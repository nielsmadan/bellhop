import hashlib
import json
import os
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bellhop.build import build_of
from bellhop.cli import main
from bellhop.cli.doctor import NEWER_WIRE, inside, remove_if_unchanged, socket_inode
from bellhop.config import config_path
from bellhop.drain import DrainLock, DrainStatus, lock_path, status_path, write_status
from bellhop.identity import Proc
from bellhop.routes import ENDPOINTS
from bellhop.routes.pi import UNLISTED_PI
from bellhop.store import SCHEMA_VERSION, connect, insert_message
from conftest import (
    ALPHA,
    ANTIGRAVITY_PID,
    ANTIGRAVITY_SESSION,
    OPENCODE_ROOT_A,
    OPENCODE_ROOT_B,
    STARTED,
    Bell,
    FakeHls,
    FakeOpenCodePlugin,
    accepting_claude,
    check_golden,
    claude_peer,
    make_message,
    opencode_plugin_server,
    pong_line,
    pong_server,
)
from fake_antigravity_server import FakeAntigravity, antigravity_server, publish


def checks(payload: dict[str, object]) -> dict[str, tuple[bool, str]]:
    rows = payload["checks"]
    assert isinstance(rows, list)
    return {row["name"]: (row["ok"], row["detail"]) for row in rows}


@pytest.fixture
def runtime(short_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = short_tmp / "rt"
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(path))
    return path


def test_a_healthy_setup_passes(bell: Bell, runtime: Path) -> None:
    code, payload = bell.run("doctor")

    assert code == 0
    found = checks(payload)
    assert found["hooklinesinker"] == (True, "4 live sessions")
    assert found["runtime directory"] == (True, str(runtime))
    assert found["store"] == (True, f"schema version {SCHEMA_VERSION} of {SCHEMA_VERSION}")
    assert found["socket paths"][0] is True
    assert found["state directory"] == (True, str(bell.tmp / "state-home" / "bellhop"))
    assert found["sockets"] == (True, "none dead")
    assert payload["pruned"] is None


def test_doctor_names_a_configured_hooklinesinker_it_cannot_execute(
    bell: Bell, runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BELLHOP_HOOKLINESINKER")
    config = config_path(os.environ)
    config.parent.mkdir(parents=True)
    helper = bell.tmp / "non-executable"
    helper.touch(mode=0o600)
    config.write_text(f"hooklinesinker_path = {json.dumps(str(helper))}\n")

    code, payload = bell.run("doctor")

    assert code == 1
    ok, detail = checks(payload)["hooklinesinker"]
    assert ok is False
    assert detail.startswith(f"cannot run {helper}: ")


def test_an_unsafe_runtime_directory_fails_and_names_the_path(bell: Bell, runtime: Path) -> None:
    runtime.mkdir(mode=0o755)
    runtime.chmod(0o755)

    code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["runtime directory"] == (
        False,
        f"runtime directory {runtime} has mode 0755; it must be 0700",
    )
    assert payload["error"] == {
        "code": "doctor_failed",
        "message": "1 doctor checks failed: runtime directory",
    }
    check_golden("doctor-failed", payload, {str(runtime): "<runtime>", str(bell.tmp): "<tmp>"})


def test_doctor_flags_agent_with_both_command_and_unavailable(bell: Bell) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[agents.enki]\nharness = "claude"\ncommand = ["/bin/echo"]\nunavailable = "paused"\n'
    )

    code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["agent config"] == (
        False,
        "enki: set both command and unavailable; unavailable is ignored while command is set",
    )


def test_doctor_flags_agent_with_both_wake_command_and_unavailable(bell: Bell) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[agents.enki]\nharness = "claude"\nwake_command = ["/bin/wake"]\nunavailable = "paused"\n'
    )

    code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["agent config"] == (
        False,
        "enki: set both wake_command and unavailable; unavailable is ignored while wake_command is set",
    )


def test_doctor_flags_agent_with_command_wake_command_and_unavailable(bell: Bell) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "[agents.enki]\n"
        'harness = "claude"\n'
        'command = ["/bin/echo"]\n'
        'wake_command = ["/bin/wake"]\n'
        'unavailable = "paused"\n'
    )

    code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["agent config"] == (
        False,
        (
            "enki: set command, wake_command and unavailable; "
            "unavailable is ignored while command or wake_command is set"
        ),
    )


def test_a_state_directory_others_can_read_fails(bell: Bell, runtime: Path) -> None:
    bell.run("doctor")
    state = bell.tmp / "state-home" / "bellhop"
    state.chmod(0o755)

    code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["state directory"] == (False, f"{state}: mode 0755; it must be 0700")


def test_doctor_text_lists_the_checks_and_names_the_failure(
    bell: Bell, runtime: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime.mkdir(mode=0o755)
    runtime.chmod(0o755)

    code = main(["doctor"])

    out, err = capsys.readouterr()
    assert code == 1
    assert f"FAIL runtime directory: runtime directory {runtime} has mode 0755" in out
    assert err == "bellhop: 1 doctor checks failed: runtime directory\n"


def test_dead_sockets_are_reported_and_pruned(bell: Bell, runtime: Path) -> None:
    runtime.mkdir(mode=0o700)
    dead = socket.socket(socket.AF_UNIX)
    dead.bind(str(runtime / "claude-1.sock"))
    dead.close()

    live = socket.socket(socket.AF_UNIX)
    live.bind(str(runtime / "pi-2.sock"))
    live.listen()
    (runtime / "notes.sock").write_text("not a socket")

    _, before = bell.run("doctor")
    code, payload = bell.run("doctor", "--prune")
    live.close()

    assert checks(before)["sockets"] == (False, "dead: claude-1.sock")
    assert (code, checks(payload)["sockets"]) == (0, (True, "none dead"))
    assert sorted(path.name for path in runtime.iterdir()) == ["notes.sock", "pi-2.sock"]
    assert payload["pruned"] == {"messages": 0, "sockets": 1}
    assert not (runtime / "claude-1.sock").exists()


def test_prune_deletes_final_messages_older_than_30_days(bell: Bell, runtime: Path) -> None:
    bell.run("doctor")
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    old = datetime.now(UTC) - timedelta(days=31)
    insert_message(conn, make_message(1, state="failed", created_at=old))
    insert_message(conn, make_message(2, urgency="hold", created_at=old))
    conn.close()

    code, payload = bell.run("doctor", "--prune")

    assert code == 0
    assert payload["pruned"] == {"messages": 1, "sockets": 0}


def test_pending_work_without_a_drainer_starts_one(
    bell: Bell, runtime: Path, drainer_starts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    bell.route(ALPHA, outcomes=["busy"])
    bell.run("send", ALPHA, "waits", "--from", "enki")
    drainer_starts.clear()
    monkeypatch.setattr("bellhop.cli.doctor.drainer_running", lambda env: False)

    code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["pending work"] == (
        False,
        "1 messages wait and no drainer runs; started the drainer",
    )
    assert drainer_starts == [str(bell.tmp / "state-home")]


def test_a_socket_replaced_after_the_probe_is_kept(runtime: Path) -> None:
    runtime.mkdir(mode=0o700)
    path, fresh = runtime / "claude-1.sock", runtime / "claude-1.tmp"
    for name in (path, fresh):
        bound = socket.socket(socket.AF_UNIX)
        bound.bind(str(name))
        bound.close()
    probed = socket_inode(path)
    assert probed is not None
    fresh.rename(path)

    assert remove_if_unchanged(path, probed) is False
    assert socket_inode(path) not in (None, probed)


def test_doctor_text_prints_hls_problems_as_warnings(
    bell: Bell, runtime: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bell.hls.respond([], problems=[{"message": "sink unreachable"}])

    main(["doctor"])

    assert capsys.readouterr().err.startswith("bellhop: warning: ")


def test_a_pi_extension_hls_does_not_list_is_named(bell: Bell, runtime: Path) -> None:
    runtime.mkdir(mode=0o700)

    with pong_server(runtime / "pi-77777.sock", pong_line("p-unlisted")):
        code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["pi sessions"] == (
        False,
        f"hooklinesinker does not list the pid behind pi-77777.sock; {UNLISTED_PI}",
    )


def test_doctor_checks_the_drainer_before_anything_starts_one(
    bell: Bell, runtime: Path, drainer_starts: list[str]
) -> None:
    bell.route(ALPHA, outcomes=["busy"])
    bell.run("send", ALPHA, "waits", "--from", "enki")
    drainer_starts.clear()

    code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["pending work"] == (
        False,
        "1 messages wait and no drainer runs; started the drainer",
    )
    assert drainer_starts == [str(bell.tmp / "state-home")]


def test_a_drain_lock_doctor_cannot_open_is_a_failed_check(
    bell: Bell, runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bell.route(ALPHA, outcomes=["busy"])
    bell.run("send", ALPHA, "waits", "--from", "enki")

    def broken(env: object) -> bool:
        raise OSError(62, "Too many levels of symbolic links")

    monkeypatch.setattr("bellhop.cli.doctor.drainer_running", broken)

    code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["pending work"] == (
        False,
        (
            "1 messages wait; cannot check or start the drainer: [Errno 62] Too many levels of "
            "symbolic links"
        ),
    )


def test_messages_to_an_unbound_agent_are_not_orphaned_work(bell: Bell, runtime: Path) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.nanna]\nharness = 'codex'\n")
    bell.run("send", "nanna", "later", "--from", "enki")

    code, payload = bell.run("doctor")

    assert code == 0
    assert checks(payload)["pending work"] == (True, "0 messages wait for the drainer")
    assert checks(payload)["pi sessions"] == (
        True,
        "every answering pi extension is listed and current",
    )


@pytest.mark.parametrize(
    ("reply", "detail"),
    [
        (
            b"ok pong\n",
            f"pi-4242.sock speaks bellhop wire 1, this bellhop wire 2; {ENDPOINTS['pi'].old_wire}",
        ),
        (
            pong_line("p1", wire=3),
            f"pi-4242.sock speaks bellhop wire 3, this bellhop wire 2; {NEWER_WIRE}",
        ),
    ],
    ids=["older", "newer"],
)
def test_a_pi_extension_on_another_wire_is_named_with_the_fix(
    bell: Bell, runtime: Path, reply: bytes, detail: str
) -> None:
    runtime.mkdir(mode=0o700)

    with pong_server(runtime / "pi-4242.sock", reply):
        code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["pi sessions"] == (False, detail)


def test_a_claude_relay_hls_does_not_list_is_named(bell: Bell, runtime: Path) -> None:
    runtime.mkdir(mode=0o700)

    with pong_server(runtime / "claude-77777.sock", pong_line("c-unlisted")):
        code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["claude sessions"] == (
        False,
        "hooklinesinker does not list the pid behind claude-77777.sock",
    )


def test_a_relay_that_cannot_name_its_session_is_named(bell: Bell, runtime: Path) -> None:
    runtime.mkdir(mode=0o700)

    with pong_server(runtime / "claude-4242.sock", pong_line(None)):
        code, payload = bell.run("doctor")

    assert code == 1
    assert checks(payload)["claude sessions"] == (
        False,
        "claude-4242.sock answers but cannot name its session",
    )


def test_doctor_reports_fake_routes_it_ignores_on_the_default_state_dir(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("XDG_STATE_HOME")

    _, payload = bell.run("doctor")

    checks = {check["name"]: check for check in payload["checks"]}
    assert checks["fake routes"]["ok"] is False


def test_a_runtime_dir_too_long_for_sockets_fails_and_its_dead_sockets_are_found(
    bell: Bell, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = tmp_path / ("r" * 90)
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    monkeypatch.chdir(runtime)
    dead = socket.socket(socket.AF_UNIX)
    dead.bind("pi-99999.sock")
    dead.close()
    monkeypatch.chdir(tmp_path)

    code, payload = bell.run("doctor")

    found = checks(payload)
    assert (code, found["socket paths"][0], found["sockets"]) == (
        1,
        False,
        (False, "dead: pi-99999.sock"),
    )
    assert "too long for a socket path" in found["socket paths"][1]


def test_doctor_fails_a_drainer_that_cannot_run_hooklinesinker(bell: Bell, runtime: Path) -> None:
    env = {"HOME": str(bell.tmp), "XDG_STATE_HOME": str(bell.tmp / "state-home")}
    lock = DrainLock(lock_path(env))
    assert lock.try_acquire()
    lock.record_owner()
    write_status(
        status_path(env),
        DrainStatus(
            os.getpid(), "2026-11-14T09:00:00+00:00", None, False, "hooklinesinker not found"
        ),
    )
    try:
        code, payload = bell.run("doctor")
    finally:
        lock.close()

    assert (code, checks(payload)["drainer"]) == (
        1,
        (
            False,
            (
                f"drainer {os.getpid()} cannot run hooklinesinker (not found): hooklinesinker "
                "not found; repair hooklinesinker; it leaves by itself after 10 consecutive "
                "failures"
            ),
        ),
    )


def test_doctor_reports_a_drainer_that_left_because_of_hooklinesinker(
    bell: Bell, runtime: Path
) -> None:
    env = {"HOME": str(bell.tmp), "XDG_STATE_HOME": str(bell.tmp / "state-home")}
    path = status_path(env)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_status(
        path,
        DrainStatus(4242, "2026-11-14T09:00:00+00:00", "/hls", False, "exited 3"),
    )

    code_idle, payload_idle = bell.run("doctor")
    assert (code_idle, checks(payload_idle)["drainer"]) == (
        0,
        (True, "drainer 4242 left because it could not run hooklinesinker (/hls): exited 3"),
    )

    conn = connect(path.parent / "bellhop.sqlite")
    try:
        insert_message(conn, make_message(1))
    finally:
        conn.close()
    code_waiting, payload_waiting = bell.run("doctor")
    assert (code_waiting, checks(payload_waiting)["drainer"]) == (
        1,
        (False, "drainer 4242 left because it could not run hooklinesinker (/hls): exited 3"),
    )


THIS_BUILD = build_of()
OTHER_BUILD = "/main-1/bellhop aaa"


@pytest.mark.parametrize(
    ("build", "changes", "ok", "said"),
    [
        (
            THIS_BUILD,
            {"follows": "/opt/bin/bellhop"},
            True,
            "hooklinesinker /hls; follows /opt/bin/bellhop; this build, {mine}",
        ),
        (
            OTHER_BUILD,
            {},
            True,
            (
                "hooklinesinker /hls; stays until no message waits; another build, {other}; "
                "this one is {mine}"
            ),
        ),
        (
            None,
            {},
            True,
            (
                "hooklinesinker /hls; stays until no message waits; a build that does not say "
                "which it is, such as one from before handovers; this one is {mine}"
            ),
        ),
        (
            OTHER_BUILD,
            {"handover_error": "gone"},
            False,
            (
                "could not hand over to the installed bellhop: gone; it keeps delivering; "
                "it is another build, {other}; this one is {mine}"
            ),
        ),
    ],
)
def test_doctor_says_which_build_drains_and_whether_it_is_the_one_that_asks(
    bell: Bell, runtime: Path, build: str | None, changes: dict[str, str], ok: bool, said: str
) -> None:
    env = {"HOME": str(bell.tmp), "XDG_STATE_HOME": str(bell.tmp / "state-home")}
    lock = DrainLock(lock_path(env))
    assert lock.try_acquire()
    lock.record_owner()
    status = DrainStatus(os.getpid(), "2026-11-14T09:00:00+00:00", "/hls", True, build=build)
    write_status(status_path(env), replace(status, **changes))  # type: ignore[arg-type]
    try:
        _, payload = bell.run("doctor")
    finally:
        lock.close()

    who = f"pid {os.getpid()}, " if ok else f"drainer {os.getpid()} "
    assert checks(payload)["drainer"] == (ok, who + said.format(mine=THIS_BUILD, other=OTHER_BUILD))


def test_a_dead_codex_session_link_is_reported_and_pruned_with_its_target(
    bell: Bell, runtime: Path, tmp_path: Path
) -> None:
    runtime.mkdir(mode=0o700)
    link = runtime / "codex-77.sock"
    name = hashlib.sha256(str(link.parent.resolve() / link.name).encode()).hexdigest()
    target = tmp_path / f"codex-daemon-{os.getuid()}" / name
    target.parent.mkdir()
    dead = socket.socket(socket.AF_UNIX)
    with inside(target.parent):
        dead.bind(target.name)
    dead.close()
    link.symlink_to(target)

    _, before = bell.run("doctor")
    _, payload = bell.run("doctor", "--prune")

    assert before["error"]["code"] == "doctor_failed"
    assert payload["pruned"]["sockets"] == 1
    assert (link.is_symlink(), target.exists()) == (False, False)


STARTED_AT = "2026-11-13T09:00:00Z"


def listed_claude(fake_hls: FakeHls, *pids: int) -> list[str]:
    sessions = [f"c{pid}a0de-0000-4000-8000-00000000c1de" for pid in pids]
    fake_hls.respond(
        [
            FakeHls.record("claude", session, process={"pid": pid, "startedAt": STARTED_AT})
            for session, pid in zip(sessions, pids, strict=True)
        ]
    )
    return sessions


def test_doctor_checks_the_socket_of_a_claude_that_accepts_peer_messages(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    short_tmp: Path,
    runtime: Path,
) -> None:
    home, sock = short_tmp / "claude", short_tmp / "4242.sock"
    (session,) = listed_claude(fake_hls, 4242)
    accepting_claude(home, sock, session=session)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))

    gone = main(["doctor", "--json"])
    without = checks(json.loads(capsys.readouterr().out))["claude-socket sessions"]
    with claude_peer(sock):
        listening = main(["doctor", "--json"])
    found = checks(json.loads(capsys.readouterr().out))["claude-socket sessions"]

    assert (gone, without) == (
        1,
        (False, f"{session}: claude's messaging socket {sock} is gone"),
    )
    assert (listening, found) == (
        0,
        (True, "accepting claude sessions: 1, every socket usable"),
    )


def test_doctor_names_each_accepting_claude_whose_socket_cannot_be_used(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    short_tmp: Path,
    runtime: Path,
) -> None:
    home, sock = short_tmp / "claude", short_tmp / "4242.sock"
    first, second = listed_claude(fake_hls, 4242, 4343)
    accepting_claude(home, sock, session=first)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))

    with claude_peer(sock):
        code = main(["doctor", "--json"])
    found = checks(json.loads(capsys.readouterr().out))["claude-socket sessions"]

    assert (code, found) == (
        1,
        (False, f"{second}: claude lists no session for pid 4343 in {home}/sessions"),
    )


def test_doctor_reads_a_bound_agents_own_claude_directory(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    short_tmp: Path,
    tmp_path: Path,
    runtime: Path,
) -> None:
    home, sock = short_tmp / "claude", short_tmp / "4242.sock"
    (session,) = listed_claude(fake_hls, 4242)
    accepting_claude(home, sock, session=session)
    config = tmp_path / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[agents.enki]\nharness = "claude"\nenv = {{ CLAUDE_CONFIG_DIR = "{home}" }}\n'
    )
    table = {4242: Proc(4242, 1, STARTED)}
    monkeypatch.setattr("bellhop.cli.context.process_table", lambda: table)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    assert main(["bind", "enki", "--json"]) == 0
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    capsys.readouterr()

    with claude_peer(sock):
        code = main(["doctor", "--json"])
    found = checks(json.loads(capsys.readouterr().out))["claude-socket sessions"]
    config.write_text("[agents.enki\n")
    broken = main(["doctor", "--json"])
    after = checks(json.loads(capsys.readouterr().out))["claude-socket sessions"]

    assert (code, found) == (0, (True, "accepting claude sessions: 1, every socket usable"))
    assert (broken, after[0]) == (1, False)
    assert str(config) in after[1]


def test_doctor_fails_only_for_an_antigravity_server_that_does_not_answer(
    fake_hls: FakeHls, capsys: pytest.CaptureFixture[str], runtime: Path
) -> None:
    fake_hls.respond(
        [
            FakeHls.record(
                "antigravity",
                ANTIGRAVITY_SESSION,
                process={"pid": ANTIGRAVITY_PID, "startedAt": STARTED_AT},
            )
        ]
    )
    daemon = Path(os.environ["HOME"]) / ".gemini" / "antigravity-cli" / "daemon"
    name = "antigravity-language-server sessions"

    def doctor() -> tuple[int, tuple[bool, str]]:
        code = main(["doctor", "--json"])
        return code, checks(json.loads(capsys.readouterr().out))[name]

    unpublished = doctor()
    known = frozenset({ANTIGRAVITY_SESSION})
    with antigravity_server(FakeAntigravity(conversations=known)) as fake:
        published = publish(daemon, ANTIGRAVITY_PID, fake.port)
        answering = doctor()
    published.unlink()
    with antigravity_server(FakeAntigravity(conversations=known, token="other")) as refusing:  # noqa: S106
        publish(daemon, ANTIGRAVITY_PID, refusing.port)
        refused = doctor()

    assert unpublished == (
        0,
        (
            True,
            (
                "antigravity sessions: 1, reachable: 0; 1 publish no server "
                "(print, stream-json and --no-server sessions publish none)"
            ),
        ),
    )
    assert answering == (0, (True, "antigravity sessions: 1, reachable: 1"))
    assert refused == (
        1,
        (
            False,
            (
                f"{ANTIGRAVITY_SESSION}: agy's language server at 127.0.0.1:{refusing.port} "
                "refused: GetConversation answered HTTP 401: invalid CSRF token"
            ),
        ),
    )


def test_doctor_reports_when_a_drainer_left_because_it_was_refused(
    fake_hls: FakeHls, capsys: pytest.CaptureFixture[str], runtime: Path
) -> None:
    fake_hls.respond([])
    path = status_path(os.environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    detail = "claude-socket: /tmp/42.sock: Operation not permitted"
    write_status(path, DrainStatus(4242, "2026-11-14T09:00:00Z", None, refused=detail))

    code_idle = main(["doctor", "--json"])
    idle_check = checks(json.loads(capsys.readouterr().out))["drainer"]
    assert (code_idle, idle_check) == (
        0,
        (True, f"drainer 4242 left because it was refused: {detail}"),
    )

    conn = connect(path.parent / "bellhop.sqlite")
    insert_message(conn, make_message(1, target="s1"))
    conn.close()

    code_waiting = main(["doctor", "--json"])
    waiting_check = checks(json.loads(capsys.readouterr().out))["drainer"]
    assert (code_waiting, waiting_check) == (
        1,
        (False, f"drainer 4242 left because it was refused: {detail}"),
    )


def test_doctor_reports_opencode_plugin_reachability(
    fake_hls: FakeHls, capsys: pytest.CaptureFixture[str], runtime: Path
) -> None:
    pid = os.getpid()
    fake_hls.respond(
        [
            FakeHls.record(
                "opencode",
                OPENCODE_ROOT_A,
                session={"id": OPENCODE_ROOT_A, "cwd": "/work", "transcriptPath": None},
                process={"pid": pid, "startedAt": "2026-11-13T09:00:00Z"},
            ),
            FakeHls.record(
                "opencode",
                OPENCODE_ROOT_B,
                session={"id": OPENCODE_ROOT_B, "cwd": "/work", "transcriptPath": None},
                process={"pid": pid, "startedAt": "2026-11-13T09:00:00Z"},
            ),
        ]
    )
    name = "opencode-plugin sessions"

    def doctor() -> tuple[int, tuple[bool, str]]:
        code = main(["doctor", "--json"])
        return code, checks(json.loads(capsys.readouterr().out))[name]

    unpublished = doctor()
    assert unpublished[0] == 0
    assert unpublished[1][0] is True
    assert unpublished[1][1].startswith("opencode sessions: 2, reachable: 0; 2 have no plugin")

    fake = FakeOpenCodePlugin()
    fake.add_root(OPENCODE_ROOT_A)
    fake.add_root(OPENCODE_ROOT_B)
    with opencode_plugin_server(runtime, fake):
        healthy = doctor()
    assert healthy == (0, (True, "opencode sessions: 2, reachable: 2"))

    broken = FakeOpenCodePlugin()
    broken.add_root(OPENCODE_ROOT_A)
    broken.add_root(OPENCODE_ROOT_B, parent_id=OPENCODE_ROOT_A)
    with opencode_plugin_server(runtime, broken):
        failed = doctor()
    assert failed[0] == 1
    assert failed[1][0] is False
    assert f"{OPENCODE_ROOT_B}: opencode session is a child of {OPENCODE_ROOT_A}" in failed[1][1]
