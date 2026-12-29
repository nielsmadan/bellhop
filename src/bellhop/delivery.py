import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from bellhop.envelope import prefix, render
from bellhop.models import Harness, Message, PushResult, Session, Urgency
from bellhop.routes import Route
from bellhop.store import (
    LAUNCH_ROUTE,
    Push,
    claim,
    confirm,
    get_message,
    holds_for_session,
    record_outcome,
    set_degraded,
)
from bellhop.transcripts import TranscriptReader
from bellhop.transcripts.antigravity import checkpoint, contains_input, has_prompt_prefix, root_path
from bellhop.transcripts.opencode import OpenCodeReader, encode_cursor

BUSY_PHASES = frozenset({"permission", "compacting", "unknown"})
# bellhop keeps an idle text this long before the harness queues it, in case the phase is wrong.
HOLD_LIMITS: Mapping[Harness, timedelta] = {
    "claude": timedelta(minutes=30),
    "pi": timedelta(minutes=60),
}


@dataclass(frozen=True)
class Channel:
    route: Route
    reader: TranscriptReader | None = None


@dataclass(frozen=True)
class Mode:
    interrupt: bool
    degraded_from: Urgency | None


@dataclass(frozen=True)
class Plan:
    push: bool
    interrupt: bool
    degraded_from: Urgency | None


def new_id() -> str:
    return f"bh_{secrets.token_hex(6)}"


def holds_idle(route: Route, session: Session) -> bool:
    return route.queues_until_idle and session.harness in HOLD_LIMITS


def turn_ended(session: Session) -> bool:
    return session.phase == "idle" or (session.phase == "working" and session.background_tasks > 0)


def overdue(session: Session, waiting: Message, now: datetime) -> bool:
    return now - waiting.created_at >= HOLD_LIMITS[session.harness]


def ready_for_idle(route: Route, session: Session) -> bool:
    if route.queues_until_idle and not holds_idle(route, session):
        return True
    busy = route.busy(session)
    return busy is False or (busy is None and turn_ended(session))


def push_mode(urgency: Urgency, route: Route) -> Mode:
    if urgency != "now":
        return Mode(interrupt=False, degraded_from=None)
    if route.can_interrupt:
        return Mode(interrupt=True, degraded_from=None)
    return Mode(interrupt=False, degraded_from="now")


def plan_send(urgency: Urgency, route: Route, session: Session, *, older_pending: bool) -> Plan:
    if urgency == "hold":
        return Plan(push=False, interrupt=False, degraded_from=None)
    mode = push_mode(urgency, route)
    if older_pending:
        return Plan(push=False, interrupt=mode.interrupt, degraded_from=mode.degraded_from)
    ready = mode.interrupt or ready_for_idle(route, session)
    return Plan(push=ready, interrupt=mode.interrupt, degraded_from=mode.degraded_from)


def drainer_may_push(route: Route, session: Session, urgency: Urgency) -> bool:
    if session.phase in BUSY_PHASES:
        return False
    return push_mode(urgency, route).interrupt or ready_for_idle(route, session)


def _opencode_capture(
    session: Session,
    route_name: str,
    reader: TranscriptReader | None,
    waiting: int,
) -> Push:
    generation = session.generation
    captured = (
        reader.checkpoint(session)
        if generation is not None and isinstance(reader, OpenCodeReader)
        else None
    )
    if captured is not None:
        return Push(
            session.session_id,
            route_name,
            captured[0],
            None,
            generation,
            encode_cursor(captured[1], None),
            waiting,
            harness="opencode",
        )
    return Push(session.session_id, route_name, None, None, generation, harness="opencode")


def push(
    conn: sqlite3.Connection,
    message: Message,
    session: Session,
    channel: Channel,
    now: datetime,
    *,
    interrupt: bool,
) -> Message:
    route, reader = channel.route, channel.reader
    waiting = holds_for_session(conn, session.session_id)
    if session.harness == "opencode":
        capture = _opencode_capture(session, route.name, reader, waiting)
    else:
        offset = reader.size(session) if reader is not None else None
        transcript = reader.path(session) if reader is not None and offset is not None else None
        generation = session.generation if session.harness == "antigravity" else None
        native = checkpoint(session) if generation is not None else None
        capture = (
            Push(
                session.session_id,
                route.name,
                native[1],
                native[0],
                generation,
                native[2],
                waiting,
                harness=session.harness,
            )
            if native is not None
            else Push(
                session.session_id,
                route.name,
                offset,
                transcript,
                generation,
                harness=session.harness,
            )
        )
    if not claim(conn, message.id, capture, now):
        return get_message(conn, message.id)
    text = render(message.id, message.sender, message.body, waiting)
    try:
        result = route.push(session, text, interrupt=interrupt)
    except Exception as error:  # noqa: BLE001
        result = PushResult("unknown", f"push raised {type(error).__name__}: {error}")
    return record_outcome(conn, message.id, result, now)


def push_waiting(
    conn: sqlite3.Connection, message: Message, session: Session, channel: Channel, now: datetime
) -> Message:
    mode = push_mode(message.urgency, channel.route)
    if mode.degraded_from is not None:
        message = set_degraded(conn, message.id, mode.degraded_from)
    return push(conn, message, session, channel, now, interrupt=mode.interrupt)


def seen(message: Message, session: Session, reader: TranscriptReader | None) -> bool:
    if message.transcript_offset is None:
        return False
    if message.harness == "antigravity" or session.harness == "antigravity":
        if not (
            message.harness == session.harness
            and message.session_id == session.session_id
            and (message.target_kind == "agent" or message.target == session.session_id)
            and message.generation is not None
            and message.generation == session.generation
            and message.transcript is not None
            and message.transcript == root_path(session)
        ):
            return False
        if message.route == LAUNCH_ROUTE:
            return has_prompt_prefix(session, prefix(message.id))
        return (
            message.transcript_prefix is not None
            and message.envelope_waiting is not None
            and contains_input(
                message.transcript,
                message.transcript_offset,
                message.transcript_prefix,
                render(message.id, message.sender, message.body, message.envelope_waiting),
            )
        )
    if message.harness == "opencode" or session.harness == "opencode":
        if not (
            message.harness == session.harness
            and message.session_id == session.session_id
            and (message.target_kind == "agent" or message.target == session.session_id)
            and message.generation is not None
            and message.generation == session.generation
            and message.transcript_prefix is not None
            and message.envelope_waiting is not None
            and isinstance(reader, OpenCodeReader)
        ):
            return False
        return reader.confirm(
            session,
            message.transcript_prefix,
            render(message.id, message.sender, message.body, message.envelope_waiting),
        )
    if reader is None:
        return False
    return reader.contains(
        session,
        prefix(message.id),
        since=message.transcript_offset,
        path=message.transcript,
        prompted=message.route == LAUNCH_ROUTE,
    )


def confirm_if_seen(
    conn: sqlite3.Connection,
    message: Message,
    session: Session,
    reader: TranscriptReader | None,
    now: datetime,
) -> Message:
    if message.state == "sent" and seen(message, session, reader):
        return confirm(conn, message.id, now)
    return message
