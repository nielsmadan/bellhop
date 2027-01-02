import json
import os
import select
import socket as unix
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import bellhop.launch as launch_mod
from bellhop import codex_session
from bellhop.cli import main
from bellhop.cli.context import Context
from bellhop.cli.info import probed_rows
from bellhop.codex_rpc import Client, listener_pid
from bellhop.codex_rpc import connect as connect_codex
from bellhop.drain import Deps, State, drainer_starts, tick
from bellhop.errors import BellhopError
from bellhop.identity import Proc, process_table
from bellhop.models import Binding, Harness, Session
from bellhop.routes import Route
from bellhop.store import (
    LAUNCH_ROUTE,
    ListingView,
    begin_start,
    connect,
    fail_start,
    finish_start,
    get_binding,
    get_message,
    insert_message,
    open_start,
    save_binding_unless,
)
from bellhop.tmux import Place, target_place, tmux_target
from conftest import (
    ALPHA,
    BETA,
    NOW,
    STARTED,
    Bell,
    FakeHls,
    FakeTmux,
    check_golden,
    make_message,
    make_session,
    pong_line,
    pong_server,
    snapshot_files,
)
from fake_app_server import app_server


def test_sessions_report_agent_route_reachability_and_pending(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    bell.route(BETA, none=True)
    bell.run("send", ALPHA, "x", "--urgency", "hold", "--from", "enki")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "enki")

    code, payload = bell.run("sessions")

    assert code == 0
    rows = {row["session_id"]: row for row in payload["sessions"]}
    assert (
        rows[ALPHA]["agent"],
        rows[ALPHA]["route"],
        rows[ALPHA]["reachable"],
        rows[ALPHA]["pending"],
    ) == (
        "enki",
        "fake",
        True,
        1,
    )
    assert (rows[BETA]["route"], rows[BETA]["reachable"]) == (None, False)
    check_golden("sessions", payload)


def test_whoami_names_the_session_and_its_agent(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "enki")

    code, payload = bell.run("whoami")

    assert code == 0
    assert payload["session"] == {
        "session_id": ALPHA,
        "harness": "claude",
        "title": "alpha",
        "agent": "enki",
    }
    check_golden("whoami", payload)


def test_whoami_resolves_live_parent_process_without_session_vars(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if sys.platform == "darwin":

        def forbid_ps() -> None:
            pytest.fail("ps must not be invoked on macOS")

        monkeypatch.setattr("bellhop.identity._ps_process_table", forbid_ps)
    live = process_table()
    assert live is not None
    parent = live[os.getppid()]
    assert parent.started is not None
    fake_hls.respond(
        [
            FakeHls.record(
                "claude",
                ALPHA,
                process={
                    "pid": parent.pid,
                    "startedAt": parent.started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
        ]
    )

    code = main(["whoami", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["session"]["session_id"] == ALPHA


def test_whoami_with_an_unlisted_session_id_is_exit_3(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_THREAD_ID", "not-live")

    code, payload = bell.run("whoami")

    assert code == 3
    assert payload["error"]["code"] == "caller_unknown"
    check_golden("whoami-caller-unknown", payload)


def test_agents_waiting_counts_name_and_bound_session_without_holds_or_sent(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.enki]\nharness = 'claude'\n[agents.nanna]\nharness = 'codex'\n")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "enki")
    state = bell.tmp / "state-home" / "bellhop"
    with closing(connect(state / "bellhop.sqlite")) as writer:
        insert_message(writer, make_message(1, target_kind="agent", target="enki", urgency="idle"))
        insert_message(writer, make_message(2, target_kind="session", target=ALPHA, urgency="now"))
        insert_message(writer, make_message(3, target_kind="agent", target="enki", urgency="hold"))
        insert_message(writer, make_message(4, target_kind="session", target=ALPHA, urgency="hold"))
        insert_message(
            writer, make_message(5, target_kind="agent", target="enki", state="sent", sent_at=NOW)
        )
        insert_message(
            writer, make_message(6, target_kind="session", target=ALPHA, state="sent", sent_at=NOW)
        )

    for flags in ([], ["--read-only"]):
        code, payload = bell.run("agents", *flags)
        assert code == 0
        by_name = {row["agent"]: row["waiting"] for row in payload["agents"]}
        assert by_name == {"enki": 2, "nanna": 0}

    assert main(["agents"]) == 0
    out = bell.capsys.readouterr().out.splitlines()
    assert out == [
        f"enki claude configured live {ALPHA} 2 waiting",
        "nanna codex configured unbound -",
    ]


def test_read_only_agents_without_store_creates_no_store_and_reports_zero_waiting(
    bell: Bell,
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.nanna]\nharness = 'codex'\n")
    store_file = bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite"
    assert not store_file.exists()

    code, payload = bell.run("agents", "--read-only")

    assert code == 0
    assert not store_file.exists()
    assert payload["agents"] == [
        {"agent": "nanna", "harness": "codex", "configured": True, "binding": None, "waiting": 0}
    ]


def test_agents_list_configured_and_bound_names(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.nanna]\nharness = 'codex'\n\n[agents.enki]\nharness = 'claude'\n")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "enki")
    bell.run("bind", "scribe")

    code, payload = bell.run("agents")

    assert code == 0
    assert payload["agents"] == [
        {
            "agent": "enki",
            "harness": "claude",
            "configured": True,
            "binding": {"state": "live", "session_id": ALPHA, "cause": "bind", "detail": None},
            "waiting": 0,
        },
        {"agent": "nanna", "harness": "codex", "configured": True, "binding": None, "waiting": 0},
        {
            "agent": "scribe",
            "harness": "claude",
            "configured": False,
            "binding": {"state": "live", "session_id": ALPHA, "cause": "bind", "detail": None},
            "waiting": 0,
        },
    ]
    check_golden("agents", payload)


@pytest.mark.parametrize("command", ["agents", "sessions"])
@pytest.mark.parametrize("as_json", [True, False])
def test_read_only_listings_show_a_refresh_without_persisting_or_kicking(
    command: str,
    as_json: bool,
    bell: Bell,
    monkeypatch: pytest.MonkeyPatch,
    drainer_starts: list[str],
) -> None:
    monkeypatch.delenv("BELLHOP_TRACE", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    assert bell.run("bind", "enki")[0] == 0
    process = bell.record("claude", ALPHA, "alpha")["process"]
    bell.sessions(bell.record("claude", "resumed", "resumed", process=process))
    state = bell.tmp / "state-home" / "bellhop"
    monkeypatch.setenv("TMPDIR", str(state))
    temporary_directory = tempfile.TemporaryDirectory

    def outside_state(*, dir: Path | None = None, prefix: str) -> tempfile.TemporaryDirectory[str]:
        assert dir is not None and not dir.resolve().is_relative_to(state.resolve())
        return temporary_directory(dir=dir, prefix=prefix)

    def invoke(*flags: str) -> str:
        argv = [command, *flags, *(["--json"] if as_json else [])]
        assert main(argv) == 0
        captured = bell.capsys.readouterr()
        assert captured.err == ""
        return captured.out

    with closing(connect(state / "bellhop.sqlite")) as writer:
        original = get_binding(writer, "enki")
        assert original is not None and original.session_id == ALPHA
        insert_message(writer, make_message(1, target="resumed"))
        insert_message(writer, make_message(2, target_kind="agent", target="enki"))
        before = snapshot_files(state)

        with monkeypatch.context() as read_only:
            read_only.setattr(tempfile, "TemporaryDirectory", outside_state)
            read_only.setattr(
                "bellhop.store.write", lambda _: pytest.fail("opened a write transaction")
            )
            output = invoke("--read-only")

        if as_json:
            payload = json.loads(output)
            assert payload["schema_version"] == 1
            if command == "agents":
                assert payload["agents"][0]["binding"]["session_id"] == "resumed"
            else:
                row = payload["sessions"][0]
                assert (row["session_id"], row["agent"], row["reachable"], row["pending"]) == (
                    "resumed",
                    "enki",
                    True,
                    2,
                )
        elif command == "agents":
            assert output == "enki claude bound only live resumed 2 waiting\n"
        else:
            assert output.splitlines()[1].split() == ["resumed", "claude", "idle", "resumed"]
        assert snapshot_files(state) == before
        assert get_binding(writer, "enki") == original
        assert drainer_starts == []

        assert invoke() == output
        persisted = get_binding(writer, "enki")
        expected = "resumed" if as_json or command == "agents" else ALPHA
        assert persisted is not None and persisted.session_id == expected
        assert drainer_starts == [str(state.parent)]


@pytest.mark.parametrize("command", ["agents", "sessions"])
def test_read_only_listings_work_without_creating_a_store(command: str, bell: Bell) -> None:
    code, payload = bell.run(command, "--read-only")

    assert code == 0
    assert payload["schema_version"] == 1
    if command == "agents":
        assert payload["agents"] == []
    else:
        assert {row["session_id"]: row["pending"] for row in payload["sessions"]}[ALPHA] == 0
    assert not (bell.tmp / "state-home").exists()


@pytest.mark.parametrize("location", ["external", "config", "runtime"])
def test_read_only_listings_use_tmpdir_only_outside_bellhop_directories(
    location: str, bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    assert bell.run("bind", "enki")[0] == 0
    config = bell.tmp / "config-home" / "bellhop"
    runtime = bell.tmp / "runtime"
    folders = {"external": bell.tmp / "external", "config": config, "runtime": runtime}
    preference = folders[location]
    preference.mkdir(mode=0o700, parents=True)
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("TMPDIR", str(preference))
    allocated = []
    temporary_directory = tempfile.TemporaryDirectory

    def observe(*, prefix: str, dir: Path) -> tempfile.TemporaryDirectory[str]:
        allocated.append(dir)
        return temporary_directory(prefix=prefix, dir=dir)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", observe)

    assert bell.run("agents", "--read-only")[0] == 0
    expected = preference.resolve() if location == "external" else Path("/tmp").resolve()
    assert allocated == [expected]


def test_read_only_agents_include_a_binding_committed_during_discovery(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    assert bell.run("bind", "enki")[0] == 0
    path = bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite"
    with closing(connect(path)) as writer:
        original = get_binding(writer, "enki")
        assert original is not None
        late = replace(original, agent="late")

        def discovery() -> None:
            save_binding_unless(writer, late, lambda _: False)

        monkeypatch.setattr("bellhop.cli.context.process_table", discovery)

        code, reply = bell.run("agents", "--read-only")

    assert code == 0
    assert [row["agent"] for row in reply["agents"]] == ["enki", "late"]


def test_bind_refuses_a_name_held_by_another_live_session(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_THREAD_ID", BETA)
    bell.run("bind", "enki")
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    code, payload = bell.run("bind", "enki")

    assert code == 1
    assert payload["error"] == {
        "code": "binding_conflict",
        "message": f"'enki' is bound to live session {BETA}",
    }
    check_golden("bind-conflict", payload)


def test_bind_takes_over_a_dead_binding(bell: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "enki")
    monkeypatch.setattr("bellhop.cli.context.process_table", dict)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    code, payload = bell.run("bind", "enki")

    assert code == 0
    assert payload["agent"]["binding"]["state"] == "live"
    check_golden("bind", payload)


def test_bind_checks_the_name_and_the_configured_harness(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.nanna]\nharness = 'codex'\n")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    assert bell.run("bind", "Bad Name")[0] == 2
    code, payload = bell.run("bind", "nanna")

    assert code == 2
    assert (
        payload["error"]["message"]
        == "'nanna' is configured as a codex agent; this session is claude"
    )


def test_whoami_text_escapes_a_title_with_terminal_controls(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bell.sessions(bell.record("claude", ALPHA, "a\x1b[2Jb"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    main(["whoami"])

    assert capsys.readouterr().out == f"{ALPHA} claude a\\x1b[2Jb -\n"


@pytest.mark.parametrize("flags", [[], ["--read-only"]])
def test_sessions_ping_a_pi_extension_for_reachable_and_route(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    short_tmp: Path,
    flags: list[str],
) -> None:
    runtime = short_tmp / "rt"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    process = {"pid": 5150, "startedAt": "2026-11-13T09:00:00Z"}
    fake_hls.respond(
        [FakeHls.record("pi", "p-live", process=process), FakeHls.record("pi", "p-quiet")]
    )
    with pong_server(runtime / "pi-5150.sock", pong_line("p-live")):
        assert main(["sessions", "--json", *flags]) == 0

    rows = {row["session_id"]: row for row in json.loads(capsys.readouterr().out)["sessions"]}
    assert (rows["p-live"]["reachable"], rows["p-live"]["route"]) == (True, "pi-extension")
    assert (rows["p-quiet"]["reachable"], rows["p-quiet"]["route"]) == (False, None)


@pytest.mark.parametrize("flags", [[], ["--read-only"]])
def test_sessions_list_every_harness_when_the_runtime_dir_is_unsafe(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    runtime = tmp_path / "rt"
    runtime.mkdir(mode=0o755)
    runtime.chmod(0o755)
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    fake_hls.respond([FakeHls.record("pi", "p1"), FakeHls.record("claude", "c1")])

    assert main(["sessions", "--json", *flags]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [(r["session_id"], r["reachable"]) for r in payload["sessions"]] == [
        ("p1", False),
        ("c1", False),
    ]
    assert payload["warnings"] == [
        f"cannot reach {harness} sessions: runtime directory {runtime} has mode 0755; it must be 0700"
        for harness in ("pi", "claude")
    ]


def test_read_only_sessions_probe_without_creating_the_runtime_dir(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(short_tmp))
    state = short_tmp / "bellhop"
    state.mkdir(parents=True)
    runtime = state / "runtime"
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    fake_hls.respond([FakeHls.record("pi", "p1", process={"pid": 5150})])

    assert main(["sessions", "--read-only", "--json"]) == 0

    reply = json.loads(capsys.readouterr().out)
    row = reply["sessions"][0]
    assert (row["session_id"], row["reachable"], row["reachability_checked"]) == ("p1", False, True)
    assert f"no bellhop extension listens at {runtime / 'pi-5150.sock'}" in row["reason"]
    assert list(state.iterdir()) == []


def test_read_only_probe_revalidates_a_directory_that_appears(
    monkeypatch: pytest.MonkeyPatch, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(
        "bellhop.routes.endpoint.ping", lambda *a, **k: pytest.fail("unexpected ping")
    )
    ctx = Context(os.environ, read_only=True)
    session = make_session("p1", harness="pi", pid=5150)
    route = ctx.wiring.untraced(session, None)
    assert route is not None
    assert not route.reachable(session)

    runtime.mkdir()
    runtime.chmod(0o755)

    with pytest.raises(BellhopError, match="it must be 0700"):
        route.reachable(session)


def test_send_to_pi_with_an_unsafe_runtime_dir_is_exit_1(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = tmp_path / "rt"
    runtime.mkdir(mode=0o755)
    runtime.chmod(0o755)
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    fake_hls.respond([FakeHls.record("pi", "p1")])

    assert main(["send", "p1", "hi", "--from", "x", "--json"]) == 1

    assert json.loads(capsys.readouterr().out)["error"]["code"] == "runtime_dir_unsafe"


@pytest.mark.parametrize("extra", [["--urgency", "hold"], ["--or-hold"]])
def test_holds_to_pi_survive_an_unsafe_runtime_dir(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    runtime = tmp_path / "rt"
    runtime.mkdir(mode=0o755)
    runtime.chmod(0o755)
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    fake_hls.respond([FakeHls.record("pi", "p1")])

    assert main(["send", "p1", "hi", "--from", "x", *extra, "--json"]) == 0

    stored = json.loads(capsys.readouterr().out)["message"]
    assert (stored["urgency"], stored["state"]) == ("hold", "pending")


def test_a_codex_binding_keeps_the_app_server_of_the_session_that_bound(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, short_tmp: Path
) -> None:
    control = short_tmp / "codex-home" / "app-server-control"
    control.mkdir(parents=True)
    monkeypatch.delenv("BELLHOP_FAKE_ROUTES")
    monkeypatch.setenv("CODEX_THREAD_ID", BETA)
    monkeypatch.setenv("CODEX_HOME", str(short_tmp / "codex-home"))
    with app_server(control / "app-server-control.sock", loaded=[BETA]) as server:
        bell.run("bind", "nanna")
        monkeypatch.delenv("CODEX_THREAD_ID")
        monkeypatch.delenv("CODEX_HOME")
        code, payload = bell.run("send", "nanna", "hi", "--from", "x")

    assert (code, payload["message"]["state"]) == (0, "sent")
    assert server.methods()[-1] == "turn/start"


@pytest.mark.parametrize("output", [[], ["--json"]], ids=["text", "json"])
def test_sessions_show_codex_system_error_alongside_the_phase(
    fake_hls: FakeHls,
    capsys: pytest.CaptureFixture[str],
    codex_socket: Path,
    output: list[str],
) -> None:
    fake_hls.respond(
        [
            FakeHls.record("codex", "c1", phase="working"),
            FakeHls.record("codex", "c2", phase="working"),
        ]
    )
    failed = {"status": {"type": "systemError"}}
    with app_server(
        codex_socket, loaded=["c1", "c2"], running_turn="turn-active", raw_threads={"c2": failed}
    ) as server:
        assert main(["sessions", "--read-only", *output]) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    if output:
        active, failed_row = json.loads(captured.out)["sessions"]
        assert (active["session_id"], active["phase"], active["reachable"]) == (
            "c1",
            "working",
            True,
        )
        assert "thread_status" not in active
        assert (
            failed_row["session_id"],
            failed_row["phase"],
            failed_row["thread_status"],
            failed_row["reachable"],
        ) == ("c2", "working", "systemError", True)
    else:
        header, active_text, failed_text = captured.out.splitlines()
        assert header.split() == ["ID", "HARNESS", "PHASE", "THREAD", "STATUS", "TITLE"]
        assert active_text.split() == ["c1", "codex", "working", "-", "title-c1"]
        assert failed_text.split() == ["c2", "codex", "working", "systemError", "title-c2"]
    assert server.methods() == ["thread/loaded/list", "thread/read", "thread/read"]


def test_text_sessions_share_a_short_deadline_across_codex_servers(
    fake_hls: FakeHls,
    capsys: pytest.CaptureFixture[str],
    codex_socket: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_home = codex_socket.parents[1] / "other"
    control = other_home / "app-server-control"
    control.mkdir(parents=True, mode=0o700)
    fake_hls.respond(
        [
            FakeHls.record("codex", "c1", phase="working"),
            FakeHls.record(
                "codex",
                "c2",
                session={
                    "id": "c2",
                    "title": "other",
                    "transcriptPath": str(other_home / "sessions/2026/12/27/rollout.jsonl"),
                },
            ),
            FakeHls.record("pi", "p1"),
        ]
    )
    probe_times: list[float] = []

    def timed_connect(path: Path, seconds: float) -> Client:
        started = time.monotonic()
        try:
            return connect_codex(path, seconds)
        finally:
            probe_times.append(time.monotonic() - started)

    monkeypatch.setattr("bellhop.routes.codex.connect", timed_connect)
    with (
        app_server(codex_socket, loaded=["c1"], delay=1.0) as slow,
        app_server(control / "app-server-control.sock", loaded=["c2"]) as next_server,
    ):
        assert main(["sessions", "--read-only", "--no-probe"]) == 0
        assert probe_times == []
        assert main(["sessions", "--read-only"]) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert slow.calls[0][0] == "initialize"
    assert next_server.calls == []
    [elapsed] = probe_times
    assert elapsed < 0.4
    ids = ["ID", "c1", "c2", "p1"]
    assert [line.split()[0] for line in captured.out.splitlines()] == [*ids, *ids]


def test_text_sessions_keep_working_during_a_store_write(
    bell: Bell, codex_socket: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bell.sessions(bell.record("codex", BETA, "beta", phase="working"))
    monkeypatch.setattr("bellhop.store.BUSY_TIMEOUT_SECONDS", 0.01)
    store = bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite"
    with closing(connect(store)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with app_server(codex_socket, loaded=[BETA], raw_status={"type": "systemError"}):
            code = main(["sessions"])
        writer.rollback()

    captured = bell.capsys.readouterr()
    assert code == 0
    assert captured.out.splitlines()[1].split() == [
        BETA[:8],
        "codex",
        "working",
        "systemError",
        "beta",
    ]


def test_sessions_stop_checking_routes_once_their_budget_is_spent(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bellhop.cli.info.PROBE_BUDGET_SECONDS", 0.0)

    code, payload = bell.run("sessions")

    assert code == 0
    assert {row["reachable"] for row in payload["sessions"]} == {False}
    assert {row["reachability_checked"] for row in payload["sessions"]} == {False}
    assert payload["warnings"] == [
        "stopped checking routes after 0s; the last 4 sessions show reachable: false unchecked"
    ]


def test_session_filters_combine_before_checking_routes(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[str] = []

    def probe(_ctx: Context, _route: Route, session: Session) -> bool:
        checked.append(session.session_id)
        return True

    monkeypatch.setattr(Context, "reachable", probe)
    code, payload = bell.run(
        "sessions", "--session", ALPHA, "--title", "alpha", "--cwd", "/work/../work/alpha"
    )

    assert code == 0
    [row] = payload["sessions"]
    assert (row["session_id"], row["reachable"], row["reachability_checked"]) == (ALPHA, True, True)
    assert checked == [ALPHA]
    for selectors in (["--title", "beta"], ["--cwd", "/work/beta"]):
        code, payload = bell.run("sessions", "--session", ALPHA, *selectors)
        assert (code, payload["sessions"]) == (0, [])
    assert checked == [ALPHA]


@pytest.mark.parametrize("flags", [[], ["--read-only"]])
def test_sessions_without_probes_return_metadata_without_building_routes(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, flags: list[str]
) -> None:
    def routes(_ctx: Context) -> None:
        pytest.fail("metadata-only lookup asked for route wiring")

    monkeypatch.setattr(Context, "wiring", property(routes))
    code, payload = bell.run("sessions", "--session", ALPHA, "--no-probe", *flags)

    assert code == 0
    [row] = payload["sessions"]
    assert (row["session_id"], row["cwd"]) == (ALPHA, "/work/alpha")
    assert (row["reachable"], row["reachability_checked"], row["route"]) == (False, False, None)
    assert payload["warnings"] == []


def test_read_only_snapshot_time_is_not_charged_to_route_probes(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0.0

    def snapshot(*_args: object, **_kw: object) -> ListingView:
        nonlocal elapsed
        elapsed += 6.0
        return ListingView(pending={("session", ALPHA): 6})

    def timed_rows(listed: Sequence[Session], ctx: Context) -> tuple[list[dict[str, object]], int]:
        return probed_rows(listed, ctx, clock=lambda: elapsed)

    monkeypatch.setattr("bellhop.cli.context.read_listing", snapshot)
    monkeypatch.setattr("bellhop.cli.info.probed_rows", timed_rows)

    code, payload = bell.run("sessions", "--read-only")

    assert code == 0
    assert len(payload["sessions"]) == 4
    assert {row["session_id"]: row["pending"] for row in payload["sessions"]}[ALPHA] == 6
    assert all(row["reachable"] for row in payload["sessions"])
    assert payload["warnings"] == []


def test_a_route_check_that_ends_past_the_budget_skips_nothing(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter([0.0, 1.0, 2.0, 3.0, 4.0, 9.0])
    ctx = Context(dict(os.environ))

    try:
        rows, skipped = probed_rows(ctx.sessions.sessions, ctx, clock=lambda: next(ticks))
    finally:
        ctx.conn.close()

    assert skipped == 0
    assert len(rows) == 4


def test_bind_inside_a_launched_codex_agent_keeps_its_own_app_server(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    launched = Binding(
        "nanna",
        "codex",
        "live",
        BETA,
        None,
        None,
        "/rt/codex-nanna-ab.sock",
        4343,
        "-S /t nanna:%0",
        "launch",
        None,
        NOW,
    )
    save_binding_unless(conn, launched, lambda existing: False)
    conn.close()
    monkeypatch.setenv("CODEX_THREAD_ID", BETA)
    monkeypatch.setenv("CODEX_HOME", str(bell.tmp / "other-codex"))

    bell.run("bind", "nanna")
    bell.run("bind", "nanna")

    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    binding = get_binding(conn, "nanna")
    conn.close()
    assert binding is not None
    assert (binding.app_server_socket, binding.cause) == ("/rt/codex-nanna-ab.sock", "bind")


@pytest.mark.parametrize("recorded, delayed", [(True, False), (False, False), (True, True)])
def test_bind_after_a_codex_start_fails_before_thread_discovery(
    bell: Bell,
    fake_tmux: FakeTmux,
    codex_socket: Path,
    monkeypatch: pytest.MonkeyPatch,
    recorded: bool,
    delayed: bool,
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'[agents.nanna]\nharness = "codex"\ncwd = "{bell.tmp}"\ncommand = ["codex"]\n'
    )
    tmux_socket = fake_tmux.directory / "socket"
    if delayed:
        tmux_socket = bell.tmp / "ordinary" / f"tmux-{os.getuid()}" / "default"
        (fake_tmux.directory / "socket-path").write_text(str(tmux_socket))
        monkeypatch.setenv("TMUX_TMPDIR", str(bell.tmp / "ordinary"))
    code, payload = bell.run("send", "nanna", "hi", "--wake", "--from", "x")
    assert code == 0
    argv = fake_tmux.argv("nanna")
    socket = Path(argv[argv.index("_codex_session") + 1])
    assert argv[-2] == f"unix://{socket}"
    fake_server = """
import select, socket, sys
with socket.socket(socket.AF_UNIX) as listener:
    listener.bind(sys.argv[1])
    listener.listen()
    select.select([sys.stdin], [], [], 15)
    if select.select([listener], [], [], 0)[0]:
        with listener.accept()[0] as peer:
            assert peer.recv(1) == b""
"""
    ctx = Context(os.environ)
    with (
        closing(ctx.conn) as conn,
        subprocess.Popen(
            [sys.executable, "-I", "-c", fake_server, str(socket)], stdin=subprocess.PIPE
        ) as child,
    ):
        assert codex_session.wait_for_socket(socket, child)
        pid = child.pid
        started = datetime.now(UTC).replace(microsecond=0)
        table = {pid: Proc(pid, os.getpid(), started)}
        monkeypatch.setattr("bellhop.cli.context.process_table", lambda: table)
        bell.sessions(
            bell.record(
                "codex",
                BETA,
                "nanna",
                process={"pid": pid, "startedAt": started.isoformat()},
                tmux=None,
            )
        )
        monkeypatch.setenv("CODEX_THREAD_ID", BETA)
        if recorded:
            monkeypatch.setattr(codex_session, "process_table", lambda: table)
            codex_session.record_server(bell.tmp / "state-home" / "bellhop", socket, child)
        env = {**os.environ, "TMUX_TMPDIR": str(bell.tmp / "private")}
        check = drainer_starts(conn, ctx.routes, env, lambda: ctx.config)
        deps = Deps(
            conn,
            lambda: ctx.sessions.sessions,
            ctx.routes,
            ctx.readers,
            lambda: table,
            ctx.now,
            lambda _: None,
            check,
        )
        state = State()
        tick(deps, state)
        if delayed:
            waiting = get_binding(conn, "nanna")
            assert waiting is not None and waiting.state == "starting"
            deadline = waiting.updated_at + launch_mod.STARTUP + timedelta(seconds=1)
            tick(replace(deps, now=lambda: deadline), state)
        failed = get_binding(conn, "nanna")
        assert failed is not None
        assert ("cannot verify" if delayed else "not the configured one") in str(failed.detail)
        assert (
            failed.state,
            failed.session_id,
            failed.app_server_pid,
            failed.process_started_at,
        ) == ("failed", None, pid if recorded else None, started if recorded else None)
        assert failed.app_server_socket == str(socket)
        assert failed.tmux_target == f"-S {tmux_socket} nanna:%0"
        assert fake_tmux.commands() == ["list-sessions", "new-session"]
        message = get_message(conn, payload["message"]["id"])
        assert (message.state, message.route, message.session_id) == ("sent", "launch", None)
        assert bell.run("bind", "nanna")[0] == 0
        bound = get_binding(conn, "nanna")
        assert bound is not None
        assert bound.tmux_target is None
        assert (bound.state, bound.session_id, bound.app_server_pid, bound.process_started_at) == (
            "live",
            BETA,
            pid,
            started,
        )
        assert bound.app_server_socket == str(socket if recorded else codex_socket)
    assert child.returncode == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"session_id": ALPHA},
        {"app_server_pid": 4242},
        {"app_server_pid": None},
        {"process_started_at": STARTED - timedelta(seconds=1)},
        {"process_started_at": None},
        {"harness": "pi"},
    ],
)
def test_bind_ignores_a_failed_launch_with_conflicting_or_missing_identity(
    bell: Bell, codex_socket: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    runtime = Path(os.environ["BELLHOP_RUNTIME_DIR"])
    runtime.mkdir(mode=0o700)
    path = runtime / "codex-nanna-3d184135.sock"
    failed = Binding(
        "nanna",
        "codex",
        "failed",
        None,
        None,
        STARTED,
        str(path),
        4343,
        "-S /t nanna:%0",
        "launch",
        "start failed: x",
        NOW,
    )
    monkeypatch.setenv("CODEX_THREAD_ID", BETA)
    with closing(Context(os.environ).conn) as conn, unix.socket(unix.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        save_binding_unless(conn, replace(failed, **changes), lambda _: False)
        assert bell.run("bind", "nanna")[0] == 0
        bound = get_binding(conn, "nanna")
        assert bound is not None
        assert bound.app_server_socket == str(codex_socket)
        assert select.select([listener], [], [], 0)[0] == []


@pytest.mark.parametrize(
    "case",
    [
        "no-table",
        "no-start",
        "other-listener",
        "unsupported",
        "outside",
        "other-name",
        "link",
        "changed",
    ],
)
def test_bind_requires_a_verified_launch_listener(
    bell: Bell, codex_socket: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    runtime = Path(os.environ["BELLHOP_RUNTIME_DIR"])
    runtime.mkdir(mode=0o700)
    path = runtime / "codex-nanna-3d184135.sock"
    endpoint = path
    if case == "outside":
        path = endpoint = codex_socket.parent / path.name
    elif case == "other-name":
        path = endpoint = runtime / "codex-other-3d184135.sock"
    elif case == "link":
        endpoint = codex_socket
        path.symlink_to(endpoint)
    pid = os.getpid() if case != "other-listener" else os.getpid() + 1
    table = {pid: Proc(pid, 1, STARTED)}
    monkeypatch.setattr(
        "bellhop.cli.context.process_table", lambda: None if case == "no-table" else table
    )
    process: dict[str, object] = {"pid": pid}
    if case != "no-start":
        process["startedAt"] = STARTED.isoformat()
    bell.sessions(bell.record("codex", BETA, "nanna", process=process, tmux=None))
    monkeypatch.setenv("CODEX_THREAD_ID", BETA)
    failed = Binding(
        "nanna",
        "codex",
        "failed",
        BETA,
        None,
        STARTED,
        str(path),
        pid,
        "-S /t nanna:%0",
        "launch",
        "start failed: x",
        NOW,
    )
    with closing(Context(os.environ).conn) as conn, unix.socket(unix.AF_UNIX) as listener:
        listener.bind(str(endpoint))
        listener.listen()
        save_binding_unless(conn, failed, lambda _: False)
        if case == "unsupported":
            monkeypatch.setattr(sys, "platform", "unsupported")
        if case == "changed":

            def replace_during_check(path: Path) -> int | None:
                result = listener_pid(path)
                newer = replace(
                    failed, app_server_socket=str(path.with_name("codex-nanna-12345678.sock"))
                )
                save_binding_unless(conn, newer, lambda _: False)
                return result

            monkeypatch.setattr(codex_session, "listener_pid", replace_during_check)
        assert bell.run("bind", "nanna")[0] == 0
        bound = get_binding(conn, "nanna")
        assert bound is not None
        assert bound.app_server_socket == str(codex_socket)
        contacted = bool(select.select([listener], [], [], 0)[0])
        assert contacted == (case in ("other-listener", "changed"))


def test_bind_refuses_a_name_over_64_characters_as_usage(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    code, payload = bell.run("bind", "a" * 300)

    assert (code, payload["error"]["code"]) == (2, "usage")


@pytest.mark.parametrize("session_name", ["main", "my work:1"])
def test_bind_stores_full_tmux_target_and_round_trips_odd_session_names(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, session_name: str
) -> None:
    socket = "/sockets/tmux-501/default"
    pane = "%266"
    bell.sessions(
        bell.record(
            "claude",
            ALPHA,
            "alpha",
            tmux={"pane": pane, "sessionName": session_name, "socket": socket},
        )
    )
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    code, _ = bell.run("bind", "enki")

    assert code == 0
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    try:
        binding = get_binding(conn, "enki")
    finally:
        conn.close()
    assert binding is not None
    expected = Place(socket, session_name, pane)
    assert binding.tmux_target == tmux_target(expected)
    assert target_place(binding.tmux_target) == expected


@pytest.mark.parametrize(
    "tmux",
    [
        None,
        {"pane": "%266", "sessionName": "main"},
        {"pane": "%266", "socket": "/sockets/tmux-501/default"},
        {"sessionName": "main", "socket": "/sockets/tmux-501/default"},
    ],
)
def test_bind_stores_no_tmux_target_when_any_part_is_missing_or_outside_tmux(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, tmux: dict[str, str] | None
) -> None:
    bell.sessions(bell.record("claude", ALPHA, "alpha", tmux=tmux))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    code, _ = bell.run("bind", "enki")

    assert code == 0
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    try:
        binding = get_binding(conn, "enki")
    finally:
        conn.close()
    assert binding is not None
    assert binding.tmux_target is None


def test_bind_and_whoami_work_for_an_antigravity_agent(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    ag_sid = "11111111-1111-1111-1111-111111111111"
    (bell.tmp / "config-home" / "bellhop" / "config.toml").parent.mkdir(parents=True, exist_ok=True)
    (bell.tmp / "config-home" / "bellhop" / "config.toml").write_text(
        '[agents.ki]\nharness = "antigravity"\ncommand = ["/bin/agy"]\n'
    )
    bell.sessions(bell.record("antigravity", ag_sid, "ki", pid=8181))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", ag_sid)

    bind_code, bind_payload = bell.run("bind", "ki")
    who_code, who_payload = bell.run("whoami")

    assert (bind_code, who_code) == (0, 0)
    assert bind_payload["agent"]["harness"] == "antigravity"
    assert bind_payload["agent"]["binding"]["session_id"] == ag_sid
    assert who_payload["session"]["agent"] == "ki"
    assert who_payload["session"]["harness"] == "antigravity"


@pytest.mark.parametrize(
    ("harness", "env_var"),
    [("claude", "CLAUDE_CODE_SESSION_ID"), ("pi", "PI_SESSION_ID")],
)
def test_whoami_names_a_starting_claude_or_pi_agent_without_writing_the_binding(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, harness: Harness, env_var: str
) -> None:
    sid = "11111111-1111-1111-1111-111111111111"
    other = "22222222-2222-2222-2222-222222222222"
    bell.sessions(bell.record(harness, sid, "alpha"), bell.record(harness, other, "other"))
    state = bell.tmp / "state-home" / "bellhop"
    now = datetime.now(UTC)
    starting = Binding(
        "enki", harness, "starting", sid, None, None, None, None, None, "launch", None, now
    )
    with closing(connect(state / "bellhop.sqlite")) as writer:
        begin_start(
            writer,
            starting,
            make_message(1, target_kind="agent", target="enki", route=LAUNCH_ROUTE),
            now,
        )

    monkeypatch.setenv(env_var, sid)
    code, payload = bell.run("whoami")

    assert (code, payload["session"]["agent"]) == (0, "enki")
    with closing(connect(state / "bellhop.sqlite")) as reader:
        stored = get_binding(reader, "enki")
    assert stored is not None and stored.state == "starting"

    monkeypatch.setenv(env_var, other)
    other_code, other_payload = bell.run("whoami")
    assert (other_code, other_payload["session"]["agent"]) == (0, None)


def test_whoami_names_a_starting_codex_agent_via_its_app_server(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, short_tmp: Path
) -> None:
    socket = short_tmp / "codex-nanna.sock"
    bell.sessions(
        bell.record("codex", "t-ours", "nanna", pid=6161),
        bell.record("codex", "t-other", "other", pid=6262),
    )
    state = bell.tmp / "state-home" / "bellhop"
    now = datetime.now(UTC)
    starting = Binding(
        "nanna",
        "codex",
        "starting",
        None,
        None,
        None,
        str(socket),
        None,
        None,
        "launch",
        None,
        now,
    )
    with closing(connect(state / "bellhop.sqlite")) as writer:
        begin_start(
            writer,
            starting,
            make_message(1, target_kind="agent", target="nanna", route=LAUNCH_ROUTE),
            now,
        )

    with app_server(
        socket, loaded=["t-ours"], previews={"t-ours": "[bellhop bh_000000000001 from x] hi"}
    ):
        monkeypatch.setenv("CODEX_THREAD_ID", "t-ours")
        code, payload = bell.run("whoami")
        monkeypatch.setenv("CODEX_THREAD_ID", "t-other")
        other_code, other_payload = bell.run("whoami")

    assert (code, payload["session"]["agent"]) == (0, "nanna")
    assert (other_code, other_payload["session"]["agent"]) == (0, None)


def _begin_codex_start(
    bell: Bell,
    socket: Path,
    *,
    agent: str = "coder",
    updated_at: datetime | None = None,
) -> None:
    state = bell.tmp / "state-home" / "bellhop"
    when = updated_at or datetime.now(UTC)
    starting = Binding(
        agent,
        "codex",
        "starting",
        None,
        None,
        None,
        str(socket),
        None,
        None,
        "launch",
        None,
        when,
    )
    with closing(connect(state / "bellhop.sqlite")) as writer:
        begin_start(
            writer,
            starting,
            make_message(1, target_kind="agent", target=agent, route=LAUNCH_ROUTE),
            when,
        )


@pytest.mark.parametrize(
    ("loaded", "ephemeral", "parents"),
    [
        (["t-ours"], {"t-ours": False}, {}),
        (["t-ours"], {"t-ours": False}, {"t-ours": None}),
        (["t-ours", "t-ephem"], {"t-ours": False, "t-ephem": True}, {}),
    ],
    ids=["sole-empty", "explicit-null-parent", "with-ephemeral-sibling"],
)
def test_whoami_names_a_starting_codex_agent_before_the_prompt_arrives(
    bell: Bell,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    loaded: list[str],
    ephemeral: dict[str, bool],
    parents: dict[str, str | None],
) -> None:
    socket = short_tmp / "codex-coder.sock"
    bell.sessions(
        bell.record("codex", "t-ours", "coder", pid=6161),
        bell.record("codex", "t-ephem", "ephem", pid=6161),
        bell.record("codex", "t-other", "other", pid=6262),
    )
    _begin_codex_start(bell, socket)

    with app_server(socket, loaded=loaded, ephemeral=ephemeral, parents=parents):
        monkeypatch.setenv("CODEX_THREAD_ID", "t-ours")
        code, payload = bell.run("whoami")
        monkeypatch.setenv("CODEX_THREAD_ID", "t-other")
        other_code, other_payload = bell.run("whoami")
        monkeypatch.setenv("CODEX_THREAD_ID", "t-ephem")
        ephem_code, ephem_payload = bell.run("whoami")

    assert (code, payload["session"]["agent"]) == (0, "coder")
    assert (other_code, other_payload["session"]["agent"]) == (0, None)
    assert (ephem_code, ephem_payload["session"]["agent"]) == (0, None)

    state = bell.tmp / "state-home" / "bellhop"
    with closing(connect(state / "bellhop.sqlite")) as reader:
        stored = get_binding(reader, "coder")
    assert stored is not None
    assert (stored.state, stored.session_id) == ("starting", None)
    assert [(m["state"], m["confirmed_at"]) for m in bell.stored()] == [("pending", None)]


@pytest.mark.parametrize(
    "server_settings",
    [
        {"loaded": ["t-ours", "t-second"], "ephemeral": {"t-ours": False, "t-second": False}},
        {
            "loaded": ["t-ours"],
            "previews": {"t-ours": "someone else's prompt"},
            "ephemeral": {"t-ours": False},
        },
        {
            "loaded": ["t-ours", "t-foreign"],
            "previews": {"t-ours": "", "t-foreign": "someone else's prompt"},
            "ephemeral": {"t-ours": False, "t-foreign": False},
        },
        {
            "loaded": ["t-ours"],
            "ephemeral": {"t-ours": False},
            "parents": {"t-ours": "t-parent"},
        },
        {
            "loaded": ["t-ours", "t-child"],
            "ephemeral": {"t-ours": False, "t-child": False},
            "parents": {"t-child": "t-ours"},
        },
        {"loaded": ["t-ours"]},
        {"loaded": ["t-ours", "t-unknown"], "ephemeral": {"t-ours": False}},
        {
            "loaded": ["t-ours"],
            "raw_threads": {"t-ours": {"status": {"type": "idle"}, "ephemeral": False}},
        },
    ],
    ids=[
        "two-empty",
        "foreign-preview",
        "empty-plus-foreign-non-ephemeral",
        "has-parent",
        "empty-plus-non-ephemeral-child",
        "missing-ephemeral",
        "sibling-missing-ephemeral",
        "missing-preview",
    ],
)
def test_whoami_returns_null_for_ambiguous_or_incomplete_starting_codex_threads(
    bell: Bell,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    server_settings: dict[str, object],
) -> None:
    socket = short_tmp / "codex-coder.sock"
    bell.sessions(bell.record("codex", "t-ours", "coder", pid=6161))
    _begin_codex_start(bell, socket)

    with app_server(socket, **server_settings):
        monkeypatch.setenv("CODEX_THREAD_ID", "t-ours")
        code, payload = bell.run("whoami")

    assert (code, payload["session"]["agent"]) == (0, None)


def test_whoami_returns_null_for_expired_starting_codex_agent_with_empty_thread(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, short_tmp: Path
) -> None:
    socket = short_tmp / "codex-coder.sock"
    bell.sessions(bell.record("codex", "t-ours", "coder", pid=6161))
    _begin_codex_start(bell, socket, updated_at=datetime.now(UTC) - timedelta(seconds=91))

    with app_server(socket, loaded=["t-ours"], ephemeral={"t-ours": False}):
        monkeypatch.setenv("CODEX_THREAD_ID", "t-ours")
        code, payload = bell.run("whoami")

    assert (code, payload["session"]["agent"]) == (0, None)


def test_whoami_names_a_starting_antigravity_agent_from_its_pane(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    ag_sid = "11111111-1111-1111-1111-111111111111"
    other_pane = "22222222-2222-2222-2222-222222222222"
    other_server = "33333333-3333-3333-3333-333333333333"
    sock = str(bell.tmp / "tmux-501" / "default")
    other_sock = str(bell.tmp / "tmux-501" / "other")
    now = datetime.now(UTC)
    started = now.isoformat().replace("+00:00", "Z")
    bell.sessions(
        bell.record(
            "antigravity",
            ag_sid,
            "ki",
            process={"pid": 8181, "startedAt": started},
            tmux={"pane": "%1", "sessionName": "ki", "socket": sock},
        ),
        bell.record(
            "antigravity",
            other_pane,
            "p2",
            process={"pid": 8282, "startedAt": started},
            tmux={"pane": "%2", "sessionName": "ki", "socket": sock},
        ),
        bell.record(
            "antigravity",
            other_server,
            "s2",
            process={"pid": 8383, "startedAt": started},
            tmux={"pane": "%1", "sessionName": "ki", "socket": other_sock},
        ),
    )
    state = bell.tmp / "state-home" / "bellhop"
    starting = Binding(
        "ki",
        "antigravity",
        "starting",
        None,
        None,
        None,
        None,
        None,
        None,
        "launch",
        None,
        now,
    )
    with closing(connect(state / "bellhop.sqlite")) as writer:
        _, stored = begin_start(
            writer,
            starting,
            make_message(1, target_kind="agent", target="ki", route=LAUNCH_ROUTE),
            now,
        )
        assert stored is not None
        open_start(
            writer, stored, replace(stored, tmux_target=tmux_target(Place(sock, "ki", "%1")))
        )

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", ag_sid)
    code, payload = bell.run("whoami")
    assert (code, payload["session"]["agent"]) == (0, "ki")

    for sid in (other_pane, other_server):
        monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", sid)
        other_code, other_payload = bell.run("whoami")
        assert (other_code, other_payload["session"]["agent"]) == (0, None)


def test_whoami_returns_null_for_expired_or_failed_start(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = "11111111-1111-1111-1111-111111111111"
    bell.sessions(bell.record("claude", sid, "alpha"))
    state = bell.tmp / "state-home" / "bellhop"
    now = datetime.now(UTC)
    expired_start = Binding(
        "enki",
        "claude",
        "starting",
        sid,
        None,
        None,
        None,
        None,
        None,
        "launch",
        None,
        now - timedelta(seconds=91),
    )
    with closing(connect(state / "bellhop.sqlite")) as writer:
        begin_start(
            writer,
            expired_start,
            make_message(1, target_kind="agent", target="enki", route=LAUNCH_ROUTE),
            now - timedelta(seconds=91),
        )

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    exp_code, exp_payload = bell.run("whoami")
    assert (exp_code, exp_payload["session"]["agent"]) == (0, None)

    with closing(connect(state / "bellhop.sqlite")) as writer:
        stored = get_binding(writer, "enki")
        assert stored is not None
        fail_start(
            writer,
            stored,
            replace(stored, state="failed", detail="start failed: stopped", updated_at=now),
            now,
            prompted=True,
        )

    fail_code, fail_payload = bell.run("whoami")
    assert (fail_code, fail_payload["session"]["agent"]) == (0, None)


def test_whoami_still_names_agent_if_drainer_finishes_start_mid_check(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, short_tmp: Path
) -> None:
    socket = short_tmp / "codex-nanna.sock"
    bell.sessions(bell.record("codex", "t-ours", "nanna", pid=6161))
    state = bell.tmp / "state-home" / "bellhop"
    now = datetime.now(UTC)
    starting = Binding(
        "nanna",
        "codex",
        "starting",
        None,
        None,
        None,
        str(socket),
        None,
        None,
        "launch",
        None,
        now,
    )
    with closing(connect(state / "bellhop.sqlite")) as writer:
        begin_start(
            writer,
            starting,
            make_message(1, target_kind="agent", target="nanna", route=LAUNCH_ROUTE),
            now,
        )

    real_find_thread = launch_mod.find_thread

    def finish_during_probe(
        sock: Path, message_id: str, *, allow_empty_preview: bool = False
    ) -> str | None:
        with closing(connect(state / "bellhop.sqlite")) as writer:
            current = get_binding(writer, "nanna")
            if current is not None and current.state == "starting":
                finish_start(
                    writer,
                    current,
                    replace(current, state="live", session_id="t-ours", app_server_pid=6161),
                    now,
                )
        return real_find_thread(sock, message_id, allow_empty_preview=allow_empty_preview)

    monkeypatch.setattr(launch_mod, "find_thread", finish_during_probe)
    monkeypatch.setenv("CODEX_THREAD_ID", "t-ours")
    code, payload = bell.run("whoami")

    assert (code, payload["session"]["agent"]) == (0, "nanna")


def test_whoami_returns_null_when_two_starting_agents_match_or_harness_differs(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = "11111111-1111-1111-1111-111111111111"
    other_harness_sid = "22222222-2222-2222-2222-222222222222"
    bell.sessions(
        bell.record("claude", sid, "alpha"),
        bell.record("pi", other_harness_sid, "beta"),
    )
    state = bell.tmp / "state-home" / "bellhop"
    now = datetime.now(UTC)
    with closing(connect(state / "bellhop.sqlite")) as writer:
        for index, agent in enumerate(("enki", "nanna"), start=1):
            begin_start(
                writer,
                Binding(
                    agent,
                    "claude",
                    "starting",
                    sid,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "launch",
                    None,
                    now,
                ),
                make_message(index, target_kind="agent", target=agent, route=LAUNCH_ROUTE),
                now,
            )
        begin_start(
            writer,
            Binding(
                "utu",
                "claude",
                "starting",
                other_harness_sid,
                None,
                None,
                None,
                None,
                None,
                "launch",
                None,
                now,
            ),
            make_message(3, target_kind="agent", target="utu", route=LAUNCH_ROUTE),
            now,
        )

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    ambiguous_code, ambiguous_payload = bell.run("whoami")
    assert (ambiguous_code, ambiguous_payload["session"]["agent"]) == (0, None)

    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("PI_SESSION_ID", other_harness_sid)
    harness_code, harness_payload = bell.run("whoami")
    assert (harness_code, harness_payload["session"]["agent"]) == (0, None)
