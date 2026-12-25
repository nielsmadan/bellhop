import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from bellhop.delivery import (
    Channel,
    Plan,
    confirm_if_seen,
    drainer_may_push,
    new_id,
    plan_send,
    push,
)
from bellhop.envelope import render
from bellhop.models import Message, ProcessGeneration, PushResult, Session
from bellhop.routes.fake import FakeRoute
from bellhop.store import (
    Push,
    claim,
    connect,
    get_message,
    insert_message,
    record_outcome,
    sweep_sending,
)
from bellhop.transcripts import PlainTranscripts
from conftest import (
    ANTIGRAVITY_GENERATION,
    ANTIGRAVITY_SESSION,
    BETA,
    NOW,
    append_native_input,
    make_message,
    make_session,
    native_session,
)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(tmp_path / "bellhop.sqlite")
    yield connection
    connection.close()


@pytest.mark.parametrize(
    ("urgency", "route", "phase", "older", "plan"),
    [
        ("hold", FakeRoute(), "idle", False, Plan(False, False, None)),
        ("now", FakeRoute(), "working", False, Plan(True, True, None)),
        ("now", FakeRoute(can_interrupt=False), "idle", False, Plan(True, False, "now")),
        ("now", FakeRoute(), "idle", True, Plan(False, True, None)),
        ("idle", FakeRoute(queues_until_idle=True), "working", False, Plan(False, False, None)),
        (
            "idle",
            FakeRoute(queues_until_idle=False, busy_answer=False),
            "working",
            False,
            Plan(True, False, None),
        ),
        (
            "idle",
            FakeRoute(queues_until_idle=False, busy_answer=True),
            "idle",
            False,
            Plan(False, False, None),
        ),
        ("idle", FakeRoute(queues_until_idle=False), "idle", False, Plan(True, False, None)),
        ("idle", FakeRoute(queues_until_idle=False), "working", False, Plan(False, False, None)),
        ("idle", FakeRoute(), "idle", True, Plan(False, False, None)),
    ],
)
def test_plan_send_follows_the_delivery_rules(
    urgency: str, route: FakeRoute, phase: str, older: bool, plan: Plan
) -> None:
    session = make_session("s1", phase=phase)

    assert plan_send(urgency, route, session, older_pending=older) == plan  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("harness", "phase", "background", "pushed"),
    [
        ("claude", "idle", 0, True),
        ("claude", "working", 0, False),
        ("claude", "working", 2, True),
        ("claude", "permission", 2, False),
        ("claude", "compacting", 0, False),
        ("claude", "unknown", 0, False),
        ("pi", "idle", 0, True),
        ("pi", "working", 0, False),
        ("antigravity", "working", 0, True),
    ],
)
def test_an_idle_text_goes_to_claude_and_pi_only_between_turns(
    harness: str, phase: str, background: int, pushed: bool
) -> None:
    session = make_session("s", harness=harness, phase=phase, background_tasks=background)

    plan = plan_send("idle", FakeRoute(), session, older_pending=False)

    assert plan.push is pushed


def test_the_drainer_holds_for_busy_phases_and_lets_a_now_reach_an_interrupting_route() -> None:
    queueing = FakeRoute(queues_until_idle=True)

    busy = FakeRoute(queues_until_idle=False, busy_answer=True)

    working = make_session("s", harness="antigravity", phase="working")
    assert drainer_may_push(queueing, working, "idle") is True
    for phase in ("permission", "compacting", "unknown"):
        assert drainer_may_push(queueing, make_session("s", phase=phase), "now") is False
    assert drainer_may_push(busy, make_session("s"), "idle") is False
    assert drainer_may_push(busy, make_session("s"), "now") is True
    assert drainer_may_push(replace(busy, can_interrupt=False), make_session("s"), "now") is False


def test_ids_are_bh_and_twelve_hex() -> None:
    value = new_id()

    assert value.startswith("bh_")
    assert len(value) == 15
    int(value[3:], 16)


@pytest.mark.parametrize(
    ("outcome", "state"),
    [("accepted", "sent"), ("busy", "pending"), ("rejected", "failed"), ("unknown", "sent")],
)
def test_each_push_outcome_maps_to_its_state(
    conn: sqlite3.Connection, outcome: str, state: str
) -> None:
    stored = insert_message(conn, make_message(1))
    route = FakeRoute(outcomes=[outcome])

    result = push(conn, stored, make_session("s1"), Channel(route, None), NOW, interrupt=False)

    assert (result.state, result.detail, result.route) == (state, f"fake {outcome}", "fake")
    assert route.pushes == [("s1", "[bellhop bh_000000000001 from enki] body 1", False)]


def test_the_envelope_counts_holds_waiting_for_the_target(conn: sqlite3.Connection) -> None:
    insert_message(conn, make_message(1, urgency="hold"))
    stored = insert_message(conn, make_message(2))
    route = FakeRoute()

    push(conn, stored, make_session("s1"), Channel(route, None), NOW, interrupt=False)

    assert route.pushes[0][1].endswith("\n(bellhop: 1 more waiting; run `bellhop inbox`)")


def test_a_push_that_raises_is_an_unknown_outcome(conn: sqlite3.Connection) -> None:
    class Exploding(FakeRoute):
        def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
            raise ConnectionResetError("gone")

    stored = insert_message(conn, make_message(1))

    result = push(
        conn, stored, make_session("s1"), Channel(Exploding(), None), NOW, interrupt=False
    )

    assert (result.state, result.detail) == ("sent", "push raised ConnectionResetError: gone")


def test_a_crash_between_claim_and_push_is_never_pushed_again(conn: sqlite3.Connection) -> None:
    stored = insert_message(conn, make_message(1))

    class Crashing(FakeRoute):
        def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
            raise SystemExit("killed mid-push")

    with pytest.raises(SystemExit):
        push(conn, stored, make_session("s1"), Channel(Crashing(), None), NOW, interrupt=False)
    assert get_message(conn, stored.id).state == "sending"
    sweep_sending(conn, NOW + timedelta(seconds=31))
    route = FakeRoute()

    again = push(
        conn, get_message(conn, stored.id), make_session("s1"), Channel(route), NOW, interrupt=False
    )

    assert (again.state, again.detail) == ("sent", "outcome unknown")
    assert route.pushes == []


def test_confirmation_needs_the_prefix_after_the_offset(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    transcript = tmp_path / "t.txt"
    transcript.write_text("[bellhop bh_000000000001 from enki] an old copy\n")
    session = make_session("s1", transcript_path=transcript)
    reader = PlainTranscripts()
    stored = insert_message(conn, make_message(1))

    sent = push(conn, stored, session, Channel(FakeRoute(), reader), NOW, interrupt=False)
    assert sent.transcript_offset == transcript.stat().st_size
    assert confirm_if_seen(conn, sent, session, reader, NOW).state == "sent"

    echoed = insert_message(conn, make_message(2))
    delivered = push(
        conn, echoed, session, Channel(FakeRoute(echo=True), reader), NOW, interrupt=False
    )
    confirmed = confirm_if_seen(conn, delivered, session, reader, NOW)

    assert (confirmed.state, confirmed.confirmed_at) == ("confirmed", NOW)
    assert confirm_if_seen(conn, get_message(conn, sent.id), session, None, NOW).state == "sent"


def test_confirmation_reads_the_file_recorded_at_push_time(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    recorded = tmp_path / "recorded.txt"
    recorded.write_text("")
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("")
    session = make_session("s1", transcript_path=recorded)
    stored = insert_message(conn, make_message(1))

    sent = push(
        conn,
        stored,
        session,
        Channel(FakeRoute(echo=True), PlainTranscripts()),
        NOW,
        interrupt=False,
    )
    moved = make_session("s1", transcript_path=elsewhere)

    assert sent.transcript == recorded
    assert confirm_if_seen(conn, sent, moved, PlainTranscripts(), NOW).state == "confirmed"


class RecordingReader(PlainTranscripts):
    def __init__(self) -> None:
        self.prompted: list[bool] = []

    def contains(
        self,
        session: Session,
        prefix: str,
        *,
        since: int,
        path: Path | None = None,
        prompted: bool = False,
    ) -> bool:
        self.prompted.append(prompted)
        return False


@pytest.mark.parametrize(("route", "prompted"), [("launch", True), ("fake", False)])
def test_only_a_start_prompt_is_looked_for_as_a_prompt(
    conn: sqlite3.Connection, route: str, prompted: bool
) -> None:
    message = make_message(1, state="sent", route=route, transcript_offset=0)
    reader = RecordingReader()

    confirm_if_seen(conn, message, make_session("s1"), reader, NOW)

    assert reader.prompted == [prompted]


def test_antigravity_crash_reopens_the_committed_pin_without_replaying_transport(
    tmp_path: Path, native_transcript: Path
) -> None:
    db = tmp_path / "bellhop.sqlite"
    session = native_session(native_transcript)
    message = make_message(1, harness="antigravity", target=session.session_id)
    envelope = render(message.id, message.sender, message.body, 1)
    append_native_input(native_transcript, envelope)
    history = native_transcript.read_bytes()

    at_transport: list[tuple[str, Message]] = []

    class CrashAtTransport(FakeRoute):
        def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
            with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as observer:
                observer.row_factory = sqlite3.Row
                at_transport.append((text, get_message(observer, message.id)))
            raise SystemExit("simulated loss at transport")

    with closing(connect(db)) as writer:
        insert_message(writer, make_message(2, target=session.session_id, urgency="hold"))
        pending = insert_message(writer, message)
        with pytest.raises(SystemExit, match="simulated loss at transport"):
            push(writer, pending, session, Channel(CrashAtTransport()), NOW, interrupt=False)

    ((text, claimed),) = at_transport
    assert text == envelope
    assert (claimed.state, claimed.session_id, claimed.generation) == (
        "sending",
        session.session_id,
        ANTIGRAVITY_GENERATION,
    )
    assert (
        claimed.transcript,
        claimed.transcript_offset,
        claimed.transcript_prefix,
        claimed.envelope_waiting,
    ) == (native_transcript, len(history), hashlib.sha256(history).hexdigest(), 1)
    with closing(connect(db)) as reopened:
        route = FakeRoute()
        sending = get_message(reopened, message.id)
        assert sending == claimed
        assert push(reopened, sending, session, Channel(route), NOW, interrupt=False) == sending
        assert sweep_sending(reopened, NOW + timedelta(seconds=31)) == 1
        unknown = get_message(reopened, message.id)
        assert (unknown.state, unknown.detail) == ("sent", "outcome unknown")
        assert push(reopened, unknown, session, Channel(route), NOW, interrupt=False) == unknown
        assert route.pushes == []
        append_native_input(native_transcript, envelope.replace(message.id, make_message(2).id))
        assert confirm_if_seen(reopened, unknown, session, None, NOW) == unknown
        append_native_input(native_transcript, envelope)
        for changed in (
            replace(session, generation=None),
            replace(session, pid=789, generation=replace(ANTIGRAVITY_GENERATION, pid=789)),
            replace(
                session,
                generation=replace(
                    ANTIGRAVITY_GENERATION, started_at="2026-11-13T09:00:00.000000002Z"
                ),
            ),
            replace(session, session_id=BETA),
        ):
            assert confirm_if_seen(reopened, unknown, changed, None, NOW) == unknown
        assert confirm_if_seen(reopened, unknown, session, None, NOW).state == "confirmed"


@pytest.mark.parametrize(
    "replacement",
    [None, replace(ANTIGRAVITY_GENERATION, started_at="2026-11-13T09:00:00.000000002Z")],
)
def test_a_busy_retry_cannot_send_to_a_changed_or_unidentified_process(
    tmp_path: Path, native_transcript: Path, replacement: ProcessGeneration | None
) -> None:
    db = tmp_path / "bellhop.sqlite"
    session = native_session(native_transcript)
    message = make_message(1, harness="antigravity", target=session.session_id)
    route = FakeRoute(outcomes=["busy", "accepted"])
    with closing(connect(db)) as conn:
        pending = insert_message(conn, message)
        busy = push(conn, pending, session, Channel(route), NOW, interrupt=False)
        assert (busy.state, busy.generation) == ("pending", session.generation)
    with closing(connect(db)) as reopened:
        retry = get_message(reopened, message.id)
        changed = replace(session, generation=replacement)
        assert push(reopened, retry, changed, Channel(route), NOW, interrupt=False) == retry
        assert len(route.pushes) == 1
        append_native_input(native_transcript, route.pushes[0][1])
        sent = push(reopened, retry, session, Channel(route), NOW, interrupt=False)
        assert len(route.pushes) == 2
        assert (sent.state, sent.generation) == ("sent", session.generation)
        assert confirm_if_seen(reopened, sent, session, None, NOW) == sent
        append_native_input(native_transcript, route.pushes[1][1])
        assert confirm_if_seen(reopened, sent, session, None, NOW).state == "confirmed"


def test_retry_after_an_unpinned_attempt_cannot_confirm_for_a_later_generation(
    tmp_path: Path, native_transcript: Path
) -> None:
    db = tmp_path / "bellhop.sqlite"
    current = native_session(native_transcript)
    message = make_message(1, harness="antigravity", target=current.session_id)
    route = FakeRoute(outcomes=["busy", "accepted"])
    with closing(connect(db)) as conn:
        pending = insert_message(conn, message)
        unidentified = replace(current, pid=789, generation=None, process_started_at=None)
        busy = push(conn, pending, unidentified, Channel(route), NOW, interrupt=False)
        assert busy.state == "pending"
        assert len(route.pushes) == 1
    with closing(connect(db)) as reopened:
        retry = get_message(reopened, message.id)
        attempted = push(reopened, retry, current, Channel(route), NOW, interrupt=False)
        append_native_input(native_transcript, route.pushes[-1][1])
        observed = confirm_if_seen(reopened, attempted, current, None, NOW)
        assert observed.state != "confirmed"


@pytest.mark.parametrize(
    ("target", "pin"),
    [
        (BETA, ANTIGRAVITY_GENERATION),
        (ANTIGRAVITY_SESSION[:12], ANTIGRAVITY_GENERATION),
        (ANTIGRAVITY_SESSION, None),
    ],
    ids=["different-conversation", "id-prefix", "missing-generation"],
)
def test_ambiguous_stored_history_cannot_confirm_even_with_an_exact_native_input(
    conn: sqlite3.Connection, native_transcript: Path, target: str, pin: ProcessGeneration | None
) -> None:
    session = native_session(native_transcript)
    message = make_message(1, harness="antigravity", target=target)
    pending = insert_message(conn, message)
    history = Push(
        session.session_id,
        "antigravity-language-server",
        0,
        native_transcript,
        pin,
        hashlib.sha256(b"").hexdigest(),
        0,
    )
    assert claim(conn, pending.id, history, NOW)
    sent = record_outcome(conn, pending.id, PushResult("unknown", "lost reply"), NOW)
    append_native_input(native_transcript, render(message.id, message.sender, message.body, 0))
    assert confirm_if_seen(conn, sent, session, PlainTranscripts(), NOW) == sent


def test_antigravity_agent_message_confirms_only_from_its_conversation_process_and_prefix(
    tmp_path: Path, conn: sqlite3.Connection, native_transcript: Path
) -> None:
    session = native_session(native_transcript)
    cleared_transcript = (
        tmp_path / "brain" / BETA / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    cleared_transcript.parent.mkdir(parents=True, exist_ok=True)
    cleared_transcript.write_text("")
    cleared_session = replace(
        session, session_id=BETA, transcript_path=cleared_transcript.resolve()
    )
    message = make_message(1, target_kind="agent", target="ki", harness="antigravity")
    pending = insert_message(conn, message)
    route = FakeRoute(outcomes=["accepted"])

    sent = push(conn, pending, session, Channel(route), NOW, interrupt=False)
    envelope = route.pushes[0][1]
    append_native_input(cleared_transcript, envelope)
    assert confirm_if_seen(conn, sent, cleared_session, None, NOW) == sent
    assert (
        confirm_if_seen(
            conn,
            sent,
            replace(session, generation=replace(ANTIGRAVITY_GENERATION, pid=999)),
            None,
            NOW,
        )
        == sent
    )

    append_native_input(native_transcript, envelope)
    assert confirm_if_seen(conn, sent, session, None, NOW).state == "confirmed"

    other_prefix = insert_message(
        conn, make_message(2, target_kind="agent", target="ki", harness="antigravity")
    )
    sent_two = push(conn, other_prefix, session, Channel(FakeRoute()), NOW, interrupt=False)
    tampered = replace(sent_two, transcript_prefix="0" * 64)
    append_native_input(native_transcript, render(other_prefix.id, "sender", "body 2", 0))
    assert confirm_if_seen(conn, tampered, session, None, NOW) == tampered


def test_antigravity_agent_replaced_between_attempts_delivers_once_and_confirms_on_new_process(
    tmp_path: Path, native_transcript: Path
) -> None:
    db = tmp_path / "bellhop.sqlite"
    first_session = native_session(native_transcript)
    second_transcript = (
        tmp_path / "brain" / BETA / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    second_transcript.parent.mkdir(parents=True, exist_ok=True)
    second_transcript.write_text("")
    second_gen = ProcessGeneration(5252, "2026-11-13T09:05:00Z")
    second_session = replace(
        first_session,
        session_id=BETA,
        pid=5252,
        generation=second_gen,
        transcript_path=second_transcript.resolve(),
    )
    route = FakeRoute(outcomes=["busy", "accepted"])

    with closing(connect(db)) as conn:
        pending = insert_message(
            conn, make_message(1, target_kind="agent", target="ki", harness="antigravity")
        )
        unpinned = replace(first_session, generation=None, process_started_at=None)
        busy = push(conn, pending, unpinned, Channel(route), NOW, interrupt=False)
        assert busy.state == "pending"

    with closing(connect(db)) as reopened:
        retry = get_message(reopened, pending.id)
        sent = push(reopened, retry, second_session, Channel(route), NOW, interrupt=False)
        assert len(route.pushes) == 2
        assert (sent.state, sent.session_id, sent.generation) == ("sent", BETA, second_gen)
        append_native_input(second_transcript, route.pushes[-1][1])
        assert confirm_if_seen(reopened, sent, second_session, None, NOW).state == "confirmed"


def test_agent_changing_harness_while_waiting_delivers_once_and_confirms_both_ways(
    tmp_path: Path, conn: sqlite3.Connection, native_transcript: Path
) -> None:
    ag_session = native_session(native_transcript)
    to_ag = insert_message(
        conn, make_message(1, target_kind="agent", target="ki", harness="claude")
    )
    ag_route = FakeRoute()
    sent_ag = push(conn, to_ag, ag_session, Channel(ag_route), NOW, interrupt=False)
    append_native_input(native_transcript, ag_route.pushes[0][1])
    assert confirm_if_seen(conn, sent_ag, ag_session, None, NOW).state == "confirmed"

    claude_log = tmp_path / "claude.txt"
    claude_log.write_text("")
    claude_session = make_session("cl-1", harness="claude", transcript_path=claude_log)
    to_claude = insert_message(
        conn, make_message(2, target_kind="agent", target="ki", harness="antigravity")
    )
    sent_claude = push(
        conn,
        to_claude,
        claude_session,
        Channel(FakeRoute(echo=True), PlainTranscripts()),
        NOW,
        interrupt=False,
    )
    assert (
        confirm_if_seen(conn, sent_claude, claude_session, PlainTranscripts(), NOW).state
        == "confirmed"
    )
