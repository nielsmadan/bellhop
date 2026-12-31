import argparse
import errno
import os
import socket
import stat
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from bellhop.build import build_of
from bellhop.cli.context import Context
from bellhop.cli.presentation import escape_controls, print_json, print_lines, print_warnings
from bellhop.codes import DOCTOR_FAILED
from bellhop.codex_session import remove_socket
from bellhop.drain import DrainStatus, drainer_running, lock_owner, read_status
from bellhop.errors import BellhopError
from bellhop.jsonout import check_object, ok_payload
from bellhop.models import FAKE_ROUTES_ENV, Harness
from bellhop.paths import state_dir
from bellhop.routes import ENDPOINTS
from bellhop.routes.antigravity import NAME as ANTIGRAVITY_ROUTE
from bellhop.routes.antigravity import UNREACHABLE_KINDS, AntigravityRoute
from bellhop.routes.claude import SOCKET_ROUTE, ClaudeRoute
from bellhop.routes.codex import SESSION_SOCKETS
from bellhop.routes.endpoint import PING_SECONDS, EndpointKind
from bellhop.routes.opencode import NAME as OPENCODE_ROUTE
from bellhop.routes.opencode import SETUP_HINT as OPENCODE_SETUP
from bellhop.routes.opencode import OpenCodeRoute
from bellhop.routes.unix import SOCKET_PATH_LIMIT, WIRE, Pong, endpoint_path, ping
from bellhop.runtime import PRIVATE_MODE, resolve_runtime_dir
from bellhop.store import SCHEMA_VERSION, orphaned, prune, schema_version
from bellhop.targets import binding_for
from bellhop.wiring import fake_routes

PRUNE_AGE = timedelta(days=30)
LONGEST_HARNESS = "opencode"
LONGEST_PID = 99_999 if sys.platform == "darwin" else 4_194_304
NEWER_WIRE = "upgrade bellhop to match the integration"
UNVERSIONED_WIRE = 1
NAMELESS_BUILD = "a build that does not say which it is, such as one from before handovers"
REFUSED = frozenset({errno.ECONNREFUSED, errno.ENOENT})


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def _dir_check(name: str, path: Path) -> Check:
    try:
        info = path.lstat()
    except OSError as error:
        return Check(name, False, f"{path}: {error.strerror or error}")
    if not stat.S_ISDIR(info.st_mode):
        return Check(name, False, f"{path}: not a directory")
    if info.st_uid != os.getuid():
        return Check(name, False, f"{path}: owned by uid {info.st_uid}")
    mode = stat.S_IMODE(info.st_mode)
    if mode != PRIVATE_MODE:
        return Check(name, False, f"{path}: mode {mode:04o}; it must be 0700")
    if not os.access(path, os.W_OK | os.X_OK):
        return Check(name, False, f"{path}: not writable by this process")
    return Check(name, True, str(path))


def socket_inode(path: Path) -> int | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    linked = stat.S_ISLNK(info.st_mode) and path.match(SESSION_SOCKETS)
    return info.st_ino if stat.S_ISSOCK(info.st_mode) or linked else None


@contextmanager
def inside(directory: Path) -> Iterator[None]:
    home = os.open(".", os.O_RDONLY)
    try:
        os.chdir(directory)
        yield
    finally:
        os.fchdir(home)
        os.close(home)


def refuses(path: Path) -> bool:
    probe = socket.socket(socket.AF_UNIX)
    probe.settimeout(1.0)
    try:
        if len(str(path).encode()) < SOCKET_PATH_LIMIT:
            probe.connect(str(path))
        else:
            with inside(path.parent):
                probe.connect(path.name)
    except OSError as error:
        return error.errno in REFUSED
    finally:
        probe.close()
    return False


def dead_sockets(runtime: Path) -> dict[Path, int]:
    try:
        candidates = sorted(runtime.glob("*.sock"))
    except OSError:
        return {}
    inodes = {path: socket_inode(path) for path in candidates}
    return {path: ino for path, ino in inodes.items() if ino is not None and refuses(path)}


def remove_if_unchanged(path: Path, inode: int) -> bool:
    if socket_inode(path) != inode:
        return False
    if path.is_symlink():
        remove_socket(path, os.getuid())
    else:
        path.unlink(missing_ok=True)
    return True


def answering_endpoints(runtime: Path, harness: str) -> dict[str, tuple[int, Pong]]:
    try:
        candidates = sorted(runtime.glob(f"{harness}-*.sock"))
    except OSError:
        return {}
    pids = {path: path.stem.removeprefix(f"{harness}-") for path in candidates}
    pongs = {path: ping(path, timeout=PING_SECONDS) for path, pid in pids.items() if pid.isdigit()}
    return {path.name: (int(pids[path]), pong) for path, pong in pongs.items() if pong is not None}


def wire_problem(kind: EndpointKind, name: str, wire: int) -> str:
    hint = kind.old_wire if wire < WIRE else NEWER_WIRE
    return f"{name} speaks bellhop wire {wire}, this bellhop wire {WIRE}; {hint}"


def endpoint_problems(
    kind: EndpointKind, pongs: Mapping[str, tuple[int, Pong]], listed: set[int]
) -> list[str]:
    unlisted = [name for name, (pid, _) in pongs.items() if pid not in listed]
    nameless = [
        name
        for name, (pid, pong) in pongs.items()
        if pid in listed and pong.current and pong.session is None
    ]
    problems = [
        wire_problem(kind, name, UNVERSIONED_WIRE if pong.wire is None else pong.wire)
        for name, (_, pong) in pongs.items()
        if not pong.current
    ]
    if nameless:
        problems.append(f"{', '.join(nameless)} answers but cannot name its session")
    if unlisted:
        names = ", ".join(unlisted)
        why = f"; {kind.unlisted}" if kind.unlisted else ""
        problems.append(f"hooklinesinker does not list the pid behind {names}{why}")
    return problems


def _endpoint(ctx: Context, runtime: Path, harness: Harness) -> Check | None:
    try:
        listed = {s.pid for s in ctx.sessions.sessions if s.pid is not None}
    except BellhopError:
        return None
    kind = ENDPOINTS[harness]
    problems = endpoint_problems(kind, answering_endpoints(runtime, harness), listed)
    name = f"{harness} sessions"
    if not problems:
        return Check(name, True, f"every answering {harness} {kind.piece} is listed and current")
    return Check(name, False, "; ".join(problems))


def _peer_sockets(ctx: Context) -> Check | None:
    try:
        claudes = [s for s in ctx.sessions.sessions if s.harness == "claude"]
    except BellhopError:
        return None
    name = f"{SOCKET_ROUTE} sessions"
    try:
        routes = [(s, ctx.wiring.untraced(s, binding_for(s, ctx.bindings))) for s in claudes]
        accepting = [
            (session, route.socket_obstacle(session))
            for session, route in routes
            if isinstance(route, ClaudeRoute) and route.accepting(session)
        ]
    except BellhopError as error:
        return Check(name, False, str(error))
    if not accepting:
        return None
    problems = [f"{session.session_id}: {why}" for session, why in accepting if why is not None]
    if problems:
        return Check(name, False, "; ".join(problems))
    return Check(name, True, f"accepting claude sessions: {len(accepting)}, every socket usable")


def _antigravity(ctx: Context) -> Check | None:
    try:
        listed = [s for s in ctx.sessions.sessions if s.harness == "antigravity"]
    except BellhopError:
        return None
    if not listed:
        return None
    name = f"{ANTIGRAVITY_ROUTE} sessions"
    try:
        routes = [(s, ctx.wiring.untraced(s, None)) for s in listed]
        found = [
            (session, route.lookup(session))
            for session, route in routes
            if isinstance(route, AntigravityRoute)
        ]
    except BellhopError as error:
        return Check(name, False, str(error))
    problems = [f"{s.session_id}: {hit.detail}" for s, hit in found if hit.state == "broken"]
    if problems:
        return Check(name, False, "; ".join(problems))
    reachable = sum(hit.state == "answers" for _, hit in found)
    detail = f"antigravity sessions: {len(found)}, reachable: {reachable}"
    unpublished = len(found) - reachable
    if unpublished:
        detail += f"; {unpublished} publish no server ({UNREACHABLE_KINDS})"
    return Check(name, True, detail)


def _opencode(ctx: Context) -> Check | None:
    try:
        listed = [s for s in ctx.sessions.sessions if s.harness == "opencode"]
    except BellhopError:
        return None
    if not listed:
        return None
    name = f"{OPENCODE_ROUTE} sessions"
    try:
        routes = [(s, ctx.wiring.untraced(s, None)) for s in listed]
        found = [
            (session, route.lookup(session))
            for session, route in routes
            if isinstance(route, OpenCodeRoute)
        ]
    except BellhopError as error:
        return Check(name, False, str(error))
    problems = [f"{s.session_id}: {hit.detail}" for s, hit in found if hit.state == "broken"]
    if problems:
        return Check(name, False, "; ".join(problems))
    reachable = sum(hit.state == "answers" for _, hit in found)
    detail = f"opencode sessions: {len(found)}, reachable: {reachable}"
    unpublished = len(found) - reachable
    if unpublished:
        detail += f"; {unpublished} have no plugin socket ({OPENCODE_SETUP})"
    return Check(name, True, detail)


def _hls(ctx: Context) -> Check:
    try:
        count = len(ctx.sessions.sessions)
    except BellhopError as error:
        return Check("hooklinesinker", False, str(error))
    return Check("hooklinesinker", True, f"{count} live sessions")


def _runtime(ctx: Context) -> tuple[Check, Path | None]:
    try:
        path = resolve_runtime_dir(ctx.env, ctx.config)
    except BellhopError as error:
        return Check("runtime directory", False, str(error)), None
    return _dir_check("runtime directory", path), path


def _socket_paths(runtime: Path) -> Check:
    try:
        longest = endpoint_path(runtime, LONGEST_HARNESS, LONGEST_PID)
    except BellhopError as error:
        return Check("socket paths", False, str(error))
    return Check("socket paths", True, f"fit: {len(str(longest).encode())} bytes at most")


def _store(ctx: Context) -> Check:
    try:
        version = schema_version(ctx.conn)
    except BellhopError as error:
        return Check("store", False, str(error))
    return Check("store", True, f"schema version {version} of {SCHEMA_VERSION}")


def _work(ctx: Context) -> Check:
    waiting = orphaned(ctx.conn)
    try:
        return _drainer(ctx, waiting)
    except OSError as error:
        detail = f"{waiting} messages wait; cannot check or start the drainer: {error}"
        return Check("pending work", False, detail)


def drainer_build(status: DrainStatus, asking: str | None) -> str:
    if status.build is None:
        return f"{NAMELESS_BUILD}; this one is {asking or 'unknown'}"
    if asking is None:
        return f"build {status.build}; this one is unknown"
    if status.build == asking:
        return f"this build, {asking}"
    return f"another build, {status.build}; this one is {asking}"


def _drainer_health(ctx: Context, *, waiting: bool = False) -> list[Check]:
    status = read_status(ctx.env)
    running = status is not None and lock_owner(ctx.env) == status.pid
    if not running or status is None or not drainer_running(ctx.env):
        if status is not None and status.refused is not None:
            detail = f"drainer {status.pid} left because it was refused: {status.refused}"
            return [Check("drainer", not waiting, detail)]
        if status is not None and status.hls_ok is False:
            detail = (
                f"drainer {status.pid} left because it could not run hooklinesinker "
                f"({status.hooklinesinker or 'not found'}): {status.last_error}"
            )
            return [Check("drainer", not waiting, detail)]
        return []
    if status.hls_ok is False:
        detail = (
            f"drainer {status.pid} cannot run hooklinesinker ({status.hooklinesinker or 'not found'}"
            f"): {status.last_error}; repair hooklinesinker; it leaves by itself after 10 "
            "consecutive failures"
        )
        return [Check("drainer", False, detail)]
    build = drainer_build(status, build_of())
    if status.handover_error is not None:
        detail = (
            f"drainer {status.pid} could not hand over to the installed bellhop: "
            f"{status.handover_error}; it keeps delivering; it is {build}"
        )
        return [Check("drainer", False, detail)]
    found = status.hooklinesinker or "lookup pending"
    follows = f"follows {status.follows}; " if status.follows else "stays until no message waits; "
    detail = f"pid {status.pid}, hooklinesinker {found}; {follows}{build}"
    return [Check("drainer", True, detail)]


def _drainer(ctx: Context, waiting: int) -> Check:
    if waiting and not drainer_running(ctx.env):
        started = ctx.starter(ctx.env)
        note = "; started the drainer" if started is not None else ""
        return Check("pending work", False, f"{waiting} messages wait and no drainer runs{note}")
    return Check("pending work", True, f"{waiting} messages wait for the drainer")


def _fake_routes(ctx: Context) -> list[Check]:
    if not ctx.env.get(FAKE_ROUTES_ENV) or fake_routes(ctx.env):
        return []
    detail = f"{FAKE_ROUTES_ENV} is set and ignored: it acts only on a non-default state dir"
    return [Check("fake routes", False, detail)]


def _agent_configs(ctx: Context) -> list[Check]:
    try:
        agents = ctx.config.agents
    except BellhopError:
        return []
    both = sorted(
        name
        for name, agent in agents.items()
        if agent.command and not agent.wake_command and agent.unavailable is not None
    )
    wake_both = sorted(
        name
        for name, agent in agents.items()
        if not agent.command and agent.wake_command and agent.unavailable is not None
    )
    all_three = sorted(
        name
        for name, agent in agents.items()
        if agent.command and agent.wake_command and agent.unavailable is not None
    )
    parts = []
    if both:
        parts.append(
            f"{', '.join(both)}: set both command and unavailable; "
            "unavailable is ignored while command is set"
        )
    if wake_both:
        parts.append(
            f"{', '.join(wake_both)}: set both wake_command and unavailable; "
            "unavailable is ignored while wake_command is set"
        )
    if all_three:
        parts.append(
            f"{', '.join(all_three)}: set command, wake_command and unavailable; "
            "unavailable is ignored while command or wake_command is set"
        )
    if not parts:
        return []
    return [Check("agent config", False, "; ".join(parts))]


def run_checks(ctx: Context) -> tuple[list[Check], Path | None]:
    hls = _hls(ctx)
    store = _store(ctx)
    state = _dir_check("state directory", state_dir(ctx.env))
    runtime, runtime_path = _runtime(ctx)
    checks = [hls, state, runtime, store, *_fake_routes(ctx), *_agent_configs(ctx)]
    waiting = False
    if store.ok:
        waiting = orphaned(ctx.conn) > 0
        checks.append(_work(ctx))
    try:
        checks += _drainer_health(ctx, waiting=waiting)
    except OSError as error:
        checks.append(Check("drainer", False, f"cannot check the drainer: {error}"))
    if runtime_path is not None and runtime.ok:
        checks.append(_socket_paths(runtime_path))
        dead = dead_sockets(runtime_path)
        names = ", ".join(path.name for path in dead)
        checks.append(Check("sockets", not dead, f"dead: {names}" if dead else "none dead"))
        found = [_endpoint(ctx, runtime_path, harness) for harness in ENDPOINTS]
        checks += [check for check in found if check is not None]
    peers = _peer_sockets(ctx) if store.ok else None
    antigravity = _antigravity(ctx)
    opencode = _opencode(ctx)
    extra = (check for check in (peers, antigravity, opencode) if check is not None)
    return [*checks, *extra], runtime_path


def prune_all(ctx: Context, runtime: Path | None) -> dict[str, int]:
    removed = prune(ctx.conn, ctx.now() - PRUNE_AGE, ctx.now())
    dead = dead_sockets(runtime) if runtime is not None else {}
    unlinked = [path for path, inode in dead.items() if remove_if_unchanged(path, inode)]
    return {"messages": removed, "sockets": len(unlinked)}


def check_line(check: Check) -> str:
    return f"{'ok  ' if check.ok else 'FAIL'} {check.name}: {escape_controls(check.detail)}"


def doctor(args: argparse.Namespace, ctx: Context) -> int:
    checks, runtime = run_checks(ctx)
    store_ok = any(check.name == "store" and check.ok for check in checks)
    pruned = prune_all(ctx, runtime) if args.prune and store_ok else None
    if pruned is not None:
        checks, runtime = run_checks(ctx)
    failed = [check.name for check in checks if not check.ok]
    fields = {"checks": [check_object(c.name, c.ok, c.detail) for c in checks], "pruned": pruned}
    if not args.json:
        print_warnings(ctx.warnings)
        lines = [check_line(check) for check in checks]
        if pruned is not None:
            lines.append(f"pruned {pruned['messages']} messages and {pruned['sockets']} sockets")
        print_lines(lines)
    if failed:
        raise BellhopError(
            f"{len(failed)} doctor checks failed: {', '.join(failed)}",
            code=DOCTOR_FAILED,
            fields=fields,
        )
    if args.json:
        print_json(ok_payload(ctx.warnings, fields))
    return 0
