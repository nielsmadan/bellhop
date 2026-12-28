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
from bellhop.codex_session import (
    parse,
    remove_socket,
    server_log,
    session_argv,
    stop,
    wait_for_socket,
)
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
