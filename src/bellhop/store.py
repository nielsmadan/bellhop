import json
import os
import shutil
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from bellhop.codes import STORE_ERROR
from bellhop.errors import BellhopError
from bellhop.files import drop_planted, open_private
from bellhop.models import (
    Attempt,
    Binding,
    Harness,
    Message,
    MessageState,
    ProcessGeneration,
    PushOutcome,
    PushResult,
    TargetKind,
    Urgency,
    WakeRequest,
)

SCHEMA_VERSION = 3
BUSY_TIMEOUT_SECONDS = 30.0
WAL_RETRY_SECONDS = 0.05
SNAPSHOT_ATTEMPTS = 3
COPY_CHUNK_BYTES = 1024 * 1024
FILE_NAME = "bellhop.sqlite"
EXPIRED_DETAIL = "expired"
GONE_DETAIL = "session gone"
REPLACED_DETAIL = "session replaced in its process"
STARTED_DETAIL = "started with this prompt"
UNKNOWN_DETAIL = "outcome unknown"
ATTEMPT_EXPIRED_REASON = "the deadline passed before the start completed"
ABANDONED_DETAIL = "start abandoned: the agent's binding changed while it was starting"
OPENED_DETAIL = "prompt passed to tmux"
LAUNCH_ROUTE = "launch"
SETTLED_DETAIL = "settled before delivery"
NATIVE_RECEIPT_HARNESSES = frozenset({"antigravity", "opencode"})

V1 = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE messages (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  key TEXT UNIQUE,
  target_kind TEXT NOT NULL CHECK (target_kind IN ('session', 'agent')),
  target TEXT NOT NULL,
  harness TEXT,
  title TEXT,
  sender TEXT NOT NULL,
  body TEXT NOT NULL,
  urgency TEXT NOT NULL CHECK (urgency IN ('now', 'idle', 'hold')),
  degraded_from TEXT CHECK (degraded_from IN ('now', 'idle')),
  wake INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL CHECK (state IN ('pending', 'sending', 'sent', 'confirmed', 'read', 'failed')),
  route TEXT,
  detail TEXT,
  session_id TEXT,
  transcript_offset INTEGER,
  created_at TEXT NOT NULL,
  sent_at TEXT,
  confirmed_at TEXT
)""",
    "CREATE INDEX messages_target ON messages (target_kind, target, state)",
    """CREATE TABLE bindings (
  agent TEXT PRIMARY KEY,
  harness TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('starting', 'live', 'failed')),
  session_id TEXT,
  pid INTEGER,
  process_started_at TEXT,
  app_server_socket TEXT,
  app_server_pid INTEGER,
  tmux_target TEXT,
  cause TEXT,
  detail TEXT,
  updated_at TEXT NOT NULL
)""",
)
V2 = (
    "ALTER TABLE messages ADD COLUMN finished_at TEXT",
    """UPDATE messages SET finished_at = coalesce(confirmed_at, sent_at, created_at)
    WHERE state IN ('confirmed', 'read', 'failed')""",
    """CREATE INDEX messages_open ON messages (state, seq)
    WHERE state IN ('pending', 'sending', 'sent')""",
)
V3 = ("ALTER TABLE messages ADD COLUMN transcript TEXT",)
MIGRATIONS: tuple[tuple[str, ...], ...] = (V1, V2, V3)
RECEIPTS = """CREATE TABLE antigravity_receipts (
    seq INTEGER PRIMARY KEY REFERENCES messages(seq) ON DELETE CASCADE,
    target_pid INTEGER NOT NULL, target_started_at TEXT NOT NULL,
    root_path TEXT, root_offset INTEGER, transcript_prefix TEXT, envelope_waiting INTEGER
)"""
# Unmodified v3 writers also pass this fence. Only the winning new claim reinstalls a pin.
CLAIM_FENCE = """CREATE TRIGGER invalidate_receipt_on_claim AFTER UPDATE OF state ON messages
    WHEN NEW.state = 'sending' BEGIN
        DELETE FROM antigravity_receipts WHERE seq = NEW.seq;
    END"""
ATTEMPTS = """CREATE TABLE start_attempts (
    agent TEXT NOT NULL, attempt_id TEXT NOT NULL, harness TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('starting', 'live', 'failed')),
    session_id TEXT, marker TEXT, app_server_socket TEXT, deadline TEXT NOT NULL,
    announced_at TEXT NOT NULL, reason TEXT, PRIMARY KEY (agent, attempt_id)
)"""
HANDOFFS = """CREATE TABLE start_handoffs (
    seq INTEGER PRIMARY KEY REFERENCES messages(seq) ON DELETE CASCADE,
    handed_from TEXT NOT NULL
)"""
WAKE_REQUESTS = """CREATE TABLE wake_requests (
    agent TEXT NOT NULL,
    request_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'invoking', 'deferred', 'started', 'done', 'failed')),
    attempt_id TEXT,
    deadline TEXT,
    retry_at TEXT,
    reason TEXT,
    detail TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (agent, request_id)
)"""
WAKE_REQUESTS_ACTIVE = """CREATE UNIQUE INDEX wake_requests_active
    ON wake_requests (agent)
    WHERE state IN ('queued', 'invoking', 'deferred', 'started')"""
ACTIVE_WAKE_STATES = "('queued', 'invoking', 'deferred', 'started')"
WAKE_TIMEOUT_REASON = "invocation timed out or drainer exited before reply"
PARKED_TARGET = "agent || '/' || attempt_id"
ENDED_WAITS = f"""SELECT seq, 'start failed: attempt ' || attempt_id || ': '
    || CASE start_attempts.state WHEN 'failed' THEN reason ELSE ? END AS detail
    FROM start_attempts JOIN messages ON target_kind = 'agent' AND target = {PARKED_TARGET}
    WHERE messages.state = 'pending' AND (start_attempts.state = 'failed'
        OR (start_attempts.state = 'starting' AND deadline <= ?))"""
# Older builds do not know attempts; this stops their launch before it opens a second session.
LAUNCH_FENCE = """CREATE TRIGGER refuse_launch_during_attempt BEFORE INSERT ON bindings
    WHEN NEW.state = 'starting' AND EXISTS (SELECT 1 FROM start_attempts
        WHERE agent = NEW.agent AND state = 'starting'
        AND deadline > strftime('%Y-%m-%dT%H:%M:%SZ', 'now')) BEGIN
        SELECT RAISE(ABORT, 'an external start of this agent is in progress');
    END"""
OPEN = "state IN ('pending', 'sending', 'sent')"
DELIVERABLE = """((state = 'pending' AND urgency != 'hold' AND (target_kind = 'session'
    OR EXISTS (SELECT 1 FROM bindings WHERE bindings.agent = messages.target
    AND bindings.state IN ('live', 'starting'))))
    OR state = 'sending')"""
SWEEP_SQL = f"""UPDATE messages SET state = 'sent', detail = '{UNKNOWN_DETAIL}'
    WHERE {OPEN} AND state = 'sending' AND sent_at < ?"""
LAUNCHED_WHERE = f"""{OPEN} AND state = 'pending' AND target_kind = 'agent' AND target = ?
    AND route = ?"""
ABANDONED_WHERE = f"""{OPEN} AND state = 'pending' AND target_kind = 'agent' AND route = ?
    AND NOT EXISTS (SELECT 1 FROM bindings WHERE bindings.agent = messages.target
    AND bindings.state = 'starting')"""
ABANDON_SETS = """state = CASE WHEN detail IS NULL THEN 'failed' ELSE 'sent' END,
    sent_at = CASE WHEN detail IS NULL THEN sent_at ELSE ? END,
    finished_at = CASE WHEN detail IS NULL THEN ? ELSE finished_at END,
    detail = CASE WHEN detail IS NULL THEN ? ELSE ? END"""
OUTCOME_STATES: Mapping[PushOutcome, MessageState] = {
    "accepted": "sent",
    "busy": "pending",
    "rejected": "failed",
    "unknown": "sent",
}

type Clock = Callable[[], float]
type Sleep = Callable[[float], None]


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text).replace(tzinfo=UTC) if text else None


def _store_error(path: Path, error: Exception) -> BellhopError:
    return BellhopError(f"cannot use the store at {path}: {error}", code=STORE_ERROR)


def _check_schema_version(path: Path, version: int) -> None:
    if version > SCHEMA_VERSION:
        raise BellhopError(
            f"the store at {path} has schema version {version}; this bellhop reads up to "
            f"{SCHEMA_VERSION}; upgrade bellhop",
            code=STORE_ERROR,
        )


def enable_wal(
    conn: sqlite3.Connection,
    *,
    deadline_seconds: float = BUSY_TIMEOUT_SECONDS,
    clock: Clock = time.monotonic,
    sleep: Sleep = time.sleep,
) -> None:
    deadline = clock() + deadline_seconds
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            busy = "locked" in str(error) or "busy" in str(error)
            if not busy or clock() >= deadline:
                raise
            sleep(WAL_RETRY_SECONDS)


def connect(path: Path) -> sqlite3.Connection:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(open_private(path, os.O_CREAT | os.O_RDWR))
        for suffix in ("-wal", "-shm"):
            companion = path.with_name(path.name + suffix)
            drop_planted(companion)
            os.close(open_private(companion, os.O_CREAT | os.O_RDWR))
        conn = sqlite3.connect(
            path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None, check_same_thread=False
        )
    except (OSError, sqlite3.Error) as error:
        raise _store_error(path, error) from error
    try:
        conn.row_factory = sqlite3.Row
        enable_wal(conn)
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        migrate(conn, path)
    except BaseException as error:
        conn.close()
        if isinstance(error, sqlite3.Error):
            raise _store_error(path, error) from error
        raise
    return conn


def open_store(state_dir: Path) -> sqlite3.Connection:
    return connect(state_dir / FILE_NAME)


@dataclass(frozen=True)
class ListingView:
    bindings: Sequence[Binding] = ()
    pending: Mapping[tuple[TargetKind, str], int] = field(default_factory=dict)
    waiting: Mapping[tuple[TargetKind, str], int] = field(default_factory=dict)


@dataclass(frozen=True)
class _FileStamp:
    device: int
    inode: int
    size: int
    modified: int
    changed: int


def _stamp(info: os.stat_result) -> _FileStamp:
    return _FileStamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _file_stamp(path: Path) -> _FileStamp | None:
    try:
        return _stamp(path.lstat())
    except FileNotFoundError:
        return None


def _copy_file(src: Path, dest: Path, expected: _FileStamp | None) -> bool:
    if expected is None:
        dest.unlink(missing_ok=True)
        return True
    try:
        descriptor = open_private(src, os.O_RDONLY)
    except FileNotFoundError:
        return False
    with os.fdopen(descriptor, "rb") as reader:
        if _stamp(os.fstat(descriptor)) != expected:
            return False
        remaining = expected.size
        dest.unlink(missing_ok=True)
        destination = open_private(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(destination, "wb") as writer:
            if remaining > shutil.disk_usage(dest.parent).free:
                raise OSError("not enough temporary space for the read-only snapshot")
            while remaining:
                chunk = reader.read(min(remaining, COPY_CHUNK_BYTES))
                if not chunk:
                    return False
                writer.write(chunk)
                remaining -= len(chunk)
        return _stamp(os.fstat(descriptor)) == expected


def _snapshot_sources(path: Path) -> tuple[Path, ...]:
    return tuple(path.with_name(path.name + suffix) for suffix in ("", "-wal", "-journal"))


def _copy_snapshot(path: Path, directory: Path) -> None:
    sources = _snapshot_sources(path)
    copied: dict[Path, _FileStamp | None] = {}
    for attempt in range(SNAPSHOT_ATTEMPTS):
        before = {source: _file_stamp(source) for source in sources}
        if before[path] is not None:
            for source, stamp in before.items():
                if source in copied and copied[source] == stamp:
                    continue
                copied.pop(source, None)
                if not _copy_file(source, directory / source.name, stamp):
                    break
                copied[source] = stamp
            else:
                if before == {source: _file_stamp(source) for source in sources}:
                    return
        if attempt + 1 < SNAPSHOT_ATTEMPTS:
            time.sleep(WAL_RETRY_SECONDS)
    raise OSError("the store changed while taking a read-only snapshot; try again")


def _open_snapshot[T](
    copy: Path, source: Path, query: Callable[[sqlite3.Connection], T], *, empty: T
) -> T:
    for mode in ("ro", "rw"):
        try:
            with closing(sqlite3.connect(f"{copy.as_uri()}?mode={mode}", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA temp_store = MEMORY")
                version = schema_version(conn)
                _check_schema_version(source, version)
                if version <= 0:
                    if conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None:
                        return empty
                    raise OSError("missing or invalid store schema version")
                return query(conn)
        except sqlite3.OperationalError as error:
            if mode == "ro" and error.sqlite_errorcode == sqlite3.SQLITE_READONLY_ROLLBACK:
                continue
            raise
    raise OSError("could not open read-only snapshot")


def _query_listing(conn: sqlite3.Connection, *, session_ids: Sequence[str]) -> ListingView:
    current = bindings(conn)
    waiting: dict[tuple[TargetKind, str], int] = {
        (row["target_kind"], row["name"]): int(row["n"])
        for row in conn.execute(
            """SELECT target_kind, CASE WHEN target_kind = 'agent' AND instr(target, '/') > 0
            THEN substr(target, 1, instr(target, '/') - 1) ELSE target END AS name,
            count(*) AS n FROM messages
            WHERE state = 'pending' AND urgency != 'hold'
            GROUP BY target_kind, name"""
        ).fetchall()
    }
    if not session_ids:
        return ListingView(current, waiting=waiting)
    pending: dict[tuple[TargetKind, str], int] = {
        ("session", name): count
        for name in session_ids
        if (count := pending_count(conn, "session", name))
    }
    pending.update(
        {
            ("agent", binding.agent): count
            for binding in current
            if (count := pending_count(conn, "agent", binding.agent))
        }
    )
    return ListingView(current, pending, waiting)


def _read_snapshot(copy: Path, source: Path, *, session_ids: Sequence[str]) -> ListingView:
    return _open_snapshot(
        copy,
        source,
        lambda conn: _query_listing(conn, session_ids=session_ids),
        empty=ListingView(),
    )


def _trusted_scratch(directory: Path, uid: int) -> bool:
    return all(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid in {0, uid}
        and (not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX)
        for info in (path.lstat() for path in reversed((directory, *directory.parents)))
    )


def _snapshot_dir(
    protected: Sequence[Path], preferred: str | None, needed: int
) -> tempfile.TemporaryDirectory[str]:
    blocked = tuple(path.resolve() for path in protected)
    last_error = OSError("no safe temporary directory for the read-only snapshot")
    for option in (preferred, "/tmp", "/var/tmp"):  # noqa: S108
        if not option:
            continue
        try:
            directory = Path(option).resolve()
            if any(directory.is_relative_to(path) for path in blocked):
                continue
            if not _trusted_scratch(directory, os.getuid()):
                continue
            if needed > shutil.disk_usage(directory).free:
                last_error = OSError("not enough temporary space for the read-only snapshot")
                continue
            return tempfile.TemporaryDirectory(prefix="bellhop-read-", dir=directory)
        except OSError as error:
            last_error = error
    raise last_error


def read_listing(
    state_dir: Path,
    *,
    temp_dir: str | None = None,
    protected: Sequence[Path] = (),
    session_ids: Sequence[str] = (),
) -> ListingView:
    path = state_dir / FILE_NAME
    try:
        if _file_stamp(path) is None:
            return ListingView()
        stamps = map(_file_stamp, _snapshot_sources(path))
        needed = sum(stamp.size for stamp in stamps if stamp is not None)
        # SQLite can create or change WAL sidecars even on a read-only connection.
        with _snapshot_dir((state_dir, *protected), temp_dir, needed) as temporary:
            directory = Path(temporary)
            _copy_snapshot(path, directory)
            return _read_snapshot(directory / FILE_NAME, path, session_ids=session_ids)
    except (OSError, sqlite3.Error) as error:
        raise _store_error(path, error) from error


@contextmanager
def write(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def schema_version(conn: sqlite3.Connection) -> int:
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if not has_meta:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(row["value"]) if row else 0


def migrate(conn: sqlite3.Connection, path: Path) -> None:
    if schema_version(conn) == SCHEMA_VERSION:
        return
    for version, statements in enumerate(MIGRATIONS, start=1):
        with write(conn):
            current = schema_version(conn)
            _check_schema_version(path, current)
            if current >= version:
                continue
            for statement in statements:
                conn.execute(statement)
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(version),),
            )


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _has_receipts(conn: sqlite3.Connection) -> bool:
    return _has_table(conn, "antigravity_receipts")


def _message_source(conn: sqlite3.Connection) -> str:
    extras = [name for name in ("antigravity_receipts", "start_handoffs") if _has_table(conn, name)]
    return " ".join(["messages", *(f"LEFT JOIN {name} USING (seq)" for name in extras)])


def _agent_name(target: str) -> str:
    return target.partition("/")[0]


def _message(row: sqlite3.Row) -> Message:
    columns = row.keys()
    offset, transcript = row["transcript_offset"], row["transcript"]
    if row["harness"] in NATIVE_RECEIPT_HARNESSES:
        offset = row["root_offset"] if "root_offset" in columns else None
        transcript = row["root_path"] if offset is not None else None
    return Message(
        seq=row["seq"],
        id=row["id"],
        key=row["key"],
        target_kind=row["target_kind"],
        target=_agent_name(row["target"]) if row["target_kind"] == "agent" else row["target"],
        harness=row["harness"],
        title=row["title"],
        sender=row["sender"],
        body=row["body"],
        urgency=row["urgency"],
        degraded_from=row["degraded_from"],
        wake=bool(row["wake"]),
        state=row["state"],
        route=row["route"],
        detail=row["detail"],
        session_id=row["session_id"],
        transcript_offset=offset,
        transcript=Path(transcript) if transcript else None,
        created_at=parse_iso(row["created_at"]) or datetime.min.replace(tzinfo=UTC),
        sent_at=parse_iso(row["sent_at"]),
        confirmed_at=parse_iso(row["confirmed_at"]),
        transcript_prefix=row["transcript_prefix"] if "transcript_prefix" in columns else None,
        envelope_waiting=row["envelope_waiting"] if "envelope_waiting" in columns else None,
        generation=(
            ProcessGeneration(row["target_pid"], row["target_started_at"])
            if "target_pid" in columns and row["target_pid"] and row["target_started_at"]
            else None
        ),
        handed_from=row["handed_from"] if "handed_from" in columns else None,
    )


def insert_message(conn: sqlite3.Connection, message: Message) -> Message:
    with write(conn):
        if message.key is not None:
            existing = find_by_key(conn, message.key)
            if existing is not None:
                return existing
        put_message(conn, message)
    return get_message(conn, message.id)


def put_message(conn: sqlite3.Connection, message: Message) -> None:
    conn.execute(
        """INSERT INTO messages (id, key, target_kind, target, harness, title, sender, body,
            urgency, degraded_from, wake, state, route, detail, session_id, transcript_offset,
            created_at, sent_at, confirmed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            message.id,
            message.key,
            message.target_kind,
            message.target,
            message.harness,
            message.title,
            message.sender,
            message.body,
            message.urgency,
            message.degraded_from,
            int(message.wake),
            message.state,
            message.route,
            message.detail,
            message.session_id,
            message.transcript_offset,
            iso(message.created_at),
            None,
            None,
        ),
    )


def find_by_key(conn: sqlite3.Connection, key: str) -> Message | None:
    row = conn.execute(f"SELECT * FROM {_message_source(conn)} WHERE key = ?", (key,)).fetchone()
    return _message(row) if row else None


def get_message(conn: sqlite3.Connection, message_id: str) -> Message:
    row = conn.execute(
        f"SELECT * FROM {_message_source(conn)} WHERE id = ?", (message_id,)
    ).fetchone()
    if row is None:
        raise BellhopError(f"message {message_id} vanished from the store", code=STORE_ERROR)
    return _message(row)


def get_messages(conn: sqlite3.Connection, ids: Sequence[str]) -> list[Message]:
    if not ids:
        return []
    found = {
        row["id"]: _message(row)
        for row in conn.execute(
            f"SELECT * FROM {_message_source(conn)} WHERE id IN ({','.join('?' * len(ids))})",
            list(ids),
        )
    }
    return [found[message_id] for message_id in ids if message_id in found]


def older_pending(
    conn: sqlite3.Connection,
    addresses: Sequence[tuple[TargetKind, str]],
    seq: int,
    urgency: Urgency,
) -> bool:
    clause = " OR ".join("(target_kind = ? AND target = ?)" for _ in addresses)
    params = [value for address in addresses for value in address]
    same = "AND urgency = 'now'" if urgency == "now" else ""
    row = conn.execute(
        f"""SELECT 1 FROM messages WHERE ({clause}) AND seq < ?
        AND urgency != 'hold' {same} AND state IN ('pending', 'sending') LIMIT 1""",
        [*params, seq],
    ).fetchone()
    return row is not None


def holds_for_session(conn: sqlite3.Connection, session_id: str) -> int:
    row = conn.execute(
        """SELECT count(*) AS n FROM messages WHERE urgency = 'hold' AND state = 'pending'
        AND ((target_kind = 'session' AND target = ?) OR (target_kind = 'agent' AND target IN
        (SELECT agent FROM bindings WHERE state = 'live' AND session_id = ?)))""",
        (session_id, session_id),
    ).fetchone()
    return int(row["n"])


def holds_waiting(conn: sqlite3.Connection, kind: TargetKind, target: str) -> int:
    row = conn.execute(
        """SELECT count(*) AS n FROM messages WHERE target_kind = ? AND target = ?
        AND urgency = 'hold' AND state = 'pending'""",
        (kind, target),
    ).fetchone()
    return int(row["n"])


@dataclass(frozen=True)
class Push:
    session_id: str
    route: str
    offset: int | None = None
    transcript: Path | None = None
    generation: ProcessGeneration | None = None
    transcript_prefix: str | None = None
    envelope_waiting: int | None = None
    harness: Harness | None = None


def claim(conn: sqlite3.Connection, message_id: str, push: Push, now: datetime) -> bool:
    transcript = str(push.transcript) if push.transcript else None
    with write(conn):
        row = conn.execute(
            f"SELECT * FROM {_message_source(conn)} WHERE id = ? AND state = 'pending'",
            (message_id,),
        ).fetchone()
        if row is None:
            return False
        prior = _message(row)
        if (
            prior.target_kind == "session"
            and prior.generation is not None
            and prior.generation != push.generation
        ):
            return False
        actual_harness = push.harness or prior.harness
        native = actual_harness in NATIVE_RECEIPT_HARNESSES
        conn.execute(
            """UPDATE messages SET state = 'sending', harness = ?, session_id = ?, route = ?,
            transcript_offset = ?, transcript = ?, sent_at = ? WHERE seq = ?""",
            (
                actual_harness,
                push.session_id,
                push.route,
                None if native else push.offset,
                None if native else transcript,
                iso(now),
                prior.seq,
            ),
        )
        if (
            native
            and push.generation is not None
            and (
                prior.route is None or prior.generation is not None or prior.target_kind == "agent"
            )
        ):
            if not _has_receipts(conn):
                conn.execute(RECEIPTS)
                conn.execute(CLAIM_FENCE)
            conn.execute(
                """INSERT INTO antigravity_receipts
                (seq, target_pid, target_started_at, root_path, root_offset,
                 transcript_prefix, envelope_waiting) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    prior.seq,
                    push.generation.pid,
                    push.generation.started_at,
                    transcript,
                    push.offset if push.transcript_prefix is not None else None,
                    push.transcript_prefix,
                    push.envelope_waiting,
                ),
            )
    return True


def record_outcome(
    conn: sqlite3.Connection, message_id: str, result: PushResult, now: datetime
) -> Message:
    state = OUTCOME_STATES[result.outcome]
    with write(conn):
        if state == "pending":
            conn.execute(
                """UPDATE messages SET state = 'pending', detail = ?, sent_at = NULL,
                transcript_offset = NULL, transcript = NULL WHERE id = ? AND state = 'sending'""",
                (result.detail, message_id),
            )
            if _has_receipts(conn):
                conn.execute(
                    """DELETE FROM antigravity_receipts
                    WHERE seq = (
                        SELECT seq FROM messages
                        WHERE id = ? AND state = 'pending' AND target_kind = 'agent'
                    )""",
                    (message_id,),
                )
                conn.execute(
                    """UPDATE antigravity_receipts SET root_path = NULL, root_offset = NULL,
                    transcript_prefix = NULL, envelope_waiting = NULL
                    WHERE seq = (
                        SELECT seq FROM messages
                        WHERE id = ? AND state = 'pending' AND target_kind = 'session'
                    )""",
                    (message_id,),
                )
        else:
            finished = iso(now) if state == "failed" else None
            cursor = conn.execute(
                """UPDATE messages SET state = ?, detail = ?, sent_at = ?, finished_at = ?
                WHERE id = ? AND state = 'sending'""",
                (state, result.detail, iso(now), finished, message_id),
            )
            if (
                cursor.rowcount == 1
                and state == "sent"
                and result.native_id is not None
                and _has_receipts(conn)
            ):
                _attach_native_id(conn, message_id, result.native_id)
        return get_message(conn, message_id)


def _attach_native_id(conn: sqlite3.Connection, message_id: str, native_id: str) -> None:
    row = conn.execute(
        """SELECT messages.seq, antigravity_receipts.transcript_prefix
        FROM messages JOIN antigravity_receipts USING (seq)
        WHERE messages.id = ? AND messages.harness = 'opencode'""",
        (message_id,),
    ).fetchone()
    if row is None or not isinstance(row["transcript_prefix"], str):
        return
    try:
        parsed = json.loads(row["transcript_prefix"])
    except json.JSONDecodeError:
        return
    if not isinstance(parsed, dict) or "after_id" not in parsed:
        return
    updated = json.dumps(
        {"after_id": parsed.get("after_id"), "native_id": native_id}, separators=(",", ":")
    )
    conn.execute(
        "UPDATE antigravity_receipts SET transcript_prefix = ? WHERE seq = ?",
        (updated, row["seq"]),
    )


def sweep_sending(conn: sqlite3.Connection, claimed_before: datetime) -> int:
    with write(conn):
        cursor = conn.execute(SWEEP_SQL, (iso(claimed_before),))
    return cursor.rowcount


def pending_targets(conn: sqlite3.Connection) -> list[tuple[TargetKind, str]]:
    rows = conn.execute(
        """SELECT target_kind, target, min(seq) AS first,
        min(CASE WHEN urgency = 'now' THEN seq END) AS first_now FROM messages
        WHERE state = 'pending' AND urgency != 'hold' GROUP BY target_kind, target
        ORDER BY first_now IS NULL, first_now, first"""
    )
    return [(row["target_kind"], row["target"]) for row in rows]


def oldest_pending(conn: sqlite3.Connection, kind: TargetKind, target: str) -> Message | None:
    row = conn.execute(
        f"""SELECT * FROM {_message_source(conn)} WHERE target_kind = ? AND target = ? AND state = 'pending'
        AND urgency != 'hold' ORDER BY urgency != 'now', seq LIMIT 1""",
        (kind, target),
    ).fetchone()
    return _message(row) if row else None


def pending_idle(
    conn: sqlite3.Connection, addresses: Sequence[tuple[TargetKind, str]]
) -> list[Message]:
    clause = " OR ".join("(target_kind = ? AND target = ?)" for _ in addresses)
    rows = conn.execute(
        f"""SELECT * FROM {_message_source(conn)} WHERE ({clause}) AND state = 'pending'
        AND urgency = 'idle' ORDER BY seq""",
        [value for address in addresses for value in address],
    )
    return [_message(row) for row in rows]


def fail_replaced_retry(conn: sqlite3.Connection, message: Message, now: datetime) -> None:
    if message.target_kind != "session" or message.generation is None:
        return
    with write(conn):
        conn.execute(
            """UPDATE messages SET state = 'failed', detail = ?, finished_at = ?
            WHERE id = ? AND state = 'pending' AND EXISTS
            (SELECT 1 FROM antigravity_receipts WHERE seq = messages.seq
            AND target_pid = ? AND target_started_at = ?)""",
            (
                REPLACED_DETAIL,
                iso(now),
                message.id,
                message.generation.pid,
                message.generation.started_at,
            ),
        )


def fail_pending(
    conn: sqlite3.Connection, kind: TargetKind, target: str, detail: str, now: datetime
) -> int:
    with write(conn):
        cursor = conn.execute(
            """UPDATE messages SET state = 'failed', detail = ?, finished_at = ?
            WHERE target_kind = ? AND target = ? AND state = 'pending' AND urgency != 'hold'""",
            (detail, iso(now), kind, target),
        )
    return cursor.rowcount


def expire_sessions(conn: sqlite3.Connection, created_before: datetime, now: datetime) -> int:
    with write(conn):
        cursor = conn.execute(
            """UPDATE messages SET state = 'failed', detail = ?, finished_at = ?
            WHERE target_kind = 'session' AND state = 'pending' AND urgency != 'hold'
            AND created_at < ?""",
            (EXPIRED_DETAIL, iso(now), iso(created_before)),
        )
    return cursor.rowcount


def _confirmable(source: str) -> str:
    cursor = "(harness IS NOT 'antigravity' AND harness IS NOT 'opencode' AND transcript_offset IS NOT NULL)"
    if "antigravity_receipts" in source:
        cursor = f"({cursor} OR root_offset IS NOT NULL)"
    return f"state = 'sent' AND {cursor} AND session_id IS NOT NULL AND sent_at >= ?"


def awaiting_sql(conn: sqlite3.Connection) -> str:
    source = _message_source(conn)
    return f"SELECT * FROM {source} WHERE {OPEN} AND {_confirmable(source)} ORDER BY seq"


def awaiting_confirmation(conn: sqlite3.Connection, sent_after: datetime) -> list[Message]:
    rows = conn.execute(awaiting_sql(conn), (iso(sent_after),))
    return [_message(row) for row in rows]


def confirm(conn: sqlite3.Connection, message_id: str, now: datetime) -> Message:
    with write(conn):
        conn.execute(
            """UPDATE messages SET state = 'confirmed', confirmed_at = ?, finished_at = ?
            WHERE id = ? AND state = 'sent'""",
            (iso(now), iso(now), message_id),
        )
    return get_message(conn, message_id)


def take_inbox(
    conn: sqlite3.Connection,
    targets: Sequence[tuple[TargetKind, str]],
    *,
    peek: bool,
    now: datetime,
) -> list[Message]:
    if not targets:
        return []
    clause = " OR ".join("(target_kind = ? AND target = ?)" for _ in targets)
    params = [value for target in targets for value in target]
    where = f"urgency = 'hold' AND state = 'pending' AND ({clause})"
    if peek:
        rows = list(conn.execute(f"SELECT * FROM messages WHERE {where} ORDER BY seq", params))
    else:
        with write(conn):
            rows = list(
                conn.execute(
                    f"UPDATE messages SET state = 'read', finished_at = ? WHERE {where} RETURNING *",
                    [iso(now), *params],
                )
            )
    return sorted((_message(row) for row in rows), key=lambda message: message.seq)


def settle_pending(conn: sqlite3.Connection, ids: Sequence[str], now: datetime) -> list[Message]:
    with write(conn):
        conn.execute(
            f"""UPDATE messages SET state = 'read', detail = ?, finished_at = ?
            WHERE id IN ({",".join("?" * len(ids))}) AND state = 'pending' AND route IS NOT ?""",
            [SETTLED_DETAIL, iso(now), *ids, LAUNCH_ROUTE],
        )
        return get_messages(conn, ids)


def pending_count(conn: sqlite3.Connection, kind: TargetKind, target: str) -> int:
    row = conn.execute(
        """SELECT count(*) AS n FROM messages WHERE target_kind = ? AND target = ?
        AND state = 'pending'""",
        (kind, target),
    ).fetchone()
    return int(row["n"])


def waiting_count(conn: sqlite3.Connection, agent: str, session_id: str | None) -> int:
    row = conn.execute(
        """SELECT count(*) AS n FROM messages
        WHERE state = 'pending' AND urgency != 'hold'
        AND ((target_kind = 'agent' AND (target = ? OR (target > ? AND target < ?)))
        OR (target_kind = 'session' AND target = ?))""",
        (agent, f"{agent}/", f"{agent}0", session_id),
    ).fetchone()
    return int(row["n"])


def has_work_sql(conn: sqlite3.Connection) -> str:
    source = _message_source(conn)
    return f"""SELECT 1 FROM {source} WHERE {OPEN} AND ({DELIVERABLE} OR ({_confirmable(source)}))
        UNION ALL SELECT 1 FROM bindings WHERE state = 'starting' LIMIT 1"""


def has_work(conn: sqlite3.Connection, confirm_after: datetime) -> bool:
    row = conn.execute(has_work_sql(conn), (iso(confirm_after),)).fetchone()
    return row is not None or _awaits_attempt(conn) or _awaits_wake(conn)


def orphaned(conn: sqlite3.Connection) -> int:
    extra = ""
    if _has_table(conn, "wake_requests"):
        extra = """ OR (state = 'pending' AND urgency != 'hold' AND target_kind = 'agent' AND (
            (wake = 1 AND EXISTS (SELECT 1 FROM wake_requests w WHERE w.agent = messages.target
                AND w.state IN ('queued', 'invoking', 'deferred')))
            OR EXISTS (SELECT 1 FROM wake_requests w WHERE w.state = 'started'
                AND w.attempt_id IS NOT NULL
                AND messages.target = w.agent || '/' || w.attempt_id)
        ))"""
    row = conn.execute(f"SELECT count(*) AS n FROM messages WHERE {DELIVERABLE}{extra}").fetchone()
    return int(row["n"])


def prune(conn: sqlite3.Connection, before: datetime, now: datetime) -> int:
    with write(conn):
        _fail_waits(conn, now)
        _settle_ended_wakes(conn, now)
        cursor = conn.execute(
            """DELETE FROM messages WHERE (state IN ('confirmed', 'read', 'failed')
            AND coalesce(finished_at, created_at) < ?)
            OR (state = 'sent' AND coalesce(sent_at, created_at) < ?)""",
            (iso(before), iso(before)),
        )
        if _has_table(conn, "start_attempts"):
            conn.execute(
                """DELETE FROM start_attempts WHERE deadline < ? AND NOT (
                    start_attempts.state = 'live' AND EXISTS (
                        SELECT 1 FROM bindings
                        WHERE bindings.agent = start_attempts.agent
                          AND bindings.session_id = start_attempts.session_id
                          AND bindings.app_server_socket = start_attempts.app_server_socket
                    )
                )""",
                (iso(before),),
            )
        if _has_table(conn, "wake_requests"):
            conn.execute(
                "DELETE FROM wake_requests WHERE state IN ('done', 'failed') AND updated_at < ?",
                (iso(before),),
            )
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return cursor.rowcount


PINNED_SOCKET_SQL = """SELECT EXISTS (
    SELECT 1 FROM start_attempts
    WHERE start_attempts.agent = bindings.agent
      AND start_attempts.session_id = bindings.session_id
      AND start_attempts.app_server_socket = bindings.app_server_socket
      AND start_attempts.state = 'live'
)"""


def _binding(row: sqlite3.Row, *, pinned_socket: bool = False) -> Binding:
    return Binding(
        agent=row["agent"],
        harness=row["harness"],
        state=row["state"],
        session_id=row["session_id"],
        pid=row["pid"],
        process_started_at=parse_iso(row["process_started_at"]),
        app_server_socket=row["app_server_socket"],
        app_server_pid=row["app_server_pid"],
        tmux_target=row["tmux_target"],
        cause=row["cause"],
        detail=row["detail"],
        updated_at=parse_iso(row["updated_at"]) or datetime.min.replace(tzinfo=UTC),
        pinned_socket=pinned_socket,
    )


def bindings(conn: sqlite3.Connection) -> list[Binding]:
    if _has_table(conn, "start_attempts"):
        query = (
            f"SELECT bindings.*, ({PINNED_SOCKET_SQL}) AS pinned_socket "
            "FROM bindings ORDER BY agent"
        )
        return [
            _binding(row, pinned_socket=bool(row["pinned_socket"])) for row in conn.execute(query)
        ]
    return [_binding(row) for row in conn.execute("SELECT * FROM bindings ORDER BY agent")]


def get_binding(conn: sqlite3.Connection, agent: str) -> Binding | None:
    if _has_table(conn, "start_attempts"):
        query = (
            f"SELECT bindings.*, ({PINNED_SOCKET_SQL}) AS pinned_socket "
            "FROM bindings WHERE agent = ?"
        )
        row = conn.execute(query, (agent,)).fetchone()
        return _binding(row, pinned_socket=bool(row["pinned_socket"])) if row else None
    row = conn.execute("SELECT * FROM bindings WHERE agent = ?", (agent,)).fetchone()
    return _binding(row) if row else None


def put_binding(conn: sqlite3.Connection, binding: Binding) -> None:
    started = iso(binding.process_started_at) if binding.process_started_at else None
    conn.execute(
        """INSERT OR REPLACE INTO bindings (agent, harness, state, session_id, pid,
        process_started_at, app_server_socket, app_server_pid, tmux_target, cause, detail, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            binding.agent,
            binding.harness,
            binding.state,
            binding.session_id,
            binding.pid,
            started,
            binding.app_server_socket,
            binding.app_server_pid,
            binding.tmux_target,
            binding.cause,
            binding.detail,
            iso(binding.updated_at),
        ),
    )


def save_binding_unless(
    conn: sqlite3.Connection,
    binding: Binding,
    refused: Callable[[Binding | None], bool],
    *,
    preserve_socket_of: Binding | None = None,
) -> Binding | None:
    with write(conn):
        existing = get_binding(conn, binding.agent)
        if refused(existing):
            return existing
        if existing is not None and existing == preserve_socket_of:
            binding = replace(binding, app_server_socket=existing.app_server_socket)
        put_binding(conn, binding)
    return None


def update_bindings(
    conn: sqlite3.Connection, refresh: Callable[[list[Binding]], list[Binding]]
) -> list[Binding]:
    with write(conn):
        before = bindings(conn)
        after = refresh(before)
        previous = {binding.agent: binding for binding in before}
        for binding in after:
            if previous.get(binding.agent) != binding:
                put_binding(conn, binding)
    return after


def begin_start(
    conn: sqlite3.Connection, binding: Binding, message: Message | None, now: datetime
) -> tuple[Message | None, Binding | None]:
    with write(conn):
        existing = find_by_key(conn, message.key) if message and message.key else None
        if existing is not None:
            return existing, None
        conn.execute(
            f"UPDATE messages SET {ABANDON_SETS} WHERE {LAUNCHED_WHERE}",
            [*abandon_values(now), binding.agent, LAUNCH_ROUTE],
        )
        put_binding(conn, binding)
        if message is not None:
            put_message(conn, message)
        stored = get_binding(conn, binding.agent)
    return (get_message(conn, message.id) if message is not None else None), stored


def launch_message(conn: sqlite3.Connection, agent: str) -> Message | None:
    row = conn.execute(
        f"SELECT * FROM messages WHERE {LAUNCHED_WHERE} ORDER BY seq LIMIT 1",
        (agent, LAUNCH_ROUTE),
    ).fetchone()
    return _message(row) if row else None


def try_record_launch_server(state: Path, socket: str, pid: int, started: datetime) -> None:
    path = state / FILE_NAME
    try:
        os.close(open_private(path, os.O_RDWR))
        for suffix in ("-wal", "-shm"):
            companion = path.with_name(path.name + suffix)
            try:
                os.close(open_private(companion, os.O_RDWR))
            except FileNotFoundError:
                continue
        with closing(
            sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=0, isolation_level=None)
        ) as conn:
            conn.row_factory = sqlite3.Row
            if schema_version(conn) == SCHEMA_VERSION:
                record_launch_server(conn, socket, pid, started)
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return


def record_launch_server(
    conn: sqlite3.Connection, socket: str, pid: int, started: datetime
) -> None:
    with write(conn):
        conn.execute(
            """UPDATE bindings SET app_server_pid = ?, process_started_at = ?
            WHERE harness = 'codex' AND state IN ('starting', 'failed')
            AND app_server_socket = ? AND app_server_pid IS NULL AND process_started_at IS NULL
            AND (SELECT count(*) FROM bindings WHERE app_server_socket = ?) = 1""",
            (pid, iso(started), socket, socket),
        )


def _update_start(
    conn: sqlite3.Connection, before: Binding, after: Binding, sets: str, values: list[object]
) -> bool:
    with write(conn):
        current = get_binding(conn, before.agent)
        if current != before:
            # The wrapper can report its child before tmux returns the pane.
            if (
                current is None
                or before.harness != "codex"
                or before.state != "starting"
                or not before.app_server_socket
                or after.app_server_socket != before.app_server_socket
                or before.app_server_pid is not None
                or before.process_started_at is not None
                or after.app_server_pid is not None
                or after.process_started_at is not None
                or current.app_server_pid is None
                or current.process_started_at is None
                or after.state not in ("starting", "failed")
                or replace(current, app_server_pid=None, process_started_at=None) != before
            ):
                return False
            after = replace(
                after,
                app_server_pid=current.app_server_pid,
                process_started_at=current.process_started_at,
            )
        put_binding(conn, after)
        conn.execute(
            f"UPDATE messages SET {sets} WHERE {LAUNCHED_WHERE}",
            [*values, before.agent, LAUNCH_ROUTE],
        )
    return True


def open_start(conn: sqlite3.Connection, before: Binding, after: Binding) -> bool:
    return _update_start(
        conn, before, after, "detail = ?", [f"{OPENED_DETAIL} {after.tmux_target}"]
    )


def finish_start(
    conn: sqlite3.Connection,
    before: Binding,
    after: Binding,
    now: datetime,
    transcript: Path | None = None,
    generation: ProcessGeneration | None = None,
) -> bool:
    if after.harness != "antigravity":
        return _update_start(
            conn,
            before,
            after,
            """state = 'sent', session_id = ?, sent_at = ?, detail = ?, transcript_offset = 0,
            transcript = ?""",
            [after.session_id, iso(now), STARTED_DETAIL, str(transcript) if transcript else None],
        )
    with write(conn):
        if get_binding(conn, before.agent) != before:
            return False
        put_binding(conn, after)
        row = conn.execute(
            f"SELECT seq FROM messages WHERE {LAUNCHED_WHERE}", (before.agent, LAUNCH_ROUTE)
        ).fetchone()
        conn.execute(
            f"""UPDATE messages SET state = 'sent', session_id = ?, sent_at = ?, detail = ?,
            transcript_offset = NULL, transcript = NULL WHERE {LAUNCHED_WHERE}""",
            (after.session_id, iso(now), STARTED_DETAIL, before.agent, LAUNCH_ROUTE),
        )
        if row is not None and generation is not None and transcript is not None:
            if not _has_receipts(conn):
                conn.execute(RECEIPTS)
                conn.execute(CLAIM_FENCE)
            conn.execute(
                """INSERT OR REPLACE INTO antigravity_receipts
                (seq, target_pid, target_started_at, root_path, root_offset,
                 transcript_prefix, envelope_waiting) VALUES (?, ?, ?, ?, 0, NULL, NULL)""",
                (row["seq"], generation.pid, generation.started_at, str(transcript)),
            )
    return True


def fail_start(
    conn: sqlite3.Connection, before: Binding, after: Binding, now: datetime, *, prompted: bool
) -> bool:
    if prompted:
        return _update_start(
            conn,
            before,
            after,
            "state = 'sent', session_id = ?, sent_at = ?, detail = ?",
            [after.session_id, iso(now), f"{UNKNOWN_DETAIL}; {after.detail}"],
        )
    return _update_start(
        conn,
        before,
        after,
        "state = 'failed', detail = ?, finished_at = ?",
        [after.detail, iso(now)],
    )


def abandon_starts(conn: sqlite3.Connection, now: datetime) -> int:
    found = conn.execute(
        f"SELECT 1 FROM messages WHERE {ABANDONED_WHERE} LIMIT 1", (LAUNCH_ROUTE,)
    ).fetchone()
    if found is None:
        return 0
    with write(conn):
        cursor = conn.execute(
            f"UPDATE messages SET {ABANDON_SETS} WHERE {ABANDONED_WHERE}",
            [*abandon_values(now), LAUNCH_ROUTE],
        )
    return cursor.rowcount


def abandon_values(now: datetime) -> list[object]:
    return [iso(now), iso(now), ABANDONED_DETAIL, f"{UNKNOWN_DETAIL}; {ABANDONED_DETAIL}"]


def set_degraded(conn: sqlite3.Connection, message_id: str, degraded_from: Urgency) -> Message:
    with write(conn):
        conn.execute(
            """UPDATE messages SET degraded_from = ?
            WHERE id = ? AND degraded_from IS NULL AND state = 'pending'""",
            (degraded_from, message_id),
        )
    return get_message(conn, message_id)


def _attempt(row: sqlite3.Row) -> Attempt:
    return Attempt(
        agent=row["agent"],
        attempt_id=row["attempt_id"],
        harness=row["harness"],
        state=row["state"],
        session_id=row["session_id"],
        marker=row["marker"],
        app_server_socket=row["app_server_socket"],
        deadline=datetime.fromisoformat(row["deadline"]),
        announced_at=datetime.fromisoformat(row["announced_at"]),
        reason=row["reason"],
    )


ATTEMPT_READ_TIMEOUT_SECONDS = 0.5
SNAPSHOT_FALLBACK_CODES = frozenset(
    {
        sqlite3.SQLITE_READONLY_RECOVERY,
        sqlite3.SQLITE_READONLY_CANTINIT,
        sqlite3.SQLITE_READONLY_ROLLBACK,
        sqlite3.SQLITE_READONLY_DBMOVED,
        sqlite3.SQLITE_READONLY_DIRECTORY,
    }
)


def _check_regular_private(path: Path) -> bool:
    try:
        descriptor = open_private(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    os.close(descriptor)
    return True


def _read_attempt_direct(path: Path, agent: str, attempt_id: str) -> Attempt | None:
    if not _check_regular_private(path):
        return None
    for suffix in ("-wal", "-shm", "-journal"):
        _check_regular_private(path.with_name(path.name + suffix))
    with closing(
        sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=ATTEMPT_READ_TIMEOUT_SECONDS)
    ) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute(f"PRAGMA busy_timeout = {int(ATTEMPT_READ_TIMEOUT_SECONDS * 1000)}")
        version = schema_version(conn)
        _check_schema_version(path, version)
        if version <= 0:
            if conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None:
                return None
            raise OSError("missing or invalid store schema version")
        return get_attempt(conn, agent, attempt_id)


def _read_attempt_snapshot(
    state_dir: Path,
    path: Path,
    agent: str,
    attempt_id: str,
    *,
    temp_dir: str | None,
    protected: Sequence[Path],
) -> Attempt | None:
    stamps = map(_file_stamp, _snapshot_sources(path))
    needed = sum(stamp.size for stamp in stamps if stamp is not None)
    with _snapshot_dir((state_dir, *protected), temp_dir, needed) as temporary:
        copy = Path(temporary) / FILE_NAME
        _copy_snapshot(path, copy.parent)
        return _open_snapshot(
            copy, path, lambda conn: get_attempt(conn, agent, attempt_id), empty=None
        )


def read_attempt(
    state_dir: Path,
    agent: str,
    attempt_id: str,
    *,
    temp_dir: str | None = None,
    protected: Sequence[Path] = (),
) -> Attempt | None:
    path = state_dir / FILE_NAME
    try:
        try:
            return _read_attempt_direct(path, agent, attempt_id)
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode not in SNAPSHOT_FALLBACK_CODES:
                raise
            return _read_attempt_snapshot(
                state_dir, path, agent, attempt_id, temp_dir=temp_dir, protected=protected
            )
    except (OSError, sqlite3.Error) as error:
        raise _store_error(path, error) from error


def get_attempt(conn: sqlite3.Connection, agent: str, attempt_id: str) -> Attempt | None:
    if not _has_table(conn, "start_attempts"):
        return None
    row = conn.execute(
        "SELECT * FROM start_attempts WHERE agent = ? AND attempt_id = ?", (agent, attempt_id)
    ).fetchone()
    return _attempt(row) if row else None


def open_attempts(conn: sqlite3.Connection, now: datetime) -> list[Attempt]:
    if not _has_table(conn, "start_attempts"):
        return []
    rows = conn.execute(
        """SELECT * FROM start_attempts WHERE state = 'starting' AND deadline > ?
        ORDER BY announced_at, agent""",
        (iso(now),),
    )
    return [_attempt(row) for row in rows]


def open_attempt(conn: sqlite3.Connection, agent: str, now: datetime) -> Attempt | None:
    return next((attempt for attempt in open_attempts(conn, now) if attempt.agent == agent), None)


def add_attempt(conn: sqlite3.Connection, attempt: Attempt, now: datetime) -> Attempt | None:
    with write(conn):
        if not _has_table(conn, "start_attempts"):
            conn.execute(ATTEMPTS)
            _ensure_handoffs(conn)
            conn.execute(LAUNCH_FENCE)
        rival = next(
            (
                other
                for other in open_attempts(conn, now)
                if other.agent == attempt.agent
                or (attempt.session_id is not None and other.session_id == attempt.session_id)
            ),
            None,
        )
        if rival is not None:
            return rival
        conn.execute(
            """INSERT INTO start_attempts (agent, attempt_id, harness, state, session_id, marker,
            app_server_socket, deadline, announced_at, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                attempt.agent,
                attempt.attempt_id,
                attempt.harness,
                attempt.state,
                attempt.session_id,
                attempt.marker,
                attempt.app_server_socket,
                iso(attempt.deadline),
                iso(attempt.announced_at),
                attempt.reason,
            ),
        )
    return None


def _settle_attempt(conn: sqlite3.Connection, before: Attempt, after: Attempt) -> bool:
    if get_attempt(conn, before.agent, before.attempt_id) != before:
        return False
    conn.execute(
        """UPDATE start_attempts SET state = ?, session_id = ?, reason = ?
        WHERE agent = ? AND attempt_id = ?""",
        (after.state, after.session_id, after.reason, before.agent, before.attempt_id),
    )
    return True


def _ended_waits(conn: sqlite3.Connection, now: datetime) -> list[tuple[str, int]]:
    if not _has_table(conn, "start_attempts"):
        return []
    rows = conn.execute(ENDED_WAITS, (ATTEMPT_EXPIRED_REASON, iso(now)))
    return [(row["detail"], row["seq"]) for row in rows]


def _fail_waits(conn: sqlite3.Connection, now: datetime) -> int:
    ended = _ended_waits(conn, now)
    conn.executemany(
        """UPDATE messages SET state = 'failed', detail = ?, finished_at = ?
        WHERE seq = ? AND state = 'pending'""",
        [(detail, iso(now), seq) for detail, seq in ended],
    )
    return len(ended)


def expire_waits(conn: sqlite3.Connection, now: datetime) -> int:
    if not _ended_waits(conn, now) and not _has_ended_wakes(conn, now):
        return 0
    with write(conn):
        return _fail_waits(conn, now) + _settle_ended_wakes(conn, now)


def _awaits_attempt(conn: sqlite3.Connection) -> bool:
    if not _has_table(conn, "start_attempts"):
        return False
    row = conn.execute(
        f"""SELECT 1 FROM start_attempts
        JOIN messages ON target_kind = 'agent' AND target = {PARKED_TARGET}
        WHERE messages.state = 'pending' AND start_attempts.state = 'starting' LIMIT 1"""
    ).fetchone()
    return row is not None


# No binding can have this name, so no build delivers the message until the attempt completes.
def parked(attempt: Attempt) -> str:
    return f"{attempt.agent}/{attempt.attempt_id}"


def fail_attempt(
    conn: sqlite3.Connection, before: Attempt, after: Attempt, clock: Callable[[], datetime]
) -> bool:
    with write(conn):
        now = clock()
        settled = now < before.deadline and _settle_attempt(conn, before, after)
        _fail_waits(conn, now)
    return settled


def _fail_expired_started_wake(
    conn: sqlite3.Connection, agent: str, attempt_id: str, now: datetime
) -> None:
    if not _has_table(conn, "wake_requests"):
        return
    stamp = iso(now)
    rows = conn.execute(
        """SELECT request_id FROM wake_requests
        WHERE agent = ? AND state = 'started' AND attempt_id = ?
        AND deadline IS NOT NULL AND deadline <= ?""",
        (agent, attempt_id, stamp),
    ).fetchall()
    if not rows:
        return
    detail = f"start failed: attempt {attempt_id}: {ATTEMPT_EXPIRED_REASON}"
    conn.execute(
        """UPDATE messages SET state = 'failed', detail = ?, finished_at = ?
        WHERE target_kind = 'agent' AND target = ? AND state = 'pending'""",
        (detail, stamp, f"{agent}/{attempt_id}"),
    )
    conn.executemany(
        """UPDATE wake_requests SET state = 'failed', reason = 'attempt_expired',
        detail = ?, updated_at = ? WHERE agent = ? AND request_id = ?""",
        [(ATTEMPT_EXPIRED_REASON, stamp, agent, row["request_id"]) for row in rows],
    )


def complete_attempt(
    conn: sqlite3.Connection,
    before: Attempt,
    after: Attempt,
    *,
    held: Binding | None,
    binding: Binding,
    clock: Callable[[], datetime],
) -> bool:
    with write(conn):
        now = clock()
        if now >= before.deadline or get_binding(conn, before.agent) != held:
            return False
        if not _settle_attempt(conn, before, after):
            return False
        _fail_expired_started_wake(conn, before.agent, before.attempt_id, now)
        put_binding(conn, binding)
        waiting = "target_kind = 'agent' AND target = ? AND state = 'pending'"
        conn.execute(
            f"INSERT INTO start_handoffs SELECT seq, ? FROM messages WHERE {waiting}",
            (before.agent, parked(before)),
        )
        conn.execute(
            f"UPDATE messages SET target_kind = 'session', target = ? WHERE {waiting}",
            (after.session_id, parked(before)),
        )
    return True


def _ensure_handoffs(conn: sqlite3.Connection) -> None:
    if not _has_table(conn, "start_handoffs"):
        conn.execute(HANDOFFS)


def _ensure_wake_tables(conn: sqlite3.Connection) -> None:
    if not _has_table(conn, "wake_requests"):
        conn.execute(WAKE_REQUESTS)
        conn.execute(WAKE_REQUESTS_ACTIVE)


def _wake_request(row: sqlite3.Row) -> WakeRequest:
    return WakeRequest(
        agent=row["agent"],
        request_id=row["request_id"],
        state=row["state"],
        attempt_id=row["attempt_id"],
        deadline=parse_iso(row["deadline"]),
        retry_at=parse_iso(row["retry_at"]),
        reason=row["reason"],
        detail=row["detail"],
        updated_at=parse_iso(row["updated_at"]) or datetime.min.replace(tzinfo=UTC),
    )


def active_wake(conn: sqlite3.Connection, agent: str) -> WakeRequest | None:
    if not _has_table(conn, "wake_requests"):
        return None
    row = conn.execute(
        f"SELECT * FROM wake_requests WHERE agent = ? AND state IN {ACTIVE_WAKE_STATES}",
        (agent,),
    ).fetchone()
    return _wake_request(row) if row else None


def active_wakes(conn: sqlite3.Connection) -> list[WakeRequest]:
    if not _has_table(conn, "wake_requests"):
        return []
    rows = conn.execute(
        f"SELECT * FROM wake_requests WHERE state IN {ACTIVE_WAKE_STATES} "
        "ORDER BY updated_at, agent"
    )
    return [_wake_request(row) for row in rows]


def _get_wake(conn: sqlite3.Connection, agent: str, request_id: str) -> WakeRequest | None:
    if not _has_table(conn, "wake_requests"):
        return None
    row = conn.execute(
        "SELECT * FROM wake_requests WHERE agent = ? AND request_id = ?",
        (agent, request_id),
    ).fetchone()
    return _wake_request(row) if row else None


def has_pending_wake(conn: sqlite3.Connection, agent: str) -> bool:
    row = conn.execute(
        """SELECT 1 FROM messages WHERE target_kind = 'agent' AND target = ?
        AND state = 'pending' AND wake = 1 AND urgency != 'hold' LIMIT 1""",
        (agent,),
    ).fetchone()
    return row is not None


def _has_parked_pending(conn: sqlite3.Connection, agent: str, attempt_id: str) -> bool:
    row = conn.execute(
        """SELECT 1 FROM messages WHERE target_kind = 'agent' AND target = ?
        AND state = 'pending' LIMIT 1""",
        (f"{agent}/{attempt_id}",),
    ).fetchone()
    return row is not None


def _awaits_wake(conn: sqlite3.Connection) -> bool:
    if not _has_table(conn, "wake_requests"):
        return False
    row = conn.execute(
        """SELECT 1 FROM wake_requests w WHERE
        (w.state IN ('queued', 'invoking', 'deferred') AND EXISTS (
            SELECT 1 FROM messages m WHERE m.target_kind = 'agent' AND m.target = w.agent
            AND m.state = 'pending' AND m.wake = 1 AND m.urgency != 'hold'
        ))
        OR (w.state = 'started' AND w.attempt_id IS NOT NULL AND EXISTS (
            SELECT 1 FROM messages m WHERE m.target_kind = 'agent'
            AND m.target = w.agent || '/' || w.attempt_id AND m.state = 'pending'
        ))
        LIMIT 1"""
    ).fetchone()
    return row is not None


def _park_pending_wakes(conn: sqlite3.Connection, agent: str, attempt_id: str) -> int:
    cursor = conn.execute(
        """UPDATE messages SET target = ?
        WHERE target_kind = 'agent' AND target = ? AND state = 'pending'
        AND wake = 1 AND urgency != 'hold'""",
        (f"{agent}/{attempt_id}", agent),
    )
    return cursor.rowcount


def _readdress_pending_wakes(conn: sqlite3.Connection, agent: str, session_id: str) -> int:
    _ensure_handoffs(conn)
    waiting = (
        "target_kind = 'agent' AND target = ? AND state = 'pending' "
        "AND wake = 1 AND urgency != 'hold'"
    )
    conn.execute(
        f"INSERT INTO start_handoffs SELECT seq, ? FROM messages WHERE {waiting}",
        (agent, agent),
    )
    cursor = conn.execute(
        f"UPDATE messages SET target_kind = 'session', target = ? WHERE {waiting}",
        (session_id, agent),
    )
    return cursor.rowcount


def _fail_pending_wakes(conn: sqlite3.Connection, agent: str, detail: str, now: datetime) -> int:
    cursor = conn.execute(
        """UPDATE messages SET state = 'failed', detail = ?, finished_at = ?
        WHERE target_kind = 'agent' AND target = ? AND state = 'pending'
        AND wake = 1 AND urgency != 'hold'""",
        (detail, iso(now), agent),
    )
    return cursor.rowcount


def _ended_wakes(conn: sqlite3.Connection, now: datetime) -> list[WakeRequest]:
    if not _has_table(conn, "wake_requests"):
        return []
    stamp = iso(now)
    invoking = conn.execute(
        "SELECT * FROM wake_requests WHERE state = 'invoking' AND deadline <= ?",
        (stamp,),
    ).fetchall()
    ended = [_wake_request(row) for row in invoking]
    started = conn.execute("SELECT * FROM wake_requests WHERE state = 'started'").fetchall()
    for row in started:
        wake = _wake_request(row)
        attempt = get_attempt(conn, wake.agent, wake.attempt_id) if wake.attempt_id else None
        wake_expired = wake.deadline is not None and wake.deadline <= now
        if attempt is not None:
            if attempt.state != "starting" or attempt.deadline <= now or wake_expired:
                ended.append(wake)
        elif wake_expired:
            ended.append(wake)
    return ended


def _has_ended_wakes(conn: sqlite3.Connection, now: datetime) -> bool:
    return bool(_ended_wakes(conn, now))


def _park_onto_open_attempt(
    conn: sqlite3.Connection, agent: str, request_id: str, now: datetime
) -> WakeRequest | None:
    attempt = open_attempt(conn, agent, now)
    if attempt is None:
        return None
    count = _park_pending_wakes(conn, agent, attempt.attempt_id)
    new_state = (
        "started" if count or _has_parked_pending(conn, agent, attempt.attempt_id) else "done"
    )
    conn.execute(
        """UPDATE wake_requests SET state = ?, attempt_id = ?, deadline = ?, retry_at = NULL,
        updated_at = ? WHERE agent = ? AND request_id = ?""",
        (new_state, attempt.attempt_id, iso(attempt.deadline), iso(now), agent, request_id),
    )
    return _get_wake(conn, agent, request_id)


def _settle_ended_wakes(conn: sqlite3.Connection, now: datetime) -> int:
    ended = _ended_wakes(conn, now)
    stamp = iso(now)
    for wake in ended:
        if wake.state == "invoking":
            if _park_onto_open_attempt(conn, wake.agent, wake.request_id, now) is not None:
                continue
            detail = f"wake failed: timeout: request {wake.request_id}: {WAKE_TIMEOUT_REASON}"
            _fail_pending_wakes(conn, wake.agent, detail, now)
            conn.execute(
                """UPDATE wake_requests SET state = 'failed', reason = 'timeout',
                detail = ?, updated_at = ? WHERE agent = ? AND request_id = ?""",
                (detail, stamp, wake.agent, wake.request_id),
            )
            continue
        attempt = get_attempt(conn, wake.agent, wake.attempt_id) if wake.attempt_id else None
        if attempt is not None and attempt.state == "live":
            conn.execute(
                """UPDATE wake_requests SET state = 'done', updated_at = ?
                WHERE agent = ? AND request_id = ?""",
                (stamp, wake.agent, wake.request_id),
            )
        elif attempt is not None and attempt.state == "failed":
            conn.execute(
                """UPDATE wake_requests SET state = 'failed', reason = 'attempt_failed',
                detail = ?, updated_at = ? WHERE agent = ? AND request_id = ?""",
                (attempt.reason, stamp, wake.agent, wake.request_id),
            )
        elif wake.attempt_id is not None:
            detail = f"start failed: attempt {wake.attempt_id}: {ATTEMPT_EXPIRED_REASON}"
            conn.execute(
                """UPDATE messages SET state = 'failed', detail = ?, finished_at = ?
                WHERE target_kind = 'agent' AND target = ? AND state = 'pending'""",
                (detail, stamp, f"{wake.agent}/{wake.attempt_id}"),
            )
            conn.execute(
                """UPDATE wake_requests SET state = 'failed', reason = 'attempt_expired',
                detail = ?, updated_at = ? WHERE agent = ? AND request_id = ?""",
                (ATTEMPT_EXPIRED_REASON, stamp, wake.agent, wake.request_id),
            )
    return len(ended)


def enqueue_wake(
    conn: sqlite3.Connection, agent: str, message: Message, request_id: str, now: datetime
) -> tuple[Message, str | None, bool]:
    with write(conn):
        if message.key is not None:
            existing = find_by_key(conn, message.key)
            if existing is not None:
                return existing, None, False
        _ensure_wake_tables(conn)
        _fail_waits(conn, now)
        _settle_ended_wakes(conn, now)
        attempt = open_attempt(conn, agent, now)
        if attempt is not None:
            put_message(conn, replace(message, target=parked(attempt)))
            return get_message(conn, message.id), attempt.attempt_id, False
        active = active_wake(conn, agent)
        if active is not None and active.state == "started" and active.attempt_id is not None:
            put_message(conn, replace(message, target=f"{agent}/{active.attempt_id}"))
            return get_message(conn, message.id), active.attempt_id, False
        put_message(conn, message)
        if active is not None:
            return get_message(conn, message.id), None, False
        conn.execute(
            """INSERT INTO wake_requests (agent, request_id, state, updated_at)
            VALUES (?, ?, 'queued', ?)""",
            (agent, request_id, iso(now)),
        )
        return get_message(conn, message.id), None, True


def sync_wake_attempt(conn: sqlite3.Connection, agent: str, now: datetime) -> bool:
    if not _has_table(conn, "wake_requests"):
        return False
    with write(conn):
        _fail_waits(conn, now)
        _settle_ended_wakes(conn, now)
        active = active_wake(conn, agent)
        if active is None or active.state not in ("queued", "deferred"):
            return False
        return _park_onto_open_attempt(conn, agent, active.request_id, now) is not None


def claim_wake(
    conn: sqlite3.Connection, agent: str, new_request_id: str, deadline: datetime, now: datetime
) -> WakeRequest | None:
    if not _has_table(conn, "wake_requests"):
        return None
    with write(conn):
        _fail_waits(conn, now)
        _settle_ended_wakes(conn, now)
        active = active_wake(conn, agent)
        if active is None or active.state not in ("queued", "deferred"):
            return None
        if active.state == "deferred" and active.retry_at is not None and now < active.retry_at:
            return None
        stamp = iso(now)
        if not has_pending_wake(conn, agent):
            conn.execute(
                """UPDATE wake_requests SET state = 'done', updated_at = ?
                WHERE agent = ? AND request_id = ?""",
                (stamp, agent, active.request_id),
            )
            return None
        if _park_onto_open_attempt(conn, agent, active.request_id, now) is not None:
            return None
        if active.state == "queued":
            conn.execute(
                """UPDATE wake_requests SET state = 'invoking', deadline = ?, updated_at = ?
                WHERE agent = ? AND request_id = ?""",
                (iso(deadline), stamp, agent, active.request_id),
            )
            return _get_wake(conn, agent, active.request_id)
        conn.execute(
            """UPDATE wake_requests SET state = 'done', updated_at = ?
            WHERE agent = ? AND request_id = ?""",
            (stamp, agent, active.request_id),
        )
        conn.execute(
            """INSERT INTO wake_requests (agent, request_id, state, deadline, updated_at)
            VALUES (?, ?, 'invoking', ?, ?)""",
            (agent, new_request_id, iso(deadline), stamp),
        )
        return _get_wake(conn, agent, new_request_id)


def finish_wake_started(
    conn: sqlite3.Connection,
    agent: str,
    request_id: str,
    attempt_id: str,
    reply_deadline: datetime,
    now: datetime,
) -> WakeRequest | None:
    with write(conn):
        current = _get_wake(conn, agent, request_id)
        if current is None or current.state != "invoking":
            return current
        stamp = iso(now)
        attempt = get_attempt(conn, agent, attempt_id)
        if attempt is not None and attempt.state == "live" and attempt.session_id is not None:
            _readdress_pending_wakes(conn, agent, attempt.session_id)
            conn.execute(
                """UPDATE wake_requests SET state = 'done', attempt_id = ?, deadline = ?,
                updated_at = ? WHERE agent = ? AND request_id = ?""",
                (attempt_id, iso(attempt.deadline), stamp, agent, request_id),
            )
        elif attempt is not None and attempt.state == "failed":
            detail = f"start failed: attempt {attempt_id}: {attempt.reason}"
            _fail_pending_wakes(conn, agent, detail, now)
            conn.execute(
                """UPDATE wake_requests SET state = 'failed', attempt_id = ?,
                reason = 'attempt_failed', detail = ?, updated_at = ?
                WHERE agent = ? AND request_id = ?""",
                (attempt_id, attempt.reason, stamp, agent, request_id),
            )
        else:
            effective = (
                min(attempt.deadline, reply_deadline) if attempt is not None else reply_deadline
            )
            if now >= effective:
                detail = f"start failed: attempt {attempt_id}: {ATTEMPT_EXPIRED_REASON}"
                _fail_pending_wakes(conn, agent, detail, now)
                conn.execute(
                    """UPDATE wake_requests SET state = 'failed', attempt_id = ?,
                    reason = 'attempt_expired', detail = ?, updated_at = ?
                    WHERE agent = ? AND request_id = ?""",
                    (attempt_id, ATTEMPT_EXPIRED_REASON, stamp, agent, request_id),
                )
            else:
                count = _park_pending_wakes(conn, agent, attempt_id)
                still_waiting = count > 0 or _has_parked_pending(conn, agent, attempt_id)
                new_state = "started" if still_waiting else "done"
                conn.execute(
                    """UPDATE wake_requests SET state = ?, attempt_id = ?, deadline = ?,
                    updated_at = ? WHERE agent = ? AND request_id = ?""",
                    (new_state, attempt_id, iso(effective), stamp, agent, request_id),
                )
        return _get_wake(conn, agent, request_id)


def _awaiting_running(wake: WakeRequest) -> bool:
    return wake.state == "invoking" or (wake.state == "queued" and wake.reason == "already_running")


def defer_wake_running(
    conn: sqlite3.Connection, agent: str, request_id: str, session_id: str, now: datetime
) -> WakeRequest | None:
    with write(conn):
        current = _get_wake(conn, agent, request_id)
        if current is None or not _awaiting_running(current):
            return current
        conn.execute(
            """UPDATE wake_requests SET state = 'queued', reason = 'already_running',
            detail = ?, deadline = NULL, updated_at = ? WHERE agent = ? AND request_id = ?""",
            (session_id, iso(now), agent, request_id),
        )
        return _get_wake(conn, agent, request_id)


def finish_wake_running(
    conn: sqlite3.Connection, agent: str, request_id: str, session_id: str, now: datetime
) -> WakeRequest | None:
    with write(conn):
        current = _get_wake(conn, agent, request_id)
        if current is None or not _awaiting_running(current):
            return current
        _readdress_pending_wakes(conn, agent, session_id)
        conn.execute(
            """UPDATE wake_requests SET state = 'done', reason = NULL, detail = ?, updated_at = ?
            WHERE agent = ? AND request_id = ?""",
            (f"already_running {session_id}", iso(now), agent, request_id),
        )
        return _get_wake(conn, agent, request_id)


def finish_wake_deferred(
    conn: sqlite3.Connection, agent: str, request_id: str, retry_at: datetime, now: datetime
) -> WakeRequest | None:
    with write(conn):
        current = _get_wake(conn, agent, request_id)
        if current is None or current.state != "invoking":
            return current
        state = "deferred" if has_pending_wake(conn, agent) else "done"
        conn.execute(
            """UPDATE wake_requests SET state = ?, retry_at = ?, deadline = NULL, updated_at = ?
            WHERE agent = ? AND request_id = ?""",
            (state, iso(retry_at), iso(now), agent, request_id),
        )
        return _get_wake(conn, agent, request_id)


def finish_wake_failed(
    conn: sqlite3.Connection,
    agent: str,
    request_id: str,
    reason_code: str,
    detail: str,
    now: datetime,
) -> WakeRequest | None:
    with write(conn):
        current = _get_wake(conn, agent, request_id)
        if current is None or not _awaiting_running(current):
            return current
        parked_wake = _park_onto_open_attempt(conn, agent, request_id, now)
        if parked_wake is not None:
            return parked_wake
        _fail_pending_wakes(conn, agent, detail, now)
        conn.execute(
            """UPDATE wake_requests SET state = 'failed', reason = ?, detail = ?, updated_at = ?
            WHERE agent = ? AND request_id = ?""",
            (reason_code, detail, iso(now), agent, request_id),
        )
        return _get_wake(conn, agent, request_id)


def settle_wake_done(conn: sqlite3.Connection, agent: str, request_id: str, now: datetime) -> None:
    if not _has_table(conn, "wake_requests"):
        return
    with write(conn):
        conn.execute(
            """UPDATE wake_requests SET state = 'done', updated_at = ?
            WHERE agent = ? AND request_id = ? AND state IN ('queued', 'invoking', 'deferred')""",
            (iso(now), agent, request_id),
        )


def fail_active_wake(
    conn: sqlite3.Connection,
    agent: str,
    request_id: str,
    reason_code: str,
    detail: str,
    now: datetime,
) -> WakeRequest | None:
    if not _has_table(conn, "wake_requests"):
        return None
    with write(conn):
        current = _get_wake(conn, agent, request_id)
        if current is None or current.state not in ("queued", "deferred"):
            return current
        _fail_pending_wakes(conn, agent, detail, now)
        conn.execute(
            """UPDATE wake_requests SET state = 'failed', reason = ?, detail = ?, updated_at = ?
            WHERE agent = ? AND request_id = ?""",
            (reason_code, detail, iso(now), agent, request_id),
        )
        return _get_wake(conn, agent, request_id)
