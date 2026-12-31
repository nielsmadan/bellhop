import contextlib
import hashlib
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from bellhop import codex_session
from bellhop.codes import STORE_ERROR
from bellhop.codex_session import (
    parse,
    remove_socket,
    server_log,
    session_argv,
    stop,
    wait_for_socket,
)
from bellhop.errors import BellhopError
from bellhop.identity import Proc
from bellhop.models import Binding
from bellhop.paths import state_dir
from bellhop.store import begin_start, get_binding, get_message, open_store
from conftest import NOW, STARTED, make_message

SERVER = """
import os, sys, time
link, target, pidfile = sys.argv[1:4]
open(pidfile, "w").write(str(os.getpid()))
os.makedirs(os.path.dirname(target), exist_ok=True)
open(target, "w").close()
open(target + ".lock", "w").close()
os.symlink(target, link)
time.sleep(60)
"""


def daemon_target(daemons: Path, link: Path) -> Path:
    name = hashlib.sha256(str(link.parent.resolve() / link.name).encode()).hexdigest()
    return daemons / f"codex-daemon-{os.getuid()}" / name


READY_SECONDS = 60
MARKING_TUI = """
import sys, time
open(sys.argv[1], "w").close()
time.sleep(60)
"""


def gone(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def wrapper(tmp_path: Path, server: str, tui: list[str]) -> tuple[list[str], Path, Path, Path]:
    link = tmp_path / "rt" / "codex-nanna-abcd.sock"
    link.parent.mkdir()
    target = daemon_target(tmp_path / "daemons", link)
    pidfile = tmp_path / "server.pid"
    serve = [sys.executable, "-c", server, str(link), str(target), str(pidfile)]
    argv = [sys.executable, "-I", "-m", "bellhop", *session_argv(link, serve, tui)]
    return argv, link, target, pidfile


def env(tmp_path: Path) -> dict[str, str]:
    return {**os.environ, "XDG_STATE_HOME": str(tmp_path / "state")}


def test_launch_listener_follows_only_the_daemon_link_for_that_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        tempfile.TemporaryDirectory(dir="/tmp", prefix="") as directory,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        root = Path(directory)
        monkeypatch.setattr(codex_session, "DAEMON_ROOT", root)
        runtime = root / "runtime"
        runtime.mkdir(mode=0o700)
        link = runtime / "codex-nanna-abcdef01.sock"
        target = daemon_target(root, link)
        target.parent.mkdir(mode=0o700)
        link.symlink_to(target)
        listener.bind(str(target))
        listener.listen()
        assert codex_session.launch_listener(runtime, "nanna", str(link)) == os.getpid()
        other = runtime / "codex-nanna-abcdef02.sock"
        other.symlink_to(target)
        assert codex_session.launch_listener(runtime, "nanna", str(other)) is None


@pytest.mark.parametrize("case", ["available", "no-table", "busy"])
def test_the_launch_wrapper_records_its_child_before_the_tui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    launch_env = {"XDG_STATE_HOME": str(tmp_path / "state")}
    path = tmp_path / "codex-nanna-abcdef01.sock"
    start = Binding(
        "nanna", "codex", "starting", None, None, None, str(path), None, None, "launch", None, NOW
    )
    child = Mock(pid=4343, poll=Mock(return_value=None))
    table = {child.pid: Proc(child.pid, os.getpid(), STARTED)} if case != "no-table" else None
    monkeypatch.setattr(codex_session, "process_table", lambda: table)
    monkeypatch.setattr(codex_session, "start_server", lambda *_: child)
    monkeypatch.setattr(codex_session, "wait_for_socket", lambda *_: True)
    monkeypatch.setattr(codex_session, "forward_signals", lambda *_: None)
    monkeypatch.setattr(codex_session, "stop", lambda *_: None)
    monkeypatch.setattr(os, "umask", lambda _: 0)
    with closing(open_store(state_dir(launch_env))) as conn:
        message = make_message(1, target_kind="agent", target="nanna", route="launch")
        stored, _ = begin_start(conn, start, message, NOW)
        other = replace(start, agent="other", app_server_socket=str(path) + ".other")
        begin_start(conn, other, None, NOW)

        def attend(tui: codex_session.Attended, argv: list[str]) -> int:
            current = get_binding(conn, "nanna")
            assert current is not None
            if case == "busy":
                assert conn.in_transaction, "the wrapper waited for the writer to release"
            assert (current.app_server_pid, current.process_started_at) == (
                (child.pid, STARTED) if case == "available" else (None, None)
            )
            assert get_binding(conn, "other") == other
            assert get_message(conn, message.id) == stored
            return 7

        monkeypatch.setattr(codex_session.Attended, "attend", attend)
        argv = session_argv(path, ["fake-server"], ["fake-tui"])
        release = threading.Timer(2, conn.rollback)
        if case == "busy":
            conn.execute("BEGIN IMMEDIATE")
            release.start()
        try:
            assert codex_session.main(argv[1:], launch_env, 0o077) == 7
        finally:
            if case == "busy":
                release.cancel()
                release.join()
                conn.rollback()


def test_the_arguments_round_trip() -> None:
    argv = session_argv(Path("/rt/s.sock"), ["codex", "app-server", "--"], ["codex", "--", "hi"])

    plan = parse(argv[1:])

    assert plan is not None
    assert (plan.socket, plan.server, plan.tui) == (
        Path("/rt/s.sock"),
        ["codex", "app-server", "--"],
        ["codex", "--", "hi"],
    )


def test_bad_arguments_do_not_parse() -> None:
    assert [parse(["/s", "x", "a"]), parse(["/s", "2", "a", "b"]), parse(["/s"])] == [None] * 3


def test_when_the_tui_exits_the_server_stops_and_its_socket_is_removed(tmp_path: Path) -> None:
    tui = [sys.executable, "-c", "import sys; sys.exit(3)"]
    argv, link, target, pidfile = wrapper(tmp_path, SERVER, tui)

    code = subprocess.run(argv, env=env(tmp_path), timeout=30, check=False).returncode

    assert code == 3
    assert gone(int(pidfile.read_text())) is True
    assert (
        link.is_symlink(),
        target.exists(),
        target.with_name(f"{target.name}.lock").exists(),
    ) == (
        False,
        False,
        False,
    )
    assert (tmp_path / "state" / "bellhop" / "codex-nanna.log").exists() is True


def started(marker: Path, process: subprocess.Popen[bytes]) -> bool:
    deadline = time.monotonic() + READY_SECONDS
    while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    return marker.exists()


def test_a_hangup_stops_the_server_too(tmp_path: Path) -> None:
    marker = tmp_path / "tui-started"
    tui = [sys.executable, "-c", MARKING_TUI, str(marker)]
    argv, link, _, pidfile = wrapper(tmp_path, SERVER, tui)
    process = subprocess.Popen(argv, env=env(tmp_path), process_group=0)
    if not started(marker, process):
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(10)
        if pidfile.exists():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(int(pidfile.read_text()), signal.SIGKILL)
        pytest.fail("the wrapper never became ready")

    process.send_signal(signal.SIGHUP)
    code = process.wait(10)

    assert (code, gone(int(pidfile.read_text())), link.is_symlink()) == (
        128 + signal.SIGHUP,
        True,
        False,
    )


def test_waiting_for_the_socket_gives_up_at_its_deadline(tmp_path: Path) -> None:
    server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    ticks = iter(range(0, 1000, 5))
    try:
        opened = wait_for_socket(tmp_path / "never.sock", server, clock=lambda: float(next(ticks)))
    finally:
        server.kill()
        server.wait(5)

    assert opened is False


def test_waiting_for_the_socket_ends_when_the_server_exits(tmp_path: Path) -> None:
    server = subprocess.Popen([sys.executable, "-c", "pass"])
    server.wait(10)

    assert wait_for_socket(tmp_path / "never.sock", server) is False


def test_only_a_daemon_socket_named_for_the_link_is_removed(tmp_path: Path) -> None:
    other = tmp_path / "elsewhere" / "keep.sock"
    other.parent.mkdir()
    other.touch()
    link = tmp_path / "s.sock"
    link.symlink_to(other)

    remove_socket(link, os.getuid())

    assert (link.is_symlink(), other.exists()) == (False, True)


SPAWNING_SERVER = """
import os, subprocess, sys, time
link, target, pidfile = sys.argv[1:4]
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
open(pidfile, "w").write(str(child.pid))
os.makedirs(os.path.dirname(target), exist_ok=True)
open(target, "w").close()
os.symlink(target, link)
child.wait()
"""
SIGINT_TUI = """
import signal, sys
open(sys.argv[1], "w").write(str(signal.getsignal(signal.SIGINT) == signal.SIG_IGN))
"""


def test_the_server_s_whole_process_group_stops_with_the_tui(tmp_path: Path) -> None:
    argv, _, _, pidfile = wrapper(tmp_path, SPAWNING_SERVER, ["/usr/bin/true"])

    subprocess.run(argv, env=env(tmp_path), timeout=30, check=False)

    assert gone(int(pidfile.read_text())) is True


def test_the_tui_does_not_inherit_an_ignored_sigint(tmp_path: Path) -> None:
    seen = tmp_path / "sigint"
    tui = [sys.executable, "-c", SIGINT_TUI, str(seen)]
    argv, _, _, _ = wrapper(tmp_path, SERVER, tui)

    subprocess.run(argv, env=env(tmp_path), timeout=30, check=False)

    assert seen.read_text() == "False"


def test_stopping_a_server_twice_never_signals_a_group_the_second_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], process_group=0
    )
    signalled: list[int] = []
    real = os.killpg

    def recording(pgid: int, signum: int) -> None:
        signalled.append(signum)
        real(pgid, signum)

    monkeypatch.setattr(os, "killpg", recording)
    stop(server)
    first = list(signalled)
    stop(server)

    assert (first[0], signalled) == (signal.SIGTERM, first)


UMASK_TUI = """
import os, sys
mask = os.umask(0)
open(sys.argv[1], "w").write(oct(mask))
"""


def test_the_server_and_tui_get_the_caller_s_umask_not_bellhop_s(tmp_path: Path) -> None:
    seen = tmp_path / "umask"
    argv, _, _, _ = wrapper(tmp_path, SERVER, [sys.executable, "-c", UMASK_TUI, str(seen)])

    subprocess.run(argv, env=env(tmp_path), timeout=30, check=False, umask=0o022)

    assert seen.read_text() == "0o22"


def test_the_server_log_replaces_a_planted_link_and_leaves_its_target(tmp_path: Path) -> None:
    target = tmp_path / "zshrc"
    target.write_text("mine\n")
    log = tmp_path / "state" / "codex-nanna.log"
    log.parent.mkdir()
    log.symlink_to(target)

    os.close(server_log(log))

    assert (target.read_text(), log.is_symlink()) == ("mine\n", False)


TRAPPING_TUI = """
import signal, sys, time
marker, caught = sys.argv[1:3]
def leave(signum, frame):
    open(caught, "w").write(str(signum))
    sys.exit(0)
signal.signal(signal.SIGTERM, leave)
open(marker, "w").close()
time.sleep(60)
"""


def test_a_termination_reaches_the_tui_so_it_can_leave_by_itself(tmp_path: Path) -> None:
    marker, caught = tmp_path / "tui-started", tmp_path / "tui-caught"
    tui = [sys.executable, "-c", TRAPPING_TUI, str(marker), str(caught)]
    argv, link, _, pidfile = wrapper(tmp_path, SERVER, tui)
    process = subprocess.Popen(argv, env=env(tmp_path), process_group=0)
    if not started(marker, process):
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(10)
        pytest.fail("the wrapper never became ready")

    process.send_signal(signal.SIGTERM)
    code = process.wait(10)

    assert caught.read_text() == str(int(signal.SIGTERM))
    assert (code, gone(int(pidfile.read_text())), link.is_symlink()) == (
        128 + signal.SIGTERM,
        True,
        False,
    )


def test_a_tui_killed_by_a_signal_gives_the_shell_s_exit_code(tmp_path: Path) -> None:
    tui = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
    argv, _, _, _ = wrapper(tmp_path, SERVER, tui)

    code = subprocess.run(argv, env=env(tmp_path), timeout=30, check=False).returncode

    assert code == 128 + signal.SIGKILL


def test_is_reserved_socket_requires_runtime_dir_and_exact_pattern(tmp_path: Path) -> None:
    rt = tmp_path / "rt"
    assert codex_session.is_reserved_socket(rt, "coder", rt / "codex-coder-0123abcd.sock") is True
    assert codex_session.is_reserved_socket(rt, "coder", rt / "codex-other-0123abcd.sock") is False
    assert (
        codex_session.is_reserved_socket(rt, "coder", tmp_path / "codex-coder-0123abcd.sock")
        is False
    )
    assert codex_session.is_reserved_socket(rt, "coder", rt / "codex-coder-short.sock") is False


def test_remove_strict_socket_noop_when_owned_is_none(tmp_path: Path) -> None:
    other = tmp_path / "other.sock"
    other.write_text("keep")
    link = tmp_path / "codex-coder-0123abcd.sock"
    link.symlink_to(other)

    codex_session.remove_strict_socket(None, os.getuid())

    assert link.is_symlink() is True
    assert other.exists() is True


def test_remove_strict_socket_retains_replaced_entries_and_removes_unchanged(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = os.getuid()
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="") as directory:
        daemon_root = Path(directory)
        monkeypatch.setattr(codex_session, "DAEMON_ROOT", daemon_root)

        # Replaced direct socket is retained (replace over live original to avoid inode reuse).
        direct = short_tmp / "codex-coder-0123abcd.sock"
        direct_new = short_tmp / "codex-coder-new.sock"
        with socket.socket(socket.AF_UNIX) as sock1, socket.socket(socket.AF_UNIX) as sock2:
            sock1.bind(str(direct))
            owned_direct = codex_session.snapshot_owned_socket(direct, uid)
            sock2.bind(str(direct_new))
            os.replace(direct_new, direct)
            codex_session.remove_strict_socket(owned_direct, uid)
            assert direct.exists() is True

        # Replaced lock is retained; unchanged daemon symlink and target are removed.
        link = short_tmp / "codex-coder-deadbeef.sock"
        expected = hashlib.sha256(str(link.parent.resolve() / link.name).encode()).hexdigest()
        target = daemon_root / f"codex-daemon-{uid}" / expected
        target.parent.mkdir()
        lock = target.with_name(f"{target.name}.lock")
        lock.write_text("orig-lock")
        lock_new = target.with_name("r.lock")
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(target))
            link.symlink_to(target)
            owned_link = codex_session.snapshot_owned_socket(link, uid)
            assert owned_link is not None
            lock_new.write_text("new-lock")
            os.replace(lock_new, lock)
            codex_session.remove_strict_socket(owned_link, uid)
            assert (link.is_symlink(), target.exists(), lock.read_text()) == (
                False,
                False,
                "new-lock",
            )

        # Replaced daemon target socket is retained; unchanged symlink is removed.
        target_new = target.with_name("r.sock")
        with socket.socket(socket.AF_UNIX) as sock, socket.socket(socket.AF_UNIX) as sock2:
            sock.bind(str(target))
            link.symlink_to(target)
            owned_target = codex_session.snapshot_owned_socket(link, uid)
            sock2.bind(str(target_new))
            os.replace(target_new, target)
            codex_session.remove_strict_socket(owned_target, uid)
            assert (link.is_symlink(), target.exists()) == (False, True)
        target.unlink()

        # Replaced symlink itself is retained with its new target.
        other = short_tmp / "replacement.sock"
        other.write_text("keep")
        link_new = short_tmp / "codex-coder-repl.sock"
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(target))
            link.symlink_to(target)
            owned_old = codex_session.snapshot_owned_socket(link, uid)
            link_new.symlink_to(other)
            os.replace(link_new, link)
            codex_session.remove_strict_socket(owned_old, uid)
            assert (link.is_symlink(), os.readlink(link), other.exists()) == (
                True,
                str(other),
                True,
            )
        link.unlink()
        target.unlink()

        # Unchanged daemon symlink, target, and lock are all removed.
        lock.write_text("own-lock")
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(target))
            link.symlink_to(target)
            owned_all = codex_session.snapshot_owned_socket(link, uid)
            codex_session.remove_strict_socket(owned_all, uid)
            assert (link.is_symlink(), target.exists(), lock.exists()) == (False, False, False)


@pytest.mark.parametrize("symlinked_parent", [False, True])
def test_snapshot_owned_socket_skips_unverified_daemon_target_and_removes_only_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlinked_parent: bool
) -> None:
    uid = os.getuid()
    daemon_root = tmp_path / "daemon-root"
    daemon_root.mkdir()
    monkeypatch.setattr(codex_session, "DAEMON_ROOT", daemon_root)
    link = tmp_path / "codex-coder-0123abcd.sock"
    expected = hashlib.sha256(str(link.parent.resolve() / link.name).encode()).hexdigest()
    if symlinked_parent:
        real_parent = tmp_path / "outside"
        real_parent.mkdir()
        link_parent = daemon_root / f"codex-daemon-{uid}"
        link_parent.symlink_to(real_parent)
        target = link_parent / expected
        real_target = real_parent / expected
    else:
        parent = tmp_path / "elsewhere" / f"codex-daemon-{uid}"
        parent.mkdir(parents=True)
        target = parent / expected
        real_target = target
    real_target.write_text("keep")
    lock = real_target.with_name(f"{real_target.name}.lock")
    lock.write_text("keep")
    link.symlink_to(target)

    owned = codex_session.snapshot_owned_socket(link, uid)
    codex_session.remove_strict_socket(owned, uid)

    assert (link.is_symlink(), real_target.exists(), lock.exists()) == (False, True, True)


def test_wait_for_ready_server_detects_foreign_listener_without_claiming_it(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock_path = short_tmp / "rt" / "codex-coder-0123abcd.sock"
    sock_path.parent.mkdir(mode=0o700)
    server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock_path))
            listener.listen(1)
            monkeypatch.setattr(codex_session, "listener_belongs_to", lambda path, pid: False)
            result = codex_session.wait_for_ready_server(sock_path, server, 2.0)
    finally:
        server.kill()
        server.wait(5)

    assert (result.status, result.ours) == ("foreign", False)


def test_probe_ready_socket_fails_closed_when_owner_cannot_be_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock_path = tmp_path / "codex-coder-0123abcd.sock"
    server = Mock(pid=4321)
    monkeypatch.setattr(codex_session, "_probe_socket_file", lambda path: None)
    monkeypatch.setattr(codex_session, "listener_belongs_to", lambda path, pid: None)

    result, owned = codex_session._probe_ready_socket(sock_path, server, 1.0)

    assert isinstance(result, codex_session.ReadyResult)
    assert (result.status, result.ours, owned) == ("failed", False, None)


@pytest.mark.parametrize(
    ("pid", "pgid", "expected"),
    [
        (None, None, None),
        (55, 42, True),
        (55, 99, False),
        (55, ProcessLookupError(), False),
    ],
)
def test_listener_belongs_to_checks_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pid: int | None,
    pgid: int | ProcessLookupError | None,
    expected: bool | None,
) -> None:
    monkeypatch.setattr(codex_session, "listener_pid", lambda path: pid)

    def fake_getpgid(_pid: int) -> int:
        if isinstance(pgid, Exception):
            raise pgid
        assert pgid is not None
        return pgid

    monkeypatch.setattr(os, "getpgid", fake_getpgid)

    assert codex_session.listener_belongs_to(tmp_path / "sock", 42) is expected


def test_run_strict_preserves_log_on_sigterm_during_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "codex-coder.log"
    log.write_text("startup stderr")
    plan = codex_session.Plan(tmp_path / "codex-coder-0123abcd.sock", ["srv"], ["tui"])
    monkeypatch.setattr(codex_session, "start_server", lambda p, lf, env=None: Mock(pid=999))
    monkeypatch.setattr(codex_session, "stop", lambda server: None)

    def interrupt(
        socket_path: Path, server: object, timeout: float, **kwargs: object
    ) -> codex_session.ReadyResult:
        raise SystemExit(128 + signal.SIGTERM)

    monkeypatch.setattr(codex_session, "wait_for_ready_server", interrupt)

    with pytest.raises(SystemExit) as info:
        codex_session.run_strict(
            plan, log, {}, codex_session.AttemptWatch(deadline=10.0, state=lambda: "starting")
        )

    assert info.value.code == 128 + signal.SIGTERM
    assert log.exists() is True


@pytest.mark.parametrize(
    ("case", "expected_failure"),
    [
        ("expired-before-tui", "deadline passed before the terminal started"),
        ("failed-before-tui", "already failed before the terminal started"),
        ("live-before-tui", "already live before the terminal started"),
        ("missing-before-tui", "disappeared before the terminal started"),
        ("server-dead-before-tui", "app server exited with status 3 before the terminal started"),
    ],
)
def test_run_strict_refuses_to_start_tui_when_attempt_or_server_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, expected_failure: str
) -> None:
    log = tmp_path / "codex-coder.log"
    log.write_text("startup stderr")
    plan = codex_session.Plan(tmp_path / "codex-coder-0123abcd.sock", ["srv"], ["tui"])
    server = Mock(pid=999, returncode=3 if case == "server-dead-before-tui" else None)
    server.poll = lambda: 3 if case == "server-dead-before-tui" else None
    started_tui: list[str] = []
    monkeypatch.setattr(codex_session, "start_server", lambda p, lf, env=None: server)
    monkeypatch.setattr(codex_session, "stop", lambda srv: None)
    monkeypatch.setattr(
        codex_session,
        "wait_for_ready_server",
        lambda *a, **kw: codex_session.ReadyResult("ready", "", ours=True),
    )
    monkeypatch.setattr(
        codex_session.Attended,
        "start",
        lambda self, argv, env=None: started_tui.append("ran"),
    )
    states = {
        "failed-before-tui": "failed",
        "live-before-tui": "live",
        "missing-before-tui": None,
    }
    watch = codex_session.AttemptWatch(
        deadline=0.0 if case == "expired-before-tui" else 10.0,
        state=lambda: states.get(case, "starting"),
        clock=lambda: 1.0,
    )

    with pytest.raises(BellhopError, match=expected_failure):
        codex_session.run_strict(plan, log, {}, watch)

    assert started_tui == []
    assert log.exists() is True


@pytest.mark.parametrize(
    ("case", "expected_code", "expected_failure"),
    [
        ("server-exits", 1, "app server exited before the start attempt bound"),
        ("server-exits-after-live", 1, "app server exited while the terminal was running"),
        ("attempt-fails", 1, "attempt failed"),
        ("deadline-passes", 1, "deadline passed"),
        ("read-error-at-deadline", 1, "cannot verify start attempt state at deadline"),
        ("early-exit-zero-starting", 1, "exited with status 0 before the start attempt bound"),
        ("early-exit-zero-live", 0, None),
        ("early-exit-seven-live", 7, None),
        ("early-exit-read-error", 1, "before binding could be verified"),
        ("bound-continues", 0, None),
        ("signalled-skips-server-error", 128 + signal.SIGTERM, None),
        ("signalled-ignored-escalates", 128 + signal.SIGTERM, None),
    ],
)
def test_monitor_attempt_enforces_readiness_and_preserves_live_session(
    case: str, expected_code: int, expected_failure: str | None
) -> None:
    now = [0.0]
    child = Mock(returncode=None)
    child_exited = [False]
    killed = [False]
    polls = [0]

    def child_poll() -> int | None:
        polls[0] += 1
        if child_exited[0]:
            return 7 if case == "early-exit-seven-live" else 0
        if case in ("early-exit-zero-starting", "early-exit-zero-live", "early-exit-read-error"):
            child_exited[0] = True
            return 0
        if case == "early-exit-seven-live":
            child_exited[0] = True
            return 7
        if case in ("bound-continues", "signalled-skips-server-error") and polls[0] >= 3:
            child_exited[0] = True
            return 0
        return None

    def kill_child() -> None:
        killed[0] = True
        child_exited[0] = True

    child.poll = child_poll
    child.terminate = lambda: (
        None if case == "signalled-ignored-escalates" else child_exited.__setitem__(0, True)
    )
    child.kill = kill_child
    child.wait = lambda: 0

    def server_poll() -> int | None:
        if case in ("server-exits", "signalled-skips-server-error"):
            return 1
        if case == "server-exits-after-live" and now[0] >= 1.0:
            return 1
        return None

    server = Mock(poll=server_poll)
    attended = codex_session.Attended(
        child=child,
        signalled=(
            signal.SIGTERM
            if case in ("signalled-skips-server-error", "signalled-ignored-escalates")
            else None
        ),
    )

    def read_state() -> str | None:
        if case in {"read-error-at-deadline", "early-exit-read-error"}:
            raise BellhopError("snapshot unavailable", code=STORE_ERROR)
        if case == "attempt-fails":
            return "failed"
        if case in (
            "bound-continues",
            "server-exits-after-live",
            "early-exit-zero-live",
            "early-exit-seven-live",
        ):
            return "live"
        return "starting"

    def advance(_seconds: float) -> None:
        now[0] += 1.0

    code, failure = codex_session.monitor_attempt(
        attended,
        child,
        server,
        codex_session.AttemptWatch(
            deadline=0.5 if case in ("deadline-passes", "read-error-at-deadline") else 1.5,
            state=read_state,
            clock=lambda: now[0],
            sleep=advance,
        ),
    )
    assert code == expected_code
    if expected_failure is None:
        assert failure is None
        if case == "bound-continues":
            assert now[0] >= 2.0
        if case == "signalled-ignored-escalates":
            assert killed[0] is True
    else:
        assert failure is not None and expected_failure in failure
        if case == "server-exits-after-live":
            assert child_exited[0] is True
