from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from bellhop.attempts import (
    Surroundings,
    expired,
    marked_conversations,
    marked_threads,
    same_request,
    seen_at,
)
from bellhop.codex_rpc import ThreadInfo
from bellhop.config import Config
from bellhop.models import Attempt, Binding
from bellhop.store import (
    add_attempt,
    complete_attempt,
    connect,
    expire_waits,
    fail_attempt,
    get_binding,
    get_message,
    has_work,
    insert_message,
    parked,
    prune,
    put_binding,
)
from bellhop.store import get_attempt as stored_attempt
from conftest import (
    ANTIGRAVITY_SESSION,
    NOW,
    append_native_input,
    make_message,
    native_session,
)

MARKER = "[bellhop-start 00ff]"
BOUND = Binding("demo", "codex", "live", "t1", 7, NOW, None, None, None, "start a1", None, NOW)


def attempt(**changes: object) -> Attempt:
    fields: dict[str, object] = {
        "agent": "demo",
        "attempt_id": "a1",
        "harness": "codex",
        "state": "starting",
        "session_id": None,
        "marker": MARKER,
        "app_server_socket": "/rt/codex-demo-00ff00ff.sock",
        "deadline": NOW + timedelta(seconds=90),
        "announced_at": NOW,
    }
    return Attempt(**{**fields, **changes})  # type: ignore[arg-type]


def thread(
    name: str, preview: str | None, *, ephemeral: bool | None = False, has_parent: bool = False
) -> ThreadInfo:
    return ThreadInfo(name, preview, ephemeral, has_parent)


@pytest.mark.parametrize(
    ("seconds", "over"), [(89, False), (90, True)], ids=["before-deadline", "at-deadline"]
)
def test_an_attempt_expires_at_its_deadline(seconds: int, over: bool) -> None:
    assert expired(attempt(), NOW + timedelta(seconds=seconds)) is over


def test_a_completed_attempt_does_not_expire() -> None:
    done = attempt(state="live", session_id="t1")

    assert seen_at(done, NOW + timedelta(days=1)) == done


def test_a_completed_marker_attempt_still_matches_its_announcement() -> None:
    done = attempt(state="live", session_id="t1")

    assert same_request(done, done.deadline, None)


@pytest.mark.parametrize(
    ("threads", "before_text", "found"),
    [
        pytest.param([thread("t1", f"{MARKER} go")], False, ("t1",), id="marked"),
        pytest.param([thread("t1", f"go {MARKER}")], False, (), id="marker-not-first"),
        pytest.param([thread("t1", None)], False, (), id="no-preview"),
        pytest.param([thread("t1", f"{MARKER} go", ephemeral=True)], False, (), id="ephemeral"),
        pytest.param([thread("t1", f"{MARKER} go", has_parent=True)], False, (), id="child"),
        pytest.param(
            [thread("t1", f"{MARKER} a"), thread("t2", f"{MARKER} a")],
            False,
            ("t1", "t2"),
            id="two-marked",
        ),
        pytest.param([thread("t1", "")], False, (), id="empty-after-text"),
        pytest.param([thread("t1", "")], True, ("t1",), id="empty-before-text"),
        pytest.param([thread("t1", ""), thread("t2", "")], True, (), id="two-empty"),
        pytest.param([thread("t1", "something else")], True, (), id="other-text"),
    ],
)
def test_marked_threads(
    threads: list[ThreadInfo], before_text: bool, found: tuple[str, ...]
) -> None:
    assert marked_threads(threads, MARKER, before_text=before_text) == found


@pytest.mark.parametrize(
    ("holder", "found"),
    [("demo", (ANTIGRAVITY_SESSION,)), ("other", ())],
    ids=["same-agent", "other-agent"],
)
def test_a_conversation_another_agent_holds_is_no_candidate(
    native_transcript: Path, holder: str, found: tuple[str, ...]
) -> None:
    append_native_input(native_transcript, f"{MARKER} go")
    session = replace(native_session(native_transcript), process_started_at=NOW)
    binding = replace(BOUND, agent=holder, session_id=ANTIGRAVITY_SESSION)
    around = Surroundings([session], [binding], Config(Path("/c/config.toml")))

    announced = attempt(harness="antigravity", app_server_socket=None)

    assert marked_conversations(announced, MARKER, around) == found


def test_a_parked_wake_is_work_until_its_attempt_expires(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        add_attempt(conn, attempt(), NOW)
        waiting = insert_message(
            conn, make_message(1, target_kind="agent", target=parked(attempt()))
        )
        before = has_work(conn, NOW)

        failed = expire_waits(conn, NOW + timedelta(seconds=90))

        assert (before, failed, has_work(conn, NOW)) == (True, 1, False)
        assert get_message(conn, waiting.id).state == "failed"


def test_prune_removes_old_attempts(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        add_attempt(conn, attempt(), NOW)

        prune(conn, NOW + timedelta(days=1), NOW + timedelta(days=31))

        assert stored_attempt(conn, "demo", "a1") is None


def test_complete_leaves_a_binding_that_changed_since_it_was_read(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        add_attempt(conn, attempt(), NOW)
        other = replace(BOUND, session_id="other")
        put_binding(conn, other)

        done = complete_attempt(
            conn,
            attempt(),
            attempt(state="live", session_id="t1"),
            held=None,
            binding=BOUND,
            clock=lambda: NOW,
        )

        assert (done, get_binding(conn, "demo")) == (False, other)
        assert stored_attempt(conn, "demo", "a1") == attempt()


def test_complete_leaves_an_attempt_that_changed_since_it_was_read(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        add_attempt(conn, attempt(), NOW)
        failed = attempt(state="failed", reason="crashed")
        fail_attempt(conn, attempt(), failed, lambda: NOW)

        done = complete_attempt(
            conn,
            attempt(),
            attempt(state="live", session_id="t1"),
            held=None,
            binding=BOUND,
            clock=lambda: NOW,
        )

        assert (done, get_binding(conn, "demo")) == (False, None)
        assert stored_attempt(conn, "demo", "a1") == failed


def test_complete_gives_up_when_the_deadline_passes_before_it_can_write(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        add_attempt(conn, attempt(), NOW)

        done = complete_attempt(
            conn,
            attempt(),
            attempt(state="live", session_id="t1"),
            held=None,
            binding=BOUND,
            clock=lambda: attempt().deadline,
        )

        assert (done, get_binding(conn, "demo")) == (False, None)


def test_fail_gives_up_when_the_deadline_passes_before_it_can_write(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        add_attempt(conn, attempt(), NOW)
        failed = attempt(state="failed", reason="crashed")

        assert not fail_attempt(conn, attempt(), failed, lambda: attempt().deadline)
        assert stored_attempt(conn, "demo", "a1") == attempt()


def test_prune_fails_the_wakes_of_the_attempts_it_removes(tmp_path: Path) -> None:
    with closing(connect(tmp_path / "bellhop.sqlite")) as conn:
        add_attempt(conn, attempt(), NOW)
        waiting = insert_message(
            conn, make_message(1, target_kind="agent", target=parked(attempt()))
        )

        prune(conn, NOW + timedelta(days=1), NOW + timedelta(days=31))

        assert get_message(conn, waiting.id).state == "failed"
