import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from bellhop.cli.context import Context
from bellhop.codes import INVALID_CONFIG, LAUNCH_FAILED, START_IN_PROGRESS
from bellhop.errors import BellhopError
from bellhop.identity import ProcessTable, alive
from bellhop.jsonout import attempt_object
from bellhop.launch import (
    CannotLaunch,
    StartSetup,
    begin,
    cannot_launch,
    decide,
)
from bellhop.models import Attempt, Binding, Message
from bellhop.runtime import resolve_runtime_dir
from bellhop.store import active_wake, enqueue_wake, insert_message, parked
from bellhop.tmux import tmux_for
from bellhop.wake import new_request_id

type Outcome = Literal["start", "queue", "send", "skip", "stored"]
type WakeMode = Literal["wake", "launch", "start_only"]
type MessageSource = Message | Callable[[], Message] | None


@dataclass(frozen=True)
class Woken:
    outcome: Outcome
    message: Message | None
    binding: Binding | None
    attempt_id: str | None = None


def server_alive(binding: Binding | None, table: ProcessTable | None) -> bool:
    if binding is None or binding.app_server_pid is None or table is None:
        return False
    return alive(binding.app_server_pid, binding.process_started_at, table)


def replay_warnings(asked: Message, stored: Message) -> list[str]:
    same = (asked.addressee, asked.body) == (stored.addressee, stored.body)
    return [] if same else [key_reused(asked.key or "", stored)]


def key_reused(key: str, stored: Message) -> str:
    return f"key '{key}' is already stored for {stored.id} with another target or text"


def store(ctx: Context, message: Message | None, attempt: Attempt | None = None) -> Message | None:
    if message is None:
        return None
    addressed = replace(message, target=parked(attempt)) if attempt is not None else message
    stored = insert_message(ctx.conn, addressed)
    if stored.id != message.id:
        ctx.warnings += replay_warnings(message, stored)
    return stored


def setup(ctx: Context) -> StartSetup:
    return StartSetup(
        env=ctx.env,
        tmux=tmux_for(ctx.env, ctx.config.tmux_socket, umask=ctx.caller_umask),
        runtime_dir=lambda: resolve_runtime_dir(ctx.env, ctx.config),
        python=sys.executable,
        new_id=lambda: str(uuid.uuid4()),
    )


def refuse(agent: str, binding: Binding, message: Message | None, ctx: Context) -> BellhopError:
    failed = replace(message, state="failed", detail=binding.detail) if message else None
    return BellhopError(
        f"cannot wake '{agent}': {binding.detail}; run `bellhop launch {agent}` to retry",
        code=LAUNCH_FAILED,
        stored=store(ctx, failed),
    )


def _resolve_message(source: MessageSource) -> Message | None:
    return source() if callable(source) else source


def _warn_unlisted_codex(agent: str, binding: Binding | None, ctx: Context) -> None:
    if binding is not None and binding.state == "failed":
        ctx.warnings.append(
            f"'{agent}' has a running codex app server whose thread hooklinesinker no "
            "longer lists; messages wait until it is listed again"
        )


def _enqueue_for_agent(
    agent: str, message: MessageSource, binding: Binding | None, ctx: Context, *, parked_only: bool
) -> Woken:
    built = _resolve_message(message)
    if built is None:
        return Woken("stored", None, binding)
    stored, parked_attempt, created = enqueue_wake(
        ctx.conn, agent, built, new_request_id(), ctx.now()
    )
    if stored.id != built.id:
        ctx.warnings += replay_warnings(built, stored)
    return Woken(
        "queue" if parked_only or not created else "start", stored, binding, parked_attempt
    )


def _wake_override(
    agent: str,
    message: MessageSource,
    binding: Binding | None,
    decision: str,
    ctx: Context,
    *,
    mode: WakeMode,
) -> Woken:
    prior_wake = active_wake(ctx.conn, agent)
    if (
        prior_wake is not None
        and prior_wake.state == "started"
        and prior_wake.attempt_id is not None
    ):
        return _enqueue_for_agent(agent, message, binding, ctx, parked_only=True)
    if decision == "send":
        _warn_unlisted_codex(agent, binding, ctx)
        return Woken("skip" if mode == "start_only" else "send", None, binding)
    if decision == "queue":
        return Woken("queue", store(ctx, _resolve_message(message)), binding)
    return _enqueue_for_agent(agent, message, binding, ctx, parked_only=False)


def _prior_wake_guard(
    agent: str, message: MessageSource, binding: Binding | None, ctx: Context
) -> Woken | None:
    prior_wake = active_wake(ctx.conn, agent)
    if prior_wake is None:
        return None
    if prior_wake.state == "started" and prior_wake.attempt_id is not None:
        return _enqueue_for_agent(agent, message, binding, ctx, parked_only=True)
    ctx.warnings.append(
        f"cannot wake '{agent}': wake_command is no longer configured; the message waits"
    )
    return Woken("stored", store(ctx, _resolve_message(message)), binding)


def wake_locked(
    agent: str,
    message: MessageSource,
    cause: str,
    ctx: Context,
    *,
    mode: WakeMode,
    attempt: Attempt | None = None,
) -> Woken:
    retry = mode != "wake"
    configured = ctx.config.agents.get(agent)
    binding = next((b for b in ctx.bindings if b.agent == agent), None)
    server = server_alive(binding, ctx.table)
    decision = decide(binding, retry=retry, server_alive=server, now=ctx.now())
    ctx.expire_waits()
    attempt = attempt or ctx.open_attempt(agent)
    if attempt is not None and retry:
        raise BellhopError(
            f"cannot launch '{agent}': attempt {attempt.attempt_id} is starting it",
            code=START_IN_PROGRESS,
            fields={"attempt": attempt_object(attempt)},
        )
    if attempt is not None:
        return Woken(
            "queue", store(ctx, _resolve_message(message), attempt), binding, attempt.attempt_id
        )
    if retry:
        prior_wake = active_wake(ctx.conn, agent)
        if prior_wake is not None and (
            prior_wake.state in ("invoking", "started") or decision != "send"
        ):
            which = (
                f"attempt {prior_wake.attempt_id}"
                if prior_wake.state == "started" and prior_wake.attempt_id is not None
                else f"wake request {prior_wake.request_id}"
            )
            raise BellhopError(
                f"cannot launch '{agent}': {which} is starting it",
                code=START_IN_PROGRESS,
            )
    if configured is not None and configured.wake_command and not retry:
        return _wake_override(agent, message, binding, decision, ctx, mode=mode)
    if not retry and (configured is None or not configured.wake_command):
        guarded = _prior_wake_guard(agent, message, binding, ctx)
        if guarded is not None:
            return guarded
    if decision == "fail" and binding is not None:
        raise refuse(agent, binding, _resolve_message(message), ctx)
    if decision == "send":
        _warn_unlisted_codex(agent, binding, ctx)
        return Woken("skip" if mode == "start_only" else "send", None, binding)
    if decision == "queue":
        queued = None if mode == "start_only" else store(ctx, _resolve_message(message))
        return Woken("queue", queued, binding)
    return _launch_default(agent, binding, message, cause, ctx, retry=retry)


def _launch_default(
    agent: str,
    binding: Binding | None,
    message: MessageSource,
    cause: str,
    ctx: Context,
    *,
    retry: bool,
) -> Woken:
    entry = ctx.config.agents.get(agent)
    reason = cannot_launch(entry, ctx.env)
    if (reason is not None or entry is None) and retry:
        raise BellhopError(
            f"cannot launch '{agent}': {reason} ({ctx.config.path})", code=INVALID_CONFIG
        )
    if reason is not None or entry is None:
        ctx.warnings.append(f"cannot launch '{agent}': {reason}; the message waits")
        return Woken("stored", store(ctx, _resolve_message(message)), binding)
    built = _resolve_message(message)
    try:
        stored, started = begin(
            ctx.conn, entry, built, cause=cause, setup=setup(ctx), now=ctx.now()
        )
        if built is not None and stored is not None and stored.id != built.id:
            ctx.warnings += replay_warnings(built, stored)
    except CannotLaunch as error:
        if retry:
            raise
        ctx.warnings.append(f"cannot launch '{agent}': {error}; the message waits")
        return Woken("stored", store(ctx, built), binding)
    return Woken("start" if started is not None else "stored", stored, started or binding)
