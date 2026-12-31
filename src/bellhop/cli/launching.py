import argparse
import time
from collections.abc import Callable
from difflib import get_close_matches

from bellhop.cli.context import Context
from bellhop.cli.messages import (
    Draft,
    asked_for,
    build,
    default_sender,
    explicit_sender,
    latest,
    message_line,
    normal_body,
    send_message,
    unrouted,
)
from bellhop.cli.presentation import escape_controls, print_json, print_lines, print_warnings
from bellhop.cli.waking import WakeMode, key_reused, wake_locked
from bellhop.codes import INVALID_CONFIG, LAUNCH_FAILED, TARGET_NOT_FOUND, WAKE_COMMAND_CONFIGURED
from bellhop.delivery import new_id
from bellhop.envelope import check_body, check_controls, clean_sender
from bellhop.errors import BellhopError
from bellhop.jsonout import agent_object, message_object, ok_payload
from bellhop.launch import STARTUP, agent_lock, failed_start, no_command_reason
from bellhop.models import Binding, Harness, Message
from bellhop.store import find_by_key, get_binding
from bellhop.targets import Target

LAUNCH_WAIT_SECONDS = STARTUP.total_seconds() + 5
LAUNCH_POLL_SECONDS = 0.25


def wait_for_start(
    ctx: Context,
    agent: str,
    *,
    seconds: float = LAUNCH_WAIT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Binding | None:
    deadline = clock() + seconds
    binding = get_binding(ctx.conn, agent)
    while binding is not None and binding.state == "starting" and clock() < deadline:
        sleep(LAUNCH_POLL_SECONDS)
        binding = get_binding(ctx.conn, agent)
    if binding is not None and binding.state == "starting":
        ctx.warnings.append(f"'{agent}' is still starting after {seconds:g}s")
    return binding


def launch_lines(agent: str, binding: Binding | None, stored: Message | None) -> list[str]:
    tail = [message_line(stored)] if stored is not None else []
    if binding is None:
        return [f"{agent} not started", *tail]
    session = f" {binding.session_id}" if binding.session_id else ""
    tmux = f" (tmux {escape_controls(binding.tmux_target)})" if binding.tmux_target else ""
    return [f"{agent} {binding.state}{session}{tmux}", *tail]


def _draft_builder(
    body: str, explicit: str | None, key: str | None, ctx: Context
) -> Callable[[], Draft]:
    def build_draft() -> Draft:
        return Draft(body, clean_sender(explicit or default_sender(ctx)), key, True)

    return build_draft


def _message_builder(
    target: Target, build_draft: Callable[[], Draft], ctx: Context
) -> Callable[[], Message]:
    def build_message() -> Message:
        return build(target, unrouted("idle"), build_draft(), new_id(), ctx.now())

    return build_message


def launch(args: argparse.Namespace, ctx: Context) -> int:
    name = args.agent
    agent = ctx.config.agents.get(name)
    if agent is None:
        raise BellhopError(
            f"no agent '{name}' in {ctx.config.path}",
            code=TARGET_NOT_FOUND,
            candidates=get_close_matches(name, sorted(ctx.config.agents), n=5, cutoff=0.6),
        )
    if agent.wake_command:
        raise BellhopError(
            f"cannot launch '{name}': configured with wake_command "
            f"{escape_controls(agent.wake_command[0])}",
            code=WAKE_COMMAND_CONFIGURED,
        )
    if not agent.command:
        raise BellhopError(
            f"cannot launch '{name}': {no_command_reason(agent)} ({ctx.config.path})",
            code=INVALID_CONFIG,
        )
    prompt_text = args.prompt if args.prompt is not None else args.start_prompt
    mode: WakeMode = "start_only" if args.start_prompt is not None else "launch"
    replay: Message | None = None
    with agent_lock(ctx.env, name):
        if args.key is not None:
            replay = find_by_key(ctx.conn, args.key)
            if replay is not None and (
                prompt_text is None or not asked_for(replay, name, normal_body(prompt_text))
            ):
                ctx.warnings.append(key_reused(args.key, replay))
        if replay is None:
            target = ctx.resolve_target(name)
            explicit = explicit_sender(args)
            build_draft = (
                _draft_builder(check_body(normal_body(prompt_text)), explicit, args.key, ctx)
                if prompt_text is not None
                else None
            )
            build_message = (
                _message_builder(target, build_draft, ctx) if build_draft is not None else None
            )
            cause = check_controls(args.cause, "--cause") if args.cause else "launch"
            woken = wake_locked(name, build_message, cause, ctx, mode=mode)
    if replay is not None:
        binding = next((b for b in ctx.bindings if b.agent == name), None)
        return emit_launch(name, agent.harness, binding, replay, args, ctx)
    if woken.outcome == "start":
        ctx.kick(again=True)
    stored, binding = woken.message, woken.binding
    if woken.outcome == "send" and build_draft is not None:
        stored = send_message(target, build_draft(), "idle", ctx, or_hold=False, confirm=None)
    if woken.outcome in ("start", "queue") and not args.no_wait:
        binding = wait_for_start(ctx, name)
        stored = latest(ctx, stored) if stored is not None else None
    if binding is not None and failed_start(binding):
        raise BellhopError(
            f"cannot launch '{name}': {binding.detail}", code=LAUNCH_FAILED, stored=stored
        )
    return emit_launch(name, agent.harness, binding, stored, args, ctx)


def emit_launch(
    name: str,
    harness: Harness,
    binding: Binding | None,
    stored: Message | None,
    args: argparse.Namespace,
    ctx: Context,
) -> int:
    if args.json:
        waiting = ctx.waiting_count(name, binding.session_id if binding else None)
        row = agent_object(name, harness, configured=True, binding=binding, waiting=waiting)
        message = message_object(stored) if stored is not None else None
        print_json(ok_payload(ctx.warnings, {"agent": row, "message": message}))
        return 0
    print_warnings(ctx.warnings)
    print_lines(launch_lines(name, binding, stored))
    return 0
