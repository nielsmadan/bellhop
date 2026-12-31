import errno
import os
import socket
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from bellhop.codex_rpc import Client, Unwritten
from bellhop.models import Binding, PushResult
from bellhop.routes import RouteSetup, route_finder
from bellhop.routes.codex import MEMO_SECONDS, PUSH_SECONDS, CodexRoute, Probes
from conftest import NOW, make_session
from fake_app_server import app_server

THREAD = "01a1d000-0000-7000-8000-00000000c0de"
SESSION = make_session(THREAD, harness="codex")


def test_reachable_needs_the_server_to_list_the_thread(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD]):
        assert CodexRoute(path).reachable(SESSION) is True
        assert CodexRoute(path).reachable(make_session("other", harness="codex")) is False
    assert CodexRoute(path).reachable(SESSION) is False
    assert CodexRoute(None).reachable(SESSION) is False


def test_an_idle_thread_gets_a_turn_start(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD]) as server:
        result = CodexRoute(path).push(SESSION, "[bellhop bh_1 from x] hi", interrupt=False)

    assert result == PushResult("accepted", "turn/start turn-1")
    started = [params for method, params in server.calls if method == "turn/start"]
    assert started[0]["threadId"] == THREAD
    assert started[0]["input"] == [
        {"type": "text", "text": "[bellhop bh_1 from x] hi", "text_elements": []}
    ]


def test_a_running_turn_is_busy_for_an_idle_push(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], running_turn="turn-9") as server:
        result = CodexRoute(path).push(SESSION, "hi", interrupt=False)
        busy = CodexRoute(path).busy(SESSION)

    assert result == PushResult("busy", "turn turn-9 is running")
    assert busy is True
    assert "turn/start" not in server.methods()


def test_an_interrupt_steers_the_running_turn(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], running_turn="turn-9") as server:
        result = CodexRoute(path).push(SESSION, "now please", interrupt=True)

    assert result == PushResult("accepted", "turn/steer turn-9")
    steered = [params for method, params in server.calls if method == "turn/steer"]
    assert (steered[0]["expectedTurnId"], steered[0]["threadId"]) == ("turn-9", THREAD)


def test_an_interrupt_to_a_turn_still_starting_waits(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], running_turn="turn-9", turns_listed=False) as server:
        result = CodexRoute(path).push(SESSION, "now please", interrupt=True)

    assert result == PushResult("busy", "a turn is starting")
    assert "turn/steer" not in server.methods()


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [("error", "rejected"), ("drop", "unknown"), ("silent", "unknown")],
)
def test_turn_start_failures_map_to_their_outcomes(
    short_tmp: Path, reply: str, outcome: str
) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], start_reply=reply):
        result = CodexRoute(path).push(SESSION, "hi", interrupt=False)

    assert result.outcome == outcome


def test_a_gone_server_is_busy_at_push_and_unknown_to_busy(short_tmp: Path) -> None:
    route = CodexRoute(short_tmp / "gone.sock")

    assert route.push(SESSION, "hi", interrupt=False).outcome == "busy"
    assert route.busy(SESSION) is None


def test_a_thread_whose_turn_is_starting_is_busy_for_every_push(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], read_error="thread is empty") as server:
        results = [CodexRoute(path).push(SESSION, "x", interrupt=flag) for flag in (False, True)]
        busy = CodexRoute(path).busy(SESSION)

    assert results == [PushResult("busy", "a turn is starting")] * 2
    assert busy is True
    assert server.methods().count("turn/start") == 0


def test_a_refused_steer_leaves_the_message_waiting(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    refusal = "expected active turn id turn-9 but found none"
    with app_server(path, loaded=[THREAD], running_turn="turn-9", steer_error=refusal):
        result = CodexRoute(path).push(SESSION, "now please", interrupt=True)

    assert result == PushResult("busy", f"turn/steer refused: {refusal}")


def test_a_status_read_that_fails_leaves_the_thread_reachable_with_its_turn_unknown(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Client, thread_id: str) -> None:
        raise Unwritten("Broken pipe")

    monkeypatch.setattr(Client, "status", broken)
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD]):
        route = CodexRoute(path)
        found = (route.reachable(SESSION), route.busy(SESSION))
        pushed = route.push(SESSION, "x", interrupt=False)

    assert found == (True, None)
    assert pushed == PushResult("busy", "app server stopped answering: Broken pipe")


def test_a_server_that_hangs_up_after_the_upgrade_is_unreachable(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], close_after_upgrade=True):
        route = CodexRoute(path)
        found = (route.reachable(SESSION), route.busy(SESSION))
        pushed = route.push(SESSION, "x", interrupt=False)

    assert found == (False, None)
    assert pushed.outcome == "busy"


def test_send_asks_the_app_server_about_the_thread_once_before_pushing(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD]) as server:
        route = CodexRoute(path)
        steps = (route.reachable(SESSION), route.busy(SESSION))
        route.push(SESSION, "x", interrupt=False)

    assert steps == (True, False)
    assert [method for method, _ in server.calls].count("initialize") == 2


@pytest.mark.parametrize("flag", ["waitingOnApproval", "waitingOnUserInput"])
def test_a_thread_waiting_on_a_dialog_takes_no_push_not_even_now(
    short_tmp: Path, flag: str
) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], running_turn="turn-9", waiting=flag) as server:
        results = [CodexRoute(path).push(SESSION, "x", interrupt=now) for now in (False, True)]
        busy = CodexRoute(path).busy(SESSION)

    assert results == [PushResult("busy", "a dialog is open in the session")] * 2
    assert busy is True
    assert "turn/steer" not in server.methods()


@pytest.mark.parametrize(
    "status",
    [
        {"type": "notLoaded"},
        {"type": "somethingNew"},
        {"kind": "active"},
        "active",
    ],
    ids=["not loaded", "unknown", "no type", "not an object"],
)
def test_an_unavailable_thread_does_not_take_a_turn_start(short_tmp: Path, status: object) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], running_turn="turn-9", raw_status=status) as server:
        result = CodexRoute(path).push(SESSION, "x", interrupt=False)
        busy = CodexRoute(path).busy(SESSION)

    assert result.outcome == "busy"
    assert result.detail.startswith("the thread's status is ")
    assert busy is True
    assert "turn/start" not in server.methods()


@pytest.mark.parametrize(
    ("status", "turns", "detail"),
    [
        ({"type": "active", "activeFlags": [{"odd": 1}]}, [], "a turn is starting"),
        ({"type": "active", "activeFlags": []}, [{"status": "inProgress"}], "a turn is starting"),
    ],
    ids=["flags that are not names", "a running turn without an id"],
)
def test_a_malformed_reply_is_busy_not_an_error(
    short_tmp: Path, status: object, turns: object, detail: str
) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], running_turn="t", raw_status=status, raw_turns=turns):
        result = CodexRoute(path).push(SESSION, "x", interrupt=True)

    assert result == PushResult("busy", detail)


@pytest.mark.parametrize(
    ("reply", "detail"),
    [
        ("silent", "no reply within 2s"),
        ("drop", "connection dropped after the write: app server closed the connection"),
    ],
    ids=["no reply", "connection dropped"],
)
def test_a_steer_whose_outcome_is_unknown_is_never_retried(
    short_tmp: Path, reply: str, detail: str
) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], running_turn="turn-9", steer_reply=reply):
        result = CodexRoute(path).push(SESSION, "now please", interrupt=True)

    assert result == PushResult("unknown", detail)


def test_a_turn_start_whose_write_failed_is_busy(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = Client.send

    def broken(self: Client, message: Mapping[str, object]) -> None:
        if message.get("method") == "turn/start":
            raise BrokenPipeError(32, "Broken pipe")
        sent(self, message)

    monkeypatch.setattr(Client, "send", broken)
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD]):
        result = CodexRoute(path).push(SESSION, "x", interrupt=False)

    assert result == PushResult("busy", "the write did not finish: Broken pipe")


def test_a_push_keeps_to_one_deadline_across_its_calls(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], delay=0.8):
        started = time.monotonic()
        result = CodexRoute(path).push(SESSION, "x", interrupt=False)
        elapsed = time.monotonic() - started

    assert result == PushResult("unknown", "no reply within 2s")
    assert elapsed < PUSH_SECONDS + 0.8


def test_one_probe_answers_every_thread_on_a_socket_within_a_second(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    clock = [100.0]
    probes = Probes(clock=lambda: clock[0])
    threads = [make_session(name, harness="codex") for name in ("t1", "t2", "t3")]
    with app_server(path, loaded=["t1", "t2", "t3"]) as server:
        first = [CodexRoute(path, probes).reachable(thread) for thread in threads]
        busy = CodexRoute(path, probes).busy(threads[0])
        clock[0] += MEMO_SECONDS
        later = CodexRoute(path, probes).reachable(threads[1])

    assert (first, busy, later) == ([True, True, True], False, True)
    assert [method for method, _ in server.calls].count("initialize") == 2


def test_a_daemon_that_never_answers_costs_one_probe_not_one_per_thread(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen(8)
    probes = Probes()
    threads = [make_session(f"t{n}", harness="codex") for n in range(5)]
    try:
        started = time.monotonic()
        found = [CodexRoute(path, probes).reachable(thread) for thread in threads]
        elapsed = time.monotonic() - started
    finally:
        listener.close()

    assert found == [False] * 5
    assert elapsed < 1.5


def test_a_daemon_that_never_answers_costs_one_probe_for_every_busy_check(
    short_tmp: Path,
) -> None:
    path = short_tmp / "app.sock"
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen(8)
    probes = Probes()
    threads = [make_session(f"t{n}", harness="codex") for n in range(5)]
    try:
        started = time.monotonic()
        found = [CodexRoute(path, probes).busy(thread) for thread in threads]
        elapsed = time.monotonic() - started
    finally:
        listener.close()

    assert found == [None] * 5
    assert elapsed < 1.5


def test_a_thread_the_daemon_has_not_loaded_is_answered_without_a_probe(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    probes = Probes()
    with app_server(path, loaded=["t1"]) as server:
        CodexRoute(path, probes).reachable(make_session("t1", harness="codex"))
        busy = CodexRoute(path, probes).busy(make_session("gone", harness="codex"))

    assert busy is None
    assert [method for method, _ in server.calls].count("initialize") == 1


def test_an_unreadable_status_is_reported_as_unknown(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=[THREAD], running_turn="t", raw_status="active"):
        result = CodexRoute(path).push(SESSION, "x", interrupt=False)

    assert result == PushResult("busy", "the thread's status is unknown")


def test_a_session_started_by_bellhop_codex_is_found_on_its_own_server(short_tmp: Path) -> None:
    daemon, own = short_tmp / "daemon.sock", short_tmp / "codex-77.sock"
    with app_server(daemon, loaded=["another-thread"]), app_server(own, loaded=[THREAD]) as server:
        route = CodexRoute(daemon, sessions=lambda: [short_tmp / "codex-gone.sock", own])
        found = (route.reachable(SESSION), route.busy(SESSION))
        result = route.push(SESSION, "[bellhop bh_1 from x] hi", interrupt=False)

    assert found == (True, False)
    assert result == PushResult("accepted", "turn/start turn-1")
    assert "turn/start" in server.methods()


def test_an_unreachable_thread_says_how_many_servers_were_asked(short_tmp: Path) -> None:
    daemon, own = short_tmp / "daemon.sock", short_tmp / "codex-77.sock"
    with app_server(daemon, loaded=[]), app_server(own, loaded=["another-thread"]):
        route = CodexRoute(daemon, sessions=lambda: [own])
        found = (route.reachable(SESSION), route.obstacle(SESSION))
        result = route.push(SESSION, "hi", interrupt=False)

    assert found[0] is False
    assert found[1].startswith("none of the 2 codex app servers bellhop can reach has this thread")
    assert found[1].endswith("start the session with `bellhop codex`")
    assert result == PushResult("busy", "no app server has this thread loaded")


def test_no_server_at_all_is_its_own_reason(short_tmp: Path) -> None:
    route = CodexRoute(short_tmp / "daemon.sock")

    assert route.obstacle(SESSION) == (
        "no codex app server bellhop can reach is running; start the session with `bellhop codex`"
    )


def test_the_sessions_own_server_is_used_when_the_daemon_lists_the_thread_too(
    short_tmp: Path,
) -> None:
    daemon, own = short_tmp / "daemon.sock", short_tmp / "codex-77.sock"
    with app_server(daemon, loaded=[THREAD]) as shared, app_server(own, loaded=[THREAD]) as server:
        result = CodexRoute(daemon, sessions=lambda: [own]).push(SESSION, "hi", interrupt=False)

    assert result.outcome == "accepted"
    assert ("turn/start" in server.methods(), "turn/start" in shared.methods()) == (True, False)


def test_a_bound_agents_own_server_comes_before_the_other_session_servers(
    short_tmp: Path,
) -> None:
    other, agent = short_tmp / "codex-11.sock", short_tmp / "codex-enki-abcd.sock"
    with app_server(other, loaded=[THREAD]) as stray, app_server(agent, loaded=[THREAD]) as server:
        route = CodexRoute(agent, sessions=lambda: [other, agent])
        result = route.push(SESSION, "hi", interrupt=False)

    assert result.outcome == "accepted"
    assert ("turn/start" in server.methods(), "turn/start" in stray.methods()) == (True, False)


def test_stat_refusal_on_codex_socket_still_reports_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = tmp_path / "codex.sock"
    resolved_sock = sock.resolve()
    real_stat = Path.stat
    real_lstat = os.lstat

    def deny_stat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == sock:
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        return real_stat(self, *args, **kwargs)

    def deny_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if isinstance(path, (str, os.PathLike)) and Path(path) == resolved_sock:
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", deny_stat)
    monkeypatch.setattr("os.lstat", deny_lstat)

    refused: list[str] = []
    route = CodexRoute(sock, Probes(on_refusal=refused.append))
    assert route.reachable(SESSION) is False
    assert len(refused) == 1
    assert str(sock) in refused[0]


def test_codex_route_ignores_other_sessions_refused_socket_when_recipient_answers(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused_sock = short_tmp / "codex-other.sock"
    refused_sock.touch()
    own = short_tmp / "codex-77.sock"
    refused: list[str] = []
    real_connect = socket.socket.connect
    resolved_refused = refused_sock.resolve()

    def selective_connect(self: socket.socket, address: Any) -> None:
        if isinstance(address, str) and Path(address).resolve() == resolved_refused:
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        real_connect(self, address)

    with app_server(own, loaded=[THREAD]):
        monkeypatch.setattr("bellhop.codex_rpc.owned_socket", lambda path: path.resolve())
        monkeypatch.setattr("bellhop.errors.own_unix_socket", lambda path: True)
        monkeypatch.setattr("socket.socket.connect", selective_connect)
        route = CodexRoute(
            None,
            Probes(on_refusal=refused.append),
            sessions=lambda: [refused_sock, own],
        )
        assert route.reachable(SESSION) is True
    assert len(refused) == 1


def test_route_finder_pins_start_binding_and_fails_closed_when_server_is_lost(
    short_tmp: Path,
) -> None:
    runtime = short_tmp / "rt"
    runtime.mkdir(mode=0o700)
    daemon_dir = short_tmp / f"codex-daemon-{os.getuid()}"
    daemon_dir.mkdir(mode=0o700)
    unrelated_target = daemon_dir / "ctrl.sock"
    unrelated_link = runtime / "codex-other-deadbeef.sock"
    unrelated_link.symlink_to(unrelated_target)
    reserved = runtime / "codex-coder-0123abcd.sock"
    finder = route_finder(RouteSetup(runtime_dir=lambda: runtime))
    strict_binding = Binding(
        agent="coder",
        harness="codex",
        state="live",
        session_id=THREAD,
        pid=123,
        process_started_at=NOW,
        app_server_socket=str(reserved),
        app_server_pid=None,
        tmux_target=None,
        cause="bind",
        detail=None,
        updated_at=NOW,
        pinned_socket=True,
    )
    launch_start_cause_binding = Binding(
        agent="coder",
        harness="codex",
        state="live",
        session_id=THREAD,
        pid=123,
        process_started_at=NOW,
        app_server_socket=str(reserved),
        app_server_pid=None,
        tmux_target=None,
        cause="start work",
        detail=None,
        updated_at=NOW,
        pinned_socket=False,
    )

    with app_server(unrelated_target, loaded=[THREAD]) as control:
        with app_server(reserved, loaded=[THREAD]) as strict_server:
            strict_route = finder(SESSION, strict_binding)
            assert strict_route is not None
            assert strict_route.reachable(SESSION) is True
            pushed = strict_route.push(SESSION, "strict msg", interrupt=False)
            assert pushed.outcome == "accepted"
            assert strict_server.methods().count("turn/start") == 1
            assert control.methods().count("turn/start") == 0

        lost_route = finder(SESSION, strict_binding)
        assert lost_route is not None
        assert lost_route.reachable(SESSION) is False
        lost_push = lost_route.push(SESSION, "after loss", interrupt=False)
        assert lost_push.outcome == "busy"
        assert control.methods().count("turn/start") == 0

        nonstrict_route = finder(SESSION, launch_start_cause_binding)
        assert nonstrict_route is not None
        assert nonstrict_route.reachable(SESSION) is True
        fallback_push = nonstrict_route.push(SESSION, "nonstrict msg", interrupt=False)
        assert fallback_push.outcome == "accepted"
        assert control.methods().count("turn/start") == 1
