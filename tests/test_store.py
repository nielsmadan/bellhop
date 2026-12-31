import multiprocessing
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from bellhop import store
from bellhop.delivery import Channel, confirm_if_seen, push
from bellhop.envelope import render
from bellhop.errors import BellhopError
from bellhop.jsonout import message_object
from bellhop.models import Attempt, Binding, Message, ProcessGeneration, PushResult
from bellhop.routes.fake import FakeRoute
from bellhop.store import (
    ABANDONED_DETAIL,
    SCHEMA_VERSION,
    SWEEP_SQL,
    V1,
    V2,
    V3,
    Push,
    abandon_starts,
    add_attempt,
    awaiting_confirmation,
    begin_start,
    bindings,
    claim,
    confirm,
    enable_wal,
    expire_sessions,
    fail_pending,
    fail_start,
    finish_start,
    get_binding,
    get_message,
    get_messages,
    has_work,
    holds_for_session,
    holds_waiting,
    insert_message,
    launch_message,
    older_pending,
    oldest_pending,
    open_start,
    pending_targets,
    prune,
    read_attempt,
    read_listing,
    record_launch_server,
    record_outcome,
    save_binding_unless,
    schema_version,
    set_degraded,
    settle_pending,
    sweep_sending,
    take_inbox,
    try_record_launch_server,
)
from bellhop.store import connect as open_connection
from bellhop.transcripts import PlainTranscripts
from conftest import (
    ANTIGRAVITY_SESSION,
    NOW,
    append_native_input,
    make_message,
    native_session,
    snapshot_files,
)

OPENED: list[sqlite3.Connection] = []


def never(existing: object) -> bool:
    return False


def connect(path: Path) -> sqlite3.Connection:
    conn = open_connection(path)
    OPENED.append(conn)
    return conn


@pytest.fixture(autouse=True)
def close_connections() -> Iterator[None]:
    yield
    while OPENED:
        OPENED.pop().close()


def _open(path: Path) -> None:
    open_connection(path).close()


def test_a_new_store_is_private_and_at_the_current_schema(tmp_path: Path) -> None:
    path = tmp_path / "state" / "bellhop.sqlite"
    conn = connect(path)

    assert schema_version(conn) == SCHEMA_VERSION
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_a_newer_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "bellhop.sqlite"
    connect(path).execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")

    with pytest.raises(
        BellhopError, match=f"has schema version 99; this bellhop reads up to {SCHEMA_VERSION}"
    ):
        connect(path)


def test_generation_is_durable_before_transport_and_cannot_change_on_retry(tmp_path: Path) -> None:
    path = tmp_path / "bellhop.sqlite"
    conn = connect(path)
    message = insert_message(conn, make_message(1, harness="antigravity"))
    pin = ProcessGeneration(73, "2026-12-23T00:01:02.000000001Z")
    sending = Push("s1", "antigravity-language-server", 30, tmp_path / "log", pin)
    assert claim(conn, message.id, sending, NOW)
    observed = store.get_message(connect(path), message.id)
    assert observed.state == "sending"
    assert message_object(observed)["target"]["process_generation"] == {  # type: ignore[index]
        "pid": 73,
        "started_at": "2026-12-23T00:01:02.000000001Z",
    }
    record_outcome(conn, message.id, PushResult("busy", "unwritten"), NOW)
    assert not claim(conn, message.id, replace(sending, generation=replace(pin, pid=80)), NOW)
    assert store.get_message(conn, message.id).generation == pin
    assert claim(conn, message.id, sending, NOW)


@pytest.mark.parametrize("legacy_busy", [False, True], ids=["sent", "deferred-again"])
def test_v3_claim_invalidates_a_previous_pin_before_legacy_transport(
    tmp_path: Path, native_transcript: Path, legacy_busy: bool
) -> None:
    path = tmp_path / store.FILE_NAME
    session = native_session(native_transcript)
    with closing(open_connection(path)) as observer, closing(open_connection(path)) as legacy:
        msg = insert_message(
            observer, make_message(1, harness="antigravity", target=session.session_id)
        )
        route = FakeRoute(outcomes=["busy"])
        pinned = push(observer, msg, session, Channel(route), NOW, interrupt=False)
        assert (pinned.state, pinned.generation) == ("pending", session.generation)
        # The unmodified UPDATE from v0.5.0 store.claim; same time, route, path and offset.
        with store.write(legacy):
            updated = legacy.execute(
                """UPDATE messages SET state = 'sending', session_id = ?, route = ?,
                transcript_offset = ?, transcript = ?, sent_at = ? WHERE id = ? AND state = 'pending'""",
                (session.session_id, route.name, 0, str(native_transcript), store.iso(NOW), msg.id),
            )
            assert updated.rowcount == 1
        claimed = store.get_message(observer, msg.id)
        assert claimed.state == "sending"
        assert (
            claimed.generation,
            claimed.transcript,
            claimed.transcript_offset,
            claimed.transcript_prefix,
            claimed.envelope_waiting,
        ) == (None,) * 5
        if legacy_busy:
            legacy.execute(
                """UPDATE messages SET state = 'pending', detail = 'busy', sent_at = NULL,
                transcript_offset = NULL, transcript = NULL WHERE id = ? AND state = 'sending'""",
                (msg.id,),
            )
            store.fail_replaced_retry(observer, pinned, NOW)
            sent = push(observer, pinned, session, Channel(route), NOW, interrupt=False)
        else:
            # No legacy outcome: crash recovery settles the claim without another push.
            assert sweep_sending(observer, NOW + timedelta(minutes=1)) == 1
            sent = store.get_message(observer, msg.id)
        append_native_input(native_transcript, route.pushes[-1][1])
        assert (sent.state, sent.generation, sent.transcript_offset) == ("sent", None, None)
        assert not awaiting_confirmation(observer, NOW)
        assert confirm_if_seen(observer, sent, session, PlainTranscripts(), NOW) == sent


def _crash_before_inserting_evidence(path: Path, message_id: str, attempt: Push) -> None:
    conn = open_connection(path)

    def lose_writer(sql: str) -> None:
        if sql.startswith("INSERT INTO antigravity_receipts"):
            os._exit(79)

    conn.set_trace_callback(lose_writer)
    claim(conn, message_id, attempt, NOW)


def test_crash_inside_first_receipt_transaction_leaves_neither_claim_nor_evidence(
    tmp_path: Path, native_transcript: Path
) -> None:
    path = tmp_path / store.FILE_NAME
    session = native_session(native_transcript)
    with closing(open_connection(path)) as writer:
        pending = insert_message(
            writer, make_message(1, harness="antigravity", target=session.session_id)
        )
    attempt = Push(
        session.session_id, "fake", 0, native_transcript, session.generation, "prefix", 0
    )
    worker = multiprocessing.get_context("spawn").Process(
        target=_crash_before_inserting_evidence, args=(path, pending.id, attempt)
    )
    worker.start()
    try:
        worker.join(10)
        assert worker.exitcode == 79
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join(5)
    with closing(open_connection(path)) as recovered:
        assert store.get_message(recovered, pending.id) == pending
        assert not recovered.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'antigravity_receipts'"
        ).fetchall()
        assert claim(recovered, pending.id, attempt, NOW)
        observed = store.get_message(recovered, pending.id)
        assert (observed.state, observed.generation, observed.transcript) == (
            "sending",
            session.generation,
            native_transcript,
        )


def test_two_processes_creating_the_store_at_once_both_succeed(tmp_path: Path) -> None:
    path = tmp_path / "bellhop.sqlite"
    context = multiprocessing.get_context("spawn")
    workers = [context.Process(target=_open, args=(path,)) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)

    assert [worker.exitcode for worker in workers] == [0, 0, 0, 0]
    assert schema_version(connect(path)) == SCHEMA_VERSION


def test_connect_retries_when_a_companion_file_vanishes_before_fstat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "bellhop.sqlite"
    shm = path.with_name(f"{path.name}-shm")
    shm.touch()
    real_fstat = os.fstat
    unlinked = False

    def fstat_with_unlink(fd: int) -> os.stat_result:
        nonlocal unlinked
        info = real_fstat(fd)
        if not unlinked and shm.exists() and info.st_ino == shm.stat().st_ino:
            unlinked = True
            shm.unlink()
            return real_fstat(fd)
        return info

    monkeypatch.setattr("bellhop.files.os.fstat", fstat_with_unlink)

    with closing(connect(path)) as conn:
        assert schema_version(conn) == SCHEMA_VERSION
    assert unlinked


def test_the_wal_switch_is_retried_while_the_database_is_busy() -> None:
    calls: list[str] = []

    class Busy:
        def execute(self, sql: str) -> None:
            calls.append(sql)
            if len(calls) < 3:
                raise sqlite3.OperationalError("database is locked")

    ticks = iter(range(100))
    enable_wal(Busy(), clock=lambda: float(next(ticks)), sleep=lambda _: None)  # type: ignore[arg-type]

    assert calls == ["PRAGMA journal_mode = WAL"] * 3


def test_the_wal_switch_raises_other_errors_at_once() -> None:
    calls: list[str] = []

    class Broken:
        def execute(self, sql: str) -> None:
            calls.append(sql)
            raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        enable_wal(Broken(), clock=lambda: 0.0, sleep=lambda _: None)  # type: ignore[arg-type]

    assert len(calls) == 1


def test_the_wal_switch_gives_up_at_the_deadline() -> None:
    class Busy:
        def execute(self, sql: str) -> None:
            raise sqlite3.OperationalError("database is locked")

    ticks = iter([0.0, 10.0, 31.0])
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        enable_wal(Busy(), clock=lambda: next(ticks), sleep=lambda _: None)  # type: ignore[arg-type]


def test_opening_waits_for_an_exclusive_lock_on_a_fresh_file(tmp_path: Path) -> None:
    path = tmp_path / "bellhop.sqlite"
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    OPENED.append(holder)
    holder.execute("BEGIN EXCLUSIVE")
    holder.execute("CREATE TABLE hold (x)")
    timer = threading.Timer(0.3, lambda: holder.execute("ROLLBACK"))
    started = time.monotonic()
    timer.start()

    conn = connect(path)

    timer.join()
    assert time.monotonic() - started >= 0.25
    assert schema_version(conn) == SCHEMA_VERSION


def test_a_known_key_returns_the_existing_message(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    first = insert_message(conn, make_message(1, key="k1"))

    second = insert_message(conn, make_message(2, key="k1", body="other"))

    assert second == first
    assert get_messages(conn, [make_message(2).id]) == []


def test_ordering_and_hold_counts(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    first = insert_message(conn, make_message(1))
    second = insert_message(conn, make_message(2))
    insert_message(conn, make_message(3, urgency="hold"))

    assert older_pending(conn, [("session", "s1")], second.seq, "idle") is True
    assert older_pending(conn, [("session", "s1")], first.seq, "idle") is False
    assert holds_waiting(conn, "session", "s1") == 1
    assert oldest_pending(conn, "session", "s1") == first
    assert pending_targets(conn) == [("session", "s1")]


def test_an_older_message_in_flight_or_to_the_other_address_counts_as_older(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    flying = insert_message(conn, make_message(1))
    claim(conn, flying.id, Push("s1", "fake", None), NOW)
    to_agent = insert_message(conn, make_message(2, target_kind="agent", target="enki"))
    newer = insert_message(conn, make_message(3))

    assert older_pending(conn, [("session", "s1")], newer.seq, "idle") is True
    assert older_pending(conn, [("session", "s9"), ("agent", "enki")], newer.seq, "idle") is True
    assert older_pending(conn, [("session", "s9")], to_agent.seq, "idle") is False


def test_claim_then_each_outcome(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    states = {}
    for number, outcome in enumerate(("accepted", "busy", "rejected", "unknown"), start=1):
        stored = insert_message(conn, make_message(number))
        assert claim(conn, stored.id, Push("s1", "fake", 7), NOW) is True
        assert claim(conn, stored.id, Push("s1", "fake", 7), NOW) is False
        result = record_outcome(conn, stored.id, PushResult(outcome, f"said {outcome}"), NOW)  # type: ignore[arg-type]
        states[outcome] = (result.state, result.detail, result.transcript_offset)

    assert states == {
        "accepted": ("sent", "said accepted", 7),
        "busy": ("pending", "said busy", None),
        "rejected": ("failed", "said rejected", 7),
        "unknown": ("sent", "said unknown", 7),
    }


def test_a_stale_claim_is_swept_to_sent_with_an_unknown_outcome(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    stored = insert_message(conn, make_message(1))
    claim(conn, stored.id, Push("s1", "fake", None), NOW)

    assert sweep_sending(conn, NOW - timedelta(seconds=30)) == 0
    assert sweep_sending(conn, NOW + timedelta(seconds=1)) == 1
    [swept] = get_messages(conn, [stored.id])
    assert (swept.state, swept.detail) == ("sent", "outcome unknown")
    assert (
        record_outcome(conn, stored.id, PushResult("accepted", "late"), NOW).detail
        == "outcome unknown"
    )


def test_inbox_takes_holds_once_and_peek_leaves_them(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    insert_message(conn, make_message(1, urgency="hold"))
    insert_message(conn, make_message(2, urgency="hold", target_kind="agent", target="enki"))
    insert_message(conn, make_message(3, urgency="idle"))
    targets = [("session", "s1"), ("agent", "enki")]

    peeked = take_inbox(conn, targets, peek=True, now=NOW)  # type: ignore[arg-type]
    taken = take_inbox(conn, targets, peek=False, now=NOW)  # type: ignore[arg-type]

    assert [m.body for m in peeked] == ["body 1", "body 2"]
    assert [(m.body, m.state) for m in taken] == [("body 1", "read"), ("body 2", "read")]
    assert take_inbox(conn, targets, peek=False, now=NOW) == []  # type: ignore[arg-type]


def test_session_messages_expire_but_holds_and_agent_messages_do_not(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    day_old = NOW - timedelta(hours=25)
    old = insert_message(conn, make_message(1, created_at=day_old))
    hold = insert_message(conn, make_message(2, urgency="hold", created_at=day_old))
    agent = insert_message(
        conn, make_message(3, target_kind="agent", target="enki", created_at=day_old)
    )

    assert expire_sessions(conn, NOW - timedelta(hours=24), NOW) == 1

    states = {m.id: (m.state, m.detail) for m in get_messages(conn, [old.id, hold.id, agent.id])}
    assert states == {
        old.id: ("failed", "expired"),
        hold.id: ("pending", None),
        agent.id: ("pending", None),
    }


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
def test_transcript_confirmation_after_a_native_pin(tmp_path: Path, harness: str) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    native = insert_message(conn, make_message(1, harness="antigravity"))
    pin = ProcessGeneration(73, "2026-12-23T00:01:02Z")
    assert claim(conn, native.id, Push("s1", "native", 0, tmp_path / "log", pin), NOW)
    record_outcome(conn, native.id, PushResult("accepted", "ok"), NOW)
    confirm(conn, native.id, NOW)
    ordinary = insert_message(conn, make_message(2, harness=harness))
    assert claim(conn, ordinary.id, Push("s2", "fake", 0), NOW)
    record_outcome(conn, ordinary.id, PushResult("accepted", "ok"), NOW)
    assert has_work(conn, NOW)
    assert [row.id for row in awaiting_confirmation(conn, NOW)] == [ordinary.id]
    confirm(conn, ordinary.id, NOW)
    assert not has_work(conn, NOW)


def test_confirmation_ends_the_work_and_a_gone_session_fails_only_its_pushes(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    sent = insert_message(conn, make_message(1, target="s2"))
    claim(conn, sent.id, Push("s2", "fake", 0), NOW)
    record_outcome(conn, sent.id, PushResult("accepted", "ok"), NOW)
    waiting = insert_message(conn, make_message(2))
    hold = insert_message(conn, make_message(3, urgency="hold"))

    assert [m.id for m in awaiting_confirmation(conn, NOW - timedelta(minutes=10))] == [sent.id]
    assert confirm(conn, sent.id, NOW).state == "confirmed"
    assert has_work(conn, NOW - timedelta(minutes=10)) is True
    assert fail_pending(conn, "session", "s1", "session gone", NOW) == 1
    assert has_work(conn, NOW - timedelta(minutes=10)) is False
    assert [m.state for m in get_messages(conn, [waiting.id, hold.id])] == ["failed", "pending"]


def test_prune_goes_by_when_a_message_became_final(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    month_ago = NOW - timedelta(days=31)
    long_done = insert_message(conn, make_message(1, created_at=month_ago))
    fail_pending(conn, "session", "s1", "session gone", month_ago)
    just_done = insert_message(
        conn, make_message(2, target_kind="agent", target="enki", created_at=month_ago)
    )
    fail_pending(conn, "agent", "enki", "session gone", NOW)
    read = insert_message(conn, make_message(3, urgency="hold", created_at=month_ago))
    take_inbox(conn, [("session", "s1")], peek=False, now=NOW)

    assert prune(conn, NOW - timedelta(days=30), NOW) == 1
    kept = get_messages(conn, [long_done.id, just_done.id, read.id])
    assert [m.id for m in kept] == [just_done.id, read.id]


def test_a_version_1_store_gains_finish_times_on_open(tmp_path: Path) -> None:
    path = tmp_path / "bellhop.sqlite"
    old = sqlite3.connect(path, isolation_level=None)
    for statement in V1:
        old.execute(statement)
    old.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    old.execute(
        """INSERT INTO messages (id, target_kind, target, sender, body, urgency, state,
        created_at, confirmed_at) VALUES ('bh_000000000001', 'session', 's1', 'x', 'b', 'idle',
        'confirmed', '2026-09-01T00:00:00Z', '2026-11-14T09:00:00Z')"""
    )
    old.close()

    conn = connect(path)

    assert schema_version(conn) == SCHEMA_VERSION
    assert prune(conn, NOW - timedelta(days=30), NOW) == 0


def test_read_listing_preserves_a_closed_store_and_counts_only_pending(tmp_path: Path) -> None:
    state = tmp_path / "state"
    path = state / "bellhop.sqlite"
    binding = binding_named("enki")
    with closing(open_connection(path)) as writer:
        save_binding_unless(writer, binding, never)
        insert_message(writer, make_message(1))
        insert_message(writer, make_message(2, state="sent"))
        insert_message(writer, make_message(3, target_kind="agent", target="enki", urgency="hold"))
        insert_message(writer, make_message(4, target="unlisted"))
    before = snapshot_files(state)

    listing = read_listing(state, session_ids=("s1",))

    assert listing.bindings == [binding]
    assert listing.pending == {("session", "s1"): 1, ("agent", "enki"): 1}
    assert snapshot_files(state) == before


def test_read_listing_reads_a_version_1_store_without_migrating(tmp_path: Path) -> None:
    path = tmp_path / "bellhop.sqlite"
    binding = binding_named("enki")
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        for statement in V1:
            writer.execute(statement)
        writer.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        save_binding_unless(writer, binding, never)
    before = path.read_bytes()

    assert read_listing(tmp_path).bindings == [binding]
    assert path.read_bytes() == before


def test_read_listing_recovers_a_hot_journal_only_on_the_copy(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    path = state / "bellhop.sqlite"
    binding = binding_named("enki")
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        for statement in V1:
            writer.execute(statement)
        writer.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        save_binding_unless(writer, binding, never)
    script = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute('PRAGMA cache_size=2')
conn.execute('BEGIN IMMEDIATE')
conn.execute("UPDATE bindings SET state = 'failed'")
conn.execute('CREATE TABLE spill(body TEXT)')
conn.executemany('INSERT INTO spill VALUES (?)', [('x' * 4000,)] * 40)
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", script, str(path)], timeout=5, check=True)
    before = snapshot_files(state)

    assert Path("bellhop.sqlite-journal") in before
    assert read_listing(state).bindings == [binding]
    assert snapshot_files(state) == before


@pytest.mark.parametrize("preference", ["private", "untrusted", "too-small"])
def test_read_listing_uses_a_trusted_temporary_directory_with_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preference: str
) -> None:
    state = tmp_path / "state"
    scratch = tmp_path / "preferred" / "scratch"
    scratch.mkdir(parents=True)
    if preference == "untrusted":
        scratch.parent.chmod(0o777)
    if preference == "too-small":
        disk_usage = shutil.disk_usage
        monkeypatch.setattr(
            shutil,
            "disk_usage",
            lambda path: disk_usage(path)._replace(free=0) if path == scratch else disk_usage(path),
        )
    writer = connect(state / "bellhop.sqlite")
    binding = binding_named("enki")
    save_binding_unless(writer, binding, never)
    used = []
    temporary_directory = tempfile.TemporaryDirectory

    def record(*, prefix: str, dir: Path) -> tempfile.TemporaryDirectory[str]:
        used.append(dir)
        return temporary_directory(prefix=prefix, dir=dir)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", record)

    assert read_listing(state, temp_dir=str(scratch)).bindings == [binding]
    expected = scratch if preference == "private" else Path("/tmp").resolve()
    assert used == [expected]
    assert list(scratch.iterdir()) == []


def test_read_listing_reports_insufficient_scratch_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    connect(state / "bellhop.sqlite").close()
    before = snapshot_files(state)
    full = shutil.disk_usage(tmp_path)._replace(free=0)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: full)

    with pytest.raises(BellhopError, match="not enough temporary space") as caught:
        read_listing(state)

    assert caught.value.code == "store_error"
    assert snapshot_files(state) == before


def test_read_listing_retries_a_commit_during_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "bellhop.sqlite"
    writer = connect(path)
    insert_message(writer, make_message(1))
    copy_file = store._copy_file
    main_copies = 0

    def commit_after_copy(src: Path, dest: Path, stamp: store._FileStamp | None) -> bool:
        nonlocal main_copies
        copied = copy_file(src, dest, stamp)
        if src == path:
            main_copies += 1
            if main_copies == 1:
                insert_message(writer, make_message(2))
        return copied

    monkeypatch.setattr(store, "_copy_file", commit_after_copy)

    assert read_listing(tmp_path, session_ids=("s1",)).pending == {("session", "s1"): 2}
    assert main_copies == 1


def test_read_listing_fails_if_the_store_keeps_changing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(tmp_path / "bellhop.sqlite")
    monkeypatch.setattr(store, "_copy_file", lambda *_: False)

    with pytest.raises(BellhopError, match="changed while taking a read-only snapshot") as caught:
        read_listing(tmp_path)

    assert caught.value.code == "store_error"


def test_opening_a_current_store_does_not_wait_for_the_write_lock(tmp_path: Path) -> None:
    path = tmp_path / "bellhop.sqlite"
    connect(path).close()
    writer = connect(path)
    writer.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    try:
        connect(path).close()
    finally:
        writer.execute("ROLLBACK")

    assert time.monotonic() - started < 2


def test_a_binding_is_saved_only_when_the_holder_allows_it(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    first = binding_named("enki", session_id="s1")
    second = binding_named("enki", session_id="s2")

    assert save_binding_unless(conn, first, lambda existing: existing is not None) is None
    assert save_binding_unless(conn, second, lambda existing: existing is not None) == first
    assert bindings(conn) == [first]


def binding_named(agent: str, **changes: object) -> Binding:
    base = Binding(
        agent=agent,
        harness="claude",
        state="live",
        session_id="s1",
        pid=42,
        process_started_at=NOW,
        app_server_socket=None,
        app_server_pid=None,
        tmux_target=None,
        cause="bind",
        detail=None,
        updated_at=NOW,
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def test_bindings_round_trip(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    binding = binding_named("enki")

    save_binding_unless(conn, binding, never)

    assert get_binding(conn, "enki") == binding
    assert get_binding(conn, "nobody") is None


def test_a_symlinked_store_file_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.sqlite"
    target.write_text("")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "bellhop.sqlite").symlink_to(target)

    with pytest.raises(BellhopError) as caught:
        connect(tmp_path / "state" / "bellhop.sqlite")

    assert caught.value.code == "store_error"


@pytest.mark.parametrize("with_receipts", [False, True])
def test_the_per_tick_queries_use_the_partial_index(tmp_path: Path, with_receipts: bool) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    if with_receipts:
        conn.execute(store.RECEIPTS)
    for sql in (store.has_work_sql(conn), store.awaiting_sql(conn), SWEEP_SQL):
        plan = conn.execute(f"EXPLAIN QUERY PLAN {sql}", ("2026-11-14T09:00:00Z",)).fetchall()
        assert any("messages_open" in str(tuple(row)) for row in plan)


def test_a_starting_binding_is_work_alone_and_for_its_agents_messages(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    window = NOW - timedelta(minutes=10)
    save_binding_unless(conn, binding_named("enki", state="starting"), never)
    assert has_work(conn, window) is True

    insert_message(conn, make_message(1, target_kind="agent", target="enki"))
    save_binding_unless(conn, binding_named("enki", state="failed"), never)
    assert has_work(conn, window) is False
    save_binding_unless(conn, binding_named("enki", state="starting"), never)
    assert has_work(conn, window) is True


def test_a_version_2_store_gains_the_transcript_column(tmp_path: Path) -> None:
    path = tmp_path / "bellhop.sqlite"
    old = sqlite3.connect(path, isolation_level=None)
    for statement in (*V1, *V2):
        old.execute(statement)
    old.execute("INSERT INTO meta VALUES ('schema_version', '2')")
    old.close()

    conn = connect(path)
    stored = insert_message(conn, make_message(1))
    claim(conn, stored.id, Push("s1", "fake", 3, Path("/t/s1.jsonl")), NOW)

    assert schema_version(conn) == SCHEMA_VERSION
    assert get_messages(conn, [stored.id])[0].transcript == Path("/t/s1.jsonl")


@pytest.mark.parametrize(
    ("state", "prior_busy"),
    [
        ("pending", False),
        ("pending", True),
        ("sent", False),
        ("confirmed", False),
        ("failed", False),
        ("read", False),
    ],
    ids=["never-attempted", "previously-attempted", "sent", "confirmed", "failed", "read"],
)
def test_v3_history_is_preserved_without_inventing_a_receipt(
    tmp_path: Path, native_transcript: Path, state: str, prior_busy: bool
) -> None:
    path = tmp_path / "legacy.sqlite"
    session = native_session(native_transcript)
    message = make_message(1, target=ANTIGRAVITY_SESSION, harness="antigravity")
    stamp = store.iso(NOW)
    with closing(sqlite3.connect(path, isolation_level=None)) as old:
        old.row_factory = sqlite3.Row
        for statement in (*V1, *V2, *V3):
            old.execute(statement)
        old.execute("INSERT INTO meta VALUES ('schema_version', '3')")
        old.execute(
            """INSERT INTO messages (id, target_kind, target, session_id, harness, sender,
            body, urgency, state, created_at, sent_at, confirmed_at, finished_at, route,
            transcript, transcript_offset, detail) VALUES (?, 'session', ?, ?, 'antigravity', ?, ?,
            'idle', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                message.id,
                session.session_id,
                session.session_id,
                message.sender,
                message.body,
                state,
                stamp,
                stamp if state in ("sent", "confirmed") else None,
                stamp if state == "confirmed" else None,
                stamp if state in ("confirmed", "read", "failed") else None,
                "antigravity-language-server"
                if prior_busy or state in ("sent", "confirmed")
                else None,
                str(native_transcript) if state in ("sent", "confirmed") else None,
                0 if state in ("sent", "confirmed") else None,
                "SendUserCascadeMessage answered HTTP 503" if prior_busy else None,
            ),
        )
        before = dict(old.execute("SELECT * FROM messages").fetchone())

    conn = connect(path)
    row = conn.execute("SELECT * FROM messages").fetchone()
    assert dict(row) == before
    assert schema_version(conn) == 3
    assert not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='antigravity_receipts'"
    ).fetchall()
    migrated = store.get_message(conn, message.id)
    envelope = render(message.id, message.sender, message.body, 0)
    append_native_input(native_transcript, envelope)
    assert confirm_if_seen(conn, migrated, session, PlainTranscripts(), NOW) == migrated
    if state == "pending":
        route = FakeRoute()
        sent = push(conn, migrated, session, Channel(route), NOW, interrupt=False)
        if prior_busy:
            append_native_input(native_transcript, envelope)
            assert confirm_if_seen(conn, sent, session, None, NOW).state != "confirmed"
            return
        assert (sent.state, sent.generation) == ("sent", session.generation)
        assert confirm_if_seen(conn, sent, session, None, NOW).state == "sent"
        append_native_input(native_transcript, route.pushes[0][1])
        assert confirm_if_seen(conn, sent, session, None, NOW).state == "confirmed"


STARTING = Binding(
    "enki", "claude", "starting", "s1", None, None, None, None, "enki:%0", "launch", None, NOW
)


def started(conn: sqlite3.Connection, number: int = 1, **changes: object) -> None:
    message = make_message(number, target_kind="agent", target="enki", route="launch", **changes)
    begin_start(conn, STARTING, message, NOW)


def test_a_start_writes_its_binding_and_first_message_together(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")

    message, binding = begin_start(
        conn, STARTING, make_message(1, target_kind="agent", target="enki", route="launch"), NOW
    )

    assert (binding, message is not None and message.route) == (STARTING, "launch")
    assert launch_message(conn, "enki") == message


def test_a_start_with_a_known_key_writes_nothing_and_returns_the_stored_message(
    tmp_path: Path,
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    known = insert_message(conn, make_message(1, key="k1"))

    message, binding = begin_start(
        conn, STARTING, make_message(2, key="k1", target_kind="agent", target="enki"), NOW
    )

    assert (message, binding, get_binding(conn, "enki")) == (known, None, None)


def test_finishing_a_start_marks_its_prompt_sent_and_the_binding_live(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    started(conn)
    live = replace(STARTING, state="live", pid=4242)

    assert finish_start(conn, STARTING, live, NOW) is True
    [message] = get_messages(conn, ["bh_000000000001"])
    assert (message.state, message.detail, message.session_id) == (
        "sent",
        "started with this prompt",
        "s1",
    )
    assert get_binding(conn, "enki") == live


@pytest.mark.parametrize(
    ("prompted", "state", "detail"),
    [(True, "sent", "outcome unknown; start failed: x"), (False, "failed", "start failed: x")],
)
def test_a_failed_start_settles_its_prompt_by_whether_the_agent_got_it(
    tmp_path: Path, prompted: bool, state: str, detail: str
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    started(conn)
    failed = replace(STARTING, state="failed", detail="start failed: x")

    fail_start(conn, STARTING, failed, NOW, prompted=prompted)

    [message] = get_messages(conn, ["bh_000000000001"])
    assert (message.state, message.detail) == (state, detail)


def test_a_start_whose_binding_changed_meanwhile_is_not_settled(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    started(conn)
    rebound = replace(STARTING, state="live", cause="bind")
    save_binding_unless(conn, rebound, never)

    settled = finish_start(conn, STARTING, replace(STARTING, state="live"), NOW)

    assert (settled, get_binding(conn, "enki")) == (False, rebound)
    assert launch_message(conn, "enki") is not None


def test_only_launch_messages_of_agents_no_longer_starting_are_abandoned(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    started(conn)
    abandoned_before = abandon_starts(conn, NOW)
    save_binding_unless(conn, replace(STARTING, state="live"), never)

    abandoned = abandon_starts(conn, NOW)

    [message] = get_messages(conn, ["bh_000000000001"])
    assert (abandoned_before, abandoned, message.state, message.detail) == (
        0,
        1,
        "failed",
        ABANDONED_DETAIL,
    )


@pytest.mark.parametrize("version", [None, 1, SCHEMA_VERSION + 1])
def test_optional_launch_metadata_never_creates_or_migrates_a_store(
    tmp_path: Path, version: int | None
) -> None:
    path = tmp_path / "bellhop.sqlite"
    if version is not None:
        with closing(sqlite3.connect(path)) as conn, conn:
            for statement in V1:
                conn.execute(statement)
            conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(version),))
    before = snapshot_files(tmp_path)
    try_record_launch_server(tmp_path, "/rt/codex-enki-abcdef01.sock", 123, NOW)
    assert snapshot_files(tmp_path) == before


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_optional_launch_metadata_refuses_linked_store_files(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / "bellhop.sqlite"
    with closing(open_connection(path)) as conn:
        begin_start(conn, STARTING, None, NOW)
    target = tmp_path / "unrelated"
    target.write_bytes(b"untouched")
    link = path.with_name(path.name + suffix)
    link.unlink(missing_ok=True)
    link.symlink_to(target)
    try_record_launch_server(tmp_path, "/rt/codex-enki-abcdef01.sock", 123, NOW)
    assert link.is_symlink()
    assert target.read_bytes() == b"untouched"


@pytest.mark.parametrize("order", ["before-open", "after-open", "after-failure"])
def test_a_codex_start_preserves_server_identity_across_launch_writes(
    tmp_path: Path, order: str
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    path = "/rt/codex-enki-abcdef01.sock"
    start = replace(
        STARTING, harness="codex", session_id=None, app_server_socket=path, tmux_target=None
    )
    begin_start(
        conn, start, make_message(1, target_kind="agent", target="enki", route="launch"), NOW
    )
    if order == "before-open":
        record_launch_server(conn, path, 123, NOW)
    opened = replace(start, tmux_target="-S /t enki:%0")
    assert open_start(conn, start, opened)
    if order == "after-open":
        record_launch_server(conn, path, 123, NOW)
    failed = replace(opened, state="failed", detail="start failed: x")
    assert fail_start(conn, opened, failed, NOW, prompted=True)
    if order == "after-failure":
        record_launch_server(conn, path, 123, NOW)
    assert get_binding(conn, "enki") == replace(failed, app_server_pid=123, process_started_at=NOW)
    assert get_message(conn, "bh_000000000001").state == "sent"


def test_a_late_codex_wrapper_cannot_modify_a_replacement_launch(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    path = "/rt/codex-enki-abcdef01.sock"
    start = replace(
        STARTING, harness="codex", session_id=None, app_server_socket=path, tmux_target=None
    )
    begin_start(conn, start, None, NOW)
    newer = replace(start, app_server_socket="/rt/codex-enki-abcdef02.sock")
    message = make_message(1, target_kind="agent", target="enki", route="launch")
    stored, _ = begin_start(conn, newer, message, NOW)
    record_launch_server(conn, path, 123, NOW)
    assert not open_start(conn, start, replace(start, tmux_target="-S /t enki:%0"))
    assert not fail_start(conn, start, replace(start, state="failed"), NOW, prompted=True)
    assert get_binding(conn, "enki") == newer
    assert get_message(conn, message.id) == stored


@pytest.mark.parametrize(
    "changes",
    [
        {"app_server_pid": 123},
        {"process_started_at": NOW},
        {"app_server_pid": 123, "process_started_at": NOW, "session_id": "different"},
    ],
)
def test_open_does_not_merge_a_partial_or_changed_codex_launch(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    path = "/rt/codex-enki-abcdef01.sock"
    start = replace(
        STARTING, harness="codex", session_id=None, app_server_socket=path, tmux_target=None
    )
    current = replace(start, **changes)
    message = make_message(1, target_kind="agent", target="enki", route="launch")
    stored, _ = begin_start(conn, current, message, NOW)
    record_launch_server(conn, path, 456, NOW)
    assert not open_start(conn, start, replace(start, tmux_target="-S /t enki:%0"))
    assert get_binding(conn, "enki") == current
    assert get_message(conn, message.id) == stored


def test_an_abandoned_prompt_that_reached_tmux_is_outcome_unknown(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    started(conn)
    open_start(conn, STARTING, replace(STARTING, tmux_target="-L t enki:%0"))
    save_binding_unless(conn, replace(STARTING, state="live"), never)

    abandon_starts(conn, NOW)

    [message] = get_messages(conn, ["bh_000000000001"])
    assert (message.state, message.detail) == ("sent", f"outcome unknown; {ABANDONED_DETAIL}")


def test_prune_also_drops_old_sent_messages_and_keeps_pending_ones(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    month_ago = NOW - timedelta(days=31)
    sent = insert_message(conn, make_message(1, created_at=month_ago))
    claim(conn, sent.id, Push("s1", "fake"), month_ago)
    record_outcome(conn, sent.id, PushResult("unknown", "no reply"), month_ago)
    waiting = insert_message(
        conn, make_message(2, target_kind="agent", target="enki", created_at=month_ago)
    )

    removed = prune(conn, NOW - timedelta(days=30), NOW)

    assert (removed, [m.id for m in get_messages(conn, [sent.id, waiting.id])]) == (1, [waiting.id])


def test_the_oldest_now_goes_before_older_idle_messages(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    insert_message(conn, make_message(1))
    urgent = insert_message(conn, make_message(2, urgency="now"))
    insert_message(conn, make_message(3, urgency="now"))

    found = oldest_pending(conn, "session", "s1")

    assert found is not None
    assert found.id == urgent.id


def test_now_waits_only_behind_older_now_messages(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    insert_message(conn, make_message(1))
    urgent = insert_message(conn, make_message(2, urgency="now"))
    later = insert_message(conn, make_message(3, urgency="now"))

    assert [older_pending(conn, [("session", "s1")], m.seq, "now") for m in (urgent, later)] == [
        False,
        True,
    ]


def test_the_waiting_count_covers_every_name_bound_to_the_session(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    save_binding_unless(conn, replace(STARTING, state="live", session_id="s1"), never)
    insert_message(conn, make_message(1, urgency="hold"))
    insert_message(conn, make_message(2, urgency="hold", target_kind="agent", target="enki"))
    insert_message(conn, make_message(3, urgency="hold", target_kind="agent", target="other"))

    assert holds_for_session(conn, "s1") == 2


def test_the_drainer_visits_the_address_holding_the_oldest_now_first(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    insert_message(conn, make_message(1, target_kind="agent", target="nanna"))
    insert_message(conn, make_message(2, urgency="now"))
    insert_message(conn, make_message(3, urgency="now", target_kind="agent", target="nanna"))

    assert pending_targets(conn) == [("session", "s1"), ("agent", "nanna")]


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
@pytest.mark.parametrize("hard", [False, True])
def test_opening_the_store_drops_a_planted_link_and_leaves_its_target(
    tmp_path: Path, suffix: str, hard: bool
) -> None:
    target = tmp_path / "zshrc"
    target.write_text("mine\n")
    planted = tmp_path / f"bellhop.sqlite{suffix}"
    if hard:
        os.link(target, planted)
    else:
        planted.symlink_to(target)

    conn = connect(tmp_path / "bellhop.sqlite")
    insert_message(conn, make_message(1))

    assert target.read_text() == "mine\n"


@pytest.mark.parametrize("hard", [False, True])
def test_read_listing_refuses_a_planted_wal_without_removing_it(tmp_path: Path, hard: bool) -> None:
    connect(tmp_path / "bellhop.sqlite").close()
    target = tmp_path / "keep"
    target.write_text("mine\n")
    wal = tmp_path / "bellhop.sqlite-wal"
    if hard:
        os.link(target, wal)
    else:
        wal.symlink_to(target)

    with pytest.raises(BellhopError) as caught:
        read_listing(tmp_path)

    assert caught.value.code == "store_error"
    assert wal.samefile(target)
    assert target.read_text() == "mine\n"


def message_row(conn: sqlite3.Connection, message_id: str) -> dict[str, object]:
    return dict(conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())


@pytest.mark.parametrize("urgency", ["now", "idle", "hold"])
def test_settling_a_pending_message_reads_it(tmp_path: Path, urgency: str) -> None:
    conn = connect(tmp_path / "s.sqlite")
    sent = insert_message(conn, make_message(1, urgency=urgency))

    (settled,) = settle_pending(conn, [sent.id], NOW + timedelta(seconds=5))

    assert (settled.state, settled.detail) == ("read", "settled before delivery")
    assert message_row(conn, sent.id)["finished_at"] == "2026-11-14T09:00:05Z"


def test_a_message_returned_busy_can_still_be_settled(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    sent = insert_message(conn, make_message(1))
    claim(conn, sent.id, Push("s1", "fake"), NOW)
    record_outcome(conn, sent.id, PushResult("busy", "a turn is running"), NOW)

    (settled,) = settle_pending(conn, [sent.id], NOW)

    assert (settled.state, settled.route) == ("read", "fake")


@pytest.mark.parametrize("state", ["sending", "sent", "confirmed", "read", "failed"])
def test_settling_leaves_every_other_state_as_it_is(tmp_path: Path, state: str) -> None:
    conn = connect(tmp_path / "s.sqlite")
    sent = insert_message(conn, make_message(1, state=state, detail="earlier"))
    before = message_row(conn, sent.id)

    (answer,) = settle_pending(conn, [sent.id], NOW)

    assert answer == sent
    assert message_row(conn, sent.id) == before


def test_a_busy_outcome_reports_the_row_it_wrote(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    other = connect(tmp_path / "s.sqlite")
    sent = insert_message(conn, make_message(1))
    claim(conn, sent.id, Push("s1", "fake"), NOW)
    committed: list[str] = []

    def settle_once_committed(sql: str) -> None:
        if sql.startswith("COMMIT"):
            committed.append(sql)
        elif committed and sql.startswith("SELECT"):
            settle_pending(other, [sent.id], NOW)

    conn.set_trace_callback(settle_once_committed)
    recorded = record_outcome(conn, sent.id, PushResult("busy", "a turn is running"), NOW)

    assert (recorded.state, recorded.detail) == ("pending", "a turn is running")


def test_settling_again_keeps_the_first_time(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    sent = insert_message(conn, make_message(1))
    first = settle_pending(conn, [sent.id], NOW)
    before = message_row(conn, sent.id)

    again = settle_pending(conn, [sent.id], NOW + timedelta(hours=1))

    assert again == first
    assert message_row(conn, sent.id) == before


def test_settling_leaves_a_pending_start_message_to_its_start(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    started(conn)

    (answer,) = settle_pending(conn, ["bh_000000000001"], NOW)

    assert (answer.state, answer.detail) == ("pending", None)
    assert launch_message(conn, "enki") == answer
    finish_start(conn, STARTING, replace(STARTING, state="live"), NOW)
    assert get_message(conn, answer.id).state == "sent"


def test_a_settled_message_is_not_marked_degraded_afterwards(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    sent = insert_message(conn, make_message(1, urgency="now"))
    settle_pending(conn, [sent.id], NOW)

    assert set_degraded(conn, sent.id, "now").degraded_from is None


def test_a_settled_message_is_no_longer_waiting_for_anything(tmp_path: Path) -> None:
    conn = connect(tmp_path / "s.sqlite")
    idle = insert_message(conn, make_message(1))
    hold = insert_message(conn, make_message(2, urgency="hold"))
    younger = insert_message(conn, make_message(3))

    settle_pending(conn, [idle.id, hold.id], NOW)

    assert not older_pending(conn, [("session", "s1")], younger.seq, "idle")
    assert holds_for_session(conn, "s1") == 0
    assert oldest_pending(conn, "session", "s1") == younger
    settle_pending(conn, [younger.id], NOW)
    assert pending_targets(conn) == []
    assert not has_work(conn, NOW)


def test_settling_waits_for_a_claim_in_progress(tmp_path: Path) -> None:
    path = tmp_path / "s.sqlite"
    conn = connect(path)
    sent = insert_message(conn, make_message(1))
    waiting = threading.Event()
    answers: list[Message] = []

    def traced(sql: str) -> None:
        if sql.startswith("BEGIN"):
            waiting.set()

    def settle() -> None:
        with closing(open_connection(path)) as other:
            other.set_trace_callback(traced)
            answers.extend(settle_pending(other, [sent.id], NOW))

    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE messages SET state = 'sending' WHERE id = ?", (sent.id,))
    settler = threading.Thread(target=settle)
    settler.start()
    assert waiting.wait(timeout=10)
    conn.execute("COMMIT")
    settler.join(timeout=30)

    assert [m.state for m in answers] == ["sending"]


def test_read_attempt_reads_wal_store_without_copying_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    attempt = Attempt(
        agent="coder",
        attempt_id="a1",
        harness="codex",
        state="starting",
        session_id=None,
        marker="[bellhop-start 0011]",
        app_server_socket=str(tmp_path / "codex-coder-0123abcd.sock"),
        deadline=NOW + timedelta(seconds=60),
        announced_at=NOW,
    )
    assert add_attempt(conn, attempt, NOW) is None

    def fail_copy(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("read_attempt should not copy the store")

    monkeypatch.setattr(store, "_copy_snapshot", fail_copy)

    assert read_attempt(tmp_path, "coder", "a1") == attempt


def test_read_attempt_falls_back_to_snapshot_on_readonly_cantinit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    attempt = Attempt(
        agent="coder",
        attempt_id="a1",
        harness="codex",
        state="starting",
        session_id=None,
        marker="[bellhop-start 0011]",
        app_server_socket=str(tmp_path / "codex-coder-0123abcd.sock"),
        deadline=NOW + timedelta(seconds=60),
        announced_at=NOW,
    )
    assert add_attempt(conn, attempt, NOW) is None

    def cant_init(*_args: object, **_kwargs: object) -> Attempt | None:
        error = sqlite3.OperationalError("readonly database")
        error.sqlite_errorcode = sqlite3.SQLITE_READONLY_CANTINIT
        raise error

    monkeypatch.setattr(store, "_read_attempt_direct", cant_init)

    assert read_attempt(tmp_path, "coder", "a1") == attempt


def test_read_attempt_refuses_planted_wal_symlink(tmp_path: Path) -> None:
    connect(tmp_path / "bellhop.sqlite").close()
    target = tmp_path / "keep"
    target.write_text("mine\n")
    wal = tmp_path / "bellhop.sqlite-wal"
    wal.unlink(missing_ok=True)
    wal.symlink_to(target)

    with pytest.raises(BellhopError) as caught:
        read_attempt(tmp_path, "coder", "a1")

    assert caught.value.code == "store_error"
    assert target.read_text() == "mine\n"


def test_prune_keeps_live_strict_attempt_provenance(tmp_path: Path) -> None:
    conn = connect(tmp_path / "bellhop.sqlite")
    sock = str(tmp_path / "codex-coder-0123abcd.sock")
    live_attempt = Attempt(
        agent="coder",
        attempt_id="live-old",
        harness="codex",
        state="starting",
        session_id=None,
        marker="[bellhop-start 0011]",
        app_server_socket=sock,
        deadline=NOW + timedelta(seconds=60),
        announced_at=NOW,
    )
    old_attempt = Attempt(
        agent="other",
        attempt_id="gone-old",
        harness="codex",
        state="failed",
        session_id=None,
        marker="[bellhop-start 0022]",
        app_server_socket=str(tmp_path / "codex-other-deadbeef.sock"),
        deadline=NOW + timedelta(seconds=60),
        announced_at=NOW,
    )
    assert add_attempt(conn, live_attempt, NOW) is None
    assert add_attempt(conn, old_attempt, NOW) is None
    binding = Binding(
        agent="coder",
        harness="codex",
        state="live",
        session_id="t-live",
        pid=None,
        process_started_at=NOW,
        app_server_socket=sock,
        app_server_pid=123,
        tmux_target=None,
        cause="start live-old",
        detail=None,
        updated_at=NOW,
    )
    done = replace(live_attempt, state="live", session_id="t-live")
    assert store.complete_attempt(
        conn, live_attempt, done, held=None, binding=binding, clock=lambda: NOW
    )

    prune(conn, NOW + timedelta(days=40), NOW + timedelta(days=70))

    found = get_binding(conn, "coder")
    assert found is not None and found.pinned_socket is True
    assert store.get_attempt(conn, "coder", "live-old") is not None
    assert store.get_attempt(conn, "other", "gone-old") is None
