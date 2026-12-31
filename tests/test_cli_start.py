import contextlib
import json
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bellhop.cli import main
from bellhop.cli.context import Context
from bellhop.drain import Deps, State, tick
from bellhop.models import Attempt, Session
from bellhop.routes.fake import FakeRoute
from bellhop.store import connect, get_attempt, get_binding, get_message
from conftest import (
    ALPHA,
    ANTIGRAVITY_SESSION,
    BETA,
    STARTED,
    Bell,
    FakeTmux,
    append_native_input,
    check_golden,
    make_session,
)
from fake_app_server import FakeAppServer, app_server

NEW = "9a9a9a9a-0000-4000-8000-000000000009"
NEXT = "8b8b8b8b-0000-4000-8000-000000000008"
SOON = "2099-01-01T00:00:00Z"


@pytest.fixture
def world(bell: Bell) -> Bell:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    agents = {"demo": "claude", "pip": "pi", "coder": "codex", "gravity": "antigravity"}
    config.write_text(
        "".join(
            f"[agents.{name}]\nharness = '{harness}'\ncwd = '{bell.tmp}'\ncommand = ['/bin/x']\n"
            for name, harness in agents.items()
        )
    )
    return bell


def database(world: Bell) -> Path:
    return world.tmp / "state-home" / "bellhop" / "bellhop.sqlite"


def announce(
    world: Bell, agent: str = "demo", attempt: str = "a1", session: str | None = NEW, **more: str
) -> tuple[int, dict[str, Any]]:
    named = ("--session", session) if session is not None else ()
    deadline = more.get("deadline", SOON)
    return world.run(
        "start", "announce", agent, "--attempt", attempt, "--deadline", deadline, *named
    )


def complete(
    world: Bell, agent: str = "demo", attempt: str = "a1", session: str = NEW
) -> tuple[int, dict[str, Any]]:
    return world.run("start", "complete", agent, "--attempt", attempt, "--session", session)


def fail(world: Bell, reason: str = "crashed", attempt: str = "a1") -> tuple[int, dict[str, Any]]:
    return world.run("start", "fail", "demo", "--attempt", attempt, "--reason", reason)


def status(world: Bell, agent: str = "demo", attempt: str = "a1") -> dict[str, Any]:
    _, payload = world.run("start", "status", agent, "--attempt", attempt)
    found: dict[str, Any] = payload["attempt"]
    return found


def wake(world: Bell, body: str = "hello", *more: str) -> dict[str, Any]:
    _, payload = world.run("send", "demo", body, "--wake", "--from", "tester", *more)
    return payload


def opened(world: Bell, session: str = NEW, harness: str = "claude", **changes: object) -> None:
    world.sessions(world.record(harness, session, "new", **changes))


def pass_deadline(world: Bell, attempt: str = "a1") -> None:
    with closing(connect(database(world))) as conn:
        conn.execute(
            "UPDATE start_attempts SET deadline = '2026-01-01T00:00:00Z' WHERE attempt_id = ?",
            (attempt,),
        )


def test_announce_reserves_a_start(world: Bell) -> None:
    code, payload = announce(world)

    assert code == 0
    check_golden("start-announce", payload)


def test_announce_names_the_attempt_in_text(
    world: Bell, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(
        ["start", "announce", "gravity", "--attempt", "a1", "--deadline", "2099-01-01T00:00:00Z"]
    )

    first, second = capsys.readouterr().out.splitlines()
    assert (code, first) == (0, "gravity a1 starting -")
    assert second.startswith("start its first text with [bellhop-start ")


def test_a_repeated_announce_is_marked_as_a_replay(world: Bell) -> None:
    first = announce(world)[1]

    code, again = announce(world)

    assert (code, again["replayed"], again["attempt"]) == (0, True, first["attempt"])


def test_a_repeated_announce_after_a_failure_reports_the_failure(world: Bell) -> None:
    announce(world)
    fail(world)

    _, again = announce(world)

    assert (again["replayed"], again["attempt"]["state"]) == (True, "failed")


def test_a_repeated_announce_with_another_deadline_is_refused(world: Bell) -> None:
    announce(world)

    code, payload = announce(world, deadline="2098-01-01T00:00:00Z")

    assert (code, payload["error"]["code"]) == (1, "attempt_mismatch")


def test_announce_refuses_a_competitor_and_names_it(world: Bell) -> None:
    announce(world)

    code, payload = announce(world, attempt="a2", session=NEXT)

    assert code == 1
    check_golden("start-in-progress", payload)


def test_announce_refuses_a_reachable_incumbent_and_names_it(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    world.run("bind", "demo")

    code, payload = announce(world)

    assert (code, payload["session_id"]) == (1, ALPHA)
    check_golden("start-already-running", payload)


def test_announce_keeps_the_binding_of_an_unreachable_incumbent(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    world.run("bind", "demo")
    world.route(reachable=False)

    code, _ = announce(world)

    with closing(connect(database(world))) as conn:
        binding = get_binding(conn, "demo")
    assert code == 0
    assert binding is not None and (binding.state, binding.session_id) == ("live", ALPHA)


def test_announce_refuses_an_unlisted_codex_thread_its_server_still_holds(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_THREAD_ID", BETA)
    world.run("bind", "coder")
    world.sessions()

    code, payload = announce(world, agent="coder", session=None)

    assert (code, payload["error"]["code"], payload["session_id"]) == (1, "already_running", BETA)


def test_announce_refuses_a_session_that_already_runs(world: Bell) -> None:
    code, payload = announce(world, session=ALPHA)

    assert (code, payload["error"]["code"]) == (1, "already_running")


def test_announce_refuses_a_session_another_attempt_announced(world: Bell) -> None:
    announce(world, agent="pip")

    code, payload = announce(world)

    assert (code, payload["error"]["code"], payload["attempt"]["agent"]) == (
        1,
        "start_in_progress",
        "pip",
    )


def test_announce_refuses_while_bellhop_starts_the_agent(world: Bell, fake_tmux: FakeTmux) -> None:
    world.run("launch", "demo", "--no-wait")

    code, payload = announce(world)

    assert (code, payload["error"]["code"], payload["attempt"]) == (1, "start_in_progress", None)


@pytest.mark.parametrize(
    ("agent", "session", "deadline"),
    [
        pytest.param("demo", None, SOON, id="claude-without-session"),
        pytest.param("pip", None, SOON, id="pi-without-session"),
        pytest.param("coder", NEW, SOON, id="codex-with-session"),
        pytest.param("gravity", NEW, SOON, id="antigravity-with-session"),
        pytest.param("demo", NEW, "2020-01-01T00:00:00Z", id="past-deadline"),
        pytest.param("demo", NEW, "2099-01-01T00:00:00", id="deadline-without-zone"),
        pytest.param("demo", NEW, "tomorrow", id="deadline-not-a-time"),
    ],
)
def test_announce_refuses_bad_arguments(
    world: Bell, agent: str, session: str | None, deadline: str
) -> None:
    code, payload = announce(world, agent=agent, session=session, deadline=deadline)

    assert (code, payload["error"]["code"]) == (2, "usage")


def test_announce_refuses_an_agent_that_is_not_configured(world: Bell) -> None:
    code, payload = announce(world, agent="dem")

    assert (code, payload["error"]["code"], payload["error"]["candidates"]) == (
        3,
        "target_not_found",
        ["demo"],
    )


def test_a_malformed_attempt_id_is_refused(world: Bell) -> None:
    code, payload = announce(world, attempt="a/1")

    assert (code, payload["error"]["code"]) == (2, "usage")


def test_an_unknown_attempt_is_exit_3(world: Bell) -> None:
    code, payload = complete(world, attempt="nope")

    assert (code, payload["error"]["code"]) == (3, "attempt_unknown")


@pytest.mark.parametrize(
    ("agent", "harness", "variable"),
    [
        pytest.param("demo", "claude", "CLAUDE_CODE_SESSION_ID", id="claude"),
        pytest.param("pip", "pi", "PI_SESSION_ID", id="pi"),
    ],
)
def test_whoami_names_an_announced_session_before_it_is_ready(
    world: Bell, monkeypatch: pytest.MonkeyPatch, agent: str, harness: str, variable: str
) -> None:
    announce(world, agent=agent)
    world.route(reachable=False)
    opened(world, harness=harness)
    monkeypatch.setenv(variable, NEW)

    _, payload = world.run("whoami")

    assert payload["session"]["agent"] == agent
    with closing(connect(database(world))) as conn:
        assert get_binding(conn, agent) is None


def test_whoami_stops_naming_an_expired_start(world: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    announce(world)
    opened(world)
    pass_deadline(world)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", NEW)

    assert world.run("whoami")[1]["session"]["agent"] is None


def test_complete_binds_the_exact_session(world: Bell) -> None:
    announce(world)
    opened(world)

    code, payload = complete(world)

    assert code == 0
    check_golden("start-complete", payload)
    with closing(connect(database(world))) as conn:
        binding = get_binding(conn, "demo")
    assert binding is not None
    assert (binding.state, binding.session_id, binding.pid, binding.cause) == (
        "live",
        NEW,
        4242,
        "start a1",
    )


def test_complete_waits_for_hooklinesinker_to_list_the_session(world: Bell) -> None:
    announce(world)

    code, payload = complete(world)

    assert code == 1
    check_golden("start-not-ready", payload)


def test_complete_waits_for_the_route_to_answer(world: Bell) -> None:
    announce(world)
    opened(world)
    world.route(reachable=False)

    refused = complete(world)[1]
    world.route(reachable=True)

    assert refused["error"]["code"] == "start_not_ready"
    assert complete(world)[1]["attempt"]["state"] == "live"


def test_complete_refuses_a_session_that_was_not_announced(world: Bell) -> None:
    announce(world)
    world.sessions(world.record("claude", NEW, "new"), world.record("claude", ALPHA, "alpha"))

    code, payload = complete(world, session=ALPHA)

    assert (code, payload["error"]["code"]) == (1, "attempt_mismatch")


def test_complete_refuses_a_session_of_another_harness(world: Bell) -> None:
    announce(world)
    opened(world, harness="pi")

    assert complete(world)[1]["error"]["code"] == "attempt_mismatch"


def test_complete_refuses_when_an_incumbent_answers_again(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    world.run("bind", "demo")
    world.route(reachable=False)
    announce(world)
    own = {"pid": 4343, "startedAt": "2026-11-13T09:00:00Z"}
    world.sessions(
        world.record("claude", NEW, "new", process=own), world.record("claude", ALPHA, "alpha")
    )
    world.route(reachable=True)

    code, payload = complete(world)

    assert (code, payload["error"]["code"], payload["session_id"]) == (1, "already_running", ALPHA)


def test_a_repeated_complete_never_rebinds(world: Bell) -> None:
    announce(world)
    opened(world)
    complete(world)
    with closing(connect(database(world))) as conn:
        conn.execute("UPDATE bindings SET session_id = 'later', pid = NULL")

    code, payload = complete(world)

    assert (code, payload["attempt"]["state"]) == (0, "live")
    with closing(connect(database(world))) as conn:
        binding = get_binding(conn, "demo")
    assert binding is not None and binding.session_id == "later"


def test_an_expired_attempt_cannot_complete_over_its_replacement(world: Bell) -> None:
    announce(world)
    pass_deadline(world)
    announce(world, attempt="a2", session=NEXT)
    opened(world)

    code, payload = complete(world)

    assert (code, payload["error"]["code"], payload["attempt"]["state"]) == (
        1,
        "attempt_expired",
        "failed",
    )
    assert status(world, attempt="a2")["state"] == "starting"


def test_a_failed_attempt_cannot_complete(world: Bell) -> None:
    announce(world)
    fail(world)
    opened(world)

    assert complete(world)[1]["error"]["code"] == "attempt_settled"


def test_fail_records_the_reason(world: Bell) -> None:
    announce(world)

    code, payload = fail(world, "the wrapper crashed")

    assert code == 0
    check_golden("start-fail", payload)


def test_a_repeated_fail_is_harmless(world: Bell) -> None:
    announce(world)
    fail(world)
    announce(world, attempt="a2", session=NEXT)

    code, _ = fail(world)

    assert (code, status(world, attempt="a2")["state"]) == (0, "starting")


def test_fail_with_another_reason_keeps_the_first(world: Bell) -> None:
    announce(world)
    fail(world, "first")

    code, payload = fail(world, "second")

    assert (code, payload["error"]["code"], payload["attempt"]["reason"]) == (
        1,
        "attempt_settled",
        "first",
    )


def test_a_late_fail_leaves_a_completed_start_bound(world: Bell) -> None:
    announce(world)
    opened(world)
    complete(world)

    code, payload = fail(world)

    assert (code, payload["error"]["code"]) == (1, "attempt_settled")
    with closing(connect(database(world))) as conn:
        binding = get_binding(conn, "demo")
    assert binding is not None and binding.state == "live"


def test_status_reports_an_expired_attempt_as_failed(world: Bell) -> None:
    announce(world)
    pass_deadline(world)

    found = status(world)

    assert (found["state"], found["reason"]) == (
        "failed",
        "the deadline passed before the start completed",
    )


def test_status_of_a_marker_start_survives_an_unreachable_hooklinesinker(world: Bell) -> None:
    announce(world, agent="gravity", session=None)
    world.hls.fail(1, "down")

    code, payload = world.run("start", "status", "gravity", "--attempt", "a1")

    assert (code, payload["attempt"]["state"]) == (0, "starting")
    assert payload["warnings"][0].startswith("cannot look for the session: ")


def test_bind_is_refused_during_an_attempt(world: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    announce(world)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    code, payload = world.run("bind", "demo")

    assert (code, payload["error"]["code"]) == (1, "binding_conflict")


def test_launch_is_refused_during_an_attempt(world: Bell, fake_tmux: FakeTmux) -> None:
    announce(world)

    code, payload = world.run("launch", "demo", "--prompt", "x")

    assert (code, payload["error"]["code"], payload["attempt"]["attempt_id"]) == (
        1,
        "start_in_progress",
        "a1",
    )
    assert fake_tmux.sessions() == []


def test_launch_works_again_after_an_attempt_failed(world: Bell, fake_tmux: FakeTmux) -> None:
    announce(world)
    fail(world)

    code, _ = world.run("launch", "demo", "--no-wait")

    assert (code, fake_tmux.sessions()) == (0, ["demo"])


def test_a_wake_during_an_attempt_waits_for_it(world: Bell, fake_tmux: FakeTmux) -> None:
    announce(world)

    payload = wake(world)

    assert fake_tmux.sessions() == []
    assert payload["warnings"] == [
        "'demo' is being started by attempt a1; the message waits for it and fails with it"
    ]
    assert (payload["message"]["state"], payload["message"]["target"]["agent"]) == (
        "pending",
        "demo",
    )


@pytest.mark.parametrize("flags", [(), ("--read-only",)], ids=["stored", "snapshot"])
def test_agents_count_a_wake_that_waits_for_an_attempt(world: Bell, flags: tuple[str, ...]) -> None:
    announce(world)
    wake(world)

    rows = {row["agent"]: row for row in world.run("agents", *flags)[1]["agents"]}

    assert rows["demo"]["waiting"] == 1


def test_a_wake_is_delivered_once_its_attempt_completes(world: Bell) -> None:
    announce(world)
    message = wake(world)["message"]
    opened(world)
    complete(world)
    route = FakeRoute()

    drain(world, route, make_session(NEW))

    assert [(session, text.split("] ")[1]) for session, text, _ in route.pushes] == [(NEW, "hello")]
    assert world.run("status", message["id"])[1]["messages"][0]["state"] == "sent"


def test_a_waiting_wake_is_logged_under_its_agent(world: Bell) -> None:
    announce(world)
    message = wake(world)["message"]

    events = world.run("log", message["id"])[1]["events"]

    assert [(event["event"], event["target"]["agent"]) for event in events] == [("message", "demo")]


def test_a_wake_keeps_its_public_target_after_the_hand_over(world: Bell) -> None:
    announce(world)
    before = wake(world, "hello", "--key", "k")["message"]
    opened(world)
    complete(world)

    replayed = wake(world, "hello", "--key", "k")
    target = replayed["message"]["target"]

    assert (replayed["message"]["id"], replayed["warnings"]) == (before["id"], [])
    assert (target["kind"], target["agent"], target["session_id"]) == ("agent", "demo", NEW)


def test_a_wake_does_not_follow_the_name_to_a_session_bound_before_the_first_delivery(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    announce(world)
    wake(world)
    opened(world)
    complete(world)
    world.sessions(world.record("claude", ALPHA, "alpha"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    world.run("bind", "demo")
    with closing(connect(database(world))) as conn:
        binding = get_binding(conn, "demo")
    route = FakeRoute()

    drain(world, route, make_session(ALPHA))

    assert binding is not None and binding.session_id == ALPHA
    assert route.pushes == []


def test_a_session_named_like_a_waiting_wake_gets_nothing(world: Bell) -> None:
    announce(world)
    wake(world)
    route = FakeRoute()

    drain(world, route, make_session("demo/a1", title="demo/a1"))

    assert route.pushes == []


def with_unreachable_incumbent(world: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    world.run("bind", "demo")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    world.route(reachable=False)
    announce(world)


@pytest.mark.parametrize("answers_again", [False, True], ids=["unreachable", "reachable-again"])
def test_a_wake_waits_for_the_attempt_while_the_earlier_session_is_listed(
    world: Bell, monkeypatch: pytest.MonkeyPatch, answers_again: bool
) -> None:
    with_unreachable_incumbent(world, monkeypatch)
    world.route(reachable=answers_again)

    message = wake(world)["message"]
    fail(world, "crashed")

    found = world.run("status", message["id"])[1]["messages"][0]
    assert (found["state"], found["detail"], found["target"]["title"]) == (
        "failed",
        "start failed: attempt a1: crashed",
        None,
    )


def test_a_wake_sent_as_its_attempt_expires_fails_with_it(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_unreachable_incumbent(world, monkeypatch)
    look = Context.open_attempt

    def look_then_expire(ctx: Context, agent: str) -> Attempt | None:
        found = look(ctx, agent)
        pass_deadline(world)
        return found

    monkeypatch.setattr(Context, "open_attempt", look_then_expire)
    message = wake(world)["message"]

    assert world.run("status", message["id"])[1]["messages"][0]["state"] == "failed"


def test_launch_is_refused_while_the_earlier_session_is_listed(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_unreachable_incumbent(world, monkeypatch)

    assert world.run("launch", "demo")[1]["error"]["code"] == "start_in_progress"


def test_complete_binds_at_once_when_the_earlier_session_has_just_ended(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_unreachable_incumbent(world, monkeypatch)
    opened(world)
    world.route(reachable=True)

    assert complete(world)[1]["attempt"]["state"] == "live"


def test_complete_starts_the_drainer_for_a_waiting_wake(
    world: Bell, drainer_starts: list[str]
) -> None:
    announce(world)
    wake(world)
    opened(world)
    before = len(drainer_starts)

    complete(world)

    assert len(drainer_starts) == before + 2


def test_a_wake_fails_with_its_attempt(world: Bell) -> None:
    announce(world)
    message = wake(world)["message"]

    fail(world, "crashed")

    found = world.run("status", message["id"])[1]["messages"][0]
    assert (found["state"], found["detail"]) == ("failed", "start failed: attempt a1: crashed")


def test_a_wake_never_reaches_the_start_that_replaces_its_own(world: Bell) -> None:
    announce(world)
    message = wake(world)["message"]
    pass_deadline(world)
    announce(world, attempt="a2")
    opened(world)
    complete(world, attempt="a2")
    route = FakeRoute()

    drain(world, route, make_session(NEW))

    assert route.pushes == []
    assert world.run("status", message["id"])[1]["messages"][0]["detail"] == (
        "start failed: attempt a1: the deadline passed before the start completed"
    )


def test_the_drainer_fails_a_wake_at_the_deadline(world: Bell) -> None:
    announce(world)
    message = wake(world)["message"]
    pass_deadline(world)

    drain(world, FakeRoute())

    with closing(connect(database(world))) as conn:
        assert get_message(conn, message["id"]).state == "failed"


def test_a_replayed_key_of_a_failed_wake_is_launch_failed(world: Bell) -> None:
    announce(world)
    wake(world, "hello", "--key", "k")
    fail(world)

    payload = wake(world, "hello", "--key", "k")

    assert payload["error"]["code"] == "launch_failed"


def test_a_plain_send_during_an_attempt_waits_for_the_agent(world: Bell) -> None:
    announce(world)
    sent = world.run("send", "demo", "hello", "--from", "tester")[1]["message"]
    fail(world)

    assert world.run("status", sent["id"])[1]["messages"][0]["state"] == "pending"


def drain(world: Bell, route: FakeRoute, *sessions: Session) -> None:
    with closing(connect(database(world))) as conn:
        tick(
            Deps(
                conn,
                lambda: list(sessions),
                lambda session, binding: route,
                lambda session, binding: None,
                lambda: None,
                lambda: datetime.now(UTC),
                lambda seconds: None,
            ),
            State(),
        )


@contextlib.contextmanager
def codex_start(
    world: Bell, monkeypatch: pytest.MonkeyPatch, **settings: object
) -> Iterator[tuple[str, FakeAppServer]]:
    monkeypatch.delenv("BELLHOP_FAKE_ROUTES", raising=False)
    marker = announce(world, agent="coder", session=None)[1]["attempt"]["marker"]
    with closing(connect(database(world))) as conn:
        attempt = get_attempt(conn, "coder", "a1")
    assert attempt is not None and attempt.app_server_socket is not None
    with app_server(Path(attempt.app_server_socket), **settings) as server:
        opened(world, harness="codex")
        yield marker, server


def test_a_codex_start_is_found_by_its_marker(world: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    with codex_start(world, monkeypatch, loaded=[NEW, "sub"], parents={"sub": NEW}) as start:
        marker, server = start
        before = status(world, "coder")["session_id"]
        server.previews.update({NEW: f"{marker} work", "sub": f"{marker} work"})

        assert (before, status(world, "coder")["session_id"]) == (None, NEW)


def test_whoami_names_a_codex_start_before_its_first_text(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_THREAD_ID", NEW)
    with codex_start(world, monkeypatch, loaded=[NEW], ephemeral={NEW: False}):
        assert world.run("whoami")[1]["session"]["agent"] == "coder"


def test_a_codex_start_does_not_complete_without_its_marker(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    with codex_start(world, monkeypatch, loaded=[NEW], ephemeral={NEW: False}):
        assert complete(world, "coder")[1]["error"]["code"] == "start_not_ready"


def test_a_completed_codex_start_keeps_its_own_server(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    with codex_start(world, monkeypatch, loaded=[NEW]) as (marker, server):
        server.previews[NEW] = f"{marker} work"

        assert complete(world, "coder")[0] == 0
        with closing(connect(database(world))) as conn:
            binding = get_binding(conn, "coder")
        assert binding is not None
        assert (binding.app_server_socket, binding.app_server_pid) == (str(server.path), 4242)


def test_two_codex_threads_with_the_marker_are_ambiguous(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    with codex_start(world, monkeypatch, loaded=[NEW, "fork"]) as (marker, server):
        server.previews.update({NEW: f"{marker} work", "fork": f"{marker} work"})

        code, payload = complete(world, "coder")

        assert (code, payload["error"]["code"]) == (1, "start_ambiguous")
        assert status(world, "coder")["session_id"] is None


def test_a_codex_marker_in_another_thread_is_a_mismatch(
    world: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    with codex_start(world, monkeypatch, loaded=[NEW, "other"]) as (marker, server):
        server.previews["other"] = f"{marker} work"

        assert complete(world, "coder")[1]["error"]["code"] == "attempt_mismatch"


def antigravity_start(world: Bell, transcript: Path, **changes: object) -> str:
    marker: str = announce(world, agent="gravity", session=None)[1]["attempt"]["marker"]
    fresh = (datetime.now(UTC) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = world.record(
        "antigravity",
        ANTIGRAVITY_SESSION,
        "gravity",
        **{"process": {"pid": 4242, "startedAt": fresh}, **changes},
    )
    session = record["session"]
    assert isinstance(session, dict)
    session |= {"transcriptPath": str(transcript), "cwd": str(world.tmp)}
    world.sessions(record)
    return marker


def test_an_antigravity_start_is_found_by_its_first_text(
    world: Bell, native_transcript: Path
) -> None:
    marker = antigravity_start(world, native_transcript)
    append_native_input(native_transcript, f"{marker} work")

    assert status(world, "gravity")["session_id"] == ANTIGRAVITY_SESSION


def test_an_antigravity_marker_in_a_later_text_is_no_evidence(
    world: Bell, native_transcript: Path
) -> None:
    marker = antigravity_start(world, native_transcript)
    append_native_input(native_transcript, "something else")
    append_native_input(native_transcript, f"{marker} work")

    assert status(world, "gravity")["session_id"] is None


def test_an_antigravity_session_from_before_the_attempt_is_ignored(
    world: Bell, native_transcript: Path
) -> None:
    old = {"pid": 4242, "startedAt": STARTED.strftime("%Y-%m-%dT%H:%M:%SZ")}
    marker = antigravity_start(world, native_transcript, process=old)
    append_native_input(native_transcript, f"{marker} work")

    assert status(world, "gravity")["session_id"] is None


def test_an_antigravity_session_in_another_folder_is_ignored(
    world: Bell, native_transcript: Path
) -> None:
    marker = antigravity_start(world, native_transcript)
    append_native_input(native_transcript, f"{marker} work")
    listed = json.loads((world.tmp / "fake-hls" / "sessions.json").read_text())["sessions"]
    listed[0]["session"]["cwd"] = "/elsewhere"
    world.sessions(*listed)

    assert status(world, "gravity")["session_id"] is None
