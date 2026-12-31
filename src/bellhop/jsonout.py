import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from bellhop.errors import BellhopError
from bellhop.models import Attempt, Binding, Harness, Message, Session

SCHEMA_VERSION = 1


def ok_payload(warnings: Sequence[str], fields: Mapping[str, object]) -> dict[str, object]:
    return {"schema_version": SCHEMA_VERSION, "status": "ok", "warnings": list(warnings), **fields}


def error_payload(error: BellhopError) -> dict[str, object]:
    detail: dict[str, object] = {"code": error.code, "message": str(error)}
    if error.candidates is not None:
        detail["candidates"] = error.candidates
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "status": "error",
        "exit_code": error.exit_code,
        "error": detail,
    }
    if error.stored is not None:
        payload["message"] = message_object(error.stored)
    return {**payload, **error.fields}


def dumps(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def iso_utc(moment: datetime | None) -> str | None:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def message_object(message: Message) -> dict[str, object]:
    delivered = message.state in ("sent", "confirmed")
    kind, name = message.addressee
    is_agent = kind == "agent"
    held_for = message.target if message.target_kind == "session" else message.session_id
    return {
        "id": message.id,
        "key": message.key,
        "sender": message.sender,
        "urgency": message.urgency,
        "state": message.state,
        "degraded_from": message.degraded_from,
        "route": message.route or "none",
        "detail": message.detail,
        "created_at": iso_utc(message.created_at),
        "sent_at": iso_utc(message.sent_at) if delivered else None,
        "confirmed_at": iso_utc(message.confirmed_at),
        "target": {
            "kind": kind,
            "agent": name if is_agent else None,
            "session_id": held_for,
            "harness": message.harness,
            **(
                {
                    "process_generation": (
                        {"pid": message.generation.pid, "started_at": message.generation.started_at}
                        if message.generation
                        else None
                    )
                }
                if message.harness in ("antigravity", "opencode")
                else {}
            ),
            "title": message.title,
        },
    }


@dataclass(frozen=True)
class SessionRoute:
    name: str | None = None
    reachable: bool | None = None
    reason: str | None = None
    thread_status: str | None = None


def session_object(
    session: Session,
    *,
    agent: str | None,
    route: SessionRoute,
    pending: int,
) -> dict[str, object]:
    return {
        "session_id": session.session_id,
        "harness": session.harness,
        "title": session.title,
        "cwd": str(session.cwd) if session.cwd else None,
        "phase": session.phase,
        "observed_at": iso_utc(session.observed_at),
        "agent": agent,
        "reachable": route.reachable is True,
        "reachability_checked": route.reachable is not None,
        "route": route.name,
        "reason": route.reason,
        "pending": pending,
        **({"thread_status": route.thread_status} if route.thread_status is not None else {}),
    }


def binding_object(binding: Binding | None) -> dict[str, object] | None:
    if binding is None:
        return None
    return {
        "state": binding.state,
        "session_id": binding.session_id,
        "cause": binding.cause,
        "detail": binding.detail,
    }


def agent_object(
    name: str,
    harness: Harness | None,
    *,
    configured: bool,
    binding: Binding | None,
    waiting: int = 0,
) -> dict[str, object]:
    return {
        "agent": name,
        "harness": harness,
        "configured": configured,
        "binding": binding_object(binding),
        "waiting": waiting,
    }


def attempt_object(attempt: Attempt) -> dict[str, object]:
    return {
        "agent": attempt.agent,
        "attempt_id": attempt.attempt_id,
        "harness": attempt.harness,
        "state": attempt.state,
        "session_id": attempt.session_id,
        "marker": attempt.marker,
        "deadline": iso_utc(attempt.deadline),
        "reason": attempt.reason,
    }


def check_object(name: str, ok: bool, detail: str) -> dict[str, object]:
    return {"name": name, "ok": ok, "detail": detail}


def integration_object(harness: str, file: Path | None, **extra: object) -> dict[str, object]:
    fields = {key: str(value) if isinstance(value, Path) else value for key, value in extra.items()}
    return {"harness": harness, "file": str(file) if file else None, **fields}


def whoami_object(session: Session, agent: str | None) -> dict[str, object]:
    return {
        "session_id": session.session_id,
        "harness": session.harness,
        "title": session.title,
        "agent": agent,
    }
