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
from bellhop.cli.waking import key_reused, wake_locked
from bellhop.codes import INVALID_CONFIG, LAUNCH_FAILED, TARGET_NOT_FOUND
from bellhop.delivery import new_id
from bellhop.envelope import check_body, check_controls, clean_sender
from bellhop.errors import BellhopError
from bellhop.jsonout import agent_object, message_object, ok_payload
from bellhop.launch import STARTUP, agent_lock, failed_start, no_command_reason
from bellhop.models import Binding, Harness, Message
from bellhop.store import find_by_key, get_binding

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


def launch(args: argparse.Namespace, ctx: Context) -> int:
    name = args.agent
    agent = ctx.config.agents.get(name)
    if agent is None:
        raise BellhopError(
            f"no agent '{name}' in {ctx.config.path}",
            code=TARGET_NOT_FOUND,
            candidates=get_close_matches(name, sorted(ctx.config.agents), n=5, cutoff=0.6),
        )
    if not agent.command:
        raise BellhopError(
            f"cannot launch '{name}': {no_command_reason(agent)} ({ctx.config.path})",
            code=INVALID_CONFIG,
        )
    with agent_lock(ctx.env, name):
        if args.key is not None:
            existing = find_by_key(ctx.conn, args.key)
            if existing is not None:
                if args.prompt is None or not asked_for(existing, name, normal_body(args.prompt)):
                    ctx.warnings.append(key_reused(args.key, existing))
                binding = next((b for b in ctx.bindings if b.agent == name), None)
                return emit_launch(name, agent.harness, binding, existing, args, ctx)
        target = ctx.resolve_target(name)
        sender = clean_sender(explicit_sender(args) or default_sender(ctx))
        draft = None
        unsent = None
        if args.prompt is not None:
            draft = Draft(check_body(normal_body(args.prompt)), sender, args.key, True)
            unsent = build(target, unrouted("idle"), draft, new_id(), ctx.now())
        cause = check_controls(args.cause, "--cause") if args.cause else "launch"
        woken = wake_locked(name, unsent, cause, ctx, retry=True)
    if woken.outcome == "start":
        ctx.kick(again=True)
    stored, binding = woken.message, woken.binding
    if woken.outcome == "send" and draft is not None:
        stored = send_message(target, draft, "idle", ctx, or_hold=False, confirm=None)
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
