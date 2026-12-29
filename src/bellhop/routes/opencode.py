import contextlib
import json
import re
import socket
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from bellhop.codex_rpc import owned_socket
from bellhop.errors import BellhopError, RuntimeDirAbsent, is_own_socket_refusal, is_refusal_errno
from bellhop.models import PushOutcome, PushResult, Session
from bellhop.routes.unix import (
    OUTCOMES,
    WIRE,
    deliver_header,
    endpoint_path,
    read_reply,
    remaining,
)
from bellhop.text import reason

NAME = "opencode-plugin"
PROBE_SECONDS = 0.5
PUSH_SECONDS = 2.0
MEMO_SECONDS = 1.0
SESSION_ID_RE = re.compile(r"^ses[A-Za-z0-9_-]+$")
TERMINAL_ERRORS = frozenset(
    {
        "session_not_found",
        "child_session",
        "archived_session",
        "inactive_location",
        "invalid_session",
        "session_mismatch",
    }
)
SETUP_HINT = "export the opencode plugin (`bellhop integration show opencode`) and restart opencode"
UPGRADE_HINT = "export the integration again: bellhop integration export opencode --to <dir>"
NO_PID = "hooklinesinker reports no pid for this opencode session"
NO_GENERATION = "hooklinesinker reports no process start time for this opencode session"

type LookupState = Literal["answers", "unpublished", "broken"]


@dataclass(frozen=True)
class Lookup:
    state: LookupState
    detail: str
    error_code: str | None = None


@dataclass(frozen=True)
class _Exchange:
    outcome: PushOutcome
    detail: str
    absent: bool = False
    local_error: bool = False


def peer_pid(conn: socket.socket) -> int | None:
    if sys.platform not in ("darwin", "linux"):
        return None
    try:
        if sys.platform == "darwin":
            # SOL_LOCAL and LOCAL_PEERPID are absent from Python's macOS socket constants.
            return int(conn.getsockopt(0, 2))
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
        pid, _, _ = struct.unpack("iII", creds)
        return int(pid)
    except OSError:
        return None


def _parse_line(line: str) -> tuple[PushOutcome, str]:
    word, _, detail = line.strip().partition(" ")
    outcome = OUTCOMES.get(word)
    if outcome is None:
        return "unknown", f"unrecognized reply: {line.strip()[:200]}"
    return outcome, detail


def _parse_json(text: str) -> dict[str, object] | None:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _int_field(value: object) -> int | None:
    return value if type(value) is int else None


def _str_field(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _send_on_socket(
    target: Path,
    path: Path,
    expected_pid: int,
    payload: bytes,
    *,
    timeout: float,
    on_refusal: Callable[[str], None] | None = None,
) -> _Exchange:
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX) as conn:
        try:
            conn.settimeout(remaining(deadline))
            conn.connect(str(target))
        except OSError as error:
            if on_refusal is not None and is_own_socket_refusal(path, error):
                on_refusal(f"{path}: {reason(error)}")
            return _Exchange("busy", f"endpoint not listening: {reason(error)}")
        actual = peer_pid(conn)
        if actual is None or actual <= 0:
            return _Exchange(
                "rejected",
                f"cannot verify peer pid for opencode plugin at {path}",
                local_error=True,
            )
        if actual != expected_pid:
            return _Exchange(
                "rejected",
                f"opencode plugin at {path} is served by pid {actual}, expected {expected_pid}",
                local_error=True,
            )
        try:
            conn.settimeout(remaining(deadline))
            conn.sendall(payload)
        except OSError as error:
            return _Exchange("busy", f"the write did not finish: {reason(error)}")
        with contextlib.suppress(OSError):
            conn.shutdown(socket.SHUT_WR)
        try:
            reply = read_reply(conn, deadline)
        except TimeoutError:
            return _Exchange("unknown", f"no reply within {timeout:g}s")
        except OSError as error:
            return _Exchange("unknown", f"connection dropped after the write: {error}")
    if not reply:
        return _Exchange("unknown", "connection dropped after the write")
    outcome, detail = _parse_line(reply)
    return _Exchange(outcome, detail)


def _exchange_verified(
    path: Path,
    expected_pid: int,
    header: str,
    body: str,
    *,
    timeout: float,
    on_refusal: Callable[[str], None] | None = None,
) -> _Exchange:
    try:
        target = owned_socket(path)
    except FileNotFoundError:
        return _Exchange("busy", f"no bellhop plugin listens at {path}; {SETUP_HINT}", absent=True)
    except ConnectionError as error:
        return _Exchange(
            "rejected", f"opencode plugin socket cannot be used: {error}", local_error=True
        )
    except OSError as error:
        if on_refusal is not None and is_refusal_errno(error):
            on_refusal(f"{path}: {reason(error)}")
        return _Exchange("busy", f"opencode plugin socket cannot be read: {reason(error)}")
    return _send_on_socket(
        target,
        path,
        expected_pid,
        f"{header}\n{body}".encode(),
        timeout=timeout,
        on_refusal=on_refusal,
    )


def _probe_error(path: Path, detail: str) -> Lookup:
    code, _, rest = detail.partition(" ")
    if code == "session_not_found":
        return Lookup("broken", f"opencode plugin at {path} has no session {rest}", code)
    if code == "child_session":
        return Lookup(
            "broken",
            f"opencode session is a child of {rest}, not a root conversation",
            code,
        )
    if code == "archived_session":
        return Lookup("broken", f"opencode session {rest} is archived", code)
    if code == "inactive_location":
        return Lookup(
            "broken",
            f"opencode plugin at {path} does not serve location {rest}",
            code,
        )
    if code == "unknown" and rest.startswith("header probe"):
        return Lookup(
            "broken",
            f"the plugin at {path} speaks another wire version; {UPGRADE_HINT}",
            "wire_version",
        )
    return Lookup("broken", f"opencode plugin at {path} refused: {detail}", code or None)


def probe(
    path: Path,
    pid: int,
    session_id: str,
    *,
    on_refusal: Callable[[str], None] | None = None,
) -> Lookup:
    ex = _exchange_verified(
        path, pid, f"probe {session_id}", "", timeout=PROBE_SECONDS, on_refusal=on_refusal
    )
    if ex.absent:
        return Lookup("unpublished", ex.detail)
    if ex.local_error:
        return Lookup("broken", ex.detail)
    if ex.outcome == "rejected":
        return _probe_error(path, ex.detail)
    if ex.outcome != "accepted":
        return Lookup("broken", f"the plugin at {path} did not answer: {ex.detail}")
    word, _, payload = ex.detail.partition(" ")
    fields = _parse_json(payload) if word == "root" else None
    if fields is None:
        return Lookup("broken", f"the plugin at {path} gave an unreadable probe reply")
    wire = _int_field(fields.get("wire"))
    if wire != WIRE:
        return Lookup(
            "broken",
            f"the plugin at {path} speaks bellhop wire {wire}, this bellhop wire {WIRE}; "
            f"{UPGRADE_HINT}",
            "wire_version",
        )
    reported_pid = _int_field(fields.get("pid"))
    reported_session = _str_field(fields.get("session"))
    if reported_pid != pid or reported_session != session_id:
        return Lookup(
            "broken",
            f"the plugin at {path} answered for pid {reported_pid} session {reported_session}",
            "session_mismatch",
        )
    return Lookup("answers", f"opencode plugin at {path} answers for {session_id}")


@dataclass
class OpenCodeProbes:
    clock: Callable[[], float] = time.monotonic
    # Always key by (path, session_id): multiple OpenCode roots share one server PID and socket.
    asked: dict[tuple[Path, str], tuple[float, Lookup]] = field(default_factory=dict)
    on_refusal: Callable[[str], None] | None = field(default=None, compare=False)

    def look(self, path: Path, pid: int, session_id: str) -> Lookup:
        now = self.clock()
        self.asked = {key: hit for key, hit in self.asked.items() if now - hit[0] < MEMO_SECONDS}
        key = (path, session_id)
        if key not in self.asked:
            found = probe(path, pid, session_id, on_refusal=self.on_refusal)
            self.asked[key] = (self.clock(), found)
        return self.asked[key][1]


def _parse_push_reply(detail: str, session_id: str) -> PushResult:
    fields = _parse_json(detail)
    if fields is None:
        return PushResult(
            "unknown", f"the plugin gave an unreadable delivery reply: {detail[:120]}"
        )
    delivery = _str_field(fields.get("delivery"))
    native_id = _str_field(fields.get("id"))
    reported = _str_field(fields.get("session"))
    if delivery not in ("queue", "steer") or native_id is None or reported != session_id:
        return PushResult("unknown", f"unexpected delivery reply for {session_id}: {detail[:120]}")
    return PushResult("accepted", delivery, native_id=native_id)


def _parse_checkpoint(detail: str) -> tuple[int, str | None] | None:
    word, _, payload = detail.partition(" ")
    fields = _parse_json(payload) if word == "checkpoint" else None
    if fields is None:
        return None
    count = _int_field(fields.get("count"))
    last_id = fields.get("last_id")
    if count is None or count < 0:
        return None
    if last_id is not None and (not isinstance(last_id, str) or not last_id):
        return None
    if (count == 0) != (last_id is None):
        return None
    return count, last_id


@dataclass(frozen=True)
class OpenCodeRoute:
    runtime_dir: Callable[[], Path]
    probes: OpenCodeProbes = field(default_factory=OpenCodeProbes, compare=False)
    name: str = field(default=NAME, init=False)
    can_interrupt: bool = field(default=True, init=False)
    queues_until_idle: bool = field(default=True, init=False)

    def _validated(self, session: Session) -> tuple[int, str] | Lookup:
        if session.pid is None:
            return Lookup("broken", NO_PID)
        if session.generation is None:
            return Lookup("broken", NO_GENERATION)
        if not SESSION_ID_RE.fullmatch(session.session_id):
            return Lookup(
                "broken",
                f"'{session.session_id}' is not a valid opencode session id",
                "invalid_session",
            )
        return session.pid, session.session_id

    def _candidate(self, pid: int) -> tuple[Path, bool]:
        try:
            directory = self.runtime_dir()
        except RuntimeDirAbsent as error:
            return endpoint_path(error.path, "opencode", pid), False
        return endpoint_path(directory, "opencode", pid), True

    def lookup(self, session: Session) -> Lookup:
        checked = self._validated(session)
        if isinstance(checked, Lookup):
            return checked
        pid, session_id = checked
        path, available = self._candidate(pid)
        if not available:
            return Lookup("unpublished", f"no bellhop plugin listens at {path}; {SETUP_HINT}")
        return self.probes.look(path, pid, session_id)

    def reachable(self, session: Session) -> bool:
        return self.lookup(session).state == "answers"

    def obstacle(self, session: Session) -> str:
        return self.lookup(session).detail

    def replaced(self, session: Session) -> bool:
        return self.lookup(session).error_code in TERMINAL_ERRORS

    def busy(self, session: Session) -> bool | None:
        return None

    def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
        checked = self._validated(session)
        if isinstance(checked, Lookup):
            return PushResult("rejected" if checked.error_code else "busy", checked.detail)
        pid, session_id = checked
        path, available = self._candidate(pid)
        if not available:
            return PushResult("busy", f"no bellhop plugin listens at {path}; {SETUP_HINT}")
        header = deliver_header("interrupt" if interrupt else "boundary", session_id, text)
        ex = _exchange_verified(
            path,
            pid,
            header,
            text,
            timeout=PUSH_SECONDS,
            on_refusal=self.probes.on_refusal,
        )
        if ex.outcome == "accepted":
            return _parse_push_reply(ex.detail, session_id)
        return PushResult(ex.outcome, ex.detail)

    def checkpoint(self, session: Session) -> tuple[int, str | None] | None:
        checked = self._validated(session)
        if isinstance(checked, Lookup):
            return None
        pid, session_id = checked
        try:
            path, available = self._candidate(pid)
        except BellhopError:
            return None
        if not available:
            return None
        ex = _exchange_verified(
            path,
            pid,
            f"checkpoint {session_id}",
            "",
            timeout=PROBE_SECONDS,
            on_refusal=self.probes.on_refusal,
        )
        if ex.outcome != "accepted":
            return None
        return _parse_checkpoint(ex.detail)

    def confirm(
        self,
        session: Session,
        after_id: str | None,
        native_id: str | None,
        envelope: str,
    ) -> bool:
        checked = self._validated(session)
        if isinstance(checked, Lookup):
            return False
        pid, session_id = checked
        try:
            path, available = self._candidate(pid)
        except BellhopError:
            return False
        if not available:
            return False
        payload = json.dumps(
            {"after_id": after_id, "native_id": native_id, "envelope": envelope},
            ensure_ascii=False,
        )
        header = f"confirm {session_id} {len(payload.encode())}"
        ex = _exchange_verified(
            path,
            pid,
            header,
            payload,
            timeout=PROBE_SECONDS,
            on_refusal=self.probes.on_refusal,
        )
        if ex.outcome != "accepted":
            return False
        fields = _parse_json(ex.detail)
        if fields is None or fields.get("confirmed") is not True:
            return False
        matched_id = _str_field(fields.get("id"))
        if matched_id is None:
            return False
        return native_id is None or matched_id == native_id
