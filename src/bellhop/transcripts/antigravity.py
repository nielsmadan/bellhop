import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from bellhop.models import Session

LIMIT = 8 * 1024 * 1024


def _explicit_input(record: Mapping[str, object]) -> str | None:
    content = record.get("content")
    if (
        record.get("type") != "USER_INPUT"
        or record.get("source") != "USER_EXPLICIT"
        or record.get("status") != "DONE"
        or not isinstance(content, str)
    ):
        return None
    return content


def recorded_input(record: Mapping[str, object], envelope: str) -> bool:
    content = _explicit_input(record)
    if content is None:
        return False
    request = f"<USER_REQUEST>\n{envelope}\n</USER_REQUEST>"
    return content == request or content.startswith(f"{request}\n<ADDITIONAL_METADATA>\n")


def has_prompt_prefix(session: Session, message_prefix: str) -> bool:
    path = root_path(session)
    if path is None:
        return False
    try:
        with path.open("rb") as handle:
            data = handle.read(LIMIT + 1)
        if len(data) > LIMIT:
            return False
        wanted = f"<USER_REQUEST>\n{message_prefix}"
        for line in data.split(b"\n")[:-1]:
            record = json.loads(line)
            content = _explicit_input(record) if isinstance(record, dict) else None
            if content is not None and content.startswith(wanted):
                return True
    except (OSError, ValueError, RecursionError):
        return False
    return False


def root_path(session: Session) -> Path | None:
    path = session.transcript_path
    try:
        canonical = str(UUID(session.session_id))
        if path is None or canonical != session.session_id or not path.is_absolute():
            return None
        suffix = ("brain", canonical, ".system_generated", "logs", "transcript_full.jsonl")
        if path.parts[-5:] != suffix or path.resolve(strict=True) != path or not path.is_file():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return path


def checkpoint(session: Session) -> tuple[Path, int, str] | None:
    path = root_path(session)
    if path is None:
        return None
    try:
        with path.open("rb") as handle:
            data = handle.read(LIMIT + 1)
    except OSError:
        return None
    if len(data) > LIMIT or (data and not data.endswith(b"\n")):
        return None
    return path, len(data), hashlib.sha256(data).hexdigest()


def contains_input(path: Path, offset: int, digest: str, envelope: str) -> bool:
    if not 0 <= offset <= LIMIT:
        return False
    try:
        with path.open("rb") as handle:
            prefix = handle.read(offset)
            if len(prefix) != offset or hashlib.sha256(prefix).hexdigest() != digest:
                return False
            tail = handle.read(LIMIT + 1)
        if len(tail) > LIMIT:
            return False
        for line in tail.split(b"\n")[:-1]:
            record = json.loads(line)
            if isinstance(record, dict) and recorded_input(record, envelope):
                return True
    except (OSError, ValueError, RecursionError):
        return False
    return False
