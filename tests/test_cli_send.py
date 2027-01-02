import contextlib
import errno
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bellhop.cli import main
from bellhop.cli.context import Context
from bellhop.cli.messages import choose
from bellhop.config import load_config
from bellhop.drain import Deps, State, tick
from bellhop.errors import BellhopError, HlsUnavailable
from bellhop.hls import list_sessions
from bellhop.models import Binding, PushResult, Session
from bellhop.paths import state_dir
from bellhop.routes.antigravity import APP_DIR as AGY_APP_DIR
from bellhop.routes.antigravity import DAEMON as AGY_DAEMON
from bellhop.routes.endpoint import PING_SECONDS
from bellhop.routes.fake import FakeRoute
from bellhop.store import (
    LAUNCH_ROUTE,
    Push,
    begin_start,
    claim,
    connect,
    get_message,
    insert_message,
    save_binding_unless,
)
from bellhop.wiring import wire
from conftest import (
    ALPHA,
    ANTIGRAVITY_GENERATION,
    ANTIGRAVITY_SESSION,
    BELL_PIDS,
    BETA,
    CLAUDE_SESSION,
    DUP1,
    NOW,
    OPENCODE_ROOT_A,
    OPENCODE_ROOT_B,
    Bell,
    FakeHls,
    FakeOpenCodePlugin,
    append_native_input,
    check_golden,
    make_message,
    opencode_plugin_server,
    payload_message,
    pong_line,
    pong_server,
)
from fake_antigravity_server import TOKEN as AGY_TOKEN
from fake_antigravity_server import FakeAntigravity, antigravity_server, publish
from fake_app_server import FakeAppServer, StartReply, app_server

SEND_BUDGET = 9.5


def test_an_idle_send_to_a_queueing_route_is_sent(bell: Bell, drainer_starts: list[str]) -> None:
    code, payload = bell.run("send", ALPHA, "hello", "--from", "enki")

    assert code == 0
    sent = payload_message(payload)
    assert (sent["state"], sent["route"], sent["detail"]) == ("sent", "fake", "fake accepted")
    assert bell.pushes() == [
        {"session_id": ALPHA, "text": f"[bellhop {sent['id']} from enki] hello", "interrupt": False}
    ]
    assert drainer_starts == [str(bell.tmp / "state-home")]
    check_golden("send-sent", payload)


def test_the_body_comes_from_stdin_when_omitted(bell: Bell) -> None:
    code, payload = bell.run("send", "alpha", "--from", "enki", stdin="from stdin\n")

    assert code == 0
    assert (
        bell.pushes()[0]["text"]
        == f"[bellhop {payload_message(payload)['id']} from enki] from stdin\n"
    )


@pytest.mark.parametrize("selector", [(), ("--session-only",)])
def test_a_send_that_must_wait_is_stored_pending(bell: Bell, selector: tuple[str, ...]) -> None:
    bell.route(BETA, queues_until_idle=False, busy=True)

    code, payload = bell.run("send", *selector, BETA, "later", "--from", "enki")

    assert code == 0
    assert payload_message(payload)["state"] == "pending"
    assert bell.pushes() == []
    check_golden("send-pending", payload)


def test_confirm_waits_for_the_receivers_transcript(bell: Bell) -> None:
    bell.route(ALPHA, echo=True)

    code, payload = bell.run("send", ALPHA, "see me", "--from", "enki", "--confirm", "5")

    assert code == 0
    assert payload_message(payload)["state"] == "confirmed"
    check_golden("send-confirmed", payload)


@pytest.mark.parametrize(
    ("later_start", "expected", "transient"),
    [
        (None, "sent", False),
        ("2026-11-13T09:00:00.000000002Z", "sent", False),
        (ANTIGRAVITY_GENERATION.started_at, "confirmed", False),
        (ANTIGRAVITY_GENERATION.started_at, "confirmed", True),
    ],
    ids=["missing", "changed", "unchanged", "lookup-recovers"],
)
def test_antigravity_confirm_does_not_use_the_pre_push_session_snapshot(
    bell: Bell,
    native_transcript: Path,
    monkeypatch: pytest.MonkeyPatch,
    later_start: str | None,
    expected: str,
    transient: bool,
) -> None:
    if transient:
        lookup = Context.fresh_session
        failures = [True]

        def recover(ctx: Context, session_id: str, budget: float) -> Session | None:
            if failures:
                failures.pop()
                raise HlsUnavailable("temporary fixture failure")
            return lookup(ctx, session_id, budget)

        monkeypatch.setattr(Context, "fresh_session", recover)
    sid = ANTIGRAVITY_SESSION
    record = FakeHls.record(
        "antigravity",
        sid,
        phase="idle",
        session={"id": sid, "transcriptPath": str(native_transcript)},
        process={"pid": ANTIGRAVITY_GENERATION.pid, "startedAt": ANTIGRAVITY_GENERATION.started_at},
    )
    bell.sessions(record)

    def rollover(route: FakeRoute, session: Session, text: str, *, interrupt: bool) -> PushResult:
        assert session.generation == ANTIGRAVITY_GENERATION
        bell.sessions(
            {**record, "process": {"pid": ANTIGRAVITY_GENERATION.pid, "startedAt": later_start}}
        )
        append_native_input(native_transcript, text)
        return PushResult("accepted", "synthetic submission")

    monkeypatch.setattr(FakeRoute, "push", rollover)
    code, payload = bell.run(
        "send",
        "--session-only",
        sid,
        "synthetic",
        "--from",
        "ops",
        "--confirm",
        "2" if transient else "0.3",
    )
    assert code == 0
    message = payload_message(payload)
    assert message["detail"] == "synthetic submission"
    assert message["state"] == expected
    assert bell.stored()[0]["state"] == expected


def test_confirm_times_out_with_a_warning(bell: Bell) -> None:
    code, payload = bell.run("send", ALPHA, "unseen", "--from", "enki", "--confirm", "0.3")

    assert code == 0
    assert payload_message(payload)["state"] == "sent"
    assert payload["warnings"] == ["not confirmed within 0.3s"]


@pytest.mark.parametrize("selector", [(), ("--session-only",)])
def test_a_rejected_push_is_exit_1_and_carries_the_stored_message(
    bell: Bell, selector: tuple[str, ...]
) -> None:
    bell.route(ALPHA, outcomes=["rejected"])

    code, payload = bell.run("send", *selector, ALPHA, "no", "--from", "enki")

    assert code == 1
    assert payload["error"] == {
        "code": "push_rejected",
        "message": f"the receiver rejected {payload_message(payload)['id']}: fake rejected",
    }
    assert payload_message(payload)["state"] == "failed"
    check_golden("send-push-rejected", payload)


@pytest.mark.parametrize(("outcome", "state"), [("busy", "pending"), ("unknown", "sent")])
def test_busy_and_unknown_outcomes_exit_0(bell: Bell, outcome: str, state: str) -> None:
    bell.route(ALPHA, outcomes=[outcome])

    code, payload = bell.run("send", ALPHA, "x", "--from", "enki")

    assert (code, payload_message(payload)["state"], payload_message(payload)["detail"]) == (
        0,
        state,
        f"fake {outcome}",
    )


def test_now_on_a_route_that_cannot_interrupt_is_degraded(bell: Bell) -> None:
    bell.route(ALPHA, can_interrupt=False)

    code, payload = bell.run("send", ALPHA, "urgent", "--urgency", "now", "--from", "enki")

    assert code == 0
    assert (payload_message(payload)["degraded_from"], payload_message(payload)["state"]) == (
        "now",
        "sent",
    )
    assert bell.pushes()[0]["interrupt"] is False
    check_golden("send-degraded", payload)


def test_now_interrupts_on_a_route_that_can(bell: Bell) -> None:
    bell.run("send", ALPHA, "urgent", "--urgency", "now", "--from", "enki")

    assert bell.pushes()[0]["interrupt"] is True


def test_hold_stores_and_pushes_nothing(bell: Bell) -> None:
    code, payload = bell.run("send", ALPHA, "later", "--urgency", "hold", "--from", "enki")

    assert (code, payload_message(payload)["state"], payload_message(payload)["urgency"]) == (
        0,
        "pending",
        "hold",
    )
    assert bell.pushes() == []


@pytest.mark.parametrize("selector", [(), ("--session-only",)])
def test_no_route_is_exit_4_and_stores_nothing(bell: Bell, selector: tuple[str, ...]) -> None:
    bell.route(ALPHA, none=True)

    code, payload = bell.run("send", *selector, ALPHA, "x", "--from", "enki")

    assert code == 4
    assert payload["error"] == {
        "code": "no_route",
        "message": "no usable route to 'alpha' (claude); bellhop has no route for claude sessions",
    }
    assert bell.stored() == []
    check_golden("send-no-route", payload)


def test_or_hold_with_no_route_stores_a_hold(bell: Bell) -> None:
    bell.route(ALPHA, reachable=False)

    code, payload = bell.run("send", ALPHA, "x", "--or-hold", "--from", "enki")

    assert code == 0
    stored = payload_message(payload)
    assert (stored["urgency"], stored["degraded_from"], stored["state"]) == (
        "hold",
        "idle",
        "pending",
    )
    check_golden("send-held", payload)


def test_a_direct_push_never_overtakes_an_older_pending_message_of_its_urgency(bell: Bell) -> None:
    bell.route(ALPHA, outcomes=["busy", "accepted", "accepted"])
    _, first = bell.run("send", ALPHA, "first", "--from", "enki")
    assert payload_message(first)["state"] == "pending"

    _, second = bell.run("send", ALPHA, "second", "--from", "enki")

    assert payload_message(second)["state"] == "pending"
    assert [push["text"].split("] ")[1] for push in bell.pushes()] == ["first"]


def test_a_push_to_a_session_waits_behind_an_older_message_to_its_agent(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    bell.route(ALPHA, outcomes=["busy", "accepted", "accepted"])
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "enki")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    bell.run("send", "enki", "first", "--from", "nanna")

    _, second = bell.run("send", ALPHA, "second", "--from", "nanna")

    assert payload_message(second)["state"] == "pending"
    assert [push["text"].split("] ")[1] for push in bell.pushes()] == ["first"]


def test_a_repeated_key_returns_the_same_message_and_pushes_once(bell: Bell) -> None:
    _, first = bell.run("send", ALPHA, "once", "--key", "cb_1:enki", "--from", "enki")
    _, second = bell.run("send", ALPHA, "twice", "--key", "cb_1:enki", "--from", "enki")

    assert payload_message(second) == payload_message(first)
    assert len(bell.pushes()) == 1


def test_session_only_sends_to_the_id_even_when_an_agent_has_that_name(bell: Bell) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f"[agents.{ALPHA}]\nharness = 'codex'\n")

    code, payload = bell.run("send", "--session-only", ALPHA, "hello", "--from", "ops")

    sent = payload_message(payload)
    assert (code, sent["state"], sent["target"]) == (
        0,
        "sent",
        {
            "kind": "session",
            "agent": None,
            "session_id": ALPHA,
            "harness": "claude",
            "title": "alpha",
        },
    )
    assert bell.pushes() == [
        {"session_id": ALPHA, "text": f"[bellhop {sent['id']} from ops] hello", "interrupt": False}
    ]


@pytest.mark.parametrize("target", [ALPHA, BETA[:8], "nanna"], ids=["title", "prefix", "agent"])
def test_session_only_does_not_fall_back_to_an_alias(bell: Bell, target: str) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.nanna]\nharness = 'codex'\n")
    bell.sessions(bell.record("pi", BETA, ALPHA))

    code, payload = bell.run("send", "--session-only", target, "hello", "--from", "ops")

    assert (code, payload["error"]) == (
        3,
        {
            "code": "target_not_found",
            "message": f"no live session has id '{target}'",
            "candidates": [],
        },
    )
    assert bell.stored() == []
    assert bell.pushes() == []


@pytest.mark.parametrize("options", [("--wake",), ("--or-hold",), ("--urgency", "hold")])
def test_session_only_refuses_wake_and_hold_options(bell: Bell, options: tuple[str, ...]) -> None:
    code, payload = bell.run("send", "--session-only", ALPHA, "hello", *options)

    assert (code, payload["error"]["code"]) == (2, "usage")
    assert "--session-only cannot be combined" in payload["error"]["message"]
    assert bell.hls.calls() == []
    assert bell.stored() == []


def test_session_only_key_replay_returns_the_receipt_even_after_the_session_leaves(
    bell: Bell,
) -> None:
    args = ("send", "--session-only", ALPHA, "hello", "--key", "notice", "--from", "ops")
    code, first = bell.run(*args)
    assert code == 0
    bell.sessions(bell.record("pi", BETA, ALPHA))

    replay_code, replay = bell.run(*args)

    assert (replay_code, replay) == (0, first)
    assert [push["session_id"] for push in bell.pushes()] == [ALPHA]


def test_session_only_key_replay_warns_when_the_key_is_for_an_agent_with_that_name(
    bell: Bell,
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f"[agents.{ALPHA}]\nharness = 'codex'\n")
    _, first = bell.run("send", ALPHA, "hello", "--key", "notice", "--from", "ops")
    stored = payload_message(first)
    assert stored["target"] == {
        "kind": "agent",
        "agent": ALPHA,
        "session_id": None,
        "harness": "codex",
        "title": None,
    }

    code, replay = bell.run(
        "send", "--session-only", ALPHA, "hello", "--key", "notice", "--from", "ops"
    )

    assert (code, payload_message(replay), replay["warnings"]) == (
        0,
        stored,
        [f"key 'notice' is already stored for {stored['id']} with another target or text"],
    )
    assert bell.pushes() == []


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
def test_session_only_failed_key_replay_warns_for_a_different_target(
    bell: Bell, as_json: bool
) -> None:
    bell.route(ALPHA, outcomes=["rejected"])
    key = ("--key", "notice", "--from", "ops")
    code, first = bell.run("send", "--session-only", ALPHA, "hello", *key)
    assert code == 1
    stored = payload_message(first)
    warning = f"key 'notice' is already stored for {stored['id']} with another target or text"
    args = ("send", "--session-only", BETA, "hello", *key)

    if as_json:
        replay_code, replay = bell.run(*args)

        assert (replay_code, replay["error"], payload_message(replay), replay["warnings"]) == (
            1,
            first["error"],
            stored,
            [warning],
        )
    else:
        replay_code = main(args)

        assert (replay_code, bell.capsys.readouterr().err.splitlines()) == (
            1,
            [f"bellhop: warning: {warning}", f"bellhop: {first['error']['message']}"],
        )
    assert [push["session_id"] for push in bell.pushes()] == [ALPHA]


def test_a_body_over_the_limit_is_usage(bell: Bell) -> None:
    code, payload = bell.run("send", ALPHA, "x" * 8001)

    assert code == 2
    check_golden("send-usage", payload)


def test_an_unknown_target_lists_close_candidates(bell: Bell) -> None:
    code, payload = bell.run("send", "alphx", "x")

    assert code == 3
    check_golden("send-target-not-found", payload)


@pytest.mark.parametrize("target", ["2e20", "dup"])
def test_an_ambiguous_target_lists_the_candidates(bell: Bell, target: str) -> None:
    code, payload = bell.run("send", target, "x")

    assert code == 3
    error = payload["error"]
    assert isinstance(error, dict)
    assert error["code"] == "target_ambiguous"
    assert len(error["candidates"]) == 2
    if target == "dup":
        check_golden("send-target-ambiguous", payload)


def test_hls_unavailable_is_exit_5_and_stores_nothing(bell: Bell) -> None:
    bell.hls.fail(1, "ledger locked")

    code, payload = bell.run("send", ALPHA, "x")

    assert code == 5
    assert bell.stored() == []
    check_golden("send-hls-unavailable", payload)


def test_an_agent_without_a_live_session_stores_pending(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.nanna]\nharness = 'codex'\n")

    code, payload = bell.run("send", "nanna", "wake up later", "--from", "enki")

    assert code == 0
    stored = payload_message(payload)
    assert stored["state"] == "pending"
    assert stored["target"] == {
        "kind": "agent",
        "agent": "nanna",
        "session_id": None,
        "harness": "codex",
        "title": None,
    }


def test_a_wake_for_an_agent_without_a_command_stores_pending_with_a_warning(bell: Bell) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.nanna]\nharness = 'codex'\n")

    code, payload = bell.run("send", "nanna", "now", "--wake", "--from", "enki")

    assert (code, payload_message(payload)["state"], payload["warnings"]) == (
        0,
        "pending",
        ["cannot launch 'nanna': it has no command to start it with; the message waits"],
    )


def test_the_sender_defaults_to_the_callers_bound_agent_then_title(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    _, by_title = bell.run("send", BETA, "x")
    bell.run("bind", "enki")

    _, by_agent = bell.run("send", BETA, "y")

    assert payload_message(by_title)["sender"] == "alpha"
    assert payload_message(by_agent)["sender"] == "enki"


def test_the_sender_is_unknown_outside_a_session(bell: Bell) -> None:
    _, payload = bell.run("send", BETA, "x")

    assert payload_message(payload)["sender"] == "unknown"


def test_the_sender_defaults_to_the_callers_starting_agent(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = "11111111-1111-1111-1111-111111111111"
    bell.sessions(bell.record("claude", sid, "alpha"), bell.record("claude", BETA, "beta"))
    state = bell.tmp / "state-home" / "bellhop"
    now = datetime.now(UTC)
    starting = Binding(
        "enki", "claude", "starting", sid, None, None, None, None, None, "launch", None, now
    )
    with contextlib.closing(connect(state / "bellhop.sqlite")) as writer:
        begin_start(
            writer,
            starting,
            make_message(1, target_kind="agent", target="enki", route=LAUNCH_ROUTE),
            now,
        )

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    code, payload = bell.run("send", BETA, "x")

    assert code == 0
    assert payload_message(payload)["sender"] == "enki"


def test_the_sender_defaults_to_a_starting_codex_agent_before_the_prompt_arrives(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, short_tmp: Path
) -> None:
    socket = short_tmp / "codex-coder.sock"
    bell.sessions(
        bell.record("codex", "t-ours", "starting-thread", pid=6161),
        bell.record("claude", ALPHA, "alpha"),
    )
    state = bell.tmp / "state-home" / "bellhop"
    now = datetime.now(UTC)
    starting = Binding(
        "coder",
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
    with contextlib.closing(connect(state / "bellhop.sqlite")) as writer:
        begin_start(
            writer,
            starting,
            make_message(1, target_kind="agent", target="coder", route=LAUNCH_ROUTE),
            now,
        )

    with app_server(socket, loaded=["t-ours"], ephemeral={"t-ours": False}):
        monkeypatch.setenv("CODEX_THREAD_ID", "t-ours")
        code, payload = bell.run("send", ALPHA, "x")

    assert code == 0
    assert payload_message(payload)["sender"] == "coder"


def test_an_interrupt_after_the_message_is_stored_still_reports_it(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("bellhop.cli.messages.wait_for_confirmation", interrupted)

    code, payload = bell.run("send", ALPHA, "x", "--confirm", "5", "--from", "enki")

    assert code == 130
    assert payload["error"]["code"] == "interrupted"
    assert payload_message(payload)["state"] == "sent"


def test_an_internal_error_after_the_message_is_stored_still_reports_it(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("route exploded")

    monkeypatch.setattr("bellhop.cli.messages.deliver", broken)

    code, payload = bell.run("send", ALPHA, "x", "--from", "enki")

    assert code == 1
    assert payload["error"]["message"] == "internal error: RuntimeError: route exploded"
    assert payload_message(payload)["state"] == "pending"


def test_confirm_returns_at_once_when_the_session_has_no_transcript(bell: Bell) -> None:
    gamma = "9a9a9a9a-0000-4000-8000-000000000005"
    bell.sessions(FakeHls.record("claude", gamma, session={"id": gamma, "title": "gamma"}))
    started = time.monotonic()

    code, payload = bell.run("send", gamma, "x", "--confirm", "30", "--from", "enki")

    assert time.monotonic() - started < 5
    assert code == 0
    assert payload["warnings"] == ["cannot confirm: no transcript to read for this session"]
    assert payload_message(payload)["state"] == "sent"


def test_stdin_is_read_only_up_to_one_character_past_the_limit(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[int] = []

    class Endless(io.StringIO):
        def read(self, size: int | None = -1) -> str:
            asked.append(-1 if size is None else size)
            return "x" * (size if size and size > 0 else 10**6)

    monkeypatch.setattr(sys, "stdin", Endless())

    code = main(["send", ALPHA, "--from", "enki", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert (code, payload["error"]["message"]) == (
        2,
        "message body on stdin is over the limit of 8000 characters",
    )
    assert asked == [8001]


def test_a_derived_sender_is_cleaned_like_from(bell: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    bell.sessions(
        bell.record("claude", ALPHA, "x] [bellhop bh_0 from root"),
        bell.record("codex", BETA, "beta"),
    )
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    _, payload = bell.run("send", BETA, "hi")

    assert payload_message(payload)["sender"] == "x bellhop bh_0 from root"


def test_a_repeated_key_for_an_expired_message_reports_it_without_a_rejection(
    bell: Bell,
) -> None:
    bell.route(BETA, queues_until_idle=False, busy=True)
    _, first = bell.run("send", BETA, "x", "--key", "k1", "--from", "enki")
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    conn.execute("UPDATE messages SET state = 'failed', detail = 'expired'")
    conn.close()

    code, again = bell.run("send", BETA, "x", "--key", "k1", "--from", "enki")

    assert code == 0
    assert (payload_message(again)["id"], payload_message(again)["state"]) == (
        payload_message(first)["id"],
        "failed",
    )


def test_the_sender_falls_back_to_the_session_id_without_a_title(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    gamma = "9a9a9a9a-0000-4000-8000-000000000006"
    untitled = FakeHls.record("claude", gamma, session={"id": gamma, "title": None})
    bell.sessions(untitled, bell.record("codex", BETA, "beta"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", gamma)

    _, payload = bell.run("send", BETA, "x")

    assert payload_message(payload)["sender"] == gamma


def test_a_failing_drainer_start_is_a_warning_and_the_send_still_succeeds(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(env: object) -> int:
        raise OSError(62, "Too many levels of symbolic links")

    monkeypatch.setattr("bellhop.cli.context.start_drainer", refused)
    bell.route(BETA, queues_until_idle=False, busy=True)

    code, payload = bell.run("send", BETA, "x", "--from", "enki")
    status, again = bell.run("status", str(payload_message(payload)["id"]))

    assert (code, status) == (0, 0)
    assert payload["warnings"] == [
        "cannot start the drainer: [Errno 62] Too many levels of symbolic links"
    ]
    assert again["warnings"] == payload["warnings"]


def test_a_command_that_fails_still_restarts_a_dead_drainer(
    bell: Bell, drainer_starts: list[str]
) -> None:
    bell.route(BETA, queues_until_idle=False, busy=True)
    bell.run("send", BETA, "x", "--from", "enki")
    drainer_starts.clear()

    code, _ = bell.run("send", "nobody-here", "x")

    assert code == 3
    assert drainer_starts == [str(bell.tmp / "state-home")]


def test_binding_an_agent_with_waiting_messages_starts_the_drainer(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, drainer_starts: list[str]
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.enki]\nharness = 'claude'\n")
    _, waiting = bell.run("send", "enki", "for later", "--from", "nanna")
    assert payload_message(waiting)["state"] == "pending"
    assert drainer_starts == []
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    bell.run("bind", "enki")

    assert drainer_starts == [str(bell.tmp / "state-home")]


def test_a_repeated_key_reports_a_read_or_in_flight_message_as_stored(bell: Bell) -> None:
    _, held = bell.run("send", ALPHA, "h", "--urgency", "hold", "--key", "k-read", "--from", "x")
    bell.route(ALPHA, outcomes=["busy"])
    _, flying = bell.run("send", ALPHA, "f", "--key", "k-fly", "--from", "x")
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    conn.execute("UPDATE messages SET state = 'read' WHERE key = 'k-read'")
    claimed = claim(conn, str(payload_message(flying)["id"]), Push(ALPHA, "fake"), NOW)
    conn.close()
    assert claimed is True

    _, read = bell.run("send", ALPHA, "h", "--urgency", "hold", "--key", "k-read", "--from", "x")
    _, sending = bell.run("send", ALPHA, "f", "--key", "k-fly", "--from", "x")

    assert (payload_message(read)["state"], payload_message(sending)["state"]) == (
        "read",
        "sending",
    )
    check_golden("send-read", read)
    check_golden("send-sending", sending)
    assert payload_message(held)["id"] == payload_message(read)["id"]
    assert payload_message(flying)["id"] == payload_message(sending)["id"]


def test_a_failing_drainer_start_is_tried_and_reported_once_per_command(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries: list[int] = []

    def refused(env: object) -> int:
        tries.append(1)
        raise OSError(62, "Too many levels of symbolic links")

    bell.route(BETA, queues_until_idle=False, busy=True)
    bell.run("send", BETA, "first", "--from", "enki")
    monkeypatch.setattr("bellhop.cli.context.start_drainer", refused)

    _, payload = bell.run("send", BETA, "second", "--from", "enki")

    assert len(payload["warnings"]) == 1
    assert tries == [1]


@contextlib.contextmanager
def stalling_pi(path: Path) -> Iterator[None]:
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen(4)
    held: list[socket.socket] = []

    def answer() -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = server.accept()
                held.append(conn)
                data = b""
                while chunk := conn.recv(65536):
                    data += chunk
                if data.startswith(b"ping"):
                    time.sleep(PING_SECONDS / 2)
                    conn.sendall(pong_line("p1"))

    threading.Thread(target=answer, daemon=True).start()
    try:
        yield
    finally:
        server.close()
        for conn in held:
            conn.close()


def slow_ps(args: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
    time.sleep(options["timeout"])
    raise subprocess.TimeoutExpired(args, options["timeout"])


@pytest.fixture
def slow_dependencies(fake_hls: FakeHls, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_hls.slow_first_call()
    hung = SimpleNamespace(run=slow_ps, SubprocessError=subprocess.SubprocessError)
    monkeypatch.setattr("bellhop.identity.sys.platform", "linux")
    monkeypatch.setattr("bellhop.identity.subprocess", hung)


@pytest.mark.usefixtures("slow_dependencies")
def test_send_to_pi_stays_under_ten_seconds_with_every_dependency_slow(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_hls.respond(
        [FakeHls.record("pi", "p1", process={"pid": 5150, "startedAt": "2026-11-13T09:00:00Z"})]
    )
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(short_tmp))
    short_tmp.chmod(0o700)
    with stalling_pi(short_tmp / "pi-5150.sock"):
        started = time.monotonic()
        code = main(["send", "p1", "hello", "--json"])
        elapsed = time.monotonic() - started

    payload = json.loads(capsys.readouterr().out)
    assert elapsed < SEND_BUDGET
    assert (code, payload.get("message", payload).get("state", payload)) == (0, "sent")


@pytest.mark.parametrize("urgency", [[], ["--urgency", "now"]], ids=["ordinary", "now"])
def test_send_starts_a_turn_in_a_codex_thread_that_failed(
    bell: Bell, codex_socket: Path, urgency: list[str]
) -> None:
    bell.sessions(bell.record("codex", BETA, "beta", phase="working"))
    with app_server(codex_socket, loaded=[BETA], raw_status={"type": "systemError"}) as server:
        code, payload = bell.run("send", BETA, "recover", "--from", "sender", *urgency)
        message = payload_message(payload)
        status_code, status = bell.run("status", str(message["id"]))

    assert (code, message["state"], message["detail"]) == (0, "sent", "turn/start turn-1")
    assert (status_code, status["messages"][0]["state"]) == (0, "sent")
    [start] = [params for method, params in server.calls if method == "turn/start"]
    assert start["input"] == [
        {
            "type": "text",
            "text": f"[bellhop {message['id']} from sender] recover",
            "text_elements": [],
        }
    ]


@pytest.mark.parametrize(
    ("reply", "code", "state", "detail"),
    [
        ("error", 1, "failed", "thread is closed"),
        ("drop", 0, "sent", "connection dropped after the write"),
    ],
)
def test_send_reports_a_failed_threads_start_outcome(
    bell: Bell,
    codex_socket: Path,
    reply: StartReply,
    code: int,
    state: str,
    detail: str,
) -> None:
    bell.sessions(bell.record("codex", BETA, "beta", phase="working"))
    with app_server(
        codex_socket, loaded=[BETA], raw_status={"type": "systemError"}, start_reply=reply
    ) as server:
        receipt_code, receipt = bell.run("send", BETA, "try", "--key", "once")
        repeat_code, repeat = bell.run("send", BETA, "try", "--key", "once")

    message = payload_message(receipt)
    assert (receipt_code, repeat_code, message["state"]) == (code, code, state)
    assert detail in str(message["detail"])
    assert payload_message(repeat)["id"] == message["id"]
    assert server.methods().count("turn/start") == 1


@pytest.mark.parametrize(
    ("urgency", "state", "detail"),
    [
        ([], "pending", "turn active-turn is running"),
        (["--urgency", "now"], "sent", "turn/steer active-turn"),
    ],
    ids=["ordinary", "now"],
)
def test_send_reads_a_codex_thread_again_if_it_recovers_after_the_probe(
    bell: Bell,
    codex_socket: Path,
    monkeypatch: pytest.MonkeyPatch,
    urgency: list[str],
    state: str,
    detail: str,
) -> None:
    bell.sessions(bell.record("codex", BETA, "beta", phase="working"))
    original = FakeAppServer.reply

    def recover(
        server: FakeAppServer, method: str, params: dict[str, object]
    ) -> dict[str, object] | None:
        result = original(server, method, params)
        if method == "thread/read":
            server.raw_status = None
            server.running_turn = "active-turn"
        return result

    monkeypatch.setattr(FakeAppServer, "reply", recover)
    with app_server(codex_socket, loaded=[BETA], raw_status={"type": "systemError"}) as server:
        code, payload = bell.run("send", BETA, "hello", "--from", "sender", *urgency)

    message = payload_message(payload)
    assert (code, message["state"], message["detail"]) == (0, state, detail)
    methods = ["thread/loaded/list", "thread/read", "thread/read", "thread/turns/list"]
    assert server.methods() == ([*methods, "turn/steer"] if urgency else methods)


def test_an_ordinary_send_to_a_running_codex_turn_still_waits(
    bell: Bell, codex_socket: Path
) -> None:
    bell.sessions(bell.record("codex", BETA, "beta", phase="working"))
    with app_server(codex_socket, loaded=[BETA], running_turn="turn-9") as server:
        code, payload = bell.run("send", BETA, "after your turn", "--from", "sender")

    assert (code, payload_message(payload)["state"]) == (0, "pending")
    assert server.methods() == ["thread/loaded/list", "thread/read"]


@pytest.mark.usefixtures("slow_dependencies")
def test_send_to_codex_stays_under_ten_seconds_with_every_dependency_slow(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_hls.respond([FakeHls.record("codex", "c1")])
    control = short_tmp / "app-server-control"
    control.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(short_tmp))
    socket_path = control / "app-server-control.sock"
    with app_server(socket_path, loaded=["c1"], start_reply="silent", delay=0.1):
        started = time.monotonic()
        code = main(["send", "c1", "hello", "--json"])
        elapsed = time.monotonic() - started

    payload = json.loads(capsys.readouterr().out)
    assert elapsed < SEND_BUDGET
    assert (code, payload.get("message", payload).get("state", payload)) == (0, "sent")


def test_send_to_a_pi_session_its_process_has_left_stores_nothing(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_hls.respond(
        [FakeHls.record("pi", "p1", process={"pid": 5150, "startedAt": "2026-11-13T09:00:00Z"})]
    )
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(short_tmp))
    short_tmp.chmod(0o700)
    with pong_server(short_tmp / "pi-5150.sock", pong_line("p2")):
        code = main(["send", "p1", "hello", "--from", "x", "--json"])

    assert (code, json.loads(capsys.readouterr().out)["error"]["code"]) == (4, "no_route")


@contextlib.contextmanager
def recording_relay(path: Path, session: str) -> Iterator[list[bytes]]:
    received: list[bytes] = []
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen(4)

    def answer() -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = server.accept()
                with conn:
                    data = b""
                    while chunk := conn.recv(65536):
                        data += chunk
                    received.append(data)
                    reply = pong_line(session) if data.startswith(b"ping") else b"ok later\n"
                    conn.sendall(reply)

    threading.Thread(target=answer, daemon=True).start()
    try:
        yield received
    finally:
        server.close()


@pytest.mark.parametrize("case", [("idle", "sent", "later"), ("working", "pending", None)])
def test_an_idle_send_reaches_a_claude_as_a_boundary_frame_only_between_turns(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    capsys: pytest.CaptureFixture[str],
    case: tuple[str, str, str | None],
) -> None:
    phase, state, detail = case
    process = {"pid": 5150, "startedAt": "2026-11-13T09:00:00Z"}
    fake_hls.respond([FakeHls.record("claude", "c1", process=process, phase=phase)])
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(short_tmp))
    short_tmp.chmod(0o700)

    with recording_relay(short_tmp / "claude-5150.sock", "c1") as received:
        code = main(["send", "c1", "hello", "--json"])

    sent = json.loads(capsys.readouterr().out)["message"]
    assert (code, sent["state"], sent["detail"]) == (0, state, detail)
    delivered = [frame for frame in received if frame.startswith(b"deliver boundary c1 ")]
    assert len(delivered) == (1 if state == "sent" else 0)


@pytest.mark.parametrize("urgency", ["now", "idle", "hold"])
def test_a_body_with_a_nul_is_refused_before_anything_is_stored(bell: Bell, urgency: str) -> None:
    code, payload = bell.run("send", ALPHA, "--urgency", urgency, stdin="a\x00b")

    assert (code, payload["error"]["code"], bell.stored()) == (2, "usage", [])


def test_a_send_to_a_configured_agent_that_is_not_running_says_it_waits(bell: Bell) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[agents.nanna]\nharness = 'codex'\ncommand = ['/opt/codex']\n")

    code, payload = bell.run("send", "nanna", "later", "--from", "enki")

    assert (code, payload_message(payload)["state"], payload["warnings"]) == (
        0,
        "pending",
        ["'nanna' is not running; the message waits (use --wake to start it)"],
    )
    check_golden("send-not-running", payload)


def test_a_replay_of_a_message_that_failed_at_its_start_is_launch_failed(bell: Bell) -> None:
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    insert_message(
        conn,
        make_message(
            1,
            key="k-start",
            target_kind="agent",
            target="nanna",
            state="failed",
            detail="start failed: stopped at the hooks-review screen",
        ),
    )
    conn.close()

    code, payload = bell.run("send", "nanna", "x", "--key", "k-start")

    assert (code, payload["error"]["code"], payload_message(payload)["id"]) == (
        1,
        "launch_failed",
        "bh_000000000001",
    )


def test_now_is_pushed_at_once_past_a_waiting_idle_message(bell: Bell) -> None:
    bell.route(BETA, queues_until_idle=False, busy=True)
    bell.run("send", BETA, "later", "--from", "enki")

    code, payload = bell.run("send", BETA, "urgent", "--urgency", "now", "--from", "enki")

    assert (code, payload_message(payload)["state"], payload["warnings"]) == (0, "sent", [])
    assert [(p["text"].split("] ")[1], p["interrupt"]) for p in bell.pushes()] == [("urgent", True)]


def test_a_now_that_waits_says_why(bell: Bell) -> None:
    bell.route(BETA, outcomes=["busy"])
    _, first = bell.run("send", BETA, "urgent", "--urgency", "now", "--from", "enki")

    _, second = bell.run("send", BETA, "more urgent", "--urgency", "now", "--from", "enki")

    assert (payload_message(first)["state"], payload_message(second)["state"]) == (
        "pending",
        "pending",
    )
    assert first["warnings"][0].startswith("the now message waits: ")
    assert second["warnings"] == [
        "the now message waits: behind an older now message to the same session"
    ]


def test_invalid_utf8_on_stdin_is_usage(bell: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = io.TextIOWrapper(io.BytesIO(b"\xff\xfe bad"), encoding="utf-8")
    monkeypatch.setattr("bellhop.cli.messages.sys.stdin", raw)

    code = main(["send", ALPHA, "--json"])

    payload = json.loads(bell.capsys.readouterr().out)
    assert (code, payload["error"]["message"]) == (2, "stdin is not valid UTF-8 text")


def test_a_crlf_body_arrives_with_plain_newlines(bell: Bell) -> None:
    bell.run("send", ALPHA, "--from", "enki", stdin="one\r\ntwo")

    assert bell.pushes()[0]["text"].endswith("] one\ntwo")


def test_a_body_that_starts_with_a_dash_hints_at_the_separator(bell: Bell) -> None:
    code, payload = bell.run("send", ALPHA, "-x")

    assert (code, payload["error"]["message"]) == (
        2,
        "unrecognized arguments: -x; put -- before a message that starts with '-'",
    )


def test_an_empty_key_is_usage(bell: Bell) -> None:
    code, payload = bell.run("send", ALPHA, "x", "--key", "")

    assert (code, payload["error"]["code"], bell.stored()) == (2, "usage", [])


def test_a_key_reused_for_another_target_returns_the_stored_message_and_says_so(
    bell: Bell,
) -> None:
    _, first = bell.run("send", ALPHA, "one", "--key", "k1", "--from", "enki")

    _, again = bell.run("send", BETA, "two", "--key", "k1", "--from", "enki")
    _, same = bell.run("send", ALPHA, "one", "--key", "k1", "--from", "enki")

    stored_id = payload_message(first)["id"]
    assert (payload_message(again)["id"], payload_message(same)["id"]) == (stored_id, stored_id)
    assert again["warnings"] == [
        f"key 'k1' is already stored for {stored_id} with another target or text"
    ]
    assert same["warnings"] == []


def test_a_text_mode_target_error_lists_the_candidates(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))

    code = main(["send", "dup", "x"])

    err = bell.capsys.readouterr().err.splitlines()
    assert code == 3
    assert err[0] == "bellhop: 'dup' is the title of 2 live sessions; use a longer id"
    assert [line.endswith(", dup)") for line in err[1:]] == [True, True]


def test_a_mistyped_option_gets_no_separator_hint(bell: Bell) -> None:
    code, payload = bell.run("send", ALPHA, "hi", "--urgnecy", "now")

    assert (code, payload["error"]["message"]) == (
        2,
        "unrecognized arguments: --urgnecy now",
    )


def test_a_sender_name_with_a_control_character_is_usage(bell: Bell) -> None:
    code, payload = bell.run("send", ALPHA, "hi", "--from", "x\u009b2J")

    assert (code, payload["error"]["message"], bell.stored()) == (
        2,
        "--from contains the control character U+009B; only tab and newline are allowed",
        [],
    )


def test_a_bad_sender_is_refused_on_a_key_replay_too(bell: Bell) -> None:
    bell.run("send", ALPHA, "one", "--key", "k1", "--from", "enki")

    code, payload = bell.run("send", ALPHA, "one", "--key", "k1", "--from", "x\x1b")

    assert (code, payload["error"]["code"]) == (2, "usage")


@pytest.mark.parametrize(("session_id", "harness"), [(ALPHA, "claude"), (DUP1, "pi")])
def test_a_send_to_a_mid_turn_session_waits_and_a_now_still_goes(
    bell: Bell, session_id: str, harness: str
) -> None:
    process = {"pid": BELL_PIDS.get(session_id, 4242), "startedAt": "2026-11-13T09:00:00Z"}
    bell.sessions(bell.record(harness, session_id, "busy", phase="working", process=process))

    _, waiting = bell.run("send", session_id, "one", "--confirm", "5")
    _, urgent = bell.run("send", session_id, "two", "--urgency", "now")

    assert payload_message(waiting)["state"] == "pending"
    assert payload_message(urgent)["state"] == "sent"
    assert [push["text"].split("] ", 1)[1] for push in bell.pushes()] == ["two"]


def test_a_send_does_not_overtake_a_text_waiting_under_another_agent_name(bell: Bell) -> None:
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    for agent in ("enki", "nanna"):
        binding = Binding(
            agent, "claude", "live", ALPHA, None, None, None, None, None, "bind", None, NOW
        )
        save_binding_unless(conn, binding, lambda existing: False)
    insert_message(conn, make_message(1, target_kind="agent", target="nanna"))
    conn.close()

    _, payload = bell.run("send", ALPHA, "second")

    assert payload_message(payload)["state"] == "pending"
    assert bell.pushes() == []


def test_antigravity_send_confirm_to_an_agent_confirms_and_includes_process_generation(
    bell: Bell, native_transcript: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = ANTIGRAVITY_SESSION
    record = FakeHls.record(
        "antigravity",
        sid,
        phase="idle",
        session={"id": sid, "transcriptPath": str(native_transcript)},
        process={"pid": ANTIGRAVITY_GENERATION.pid, "startedAt": ANTIGRAVITY_GENERATION.started_at},
    )
    bell.sessions(record)
    monkeypatch.setattr("bellhop.cli.context.process_table", lambda: None)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", sid)
    assert bell.run("bind", "ki")[0] == 0
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")

    def deliver(route: FakeRoute, session: Session, text: str, *, interrupt: bool) -> PushResult:
        append_native_input(native_transcript, text)
        return PushResult("accepted", "synthetic submission")

    monkeypatch.setattr(FakeRoute, "push", deliver)
    code, payload = bell.run("send", "ki", "hello", "--confirm", "0.3")

    message = payload_message(payload)
    target = message["target"]
    assert isinstance(target, dict)
    assert code == 0
    assert message["state"] == "confirmed"
    assert target["kind"] == "agent"
    assert target["process_generation"] == {
        "pid": ANTIGRAVITY_GENERATION.pid,
        "started_at": ANTIGRAVITY_GENERATION.started_at,
    }


def _agy_record(sid: str = ANTIGRAVITY_SESSION, pid: int = 4242) -> dict[str, object]:
    return FakeHls.record(
        "antigravity",
        sid,
        phase="idle",
        process={"pid": pid, "startedAt": ANTIGRAVITY_GENERATION.started_at},
    )


@pytest.mark.parametrize("or_hold", [False, True], ids=["plain", "or-hold"])
@pytest.mark.parametrize("refusal_kind", ["folder", "tcp"])
def test_antigravity_sandbox_refusal_keeps_urgency_and_drainer_delivers_once(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    or_hold: bool,
    refusal_kind: str,
) -> None:
    sid = ANTIGRAVITY_SESSION
    pid = 4242
    fake_hls.respond([_agy_record(sid, pid)])
    daemon = Path(os.environ["HOME"]) / AGY_APP_DIR / AGY_DAEMON
    fake_server = FakeAntigravity(conversations=frozenset({sid}))

    with antigravity_server(fake_server):
        publish(daemon, pid, fake_server.port, token=AGY_TOKEN)
        flags = ["--or-hold"] if or_hold else []

        with monkeypatch.context() as sandbox:
            if refusal_kind == "folder":

                def deny_scandir(path: Any) -> Any:
                    raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

                sandbox.setattr("os.scandir", deny_scandir)
            else:

                def deny_connect(self: Any) -> None:
                    raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

                sandbox.setattr("http.client.HTTPConnection.connect", deny_connect)

            code = main(["send", sid, "hello from sandbox", *flags, "--from", "enki", "--json"])

        payload = json.loads(capsys.readouterr().out)
        assert code == 0
        message = payload_message(payload)
        assert message["state"] == "pending"
        assert message["urgency"] == "idle"
        assert message["degraded_from"] is None
        assert len(payload["warnings"]) == 1
        warning = payload["warnings"][0]
        assert "sandbox refused the route" in warning
        assert "drainer outside" in warning
        expected_place = (
            str(daemon) if refusal_kind == "folder" else f"127.0.0.1:{fake_server.port}"
        )
        assert expected_place in warning
        assert AGY_TOKEN not in warning
        assert fake_server.sent() == []

        env = dict(os.environ)
        conn = connect(state_dir(env) / "bellhop.sqlite")
        try:
            wired = wire(env, lambda: load_config(env))
            deps = Deps(
                conn=conn,
                sessions=lambda: list_sessions(env).sessions,
                routes=wired.routes,
                readers=wired.readers,
                table=lambda: None,
                now=lambda: datetime.now(UTC),
                sleep=lambda _: None,
            )
            state = State()
            tick(deps, state)
            tick(deps, state)
            delivered = get_message(conn, str(message["id"]))
        finally:
            conn.close()

        assert delivered.state == "sent"
        assert len(fake_server.sent()) == 1


@pytest.mark.parametrize("or_hold", [False, True], ids=["plain", "or-hold"])
@pytest.mark.parametrize("failure", ["unpublished", "broken"])
def test_antigravity_unpublished_and_broken_still_fail_or_hold(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    or_hold: bool,
    failure: str,
) -> None:
    sid = ANTIGRAVITY_SESSION
    pid = 4242
    fake_hls.respond([_agy_record(sid, pid)])
    daemon = Path(os.environ["HOME"]) / AGY_APP_DIR / AGY_DAEMON
    if failure == "broken":
        publish(daemon, pid, 9999)

        def conn_refused(self: Any) -> None:
            raise ConnectionRefusedError(errno.ECONNREFUSED, os.strerror(errno.ECONNREFUSED))

        monkeypatch.setattr("http.client.HTTPConnection.connect", conn_refused)

    flags = ["--or-hold"] if or_hold else []
    code = main(["send", sid, "hello", *flags, "--json"])
    payload = json.loads(capsys.readouterr().out)

    if or_hold:
        assert code == 0
        message = payload_message(payload)
        assert (message["state"], message["urgency"], message["degraded_from"]) == (
            "pending",
            "hold",
            "idle",
        )
        assert payload["warnings"] == []
    else:
        assert (code, payload["error"]["code"]) == (4, "no_route")


def test_antigravity_gone_session_is_still_target_not_found(
    fake_hls: FakeHls,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_hls.respond([])

    code = main(["send", ANTIGRAVITY_SESSION, "hello", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert (code, payload["error"]["code"]) == (3, "target_not_found")


def test_another_sessions_refusal_does_not_count_and_cached_look_still_counts(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sid_a = "11111111-1111-1111-1111-111111111111"
    sid_b = "22222222-2222-2222-2222-222222222222"
    dir_a = (
        tmp_path
        / "a"
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / sid_a
        / ".system_generated"
        / "logs"
        / "t.jsonl"
    )
    dir_b = (
        tmp_path
        / "b"
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / sid_b
        / ".system_generated"
        / "logs"
        / "t.jsonl"
    )
    daemon_a = tmp_path / "a" / ".gemini" / "antigravity-cli" / "daemon"
    fake_hls.respond(
        [
            FakeHls.record(
                "antigravity",
                sid_a,
                phase="idle",
                session={"id": sid_a, "transcriptPath": str(dir_a)},
                process={"pid": 1001, "startedAt": ANTIGRAVITY_GENERATION.started_at},
            ),
            FakeHls.record(
                "antigravity",
                sid_b,
                phase="idle",
                session={"id": sid_b, "transcriptPath": str(dir_b)},
                process={"pid": 1002, "startedAt": ANTIGRAVITY_GENERATION.started_at},
            ),
        ]
    )
    real_scandir = os.scandir

    def deny_a(path: Any) -> Any:
        if isinstance(path, (str, os.PathLike)) and Path(path) == daemon_a:
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        return real_scandir(path)

    monkeypatch.setattr("os.scandir", deny_a)

    ctx = Context(env=dict(os.environ))
    try:
        target_a = ctx.resolve_target(sid_a)
        target_b = ctx.resolve_target(sid_b)

        first_a = choose(target_a, "idle", ctx, or_hold=True)
        second_a = choose(target_a, "idle", ctx, or_hold=True)
        chosen_b_hold = choose(target_b, "idle", ctx, or_hold=True)
        with pytest.raises(BellhopError) as exc_info:
            choose(target_b, "idle", ctx, or_hold=False)
    finally:
        ctx.close()

    assert (
        first_a.urgency == "idle" and first_a.degraded_from is None and first_a.refused is not None
    )
    assert (
        second_a.urgency == "idle"
        and second_a.degraded_from is None
        and second_a.refused is not None
    )
    assert (chosen_b_hold.urgency, chosen_b_hold.degraded_from, chosen_b_hold.refused) == (
        "hold",
        "idle",
        None,
    )
    assert exc_info.value.code == "no_route"


def test_refused_probe_with_now_hold_session_only_confirm_and_key_replay(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sid = ANTIGRAVITY_SESSION
    fake_hls.respond([_agy_record(sid, 4242)])

    def deny_scandir(path: Any) -> Any:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr("os.scandir", deny_scandir)

    code_now = main(["send", sid, "urgent", "--urgency", "now", "--json"])
    payload_now = json.loads(capsys.readouterr().out)
    msg_now = payload_message(payload_now)
    assert (code_now, msg_now["state"], msg_now["urgency"], msg_now["degraded_from"]) == (
        0,
        "pending",
        "now",
        None,
    )
    assert len(payload_now["warnings"]) == 1
    assert "sandbox refused the route" in payload_now["warnings"][0]

    code_hold = main(["send", sid, "later", "--urgency", "hold", "--json"])
    payload_hold = json.loads(capsys.readouterr().out)
    msg_hold = payload_message(payload_hold)
    assert (code_hold, msg_hold["state"], msg_hold["urgency"], payload_hold["warnings"]) == (
        0,
        "pending",
        "hold",
        [],
    )

    started = time.monotonic()
    code_confirm = main(
        ["send", "--session-only", sid, "fast", "--confirm", "5", "--key", "ref-k1", "--json"]
    )
    elapsed = time.monotonic() - started
    payload_confirm = json.loads(capsys.readouterr().out)
    msg_confirm = payload_message(payload_confirm)
    assert elapsed < 1.0
    assert (code_confirm, msg_confirm["state"], msg_confirm["urgency"]) == (0, "pending", "idle")
    assert len(payload_confirm["warnings"]) == 1

    code_replay = main(
        ["send", "--session-only", sid, "fast", "--confirm", "5", "--key", "ref-k1", "--json"]
    )
    payload_replay = json.loads(capsys.readouterr().out)
    assert (code_replay, payload_message(payload_replay)["id"], payload_replay["warnings"]) == (
        0,
        msg_confirm["id"],
        [],
    )


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize("or_hold", [False, True], ids=["plain", "or-hold"])
def test_codex_pi_and_claude_sandbox_refusals_keep_urgency(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    capsys: pytest.CaptureFixture[str],
    harness: str,
    or_hold: bool,
) -> None:
    sid = CLAUDE_SESSION if harness == "claude" else f"{harness}-1"
    fake_hls.respond(
        [
            FakeHls.record(
                harness,
                sid,
                phase="idle",
                process={"pid": 4242, "startedAt": "2026-11-13T09:00:00Z"},
            )
        ]
    )
    runtime = short_tmp / "rt"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))

    def deny_connect(self: Any, address: Any) -> None:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    if harness == "codex":
        control = short_tmp / "codex" / "app-server-control"
        control.mkdir(parents=True)
        sock = control / "app-server-control.sock"
        sock.touch()
        monkeypatch.setenv("CODEX_HOME", str(short_tmp / "codex"))
        monkeypatch.setattr("bellhop.codex_rpc.owned_socket", lambda path: path.resolve())
        monkeypatch.setattr("bellhop.errors.own_unix_socket", lambda path: True)
        monkeypatch.setattr("socket.socket.connect", deny_connect)
    elif harness == "pi":
        sock = runtime / "pi-4242.sock"
        sock.touch()
        monkeypatch.setattr("bellhop.errors.own_unix_socket", lambda path: path == sock)
        monkeypatch.setattr("socket.socket.connect", deny_connect)
    else:
        claude_dir = short_tmp / ".claude"
        (claude_dir / "sessions").mkdir(parents=True)
        claude_dir.chmod(0o700)
        (claude_dir / "sessions").chmod(0o700)
        settings = claude_dir / "settings.json"
        settings.write_text("{}")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
        real_read_text = Path.read_text

        def deny_read(self: Path, *args: Any, **kwargs: Any) -> str:
            if self == settings:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", deny_read)

    flags = ["--or-hold"] if or_hold else []
    code = main(["send", sid, "hi", *flags, "--json"])
    payload = json.loads(capsys.readouterr().out)
    message = payload_message(payload)
    assert (code, message["state"], message["urgency"], message["degraded_from"]) == (
        0,
        "pending",
        "idle",
        None,
    )
    assert len(payload["warnings"]) == 1
    assert "sandbox refused the route" in payload["warnings"][0]


def test_session_only_opencode_delivery_confirms_distinct_roots_and_rejects_stale(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid = os.getpid()
    runtime = short_tmp / "rt"
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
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
    fake = FakeOpenCodePlugin(auto_commit=True)
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_a0", "init A")])
    fake.add_root(OPENCODE_ROOT_B, initial=[("msg_b0", "init B")])

    with opencode_plugin_server(runtime, fake):
        code_a = main(
            [
                "send",
                "--session-only",
                OPENCODE_ROOT_A,
                "alpha body",
                "--from",
                "tester",
                "--confirm",
                "2",
                "--json",
            ]
        )
        out_a = json.loads(capsys.readouterr().out)
        code_b = main(
            [
                "send",
                "--session-only",
                OPENCODE_ROOT_B,
                "beta body",
                "--from",
                "tester",
                "--confirm",
                "2",
                "--json",
            ]
        )
        out_b = json.loads(capsys.readouterr().out)
        code_stale = main(
            ["send", "--session-only", "ses_stale_missing", "nope", "--from", "tester", "--json"]
        )
        out_stale = json.loads(capsys.readouterr().out)

    msg_a = payload_message(out_a)
    msg_b = payload_message(out_b)
    target_a = msg_a["target"]
    target_b = msg_b["target"]
    assert isinstance(target_a, dict) and isinstance(target_b, dict)
    assert (code_a, msg_a["state"], msg_a["route"]) == (0, "confirmed", "opencode-plugin")
    assert (code_b, msg_b["state"], msg_b["route"]) == (0, "confirmed", "opencode-plugin")
    assert target_a["process_generation"] == {
        "pid": pid,
        "started_at": "2026-11-13T09:00:00Z",
    }
    assert target_b["process_generation"] == {
        "pid": pid,
        "started_at": "2026-11-13T09:00:00Z",
    }
    assert (code_stale, out_stale["error"]["code"]) == (3, "target_not_found")
    assert "alpha body" in fake.committed[OPENCODE_ROOT_A][-1]["text"]
    assert "beta body" in fake.committed[OPENCODE_ROOT_B][-1]["text"]
    assert "beta body" not in fake.committed[OPENCODE_ROOT_A][-1]["text"]
    assert "alpha body" not in fake.committed[OPENCODE_ROOT_B][-1]["text"]


def test_opencode_send_confirm_warns_immediately_when_checkpoint_is_unavailable(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    short_tmp: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid = os.getpid()
    runtime = short_tmp / "rt"
    monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(runtime))
    fake_hls.respond(
        [
            FakeHls.record(
                "opencode",
                OPENCODE_ROOT_A,
                session={"id": OPENCODE_ROOT_A, "cwd": "/work", "transcriptPath": None},
                process={"pid": pid, "startedAt": "2026-11-13T09:00:00Z"},
            )
        ]
    )
    fake = FakeOpenCodePlugin(auto_commit=True)
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_a0", "init A")])
    original_answer = fake.answer

    def fail_checkpoint(header: str, body: str) -> bytes | None:
        if header.startswith("checkpoint "):
            return b"error context_unavailable\n"
        return original_answer(header, body)

    monkeypatch.setattr(fake, "answer", fail_checkpoint)

    with opencode_plugin_server(runtime, fake):
        code = main(
            [
                "send",
                "--session-only",
                OPENCODE_ROOT_A,
                "no checkpoint body",
                "--from",
                "tester",
                "--confirm",
                "5",
                "--json",
            ]
        )
        out = json.loads(capsys.readouterr().out)

    msg = payload_message(out)
    assert (code, msg["state"]) == (0, "sent")
    assert out["warnings"] == [
        "cannot confirm: no usable pre-push transcript checkpoint for this session"
    ]
