import argparse
import secrets
from dataclasses import replace
from difflib import get_close_matches
from pathlib import Path

from bellhop.attempts import candidates, expired, same_request, seen_at
from bellhop.cli.context import Context
from bellhop.cli.presentation import escape_controls, print_json, print_lines, print_warnings
from bellhop.cli.waking import server_alive
from bellhop.codes import (
    ALREADY_RUNNING,
    ATTEMPT_EXPIRED,
    ATTEMPT_MISMATCH,
    ATTEMPT_SETTLED,
    ATTEMPT_UNKNOWN,
    NO_ROUTE,
    START_AMBIGUOUS,
    START_IN_PROGRESS,
    START_NOT_READY,
    TARGET_NOT_FOUND,
    USAGE,
    Code,
)
from bellhop.envelope import check_controls
from bellhop.errors import BellhopError, HlsUnavailable
from bellhop.identity import describe
from bellhop.jsonout import attempt_object, ok_payload
from bellhop.launch import STALE_START, agent_lock, session_binding
from bellhop.models import Attempt, Binding, Session
from bellhop.runtime import resolve_runtime_dir
from bellhop.store import add_attempt, complete_attempt, fail_attempt, get_attempt, get_binding

STARTER_NAMES_SESSION = frozenset({"claude", "pi"})


def refusal(message: str, code: Code, attempt: Attempt | None, ctx: Context) -> BellhopError:
    shown = attempt_object(seen_at(attempt, ctx.now())) if attempt is not None else None
    return BellhopError(message, code=code, fields={"attempt": shown})


def running(message: str, session_id: str) -> BellhopError:
    return BellhopError(message, code=ALREADY_RUNNING, fields={"session_id": session_id})


def in_progress(rival: Attempt, ctx: Context) -> BellhopError:
    return refusal(
        f"'{rival.agent}' is already being started by attempt {rival.attempt_id}",
        START_IN_PROGRESS,
        rival,
        ctx,
    )


def known_attempt(args: argparse.Namespace, ctx: Context) -> Attempt:
    found = get_attempt(ctx.conn, args.agent, args.attempt)
    if found is None:
        raise BellhopError(
            f"'{args.agent}' has no start attempt {args.attempt}", code=ATTEMPT_UNKNOWN
        )
    return found


def require_starting(attempt: Attempt, ctx: Context) -> None:
    if expired(attempt, ctx.now()):
        raise refusal(
            f"attempt {attempt.attempt_id} passed its deadline", ATTEMPT_EXPIRED, attempt, ctx
        )
    if attempt.state != "starting":
        raise refusal(
            f"attempt {attempt.attempt_id} has already ended as {attempt.state}",
            ATTEMPT_SETTLED,
            attempt,
            ctx,
        )


def remembered(binding: Binding, session_id: str) -> Session:
    return Session(
        session_id=session_id,
        binding_id="",
        harness=binding.harness,
        title=None,
        cwd=None,
        transcript_path=None,
        phase="unknown",
        observed_at=binding.updated_at,
        pid=binding.pid or binding.app_server_pid,
        process_started_at=binding.process_started_at,
        tmux_pane=None,
        tmux_socket=None,
    )


def refuse_reachable(binding: Binding | None, ctx: Context, *, besides: str | None = None) -> None:
    if binding is None or binding.session_id is None or binding.session_id == besides:
        return
    if binding.state != "live" and not server_alive(binding, ctx.table):
        return
    listed = (s for s in ctx.sessions.sessions if s.session_id == binding.session_id)
    session = next(listed, None) or remembered(binding, binding.session_id)
    route = ctx.routes(session, binding)
    if route is None:
        return
    reachable, refused = ctx.probe(route, session, strict=True)
    if refused is not None:
        raise BellhopError(
            f"cannot tell whether session {session.session_id} of '{binding.agent}' still runs; "
            f"the sandbox refused its route ({refused})",
            code=NO_ROUTE,
        )
    if reachable:
        raise running(
            f"'{binding.agent}' is bound to reachable session {session.session_id}",
            session.session_id,
        )


def bound(agent: str, ctx: Context) -> Binding | None:
    return next((binding for binding in ctx.bindings if binding.agent == agent), None)


def new_attempt(args: argparse.Namespace, ctx: Context) -> Attempt:
    agent = ctx.config.agents[args.agent]
    now = ctx.now()
    if args.deadline <= now:
        raise BellhopError("--deadline is in the past", code=USAGE)
    names_session = agent.harness in STARTER_NAMES_SESSION
    if names_session and args.session is None:
        raise BellhopError(
            f"'{agent.name}' is a {agent.harness} agent; give the new session's id with --session",
            code=USAGE,
        )
    if not names_session and args.session is not None:
        raise BellhopError(
            f"'{agent.name}' is a {agent.harness} agent; its session id is found by the marker, "
            "so leave --session out",
            code=USAGE,
        )
    socket = (
        resolve_runtime_dir(ctx.env, ctx.config) / f"codex-{agent.name}-{secrets.token_hex(4)}.sock"
        if agent.harness == "codex"
        else None
    )
    return Attempt(
        agent=agent.name,
        attempt_id=args.attempt,
        harness=agent.harness,
        state="starting",
        session_id=args.session,
        marker=None if names_session else f"[bellhop-start {secrets.token_hex(16)}]",
        app_server_socket=str(socket) if socket is not None else None,
        deadline=args.deadline,
        announced_at=now.replace(microsecond=0),
    )


def reserve(args: argparse.Namespace, ctx: Context) -> Attempt:
    attempt = new_attempt(args, ctx)
    ctx.expire_waits()
    rival = ctx.open_attempt(attempt.agent)
    if rival is not None:
        raise in_progress(rival, ctx)
    binding = bound(attempt.agent, ctx)
    if (
        binding is not None
        and binding.state == "starting"
        and ctx.now() - binding.updated_at <= STALE_START
    ):
        raise refusal(
            f"'{attempt.agent}' is already being started by bellhop", START_IN_PROGRESS, None, ctx
        )
    refuse_reachable(binding, ctx)
    if any(s.session_id == attempt.session_id for s in ctx.sessions.sessions):
        raise running(
            f"session {attempt.session_id} is already running; announce a new session id",
            args.session,
        )
    rival = add_attempt(ctx.conn, attempt, ctx.now())
    if rival is not None:
        raise in_progress(rival, ctx)
    return attempt


def announce(args: argparse.Namespace, ctx: Context) -> int:
    name = args.agent
    if name not in ctx.config.agents:
        raise BellhopError(
            f"no agent '{name}' in {ctx.config.path}",
            code=TARGET_NOT_FOUND,
            candidates=get_close_matches(name, sorted(ctx.config.agents), n=5, cutoff=0.6),
        )
    with agent_lock(ctx.env, name):
        known = get_attempt(ctx.conn, name, args.attempt)
        if known is not None and not same_request(known, args.deadline, args.session):
            raise refusal(
                f"attempt {known.attempt_id} was announced with another deadline or session",
                ATTEMPT_MISMATCH,
                known,
                ctx,
            )
        attempt = known or reserve(args, ctx)
        if known is None:
            require_starting(attempt, ctx)
    return emit(attempt, args, ctx, replayed=known is not None)


def start_status(args: argparse.Namespace, ctx: Context) -> int:
    attempt = seen_at(known_attempt(args, ctx), ctx.now())
    if attempt.state != "starting" or attempt.marker is None:
        return emit(attempt, args, ctx)
    try:
        found = candidates(attempt, ctx.surroundings)
    except HlsUnavailable as error:
        ctx.warnings.append(f"cannot look for the session: {error}")
        return emit(attempt, args, ctx)
    if len(found) > 1:
        ctx.warnings.append(f"more than one session starts with the marker: {', '.join(found)}")
    return emit(replace(attempt, session_id=found[0]) if len(found) == 1 else attempt, args, ctx)


def started_session(attempt: Attempt, session_id: str, ctx: Context) -> Session:
    if attempt.marker is None and attempt.session_id != session_id:
        raise refusal(
            f"attempt {attempt.attempt_id} announced session {attempt.session_id}, "
            f"not {session_id}",
            ATTEMPT_MISMATCH,
            attempt,
            ctx,
        )
    found = candidates(attempt, ctx.surroundings)
    listed = [s for s in ctx.sessions.sessions if s.session_id in found]
    if len(found) > 1:
        error = refusal(
            f"more than one session starts with the marker of attempt {attempt.attempt_id}",
            START_AMBIGUOUS,
            attempt,
            ctx,
        )
        error.candidates = [describe(session) for session in listed]
        raise error
    if found and found[0] != session_id:
        raise refusal(
            f"the marker of attempt {attempt.attempt_id} is in session {found[0]}, "
            f"not {session_id}",
            ATTEMPT_MISMATCH,
            attempt,
            ctx,
        )
    if not found or not listed:
        missing = (
            "no session starts with its marker" if not found else "hooklinesinker does not list it"
        )
        raise refusal(
            f"session {session_id} is not ready: {missing}", START_NOT_READY, attempt, ctx
        )
    if listed[0].harness != attempt.harness:
        raise refusal(
            f"session {session_id} is {listed[0].harness}; '{attempt.agent}' is {attempt.harness}",
            ATTEMPT_MISMATCH,
            attempt,
            ctx,
        )
    return listed[0]


def bind_attempt(attempt: Attempt, session: Session, ctx: Context) -> Attempt:
    held = get_binding(ctx.conn, attempt.agent) if bound(attempt.agent, ctx) else None
    refuse_reachable(held, ctx, besides=session.session_id)
    binding = session_binding(
        attempt.agent,
        session,
        cause=f"start {attempt.attempt_id}",
        socket=attempt.app_server_socket,
        now=ctx.now(),
    )
    if attempt.app_server_socket is not None:
        reachable, refused = ctx.probe_socket(Path(attempt.app_server_socket), session)
        obstacle = (
            f"the attempt's app server {attempt.app_server_socket} is unreachable or "
            "does not have this thread loaded"
        )
    else:
        route = ctx.routes(session, binding)
        reachable, refused = ctx.probe(route, session) if route is not None else (False, None)
        obstacle = ctx.obstacle(route, session)
    if not reachable:
        why = refused or obstacle
        raise refusal(
            f"session {session.session_id} is not ready: {why}", START_NOT_READY, attempt, ctx
        )
    done = replace(attempt, state="live", session_id=session.session_id)
    if not complete_attempt(ctx.conn, attempt, done, held=held, binding=binding, clock=ctx.now):
        require_starting(attempt, ctx)
        raise refusal(
            f"the binding of '{attempt.agent}' changed during the check; try again",
            START_NOT_READY,
            attempt,
            ctx,
        )
    ctx.forget_bindings()
    ctx.kick(again=True)
    return done


def complete(args: argparse.Namespace, ctx: Context) -> int:
    known_attempt(args, ctx)
    with agent_lock(ctx.env, args.agent):
        attempt = known_attempt(args, ctx)
        if (attempt.state, attempt.session_id) != ("live", args.session):
            require_starting(attempt, ctx)
            attempt = bind_attempt(attempt, started_session(attempt, args.session, ctx), ctx)
    return emit(attempt, args, ctx)


def fail(args: argparse.Namespace, ctx: Context) -> int:
    reason = check_controls(args.reason, "--reason")
    known_attempt(args, ctx)
    with agent_lock(ctx.env, args.agent):
        attempt = known_attempt(args, ctx)
        if (attempt.state, attempt.reason) != ("failed", reason):
            require_starting(attempt, ctx)
            failed = replace(attempt, state="failed", reason=reason)
            if not fail_attempt(ctx.conn, attempt, failed, ctx.now):
                require_starting(known_attempt(args, ctx), ctx)
            attempt = failed
    return emit(attempt, args, ctx)


def attempt_lines(attempt: Attempt, *, replayed: bool | None) -> list[str]:
    reason = f" ({escape_controls(attempt.reason)})" if attempt.reason else ""
    again = " already announced" if replayed else ""
    session = escape_controls(attempt.session_id or "-")
    line = f"{attempt.agent} {attempt.attempt_id} {attempt.state} {session}{again}{reason}"
    marker = [f"start its first text with {attempt.marker}"] if attempt.marker else []
    return [line, *(marker if replayed is False else [])]


def emit(
    attempt: Attempt, args: argparse.Namespace, ctx: Context, *, replayed: bool | None = None
) -> int:
    shown = seen_at(attempt, ctx.now())
    if args.json:
        fields = {} if replayed is None else {"replayed": replayed}
        print_json(ok_payload(ctx.warnings, {"attempt": attempt_object(shown), **fields}))
        return 0
    print_warnings(ctx.warnings)
    print_lines(attempt_lines(shown, replayed=replayed))
    return 0
