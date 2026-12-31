import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from bellhop.codex_rpc import RpcError, ThreadInfo, connect
from bellhop.config import Config
from bellhop.launch import THREAD_PROBE_SECONDS, sole_empty_thread, started_since
from bellhop.models import Attempt, Binding, Session
from bellhop.store import ATTEMPT_EXPIRED_REASON
from bellhop.transcripts.antigravity import opens_with


@dataclass(frozen=True)
class Surroundings:
    sessions: Sequence[Session]
    bindings: Sequence[Binding]
    config: Config


def expired(attempt: Attempt, now: datetime) -> bool:
    return attempt.state == "starting" and now >= attempt.deadline


def seen_at(attempt: Attempt, now: datetime) -> Attempt:
    if expired(attempt, now):
        return replace(attempt, state="failed", reason=ATTEMPT_EXPIRED_REASON)
    return attempt


def same_request(attempt: Attempt, deadline: datetime, session_id: str | None) -> bool:
    announced = attempt.session_id if attempt.marker is None else None
    return (attempt.deadline, announced) == (deadline, session_id)


def server_threads(socket: Path) -> list[ThreadInfo]:
    try:
        with connect(socket, THREAD_PROBE_SECONDS) as client:
            return [client.thread_info(thread) for thread in client.loaded()]
    except (OSError, RpcError, ValueError):
        return []


def marked_threads(
    threads: Sequence[ThreadInfo], marker: str, *, before_text: bool
) -> tuple[str, ...]:
    marked = tuple(
        thread.id
        for thread in threads
        if not thread.has_parent
        and thread.ephemeral is not True
        and (thread.preview or "").startswith(marker)
    )
    sole = sole_empty_thread(threads) if before_text and not marked else None
    return (sole,) if sole is not None else marked


def in_agent_cwd(session: Session, agent: str, config: Config) -> bool:
    configured = config.agents.get(agent)
    if configured is None or configured.cwd is None:
        return True
    return session.cwd is not None and os.path.realpath(session.cwd) == os.path.realpath(
        configured.cwd
    )


def marked_conversations(attempt: Attempt, marker: str, around: Surroundings) -> tuple[str, ...]:
    bound = {
        binding.session_id
        for binding in around.bindings
        if binding.state == "live" and binding.agent != attempt.agent
    }
    return tuple(
        session.session_id
        for session in around.sessions
        if session.harness == attempt.harness
        and session.session_id not in bound
        and started_since(session, attempt.announced_at)
        and in_agent_cwd(session, attempt.agent, around.config)
        and opens_with(session, marker)
    )


def candidates(
    attempt: Attempt, around: Surroundings, *, before_text: bool = False
) -> tuple[str, ...]:
    if attempt.marker is None:
        return (attempt.session_id,) if attempt.session_id is not None else ()
    if attempt.app_server_socket is not None:
        threads = server_threads(Path(attempt.app_server_socket))
        return marked_threads(threads, attempt.marker, before_text=before_text)
    return marked_conversations(attempt, attempt.marker, around)


def external_agent(
    session: Session, attempts: Sequence[Attempt], around: Surroundings
) -> str | None:
    matches = [
        attempt.agent
        for attempt in attempts
        if attempt.harness == session.harness
        and candidates(attempt, around, before_text=True) == (session.session_id,)
    ]
    return matches[0] if len(matches) == 1 else None
