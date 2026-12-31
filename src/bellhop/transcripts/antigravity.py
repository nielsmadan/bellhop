import hashlib
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from bellhop.models import Session

LIMIT = 64 * 1024 * 1024
CHUNK = 64 * 1024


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


def _within_limit(handle: BinaryIO, remaining: int) -> bool:
    while remaining > 0:
        chunk = handle.read(min(CHUNK, remaining))
        if not chunk:
            return True
        remaining -= len(chunk)
    return not handle.read(1)


def _scan_lines(
    handle: BinaryIO,
    limit: int,
    match: Callable[[Mapping[str, object]], bool],
    *,
    require_within_limit: bool,
) -> bool:
    remaining = limit
    parts: list[bytes] = []
    while remaining > 0:
        chunk = handle.read(min(CHUNK, remaining))
        if not chunk:
            return False
        remaining -= len(chunk)
        start = 0
        while (newline := chunk.find(b"\n", start)) != -1:
            segment = chunk[start:newline]
            if parts:
                parts.append(segment)
                line = b"".join(parts)
                parts.clear()
            else:
                line = segment
            record = json.loads(line)
            if isinstance(record, dict) and match(record):
                return _within_limit(handle, remaining) if require_within_limit else True
            start = newline + 1
        if start < len(chunk):
            parts.append(chunk[start:] if start else chunk)
    return False


def _matches_prefix(handle: BinaryIO, offset: int, digest: str) -> bool:
    hasher = hashlib.sha256()
    remaining = offset
    while remaining > 0:
        chunk = handle.read(min(CHUNK, remaining))
        if not chunk:
            return False
        hasher.update(chunk)
        remaining -= len(chunk)
    return hasher.hexdigest() == digest


def _has_prefix(record: Mapping[str, object], wanted: str) -> bool:
    content = _explicit_input(record)
    return content is not None and content.startswith(wanted)


def has_prompt_prefix(session: Session, message_prefix: str) -> bool:
    path = root_path(session)
    if path is None:
        return False
    wanted = f"<USER_REQUEST>\n{message_prefix}"
    try:
        with path.open("rb") as handle:
            return _scan_lines(
                handle,
                LIMIT,
                lambda record: _has_prefix(record, wanted),
                require_within_limit=False,
            )
    except (OSError, ValueError, RecursionError):
        return False


def opens_with(session: Session, marker: str) -> bool:
    path = root_path(session)
    if path is None:
        return False
    first: list[str] = []

    def is_input(record: Mapping[str, object]) -> bool:
        content = _explicit_input(record)
        first.extend([] if content is None else [content])
        return content is not None

    try:
        with path.open("rb") as handle:
            _scan_lines(handle, LIMIT, is_input, require_within_limit=False)
    except (OSError, ValueError, RecursionError):
        return False
    return bool(first) and first[0].startswith(f"<USER_REQUEST>\n{marker}")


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
    hasher = hashlib.sha256()
    total = 0
    last = b""
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(min(CHUNK, LIMIT + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > LIMIT:
                    return None
                hasher.update(chunk)
                last = chunk[-1:]
    except OSError:
        return None
    if total and last != b"\n":
        return None
    return path, total, hasher.hexdigest()


def contains_input(path: Path, offset: int, digest: str, envelope: str) -> bool:
    if not 0 <= offset <= LIMIT:
        return False
    try:
        with path.open("rb") as handle:
            if not _matches_prefix(handle, offset, digest):
                return False
            return _scan_lines(
                handle,
                LIMIT,
                lambda record: recorded_input(record, envelope),
                require_within_limit=True,
            )
    except (OSError, ValueError, RecursionError):
        return False
