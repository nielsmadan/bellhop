import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from bellhop.models import Session

type CheckpointFn = Callable[[Session], tuple[int, str | None] | None]
type ConfirmFn = Callable[[Session, str | None, str | None, str], bool]


def encode_cursor(after_id: str | None, native_id: str | None) -> str:
    return json.dumps({"after_id": after_id, "native_id": native_id}, separators=(",", ":"))


def decode_cursor(text: str) -> tuple[str | None, str | None] | None:
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    after_id = raw.get("after_id")
    native_id = raw.get("native_id")
    if after_id is not None and (not isinstance(after_id, str) or not after_id):
        return None
    if native_id is not None and (not isinstance(native_id, str) or not native_id):
        return None
    return after_id, native_id


@runtime_checkable
class OpenCodeReader(Protocol):
    def checkpoint(self, session: Session) -> tuple[int, str | None] | None: ...

    def confirm(self, session: Session, cursor: str, envelope: str) -> bool: ...


@dataclass(frozen=True)
class OpenCodeTranscripts:
    checkpoint_fn: CheckpointFn
    confirm_fn: ConfirmFn

    def path(self, session: Session) -> Path | None:
        return None

    def size(self, session: Session) -> int | None:
        return None

    def contains(
        self,
        session: Session,
        prefix: str,
        *,
        since: int,
        path: Path | None = None,
        prompted: bool = False,
    ) -> bool:
        return False

    def checkpoint(self, session: Session) -> tuple[int, str | None] | None:
        return self.checkpoint_fn(session)

    def confirm(self, session: Session, cursor: str, envelope: str) -> bool:
        decoded = decode_cursor(cursor)
        if decoded is None:
            return False
        after_id, native_id = decoded
        return self.confirm_fn(session, after_id, native_id, envelope)
