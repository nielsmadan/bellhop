import contextlib
import hashlib
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Literal

from bellhop.codes import FAILURE_EXIT, LAUNCH_FAILED, USAGE_EXIT
from bellhop.codex_rpc import RpcError, connect, listener_pid, owned_socket
from bellhop.errors import BellhopError
from bellhop.files import open_private
from bellhop.identity import process_table
from bellhop.paths import state_dir
from bellhop.store import try_record_launch_server
from bellhop.trace import Emit, quiet

SOCKET_WAIT_SECONDS = 15.0
STOP_SECONDS = 5.0
POLL_SECONDS = 0.1
RPC_PROBE_SECONDS = 0.5
STATUS_POLL_SECONDS = 0.5
DAEMON_ROOT = Path("/tmp")  # noqa: S108


@dataclass(frozen=True)
class Plan:
    socket: Path
    server: list[str]
    tui: list[str]


def session_argv(socket: Path, server: Sequence[str], tui: Sequence[str]) -> list[str]:
    return ["_codex_session", str(socket), str(len(server)), *server, *tui]


def parse(argv: Sequence[str]) -> Plan | None:
    if len(argv) < 3 or not argv[1].isdigit():  # noqa: PLR2004
        return None
    count = int(argv[1])
    rest = list(argv[2:])
    if count < 1 or len(rest) <= count:
        return None
    return Plan(Path(argv[0]), rest[:count], rest[count:])


def _daemon_path(link: Path, raw_target: str, uid: int) -> Path | None:
    target = Path(raw_target)
    expected = hashlib.sha256(str(link.parent.resolve() / link.name).encode()).hexdigest()
    if target.parent.name != f"codex-daemon-{uid}" or target.name != expected:
        return None
    return target


def daemon_target(link: Path, uid: int) -> Path | None:
    try:
        raw_target = os.readlink(link)
    except OSError:
        return None
    return _daemon_path(link, raw_target, uid)


def is_reserved_socket(runtime: Path, agent: str, path: Path) -> bool:
    return path.parent == runtime and bool(
        re.fullmatch(rf"codex-{re.escape(agent)}-[0-9a-f]{{8}}\.sock", path.name)
    )


def _verified_daemon_path(link: Path, raw_target: str, uid: int) -> Path | None:
    target = _daemon_path(link, raw_target, uid)
    if (
        target is None
        or target.is_symlink()
        or target.parent.is_symlink()
        or target.parent.parent.resolve() != DAEMON_ROOT.resolve()
    ):
        return None
    return target


def _verified_daemon_target(link: Path, uid: int) -> Path | None:
    try:
        raw_target = os.readlink(link)
    except OSError:
        return None
    return _verified_daemon_path(link, raw_target, uid)


def launch_listener(runtime: Path, agent: str, socket: str) -> int | None:
    path = Path(socket)
    if not is_reserved_socket(runtime, agent, path):
        return None
    if path.is_symlink():
        target = _verified_daemon_target(path, os.getuid())
        if target is None:
            return None
        path = target
    return listener_pid(path)


def remove_socket(link: Path, uid: int) -> None:
    target = daemon_target(link, uid)
    if target is not None:
        for path in (target, target.with_name(f"{target.name}.lock")):
            path.unlink(missing_ok=True)
    if link.is_symlink() or link.is_socket():
        link.unlink(missing_ok=True)


def ignore(signum: int, frame: FrameType | None) -> None:
    return None


def signal_group(server: subprocess.Popen[bytes], signum: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(server.pid, signum)


def exited_unreaped(server: subprocess.Popen[bytes]) -> bool:
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    try:
        return os.waitid(os.P_PID, server.pid, flags) is not None
    except ChildProcessError:
        return True


def stop(server: subprocess.Popen[bytes], clock: Callable[[], float] = time.monotonic) -> None:
    if server.returncode is not None:
        return
    signal_group(server, signal.SIGTERM)
    deadline = clock() + STOP_SECONDS
    while not exited_unreaped(server) and clock() < deadline:
        time.sleep(POLL_SECONDS)
    signal_group(server, signal.SIGKILL)
    server.wait()


def wait_for_socket(
    socket: Path,
    server: subprocess.Popen[bytes],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    deadline = clock() + SOCKET_WAIT_SECONDS
    while clock() < deadline and server.poll() is None:
        if socket.exists():
            return True
        sleep(POLL_SECONDS)
    return False


def log_path(env: Mapping[str, str], socket: Path) -> Path:
    return state_dir(env) / f"{socket.stem.rsplit('-', 1)[0]}.log"


def server_log(path: Path) -> int:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    return open_private(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)


def note(text: str) -> None:
    print(f"bellhop: codex session: {text}", file=sys.stderr, flush=True)


def start_server(
    plan: Plan, log_file: Path, *, env: Mapping[str, str] | None = None
) -> subprocess.Popen[bytes]:
    log = server_log(log_file)
    try:
        return subprocess.Popen(
            plan.server,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            env=env,
            process_group=0,
        )
    finally:
        os.close(log)


@dataclass(frozen=True)
class FileId:
    dev: int
    ino: int


@dataclass(frozen=True)
class OwnedSocket:
    link: Path
    link_id: FileId
    link_target: str | None = None
    target: Path | None = None
    target_id: FileId | None = None
    lock: Path | None = None
    lock_id: FileId | None = None


def _file_id(info: os.stat_result) -> FileId:
    return FileId(info.st_dev, info.st_ino)


def _stat_id(path: Path, predicate: Callable[[int], bool]) -> FileId | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return _file_id(info) if predicate(info.st_mode) else None


def snapshot_owned_socket(link: Path, uid: int) -> OwnedSocket | None:
    try:
        info = os.lstat(link)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        try:
            raw_target = os.readlink(link)
            verified = _verified_daemon_path(link, raw_target, uid)
        except OSError:
            return None
        if verified is None:
            return OwnedSocket(link, _file_id(info), link_target=raw_target)
        lock = verified.with_name(f"{verified.name}.lock")
        return OwnedSocket(
            link,
            _file_id(info),
            link_target=raw_target,
            target=verified,
            target_id=_stat_id(verified, stat.S_ISSOCK),
            lock=lock,
            lock_id=_stat_id(lock, stat.S_ISREG),
        )
    if stat.S_ISSOCK(info.st_mode):
        return OwnedSocket(link, _file_id(info))
    return None


@dataclass(frozen=True)
class ReadyResult:
    status: Literal["ready", "failed", "foreign"]
    detail: str
    ours: bool
    owned: OwnedSocket | None = None


def listener_belongs_to(socket_path: Path, server_pid: int) -> bool | None:
    pid = listener_pid(socket_path)
    if pid is None:
        return None
    try:
        return os.getpgid(pid) == server_pid
    except (ProcessLookupError, PermissionError):
        return False


def _probe_socket_file(socket_path: Path) -> str | None:
    try:
        socket_path.lstat()
    except FileNotFoundError:
        return ""
    except OSError as error:
        return error.strerror or str(error)
    try:
        owned_socket(socket_path)
    except FileNotFoundError:
        return ""
    except (OSError, ConnectionError) as error:
        return str(error)
    return None


def _probe_ready_socket(
    socket_path: Path, server: subprocess.Popen[bytes], remaining: float
) -> tuple[ReadyResult | str, OwnedSocket | None]:
    problem = _probe_socket_file(socket_path)
    if problem is not None:
        return problem, None
    try:
        belongs = listener_belongs_to(socket_path, server.pid)
    except (OSError, ConnectionError) as error:
        return str(error), None
    if belongs is False:
        return (
            ReadyResult(
                "foreign", f"reserved socket {socket_path} belongs to another process", ours=False
            ),
            None,
        )
    if belongs is None:
        return (
            ReadyResult(
                "failed",
                f"cannot verify owner process group of reserved socket {socket_path}",
                ours=False,
            ),
            None,
        )
    owned = snapshot_owned_socket(socket_path, os.getuid())
    if owned is None:
        return (
            ReadyResult(
                "failed", f"cannot verify reserved socket identity for {socket_path}", ours=False
            ),
            None,
        )
    try:
        with connect(socket_path, min(RPC_PROBE_SECONDS, remaining)) as client:
            client.loaded()
    except (OSError, RpcError, ValueError) as error:
        return str(error), owned
    if server.poll() is not None:
        status = exit_status(server.returncode or 0)
        return (
            ReadyResult(
                "failed", f"the app server exited with status {status}", ours=True, owned=owned
            ),
            owned,
        )
    return ReadyResult("ready", "", ours=True, owned=owned), owned


def wait_for_ready_server(
    socket_path: Path,
    server: subprocess.Popen[bytes],
    timeout: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> ReadyResult:
    deadline = clock() + timeout
    last_error = ""
    owned: OwnedSocket | None = None
    while (remaining := deadline - clock()) > 0 and server.poll() is None:
        result, seen_owned = _probe_ready_socket(socket_path, server, remaining)
        if seen_owned is not None:
            owned = seen_owned
        if isinstance(result, ReadyResult):
            return result
        if result:
            last_error = result
        sleep(min(POLL_SECONDS, max(0.0, deadline - clock())))
    if server.returncode is not None:
        detail = f"the app server exited with status {exit_status(server.returncode)} before opening {socket_path}"
    elif last_error:
        detail = f"the app server on {socket_path} is not ready: {last_error}"
    else:
        detail = f"the app server did not open {socket_path} within {timeout:g}s"
    return ReadyResult("failed", detail, ours=owned is not None, owned=owned)


def exit_status(status: int) -> int:
    return 128 - status if status < 0 else status


@dataclass
class Attended:
    child: subprocess.Popen[bytes] | None = None
    signalled: int | None = None

    def forward(self, signum: int) -> bool:
        if self.child is None:
            return False
        self.signalled = signum
        with contextlib.suppress(ProcessLookupError):
            self.child.send_signal(signum)
        return True

    def attend(self, argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> int:
        signal.signal(signal.SIGINT, ignore)
        self.child = subprocess.Popen(argv, env=env)
        try:
            status = self.child.wait()
        finally:
            self.child = None
        return 128 + self.signalled if self.signalled is not None else exit_status(status)

    def start(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> subprocess.Popen[bytes]:
        signal.signal(signal.SIGINT, ignore)
        self.child = subprocess.Popen(argv, env=env)
        return self.child


def stop_attended(
    child: subprocess.Popen[bytes],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    grace: float = STOP_SECONDS,
) -> None:
    if child.poll() is not None:
        return
    if grace > 0:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            child.terminate()
        deadline = clock() + grace
        while child.poll() is None and clock() < deadline:
            sleep(POLL_SECONDS)
    if child.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            child.kill()
        child.wait()


@dataclass(frozen=True)
class AttemptWatch:
    deadline: float
    state: Callable[[], str | None]
    wait_timeout: float = SOCKET_WAIT_SECONDS
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


def _read_watch_state(watch: AttemptWatch) -> tuple[str | None, str | None]:
    try:
        return watch.state(), None
    except (BellhopError, OSError) as error:
        return None, str(error)


def _check_early_exit(
    status: int, server: subprocess.Popen[bytes], watch: AttemptWatch
) -> tuple[int, str | None]:
    state, read_error = _read_watch_state(watch)
    if state == "live":
        return exit_status(status), None
    if state == "failed":
        return FAILURE_EXIT, "the start attempt failed before binding"
    code = exit_status(status)
    if read_error is not None:
        return (
            FAILURE_EXIT,
            f"the configured terminal exited with status {code} before binding could be verified: {read_error}",
        )
    if server.poll() is not None:
        return FAILURE_EXIT, "the app server exited before the start attempt bound"
    return (
        FAILURE_EXIT,
        f"the configured terminal exited with status {code} before the start attempt bound",
    )


def _server_exit_failure(bound: bool) -> str:
    if bound:
        return "the app server exited while the terminal was running"
    return "the app server exited before the start attempt bound"


def _poll_unbound_attempt(
    watch: AttemptWatch, next_check: float
) -> tuple[float, Literal["live"] | str | None]:
    now = watch.clock()
    if now < next_check and now < watch.deadline:
        return next_check, None
    state, read_error = _read_watch_state(watch)
    if state == "live":
        return now + STATUS_POLL_SECONDS, "live"
    if state == "failed":
        return now + STATUS_POLL_SECONDS, "the start attempt failed before binding"
    if now >= watch.deadline:
        if read_error is not None:
            return now + STATUS_POLL_SECONDS, (
                f"cannot verify start attempt state at deadline: {read_error}"
            )
        return (
            now + STATUS_POLL_SECONDS,
            "the start attempt deadline passed before the session bound",
        )
    return now + STATUS_POLL_SECONDS, None


def monitor_attempt(
    attended: Attended,
    child: subprocess.Popen[bytes],
    server: subprocess.Popen[bytes],
    watch: AttemptWatch,
) -> tuple[int, str | None]:
    bound = False
    next_check = watch.clock()
    signal_deadline: float | None = None
    try:
        while (status := child.poll()) is None:
            if attended.signalled is not None:
                if signal_deadline is None:
                    signal_deadline = watch.clock() + STOP_SECONDS
                elif watch.clock() >= signal_deadline:
                    stop_attended(child, clock=watch.clock, sleep=watch.sleep, grace=0.0)
                    return 128 + attended.signalled, None
            elif server.poll() is not None:
                stop_attended(child, clock=watch.clock, sleep=watch.sleep)
                return FAILURE_EXIT, _server_exit_failure(bound)
            elif not bound:
                next_check, outcome = _poll_unbound_attempt(watch, next_check)
                if outcome == "live":
                    bound = True
                elif outcome is not None:
                    stop_attended(child, clock=watch.clock, sleep=watch.sleep)
                    return FAILURE_EXIT, outcome
            watch.sleep(POLL_SECONDS)
    finally:
        if child.poll() is None:
            stop_attended(child, clock=watch.clock, sleep=watch.sleep)
        attended.child = None
    if attended.signalled is not None:
        return 128 + attended.signalled, None
    if not bound:
        return _check_early_exit(status, server, watch)
    return exit_status(status), None


def _unlink_matching(path: Path, expected: FileId | None, predicate: Callable[[int], bool]) -> None:
    if expected is None or _stat_id(path, predicate) != expected:
        return
    with contextlib.suppress(OSError):
        path.unlink()


def remove_strict_socket(owned: OwnedSocket | None, uid: int) -> None:
    if owned is None:
        return
    try:
        info = os.lstat(owned.link)
    except OSError:
        return
    if _file_id(info) != owned.link_id:
        return
    if owned.link_target is not None:
        if not stat.S_ISLNK(info.st_mode):
            return
        try:
            current_target = os.readlink(owned.link)
        except OSError:
            return
        if current_target != owned.link_target:
            return
        if owned.target is not None:
            try:
                verified = _verified_daemon_path(owned.link, current_target, uid)
            except OSError:
                return
            if verified != owned.target:
                return
            _unlink_matching(owned.target, owned.target_id, stat.S_ISSOCK)
            if owned.lock is not None:
                _unlink_matching(owned.lock, owned.lock_id, stat.S_ISREG)
        with contextlib.suppress(OSError):
            owned.link.unlink()
    elif stat.S_ISSOCK(info.st_mode):
        with contextlib.suppress(OSError):
            owned.link.unlink()


def _check_ready_attempt(
    server: subprocess.Popen[bytes], log_file: Path, watch: AttemptWatch
) -> None:
    if watch.clock() >= watch.deadline:
        raise BellhopError(
            "the start attempt deadline passed before the terminal started", code=LAUNCH_FAILED
        )
    state, read_error = _read_watch_state(watch)
    if read_error is not None:
        raise BellhopError(
            f"cannot verify start attempt state before starting terminal: {read_error}",
            code=LAUNCH_FAILED,
        )
    if state != "starting":
        detail = (
            "the start attempt disappeared before the terminal started"
            if state is None
            else f"the start attempt is already {state} before the terminal started"
        )
        raise BellhopError(detail, code=LAUNCH_FAILED)
    if server.poll() is not None:
        status = exit_status(server.returncode or 0)
        raise BellhopError(
            f"the app server exited with status {status} before the terminal started; see {log_file}",
            code=LAUNCH_FAILED,
        )


def run_strict(
    plan: Plan,
    log_file: Path,
    env: Mapping[str, str],
    watch: AttemptWatch,
    *,
    trace: Emit = quiet,
    caller_umask: int | None = None,
) -> int:
    previous_handlers = {
        signum: signal.getsignal(signum)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    previous_umask = os.umask(caller_umask) if caller_umask is not None else None
    attended = Attended()
    owned_socket: OwnedSocket | None = None
    foreign_socket = False
    succeeded = False
    try:
        try:
            server = start_server(plan, log_file, env=env)
        except OSError as error:
            trace("failed", socket=str(plan.socket), error=str(error), fallback=False)
            raise BellhopError(
                f"cannot start the app server: {error.strerror or error}", code=LAUNCH_FAILED
            ) from error

        def clean_up(signum: int | None = None) -> None:
            for sig in (signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, ignore)
            stop(server)
            if not foreign_socket:
                remove_strict_socket(owned_socket, os.getuid())
            if signum is not None:
                trace("stop", socket=str(plan.socket), signal=signum)

        forward_signals(attended, clean_up)
        try:
            ready = wait_for_ready_server(
                plan.socket,
                server,
                watch.wait_timeout,
                clock=watch.clock,
                sleep=watch.sleep,
            )
            owned_socket = ready.owned
            if ready.status != "ready":
                foreign_socket = ready.status == "foreign"
                trace("failed", socket=str(plan.socket), log=str(log_file), fallback=False)
                detail = ready.detail if foreign_socket else f"{ready.detail}; see {log_file}"
                raise BellhopError(detail, code=LAUNCH_FAILED)
            _check_ready_attempt(server, log_file, watch)
            trace("listening", socket=str(plan.socket), server=server.pid)
            try:
                child = attended.start(plan.tui, env=env)
            except OSError as error:
                trace("failed", socket=str(plan.socket), error=str(error), fallback=False)
                raise BellhopError(
                    f"cannot run {plan.tui[0]}: {error.strerror or error}", code=LAUNCH_FAILED
                ) from error
            code, failure = monitor_attempt(attended, child, server, watch)
            if failure is not None:
                trace("failed", socket=str(plan.socket), error=failure, fallback=False)
                detail = (
                    f"{failure}; see {log_file}"
                    if failure.startswith("the app server exited")
                    else failure
                )
                raise BellhopError(detail, code=LAUNCH_FAILED)
            trace("stop", socket=str(plan.socket), exit=code, signal=attended.signalled)
            succeeded = True
            return code
        except KeyboardInterrupt:
            return 128 + signal.SIGINT
        finally:
            clean_up()
            if succeeded:
                with contextlib.suppress(OSError):
                    log_file.unlink(missing_ok=True)
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        if previous_umask is not None:
            os.umask(previous_umask)


def forward_signals(attended: Attended, idle: Callable[[int], None]) -> None:
    def handle(signum: int, frame: FrameType | None) -> None:
        if not attended.forward(signum):
            idle(signum)
            sys.exit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, handle)


def without_server(fallback: Sequence[str] | None, attended: Attended) -> int:
    if fallback is None:
        return FAILURE_EXIT
    note("starting codex without it; bellhop cannot reach this session")
    try:
        return attended.attend(fallback)
    except OSError as error:
        note(f"cannot run {fallback[0]}: {error.strerror or error}")
        return FAILURE_EXIT


def nothing(signum: int) -> None:
    return None


def record_server(state: Path, socket: Path, server: subprocess.Popen[bytes]) -> None:
    table = process_table()
    child = table.get(server.pid) if table is not None else None
    if (
        child is None
        or child.ppid != os.getpid()
        or child.started is None
        or server.poll() is not None
    ):
        return
    try_record_launch_server(state, str(socket), child.pid, child.started)


def run(
    plan: Plan,
    log_file: Path,
    *,
    fallback: Sequence[str] | None = None,
    trace: Emit = quiet,
    keep_log: bool = True,
    launch_state: Path | None = None,
) -> int:
    attended = Attended()
    try:
        server = start_server(plan, log_file)
    except OSError as error:
        if fallback is None:
            raise
        note(f"cannot start the app server: {error.strerror or error}")
        trace("failed", socket=str(plan.socket), error=str(error), fallback=True)
        forward_signals(attended, nothing)
        return without_server(fallback, attended)

    def clean_up(signum: int | None = None) -> None:
        stop(server)
        remove_socket(plan.socket, os.getuid())
        if signum is not None:
            trace("stop", socket=str(plan.socket), signal=signum)

    forward_signals(attended, clean_up)
    failed = False
    try:
        if wait_for_socket(plan.socket, server):
            if launch_state is not None:
                record_server(launch_state, plan.socket, server)
            trace("listening", socket=str(plan.socket), server=server.pid)
            code = attended.attend(plan.tui)
            trace("stop", socket=str(plan.socket), exit=code, signal=attended.signalled)
            return code
        failed = True
        note(f"the app server did not open {plan.socket}; see {log_file}")
        trace("failed", socket=str(plan.socket), log=str(log_file), fallback=fallback is not None)
    except KeyboardInterrupt:
        return 128 + signal.SIGINT
    finally:
        clean_up()
        if not keep_log and not failed:
            with contextlib.suppress(OSError):
                log_file.unlink(missing_ok=True)
    return without_server(fallback, attended)


def main(argv: Sequence[str], env: Mapping[str, str], caller_umask: int) -> int:
    plan = parse(argv)
    if plan is None:
        note("bad arguments")
        return USAGE_EXIT
    os.umask(caller_umask)
    return run(plan, log_path(env, plan.socket), launch_state=state_dir(env))
