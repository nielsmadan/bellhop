import argparse
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from bellhop.cli.context import Context
from bellhop.cli.presentation import (
    escape_controls,
    print_json,
    print_lines,
    print_warnings,
    session_lines,
)
from bellhop.codes import BINDING_CONFLICT, USAGE
from bellhop.codex_session import launch_listener
from bellhop.config import NAME_LIMIT, Config, valid_name
from bellhop.errors import BellhopError
from bellhop.identity import alive, same_start
from bellhop.identity import whoami as identify_caller
from bellhop.jsonout import SessionRoute, agent_object, ok_payload, session_object, whoami_object
from bellhop.launch import agent_lock
from bellhop.models import Binding, Harness, Session
from bellhop.routes.codex import CodexRoute, daemon_socket
from bellhop.runtime import resolve_runtime_dir
from bellhop.store import get_binding, save_binding_unless
from bellhop.targets import agent_names, agent_of, binding_for
from bellhop.tmux import Place, tmux_target
from bellhop.wiring import codex_home, wire

PROBE_BUDGET_SECONDS = 5.0
TEXT_PROBE_BUDGET_SECONDS = 0.1


def session_route(
    session: Session, binding: Binding | None, ctx: Context, deadline: float
) -> SessionRoute:
    route = ctx.wiring.untraced(session, binding)
    if isinstance(route, CodexRoute):
        reachable, status = route.observation(session, deadline)
    else:
        reachable, status = (route is not None and ctx.reachable(route, session)), None
    return SessionRoute(
        name=route.name if route is not None and reachable else None,
        reachable=reachable,
        reason=ctx.obstacle(route, session) if not reachable else None,
        thread_status=status,
    )


def session_row(
    session: Session, ctx: Context, *, deadline: float | None = None
) -> dict[str, object]:
    agent = agent_of(session, ctx.bindings)
    pending = ctx.pending_count("session", session.session_id) + (
        ctx.pending_count("agent", agent) if agent else 0
    )
    route = (
        session_route(session, binding_for(session, ctx.bindings), ctx, deadline)
        if deadline is not None
        else SessionRoute()
    )
    return session_object(session, agent=agent, route=route, pending=pending)


def probed_rows(
    listed: Sequence[Session], ctx: Context, clock: Callable[[], float] = time.monotonic
) -> tuple[list[dict[str, object]], int]:
    deadline = clock() + PROBE_BUDGET_SECONDS
    rows: list[dict[str, object]] = []
    skipped = 0
    for session in listed:
        probe = clock() < deadline
        skipped += not probe
        rows.append(session_row(session, ctx, deadline=deadline if probe else None))
    return rows, skipped


def text_thread_errors(listed: Sequence[Session], ctx: Context) -> dict[str, str]:
    codex = [session for session in listed if session.harness == "codex"]
    if not codex:
        return {}
    errors: dict[str, str] = {}
    deadline = time.monotonic() + TEXT_PROBE_BUDGET_SECONDS
    find = wire(ctx.env, lambda: ctx.config, read_only=True).untraced
    for session in codex:
        if time.monotonic() >= deadline:
            break
        route = find(session, None)
        if isinstance(route, CodexRoute):
            _, status = route.observation(session, deadline)
            if status is not None:
                errors[session.session_id] = status
    return errors


def sessions(args: argparse.Namespace, ctx: Context) -> int:
    cwd = os.path.abspath(args.cwd) if args.cwd is not None else None
    listed = [
        session
        for session in ctx.sessions.sessions
        if (args.session is None or session.session_id == args.session)
        and (args.title is None or session.title == args.title)
        and (cwd is None or (session.cwd is not None and str(session.cwd) == cwd))
    ]
    if args.json:
        if listed:
            ctx.prepare_listing(listed)
        rows, skipped = (
            ([session_row(session, ctx) for session in listed], 0)
            if args.no_probe
            else probed_rows(listed, ctx)
        )
        if skipped:
            ctx.warnings.append(
                f"stopped checking routes after {PROBE_BUDGET_SECONDS:g}s; "
                f"the last {skipped} sessions show reachable: false unchecked"
            )
        ctx.trace("sessions", listed=len(rows), reachable=sum(1 for r in rows if r["reachable"]))
        print_json(ok_payload(ctx.warnings, {"sessions": rows}))
        return 0
    try:
        errors = {} if args.no_probe else text_thread_errors(listed, ctx)
    except BellhopError as error:
        errors = {}
        ctx.warnings.append(f"cannot check codex thread status: {error}")
    print_warnings(ctx.warnings)
    print_lines(session_lines(listed, errors))
    return 0


def whoami(args: argparse.Namespace, ctx: Context) -> int:
    session = identify_caller(ctx.env, ctx.sessions.sessions, ctx.table)
    agent = ctx.caller_agent(session)
    if args.json:
        print_json(ok_payload(ctx.warnings, {"session": whoami_object(session, agent)}))
        return 0
    print_warnings(ctx.warnings)
    title = escape_controls(session.title) if session.title else "-"
    print_lines([f"{session.session_id} {session.harness} {title} {agent or '-'}"])
    return 0


@dataclass(frozen=True)
class AgentRow:
    name: str
    harness: Harness | None
    configured: bool
    binding: Binding | None
    waiting: int = 0


def agent_row(name: str, config: Config, current: Mapping[str, Binding], ctx: Context) -> AgentRow:
    configured = config.agents.get(name)
    binding = current.get(name)
    harness = configured.harness if configured else binding.harness if binding else None
    waiting = ctx.waiting_count(name, binding.session_id if binding else None)
    return AgentRow(name, harness, configured is not None, binding, waiting)


def agent_rows(ctx: Context) -> list[AgentRow]:
    current = {binding.agent: binding for binding in ctx.bindings}
    return [
        agent_row(name, ctx.config, current, ctx) for name in agent_names(ctx.config, ctx.bindings)
    ]


def agent_line(row: AgentRow) -> str:
    state = row.binding.state if row.binding else "unbound"
    session = row.binding.session_id if row.binding else None
    configured = "configured" if row.configured else "bound only"
    waiting = f" {row.waiting} waiting" if row.waiting else ""
    return escape_controls(
        f"{row.name} {row.harness} {configured} {state} {session or '-'}{waiting}"
    )


def agents(args: argparse.Namespace, ctx: Context) -> int:
    ctx.prepare_listing()
    rows = agent_rows(ctx)
    if args.json:
        objects = [
            agent_object(
                r.name, r.harness, configured=r.configured, binding=r.binding, waiting=r.waiting
            )
            for r in rows
        ]
        print_json(ok_payload(ctx.warnings, {"agents": objects}))
        return 0
    print_warnings(ctx.warnings)
    print_lines([agent_line(row) for row in rows] or ["no agents configured or bound"])
    return 0


def _holder_alive(binding: Binding, ctx: Context) -> bool:
    if binding.state == "failed":
        return False
    if binding.pid is not None:
        return ctx.table is None or alive(binding.pid, binding.process_started_at, ctx.table)
    return any(s.session_id == binding.session_id for s in ctx.sessions.sessions)


def _bound_elsewhere(binding: Binding | None, session: Session, ctx: Context) -> bool:
    if binding is None or not _holder_alive(binding, ctx):
        return False
    if binding.pid is not None:
        return not (binding.pid == session.pid and session.harness not in ("codex", "opencode"))
    return binding.session_id != session.session_id


def kept_socket(existing: Binding | None, binding: Binding) -> str | None:
    if (
        existing is not None
        and existing.state == "live"
        and existing.session_id == binding.session_id
        and existing.app_server_socket is not None
    ):
        return existing.app_server_socket
    return binding.app_server_socket


def verified_launch(existing: Binding | None, session: Session, ctx: Context) -> bool:
    if (
        existing is None
        or existing.state != "failed"
        or existing.harness != "codex"
        or session.harness != "codex"
        or existing.session_id not in (None, session.session_id)
        or not existing.app_server_socket
        or session.pid is None
        or session.pid <= 0
        or existing.app_server_pid != session.pid
        or existing.process_started_at is None
        or not same_start(session.process_started_at, existing.process_started_at)
    ):
        return False
    proc = ctx.table.get(session.pid) if ctx.table is not None else None
    if proc is None or proc.started != existing.process_started_at:
        return False
    try:
        runtime = resolve_runtime_dir(ctx.env, ctx.config, create=False)
        return launch_listener(runtime, existing.agent, existing.app_server_socket) == session.pid
    except (BellhopError, OSError, ValueError, RuntimeError):
        return False


def bound_socket(env: Mapping[str, str]) -> str | None:
    socket = daemon_socket(codex_home(env))
    return str(socket) if socket is not None else None


def bound_tmux_target(session: Session) -> str | None:
    if session.tmux_socket and session.tmux_session and session.tmux_pane:
        return tmux_target(Place(session.tmux_socket, session.tmux_session, session.tmux_pane))
    return None


def bind(args: argparse.Namespace, ctx: Context) -> int:
    name = args.agent
    if not valid_name(name):
        raise BellhopError(
            f"agent name '{name}' must use lowercase letters, digits, '_' and '-', "
            f"at most {NAME_LIMIT} characters",
            code=USAGE,
        )
    session = identify_caller(ctx.env, ctx.sessions.sessions, ctx.table)
    configured = ctx.config.agents.get(name)
    if configured is not None and configured.harness != session.harness:
        raise BellhopError(
            f"'{name}' is configured as a {configured.harness} agent; this session is {session.harness}",
            code=USAGE,
        )
    codex = session.harness == "codex"
    shared_process = session.harness in ("codex", "opencode")
    binding = Binding(
        agent=name,
        harness=session.harness,
        state="live",
        session_id=session.session_id,
        pid=None if shared_process else session.pid,
        process_started_at=session.process_started_at,
        app_server_socket=bound_socket(ctx.env) if codex else None,
        app_server_pid=session.pid if shared_process else None,
        tmux_target=bound_tmux_target(session),
        cause="bind",
        detail=None,
        updated_at=ctx.now(),
    )
    with agent_lock(ctx.env, name):
        previous = get_binding(ctx.conn, name)
        recovered = verified_launch(previous, session, ctx)
        binding = replace(binding, app_server_socket=kept_socket(previous, binding))
        held = save_binding_unless(
            ctx.conn,
            binding,
            lambda existing: (
                existing is not None
                and (existing.state == "starting" or _bound_elsewhere(existing, session, ctx))
            ),
            preserve_socket_of=previous if recovered else None,
        )
    if held is not None and held.state == "starting":
        raise BellhopError(
            f"'{name}' is starting; wait for it to go live, or run `bellhop launch {name}`",
            code=BINDING_CONFLICT,
        )
    if held is not None:
        raise BellhopError(
            f"'{name}' is bound to live session {held.session_id}", code=BINDING_CONFLICT
        )
    ctx.forget_bindings()
    ctx.kick()
    waiting = ctx.waiting_count(name, binding.session_id)
    row = agent_object(
        name, session.harness, configured=configured is not None, binding=binding, waiting=waiting
    )
    if args.json:
        print_json(ok_payload(ctx.warnings, {"agent": row}))
        return 0
    print_warnings(ctx.warnings)
    print_lines([f"bound {name} to {session.session_id}"])
    return 0
