import contextlib
import fcntl
import json
import os
import socket
import sqlite3
import sys
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, NamedTuple, Protocol

from bellhop.build import (
    DESCRIBE,
    DRAIN,
    Followed,
    Look,
    Successor,
    Watch,
    build_of,
    describe,
    followed,
    is_installed,
    launcher,
    leads_here,
    look,
    own_modules_only,
    successor_of,
)
from bellhop.config import Config, watched_config
from bellhop.delivery import (
    Channel,
    confirm_if_seen,
    drainer_may_push,
    holds_idle,
    overdue,
    push_waiting,
    ready_for_idle,
)
from bellhop.errors import BellhopError, HlsUnavailable, is_refusal_errno
from bellhop.files import drop_planted, open_private, read_private, write_private
from bellhop.hls import find_binary, list_sessions
from bellhop.identity import SESSION_VARS, ProcessTable, alive, process_table
from bellhop.launch import STARTUP, Progress, StartCheck, expired, failure, start_checker
from bellhop.models import Binding, Message, ProcessGeneration, Session, TargetKind
from bellhop.paths import state_dir
from bellhop.routes import Route, RouteFinder
from bellhop.runtime import resolve_runtime_dir
from bellhop.store import (
    GONE_DETAIL,
    REPLACED_DETAIL,
    SETTLED_DETAIL,
    abandon_starts,
    awaiting_confirmation,
    bindings,
    expire_sessions,
    fail_pending,
    fail_replaced_retry,
    fail_start,
    finish_start,
    has_work,
    oldest_pending,
    open_store,
    pending_idle,
    pending_targets,
    save_binding_unless,
    sweep_sending,
    update_bindings,
)
from bellhop.targets import (
    binding_for,
    follows_processes,
    live_session,
    refresh_bindings,
    session_addresses,
)
from bellhop.text import reason
from bellhop.tmux import Tmux, configured_server, tmux_for
from bellhop.trace import Emit, quiet, tracer
from bellhop.transcripts import ReaderFinder
from bellhop.transcripts.antigravity import root_path
from bellhop.wiring import wire

TICK_SECONDS = 1.0
PACE = timedelta(seconds=3)
GONE_POLLS = 3
EXPIRY = timedelta(hours=24)
CONFIRM_WINDOW = timedelta(minutes=10)
STALE_CLAIM = timedelta(seconds=30)
BACKOFF_MAX_SECONDS = 10.0
BACKOFF_STEPS = 4
HLS_FAILURES_LIMIT = 10
STDERR_FD = 2
LOCK_NAME = "drain.lock"
WAIT_SECONDS = 1.5
WAIT_POLL_SECONDS = 0.05
STATUS_NAME = "drain.status.json"
STATUS_LIMIT = 64 * 1024
LOG_NAME = "drain.log"
LOG_LIMIT = 1 << 20
PRIVATE_FILE = 0o600
CALLER_ONLY_PREFIXES = ("CLAUDE_CODE_MESSAGING_",)
STARTED_THROUGH = "--from"
LOCK_DESCRIPTOR = "--lock"
EXPECTED_BUILD = "--expect"


class Lock(Protocol):
    def try_acquire(self) -> bool: ...

    def release(self) -> None: ...


def same_file(one: int, other: int) -> bool:
    try:
        return os.path.samestat(os.fstat(one), os.fstat(other))
    except OSError:
        return False


class DrainLock:
    def __init__(self, path: Path, inherited: int | None = None) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = open_private(path, os.O_RDWR | os.O_CREAT, PRIVATE_FILE)
        if inherited is not None and same_file(inherited, descriptor):
            os.close(descriptor)
            descriptor = inherited
            os.set_inheritable(descriptor, False)
        self.handle: IO[str] = os.fdopen(descriptor, "r+", encoding="utf-8")

    def try_acquire(self) -> bool:
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def record_owner(self) -> None:
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(f"{os.getpid()}\n")
        self.handle.flush()

    def release(self) -> None:
        fcntl.flock(self.handle, fcntl.LOCK_UN)

    def pass_on(self, passing: bool) -> int:
        os.set_inheritable(self.handle.fileno(), passing)
        return self.handle.fileno()

    def close(self) -> None:
        self.handle.close()


def no_starts(binding: Binding, sessions: Sequence[Session], now: datetime) -> Progress:
    return Progress("waiting", "nothing checks starts here", binding)


def no_successor(now: datetime) -> Successor | None:
    return None


def stay(successor: Successor) -> None:
    return None


def no_refused(reasons: Sequence[str]) -> None:
    return None


def no_ready() -> None:
    return None


@dataclass(frozen=True)
class Deps:
    conn: sqlite3.Connection
    sessions: Callable[[], Sequence[Session]]
    routes: RouteFinder
    readers: ReaderFinder
    table: Callable[[], ProcessTable | None]
    now: Callable[[], datetime]
    sleep: Callable[[float], None]
    starts: StartCheck = no_starts
    trace: Emit = quiet
    successor: Callable[[datetime], Successor | None] = no_successor
    hand_over: Callable[[Successor], None] = stay
    refused: Sequence[str] = ()
    on_refused: Callable[[Sequence[str]], None] = no_refused
    on_ready: Callable[[], None] = no_ready


class Pushed(NamedTuple):
    at: datetime
    observed_at: datetime


@dataclass
class State:
    pushed: dict[str, Pushed] = field(default_factory=dict)
    absent: dict[str, int] = field(default_factory=dict)
    seen: dict[str, Session] = field(default_factory=dict)
    errors: dict[tuple[TargetKind, str], str] = field(default_factory=dict)
    failures: int = 0
    working: dict[str, datetime] = field(default_factory=dict)
    watch_until: datetime | None = None
    released: dict[str, int] = field(default_factory=dict)
    handover_error: str | None = None


@dataclass(frozen=True)
class View:
    present: Mapping[str, Session]
    bindings: Sequence[Binding]
    table: ProcessTable | None
    now: datetime


def follow_bindings(
    conn: sqlite3.Connection,
    observed: Sequence[Binding],
    sessions: Sequence[Session],
    table: ProcessTable | None,
    now: datetime,
) -> list[Binding]:
    refreshed = dict(zip(observed, refresh_bindings(observed, sessions, table, now), strict=True))
    return update_bindings(
        conn, lambda current: [refreshed.get(binding, binding) for binding in current]
    )


def drain_work(conn: sqlite3.Connection, now: datetime) -> bool:
    return has_work(conn, now - CONFIRM_WINDOW)


def absences(
    targets: Sequence[tuple[TargetKind, str]], present: Mapping[str, Session], state: State
) -> dict[str, int]:
    return {
        name: state.absent.get(name, 0) + 1
        for kind, name in targets
        if kind == "session" and name not in present
    }


def needs_table(current: Sequence[Binding], absent: Mapping[str, int]) -> bool:
    return follows_processes(current) or any(count >= GONE_POLLS for count in absent.values())


def known_dead(last: Session | None, table: ProcessTable | None) -> bool:
    if last is None or last.pid is None or table is None:
        return False
    return not alive(last.pid, last.process_started_at, table)


def ended(deps: Deps, state: State, target: str, view: View, route: Route | None) -> str | None:
    if target in view.present:
        return (
            REPLACED_DETAIL if route is not None and route.replaced(view.present[target]) else None
        )
    last = state.seen.get(target)
    if state.absent.get(target, 0) < GONE_POLLS or last is None:
        return None
    if known_dead(last, view.table):
        return GONE_DETAIL
    found = deps.routes(last, binding_for(last, view.bindings))
    return REPLACED_DETAIL if found is not None and found.replaced(last) else None


def paced(session: Session, state: State, now: datetime) -> bool:
    last = state.pushed.get(session.session_id)
    return last is not None and session.observed_at <= last.observed_at and now - last.at < PACE


def _hand_over(
    deps: Deps,
    state: State,
    session: Session,
    binding: Binding | None,
    route: Route,
    view: View,
) -> None:
    sid = session.session_id
    waiting = pending_idle(deps.conn, session_addresses(session, view.bindings))
    batch = [message for message in waiting if message.seq <= state.released.get(sid, 0)]
    if waiting and (ready_for_idle(route, session) or overdue(session, waiting[0], view.now)):
        # Pi gives each queued prompt a turn of its own, so one handed over early cannot be settled.
        batch = waiting[:1] if session.harness == "pi" else waiting
    if not route.reachable(session) or not batch:
        return
    channel = Channel(route, deps.readers(session, binding))
    for message in batch:
        pushed = push_waiting(deps.conn, message, session, channel, view.now)
        if pushed.detail == SETTLED_DETAIL:
            continue
        state.pushed[sid] = Pushed(view.now, session.observed_at)
        if pushed.state in ("pending", "sending"):
            return
        state.released[sid] = batch[-1].seq


def _drain_target(deps: Deps, state: State, target: tuple[TargetKind, str], view: View) -> None:
    kind, name = target
    agent = next((b for b in view.bindings if b.agent == name), None) if kind == "agent" else None
    session = (
        view.present.get(name) if kind == "session" else live_session(agent, view.present.values())
    )
    binding = agent or (binding_for(session, view.bindings) if session is not None else None)
    route = deps.routes(session, binding) if session is not None else None
    detail = ended(deps, state, name, view, route) if kind == "session" else None
    if detail is not None:
        failed = fail_pending(deps.conn, kind, name, detail, view.now)
        if failed:
            deps.trace("fail", target=name, kind=kind, detail=detail, messages=failed)
        return
    message = oldest_pending(deps.conn, kind, name)
    if session is None or message is None:
        return
    if (
        kind == "session"
        and message.generation is not None
        and session.generation is not None
        and message.generation != session.generation
    ):
        fail_replaced_retry(deps.conn, message, view.now)
        return
    if paced(session, state, view.now) or route is None:
        return
    may_push = drainer_may_push(route, session, message.urgency)
    if holds_idle(route, session) and (message.urgency == "idle" or not may_push):
        _hand_over(deps, state, session, binding, route, view)
        return
    if not route.reachable(session) or not may_push:
        return
    channel = Channel(route, deps.readers(session, binding))
    if push_waiting(deps.conn, message, session, channel, view.now).detail != SETTLED_DETAIL:
        state.pushed[session.session_id] = Pushed(view.now, session.observed_at)


def _report(
    state: State, target: tuple[TargetKind, str], error: Exception, trace: Emit = quiet
) -> None:
    text = f"{type(error).__name__}: {error}"
    if state.errors.get(target) != text:
        print(f"bellhop: drainer: {target[0]} {target[1]}: {text}", file=sys.stderr, flush=True)
        trace("error", target=target[1], kind=target[0], error=text)
    state.errors[target] = text


def first_transcript(deps: Deps, live: Binding, sessions: Sequence[Session]) -> Path | None:
    session = next((s for s in sessions if s.session_id == live.session_id), None)
    reader = deps.readers(session, live) if session is not None else None
    return reader.path(session) if reader is not None and session is not None else None


def first_receipt(
    deps: Deps, live: Binding, sessions: Sequence[Session]
) -> tuple[Path | None, ProcessGeneration | None]:
    session = next((s for s in sessions if s.session_id == live.session_id), None)
    if session is None:
        return None, None
    if live.harness == "antigravity":
        return root_path(session), session.generation
    return first_transcript(deps, live, sessions), None


def _apply_progress(
    deps: Deps, binding: Binding, progress: Progress, sessions: Sequence[Session], now: datetime
) -> None:
    if progress.state == "ready":
        transcript, generation = first_receipt(deps, progress.binding, sessions)
        finish_start(deps.conn, binding, progress.binding, now, transcript, generation)
    elif progress.state == "failed":
        prompted = binding.tmux_target is not None
        fail_start(deps.conn, binding, progress.binding, now, prompted=prompted)
    elif progress.binding != binding:
        save_binding_unless(deps.conn, progress.binding, lambda existing: existing != binding)


def _complete_start(
    deps: Deps, state: State, binding: Binding, sessions: Sequence[Session], now: datetime
) -> None:
    try:
        progress = deps.starts(binding, sessions, now)
    except Exception as error:  # noqa: BLE001
        _report(state, ("agent", binding.agent), error, deps.trace)
        if not expired(binding, now):
            return
        detail = f"not ready after {STARTUP.seconds}s ({type(error).__name__}: {error})"
        progress = failure(binding, detail, now)
    _apply_progress(deps, binding, progress, sessions, now)


def _complete_starts(
    deps: Deps,
    state: State,
    starting: Sequence[Binding],
    sessions: Sequence[Session],
    now: datetime,
) -> None:
    for binding in starting:
        try:
            _complete_start(deps, state, binding, sessions, now)
        except Exception as error:  # noqa: BLE001
            _report(state, ("agent", binding.agent), error, deps.trace)
    abandon_starts(deps.conn, now)


WORKING = frozenset({"working", "permission", "compacting"})


def still_confirmable(message: Message, working: Mapping[str, datetime], now: datetime) -> bool:
    sent = message.sent_at or message.created_at
    busy = working.get(message.session_id or "", sent)
    return now - max(sent, busy) < CONFIRM_WINDOW


def _confirm(deps: Deps, state: State, view: View) -> None:
    state.working = {
        sid: at for sid, at in state.working.items() if view.now - at < CONFIRM_WINDOW
    } | {sid: view.now for sid, session in view.present.items() if session.phase in WORKING}
    waiting = [
        message
        for message in awaiting_confirmation(deps.conn, view.now - EXPIRY)
        if still_confirmable(message, state.working, view.now)
    ]
    for message in waiting:
        session = view.present.get(message.session_id or "")
        if session is not None:
            reader = deps.readers(session, binding_for(session, view.bindings))
            confirm_if_seen(deps.conn, message, session, reader, view.now)
    state.watch_until = view.now + CONFIRM_WINDOW if waiting else None


def starting_bindings(current: Sequence[Binding]) -> list[Binding]:
    return [binding for binding in current if binding.state == "starting"]


def tick(deps: Deps, state: State) -> None:
    now = deps.now()
    sweep_sending(deps.conn, now - STALE_CLAIM)
    expire_sessions(deps.conn, now - EXPIRY, now)
    observed = bindings(deps.conn)
    try:
        sessions = deps.sessions()
    except HlsUnavailable:
        _complete_starts(deps, state, starting_bindings(bindings(deps.conn)), [], now)
        raise
    present = {session.session_id: session for session in sessions}
    targets = pending_targets(deps.conn)
    state.absent = absences(targets, present, state)
    table = deps.table() if needs_table(observed, state.absent) else None
    current = follow_bindings(deps.conn, observed, sessions, table, now)
    starting = starting_bindings(current)
    _complete_starts(deps, state, starting, sessions, now)
    if starting:
        current = bindings(deps.conn)
        targets = pending_targets(deps.conn)
    view = View(present, current, table, now)
    _confirm(deps, state, view)
    for target in targets:
        try:
            _drain_target(deps, state, target, view)
        except Exception as error:  # noqa: BLE001
            _report(state, target, error, deps.trace)
    started = {("agent", b.agent) for b in current if b.state == "starting"}
    state.errors = {
        target: text
        for target, text in state.errors.items()
        if target in targets or target in started
    }
    state.seen = {name: state.seen[name] for name in state.absent if name in state.seen} | present
    state.pushed = {sid: last for sid, last in state.pushed.items() if now - last.at < PACE}
    state.released = {sid: seq for sid, seq in state.released.items() if sid in present}


def work_left(deps: Deps, state: State) -> bool:
    watching = state.watch_until is not None and deps.now() < state.watch_until
    return drain_work(deps.conn, deps.now()) or watching


def backoff(failures: int) -> float:
    return min(TICK_SECONDS * float(2 ** min(failures, BACKOFF_STEPS)), BACKOFF_MAX_SECONDS)


def pacing_left(state: State, now: datetime) -> float:
    waits = [(PACE - (now - last.at)).total_seconds() for last in state.pushed.values()]
    return min(max([0.0, *waits]), PACE.total_seconds())


def give_way(deps: Deps, state: State) -> None:
    try:
        successor = deps.successor(deps.now())
        if successor is not None:
            deps.sleep(pacing_left(state, deps.now()))
            deps.hand_over(successor)
    except Exception as error:  # noqa: BLE001
        text = f"{type(error).__name__}: {error}"
        if text != state.handover_error:
            state.handover_error = text
            deps.trace("error", error=f"handover: {text}")
            with contextlib.suppress(OSError):
                print(f"bellhop: drainer: handover: {text}", file=sys.stderr, flush=True)


def taking_over(now: datetime) -> State:
    return State(watch_until=now + CONFIRM_WINDOW)


def run(deps: Deps, lock: Lock, state: State | None = None) -> int:
    state = state or State()
    while True:
        if not work_left(deps, state):
            lock.release()
            if not work_left(deps, state) or not lock.try_acquire():
                return 0
            continue
        give_way(deps, state)
        try:
            tick(deps, state)
            state.failures = 0
            delay = TICK_SECONDS
        except HlsUnavailable as error:
            state.failures += 1
            if state.failures == 1:
                deps.trace("hls", error=str(error))
            if state.failures >= HLS_FAILURES_LIMIT:
                deps.trace("hls_leave", error=str(error), failures=state.failures)
                print(
                    f"bellhop: drainer: {error} ({state.failures} times in a row); leaving",
                    file=sys.stderr,
                    flush=True,
                )
                lock.release()
                return 0
            delay = backoff(state.failures)
            print(f"bellhop: drainer: {error}; retrying in {delay:g}s", file=sys.stderr, flush=True)
        if deps.refused:
            summary = "; ".join(deps.refused)
            deps.on_refused(deps.refused)
            deps.trace("refused", reasons=list(deps.refused), detail=summary)
            print(f"bellhop: drainer: refused ({summary}); leaving", file=sys.stderr, flush=True)
            lock.release()
            return 0
        if state.failures == 0:
            deps.on_ready()
        deps.sleep(delay)


def drainer_starts(
    conn: sqlite3.Connection,
    routes: RouteFinder,
    env: Mapping[str, str],
    config: Callable[[], Config],
    *,
    on_refusal: Callable[[str], None] | None = None,
) -> StartCheck:
    def server(socket: str) -> Tmux | None:
        allowed = configured_server(env, config().tmux_socket, socket)
        return tmux_for(env, socket) if allowed else None

    return start_checker(conn, routes, server, on_refusal=on_refusal)


def keeping_config(error: Exception) -> None:
    print(f"bellhop: drainer: {error}; keeping the last good config", file=sys.stderr, flush=True)


def lock_path(env: Mapping[str, str]) -> Path:
    return state_dir(env) / LOCK_NAME


@dataclass(frozen=True)
class DrainStatus:
    pid: int
    started_at: str
    hooklinesinker: str | None
    hls_ok: bool | None = None
    last_error: str | None = None
    build: str | None = None
    follows: str | None = None
    handover_error: str | None = None
    refused: str | None = None
    ready: bool | None = None


def status_path(env: Mapping[str, str]) -> Path:
    return state_dir(env) / STATUS_NAME


def write_status(path: Path, status: DrainStatus) -> None:
    try:
        write_private(path, json.dumps(asdict(status)))
    except OSError as error:
        print(f"bellhop: drainer: cannot write {path}: {error}", file=sys.stderr, flush=True)


def read_status(env: Mapping[str, str]) -> DrainStatus | None:
    try:
        raw = json.loads(read_private(status_path(env), STATUS_LIMIT))
        known = {item.name for item in fields(DrainStatus)}
        return DrainStatus(**{name: raw[name] for name in raw if name in known})
    except (OSError, ValueError, TypeError):
        return None


def lock_owner(env: Mapping[str, str]) -> int | None:
    try:
        text = read_private(lock_path(env), STATUS_LIMIT).strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


class StatusFile:
    def __init__(self, path: Path, first: DrainStatus) -> None:
        self.path = path
        self.current = first
        write_status(path, first)

    def update(self, **changes: str | bool | None) -> None:
        status = replace(self.current, **changes)  # type: ignore[arg-type]
        if status != self.current:
            write_status(self.path, status)
            self.current = status


def reporting_sessions(
    env: Mapping[str, str], config: Callable[[], Config], status: StatusFile
) -> Callable[[], Sequence[Session]]:
    def listed() -> Sequence[Session]:
        hooklinesinker = None
        try:
            binary = find_binary(env, configured_path=lambda: config().hooklinesinker_path)
            hooklinesinker = str(binary)
            found = list_sessions(env, binary=binary).sessions
        except HlsUnavailable as error:
            status.update(hooklinesinker=hooklinesinker, hls_ok=False, last_error=str(error))
            raise
        status.update(hooklinesinker=hooklinesinker, hls_ok=True, last_error=None)
        return found

    return listed


def drainer_running(env: Mapping[str, str]) -> bool:
    lock = DrainLock(lock_path(env))
    try:
        if lock.try_acquire():
            lock.release()
            return False
        return True
    finally:
        lock.close()


def drainer_ready(env: Mapping[str, str]) -> bool:
    owner = lock_owner(env)
    status = read_status(env)
    return (
        owner is not None
        and status is not None
        and status.pid == owner
        and status.ready is not False
    )


def acquire_or_wait(
    lock: Lock,
    is_ready: Callable[[], bool],
    *,
    timeout: float = WAIT_SECONDS,
    poll: float = WAIT_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    if lock.try_acquire():
        return True
    if is_ready():
        return False
    deadline = clock() + timeout
    while clock() < deadline:
        sleep(min(poll, max(0.0, deadline - clock())))
        if lock.try_acquire():
            return True
        if is_ready():
            return False
    return False


def drainer_env(env: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in env.items()
        if name not in SESSION_VARS and not name.startswith(CALLER_ONLY_PREFIXES)
    }


# Some Python builds have no posix_spawn setsid; the drainer then leaves the caller's session itself.
OWN_SESSION = (
    "import os, sys; os.setsid(); os.execv(sys.executable, [sys.executable, *sys.argv[1:]])"
)

type Spawn = Callable[..., int]


def drainer_argv(executable: str, started_through: Path | str | None = None) -> list[str]:
    through = [STARTED_THROUGH, str(started_through)] if started_through is not None else []
    return [executable, "-I", "-m", "bellhop", DRAIN, *through]


def rotate_log(log: Path, limit: int = LOG_LIMIT) -> None:
    try:
        if not log.is_symlink() and log.stat().st_size > limit:
            log.replace(log.with_name(f"{LOG_NAME}.1"))
    except FileNotFoundError:
        pass


def inherited_fds(candidates: Sequence[int]) -> list[int]:
    def inheritable(fd: int) -> bool:
        try:
            return fd > STDERR_FD and os.get_inheritable(fd)
        except OSError:
            return False

    return [fd for fd in candidates if inheritable(fd)]


def open_fds() -> list[int]:
    try:
        return sorted(int(name) for name in os.listdir("/dev/fd") if name.isdigit())
    except OSError:
        return list(range(3, 256))


def spawn_detached(
    argv: Sequence[str],
    env: Mapping[str, str],
    file_actions: Sequence[tuple[object, ...]],
    spawn: Spawn = os.posix_spawn,
) -> int:
    try:
        return spawn(argv[0], argv, env, file_actions=file_actions, setsid=True)
    except NotImplementedError:
        own_session = [argv[0], "-I", "-c", OWN_SESSION, *argv[1:]]
        return spawn(argv[0], own_session, env, file_actions=file_actions)


def start_drainer(
    env: Mapping[str, str], spawn: Spawn = os.posix_spawn, called_by: str | None = None
) -> int | None:
    if drainer_running(env) and drainer_ready(env):
        return None
    started_through = launcher(sys.argv[0] if called_by is None else called_by)
    log = state_dir(env) / LOG_NAME
    rotate_log(log)
    drop_planted(log)
    opened = open_private(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, PRIVATE_FILE)
    descriptor = fcntl.fcntl(opened, fcntl.F_DUPFD_CLOEXEC, STDERR_FD + 1)
    os.close(opened)
    try:
        closes = [(os.POSIX_SPAWN_CLOSE, fd) for fd in inherited_fds(open_fds())]
        return spawn_detached(
            drainer_argv(sys.executable, started_through),
            drainer_env(env),
            [
                (os.POSIX_SPAWN_DUP2, descriptor, 1),
                (os.POSIX_SPAWN_DUP2, descriptor, 2),
                *closes,
                (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
            ],
            spawn,
        )
    finally:
        os.close(descriptor)


def successor_argv(successor: Successor, lock: DrainLock) -> list[str]:
    if not successor.takes_lock:
        return list(successor.argv)
    through = [STARTED_THROUGH, successor.launcher] if successor.launcher is not None else []
    descriptor = str(lock.pass_on(True))
    return [
        *successor.argv,
        *through,
        *(LOCK_DESCRIPTOR, descriptor),
        *(EXPECTED_BUILD, successor.build),
    ]


type Execute = Callable[[str, list[str], Mapping[str, str]], object]


def replacing(
    lock: DrainLock,
    env: Mapping[str, str],
    status: StatusFile,
    trace: Emit,
    execute: Execute = os.execve,
) -> Callable[[Successor], None]:
    def hand_over(successor: Successor) -> None:
        trace("handover", build=successor.build, was=status.current.build)
        print(f"bellhop: drainer: giving way to {successor.build}", file=sys.stderr, flush=True)
        try:
            argv = successor_argv(successor, lock)
            execute(argv[0], argv, own_modules_only(env))
        except (OSError, ValueError) as error:
            problem = f"{successor.argv[0]} does not start: {reason(error)}"
            status.update(handover_error=problem)
            trace("error", error=problem)
        finally:
            lock.pass_on(False)

    return hand_over


@dataclass(frozen=True)
class Origin:
    started_through: Path | None = None
    lock: int | None = None
    expected: str | None = None


def origin(arguments: Sequence[str]) -> Origin:
    given = dict(zip(arguments[::2], arguments[1::2], strict=False))
    through, lock = given.get(STARTED_THROUGH), given.get(LOCK_DESCRIPTOR, "")
    return Origin(
        Path(through) if through is not None else None,
        int(lock) if lock.isdecimal() else None,
        given.get(EXPECTED_BUILD),
    )


def follows(env: Mapping[str, str], came: Origin) -> Followed:
    return followed(env, came.started_through, executable=sys.executable, installed=is_installed())


def first_status(env: Mapping[str, str], came: Origin, started: datetime) -> DrainStatus:
    return DrainStatus(
        os.getpid(),
        started.isoformat(),
        None,
        build=build_of(),
        follows=follows(env, came).shown,
        ready=came.lock is not None,
    )


def watch(
    env: Mapping[str, str],
    came: Origin,
    status: StatusFile,
    now: datetime,
    trace: Emit,
    *,
    first: Look | None = None,
) -> Watch:
    def looking() -> Look:
        return look((follows(env, came).name, came.started_through))

    def report(problem: str | None) -> None:
        if problem is not None and problem != status.current.handover_error:
            trace("error", error=problem)
        status.update(follows=follows(env, came).shown, handover_error=problem)

    build = status.current.build
    misled = came.expected is not None and came.expected != build
    initial = looking() if first is None else first
    known = initial if misled or leads_here(follows(env, came).name, sys.executable) else None
    return Watch(
        build, looking, lambda: successor_of(follows(env, came), env), report, known=known, now=now
    )


def can_connect_unix(directory: Path) -> str | None:
    path = directory / f"probe-{os.getpid()}.sock"
    server: socket.socket | None = None
    client: socket.socket | None = None
    try:
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(path))
        server.listen(1)
        client = socket.socket(socket.AF_UNIX)
        client.settimeout(0.5)
        client.connect(str(path))
    except OSError as error:
        if client is not None and is_refusal_errno(error):
            return f"unix connect: {path}: {reason(error)}"
        return None
    finally:
        if client is not None:
            client.close()
        if server is not None:
            server.close()
        with contextlib.suppress(OSError):
            path.unlink()
    return None


def probe_runtime_socket(env: Mapping[str, str], config: Callable[[], Config]) -> str | None:
    try:
        directory = resolve_runtime_dir(env, config())
    except (BellhopError, OSError):
        return None
    return can_connect_unix(directory)


def main(env: Mapping[str, str], arguments: Sequence[str] = ()) -> int:
    if list(arguments) == [DESCRIBE]:
        print(describe(drainer_argv(sys.executable), sys.argv[0]))
        return 0
    came = origin(arguments)
    os.chdir("/")
    lock = DrainLock(lock_path(env), came.lock)
    if not acquire_or_wait(lock, lambda: drainer_ready(env)):
        lock.close()
        return 0
    lock.record_owner()
    started = datetime.now(UTC)
    trace = tracer(env, "drain")
    first = look((follows(env, came).name, came.started_through))
    status = StatusFile(status_path(env), first_status(env, came, started))
    watching = watch(env, came, status, started, trace, first=first)
    conn = open_store(state_dir(env))
    config = watched_config(env, on_error=keeping_config)
    refusals: list[str] = []

    def record_refusal(detail: str) -> None:
        if detail not in refusals:
            refusals.append(detail)

    probed = probe_runtime_socket(env, config)
    if probed is not None:
        record_refusal(probed)

    wiring = wire(env, config, trace, on_refusal=record_refusal)
    deps = Deps(
        conn=conn,
        sessions=reporting_sessions(env, config, status),
        routes=wiring.routes,
        readers=wiring.readers,
        table=process_table,
        now=lambda: datetime.now(UTC),
        sleep=time.sleep,
        starts=drainer_starts(conn, wiring.routes, env, config, on_refusal=record_refusal),
        trace=trace,
        successor=watching.successor,
        hand_over=replacing(lock, env, status, trace),
        refused=refusals,
        on_refused=lambda reasons: status.update(refused="; ".join(reasons)),
        on_ready=lambda: status.update(ready=True),
    )
    trace("start", build=status.current.build, handover=came.lock is not None or None)
    try:
        code = run(deps, lock, taking_over(started) if came.lock is not None else None)
        trace("exit", exit=code, refused="; ".join(refusals) if refusals else None)
        return code
    except Exception as error:  # noqa: BLE001
        traceback.print_exc()
        trace("exit", exit=1, error=f"{type(error).__name__}: {error}")
        return 1
    finally:
        conn.close()
        lock.close()
