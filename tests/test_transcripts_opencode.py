import json
import os
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

from bellhop import store
from bellhop.cli import main
from bellhop.delivery import Channel, confirm_if_seen, push
from bellhop.envelope import render
from bellhop.identity import Proc
from bellhop.models import Binding, PushResult
from bellhop.routes.fake import FakeRoute
from bellhop.routes.opencode import OpenCodeProbes, OpenCodeRoute
from bellhop.store import (
    Push,
    awaiting_confirmation,
    claim,
    connect,
    fail_replaced_retry,
    get_message,
    has_work,
    insert_message,
    record_outcome,
    schema_version,
)
from bellhop.targets import refresh_bindings
from bellhop.transcripts.opencode import OpenCodeTranscripts, decode_cursor, encode_cursor
from conftest import (
    NOW,
    OPENCODE_ROOT_A,
    OPENCODE_ROOT_B,
    FakeHls,
    FakeOpenCodePlugin,
    make_message,
    opencode_plugin_server,
    opencode_session,
)


def make_channel(runtime: Path) -> tuple[OpenCodeRoute, OpenCodeTranscripts]:
    route = OpenCodeRoute(lambda: runtime, OpenCodeProbes(clock=lambda: 0.0))
    reader = OpenCodeTranscripts(route.checkpoint, route.confirm)
    return route, reader


def test_cursor_encoding_round_trips_and_rejects_malformed_values() -> None:
    encoded = encode_cursor("msg_001", "msg_002")
    assert decode_cursor(encoded) == ("msg_001", "msg_002")
    assert decode_cursor(encode_cursor(None, None)) == (None, None)
    assert decode_cursor("not json") is None
    assert decode_cursor("[]") is None
    assert decode_cursor('{"after_id": ""}') is None
    assert decode_cursor('{"native_id": 123}') is None


def test_held_turn_stays_sent_until_absorbed_then_confirms_with_native_id(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin(auto_commit=False)
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_init", "initial prompt")])
    session = opencode_session(OPENCODE_ROOT_A)
    route, reader = make_channel(runtime)

    with (
        opencode_plugin_server(runtime, fake),
        closing(connect(tmp_path / store.FILE_NAME)) as conn,
    ):
        assert schema_version(conn) == 3
        pending = insert_message(
            conn, make_message(1, harness="opencode", target=OPENCODE_ROOT_A, body="hello root A")
        )
        sent = push(conn, pending, session, Channel(route, reader), NOW, interrupt=False)
        assert sent.state == "sent"
        assert sent.generation == session.generation
        assert sent.transcript_offset == 1
        assert sent.transcript_prefix is not None
        assert decode_cursor(sent.transcript_prefix) == ("msg_init", "msg_000001")
        row = conn.execute(
            "SELECT transcript_offset, transcript FROM messages WHERE id = ?", (sent.id,)
        ).fetchone()
        assert (row["transcript_offset"], row["transcript"]) == (None, None)

        # Queued in inbox only — must NOT confirm yet.
        assert len(fake.inbox[OPENCODE_ROOT_A]) == 1
        assert confirm_if_seen(conn, sent, session, reader, NOW).state == "sent"

        # Once absorbed into committed user messages, confirms natively.
        fake.commit_inbox(OPENCODE_ROOT_A)
        confirmed = confirm_if_seen(conn, sent, session, reader, NOW)
        assert confirmed.state == "confirmed"


def test_two_concurrent_roots_confirm_only_their_own_distinct_messages(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin(auto_commit=False)
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_a0", "init A")])
    fake.add_root(OPENCODE_ROOT_B, initial=[("msg_b0", "init B")])
    root_a = opencode_session(OPENCODE_ROOT_A)
    root_b = opencode_session(OPENCODE_ROOT_B)
    route, reader = make_channel(runtime)

    with (
        opencode_plugin_server(runtime, fake),
        closing(connect(tmp_path / store.FILE_NAME)) as conn,
    ):
        msg_a = insert_message(
            conn, make_message(1, harness="opencode", target=OPENCODE_ROOT_A, body="only for A")
        )
        msg_b = insert_message(
            conn, make_message(2, harness="opencode", target=OPENCODE_ROOT_B, body="only for B")
        )
        sent_a = push(conn, msg_a, root_a, Channel(route, reader), NOW, interrupt=False)
        sent_b = push(conn, msg_b, root_b, Channel(route, reader), NOW, interrupt=False)

        fake.commit_inbox(OPENCODE_ROOT_A)
        assert confirm_if_seen(conn, sent_a, root_a, reader, NOW).state == "confirmed"
        assert confirm_if_seen(conn, sent_b, root_b, reader, NOW).state == "sent"
        assert confirm_if_seen(conn, sent_b, root_a, reader, NOW).state == "sent"

        fake.commit_inbox(OPENCODE_ROOT_B)
        assert confirm_if_seen(conn, sent_b, root_b, reader, NOW).state == "confirmed"


def test_prior_identical_text_and_wrong_native_id_never_false_confirm(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    envelope = render("bh_000000000001", "enki", "repeated text", 0)
    fake = FakeOpenCodePlugin(auto_commit=False)
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_prior", envelope)])
    session = opencode_session(OPENCODE_ROOT_A)
    route, reader = make_channel(runtime)

    with (
        opencode_plugin_server(runtime, fake),
        closing(connect(tmp_path / store.FILE_NAME)) as conn,
    ):
        pending = insert_message(
            conn, make_message(1, harness="opencode", target=OPENCODE_ROOT_A, body="repeated text")
        )
        sent = push(conn, pending, session, Channel(route, reader), NOW, interrupt=False)
        assert confirm_if_seen(conn, sent, session, reader, NOW).state == "sent"

        # A different native ID carrying the same text must not satisfy a known native_id pin.
        fake.committed[OPENCODE_ROOT_A].append({"id": "msg_wrong_id", "text": envelope})
        assert confirm_if_seen(conn, sent, session, reader, NOW).state == "sent"

        fake.commit_inbox(OPENCODE_ROOT_A)
        assert confirm_if_seen(conn, sent, session, reader, NOW).state == "confirmed"


def test_unknown_outcome_confirms_only_strictly_after_checkpoint(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    envelope = render("bh_000000000001", "enki", "uncertain push", 0)
    fake = FakeOpenCodePlugin(deliver_mode="drop")
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_prior", envelope)])
    session = opencode_session(OPENCODE_ROOT_A)
    route, reader = make_channel(runtime)

    with (
        opencode_plugin_server(runtime, fake),
        closing(connect(tmp_path / store.FILE_NAME)) as conn,
    ):
        pending = insert_message(
            conn, make_message(1, harness="opencode", target=OPENCODE_ROOT_A, body="uncertain push")
        )
        sent = push(conn, pending, session, Channel(route, reader), NOW, interrupt=False)
        assert sent.state == "sent"
        assert sent.transcript_prefix is not None
        assert decode_cursor(sent.transcript_prefix) == ("msg_prior", None)
        assert confirm_if_seen(conn, sent, session, reader, NOW).state == "sent"

        fake.committed[OPENCODE_ROOT_A].append({"id": "msg_after", "text": envelope})
        assert confirm_if_seen(conn, sent, session, reader, NOW).state == "confirmed"


def test_changed_generation_blocks_confirmation_and_retry(tmp_path: Path, short_tmp: Path) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin(auto_commit=True)
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_init", "init")])
    original = opencode_session(OPENCODE_ROOT_A)
    restarted = opencode_session(OPENCODE_ROOT_A, started_at="2026-11-13T10:00:00Z")
    assert restarted.generation != original.generation
    route, reader = make_channel(runtime)

    with (
        opencode_plugin_server(runtime, fake),
        closing(connect(tmp_path / store.FILE_NAME)) as conn,
    ):
        pending = insert_message(
            conn, make_message(1, harness="opencode", target=OPENCODE_ROOT_A, body="pin test")
        )
        sent = push(conn, pending, original, Channel(route, reader), NOW, interrupt=False)
        assert confirm_if_seen(conn, sent, restarted, reader, NOW).state == "sent"
        assert confirm_if_seen(conn, sent, original, reader, NOW).state == "confirmed"

        # Busy retry stays pinned to original generation and fails on replacement.
        retry_msg = insert_message(
            conn, make_message(2, harness="opencode", target=OPENCODE_ROOT_A, body="busy retry")
        )
        busy_route = FakeRoute(outcomes=["busy"])
        deferred = push(
            conn, retry_msg, original, Channel(busy_route, reader), NOW, interrupt=False
        )
        assert (deferred.state, deferred.generation, deferred.transcript_offset) == (
            "pending",
            original.generation,
            None,
        )
        fail_replaced_retry(conn, deferred, NOW)
        assert get_message(conn, deferred.id).state == "failed"


def test_bound_agent_confirms_while_mismatched_target_or_missing_checkpoint_stays_sent(
    tmp_path: Path, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin(auto_commit=True)
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_a0", "init A")])
    fake.add_root(OPENCODE_ROOT_B, initial=[("msg_b0", "init B")])
    root_a = opencode_session(OPENCODE_ROOT_A)
    root_b = opencode_session(OPENCODE_ROOT_B)
    route, reader = make_channel(runtime)

    with (
        opencode_plugin_server(runtime, fake),
        closing(connect(tmp_path / store.FILE_NAME)) as conn,
    ):
        agent_msg = insert_message(
            conn,
            make_message(
                1, target_kind="agent", target="oc-agent", harness="opencode", body="agent msg"
            ),
        )
        sent_agent = push(conn, agent_msg, root_a, Channel(route, reader), NOW, interrupt=False)
        assert confirm_if_seen(conn, sent_agent, root_b, reader, NOW).state == "sent"
        assert confirm_if_seen(conn, sent_agent, root_a, reader, NOW).state == "confirmed"

        # Session target pushed to another session id never confirms on the wrong target.
        wrong_target = insert_message(
            conn, make_message(2, harness="opencode", target=OPENCODE_ROOT_B, body="wrong target")
        )
        sent_wrong = push(conn, wrong_target, root_a, Channel(route, reader), NOW, interrupt=False)
        assert confirm_if_seen(conn, sent_wrong, root_a, reader, NOW).state == "sent"

        # Missing reader means no checkpoint -> stays sent, never confirms.
        no_ckpt = insert_message(
            conn, make_message(3, harness="opencode", target=OPENCODE_ROOT_A, body="no ckpt")
        )
        sent_no_ckpt = push(conn, no_ckpt, root_a, Channel(route, None), NOW, interrupt=False)
        assert sent_no_ckpt.transcript_offset is None
        assert confirm_if_seen(conn, sent_no_ckpt, root_a, reader, NOW).state == "sent"


def test_null_harness_sent_message_remains_confirmable_in_store(tmp_path: Path) -> None:
    with closing(connect(tmp_path / store.FILE_NAME)) as conn:
        pending = insert_message(conn, make_message(1, harness=None, target="s1", body="legacy"))
        claimed = claim(conn, pending.id, Push("s1", "fake", 0, None), NOW)
        assert claimed is not None
        record_outcome(conn, pending.id, PushResult("accepted", "ok"), NOW)
        since = NOW - timedelta(minutes=5)
        assert [m.id for m in awaiting_confirmation(conn, since)] == [pending.id]
        assert has_work(conn, since) is True


def test_opencode_binding_isolates_sibling_roots_sharing_one_pid(
    fake_hls: FakeHls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid = os.getpid()
    records = [
        FakeHls.record(
            "opencode",
            OPENCODE_ROOT_A,
            session={"id": OPENCODE_ROOT_A, "cwd": "/work", "transcriptPath": None},
            process={"pid": pid, "startedAt": "2026-11-13T09:00:00Z"},
        ),
        FakeHls.record(
            "opencode",
            OPENCODE_ROOT_B,
            session={"id": OPENCODE_ROOT_B, "cwd": "/work", "transcriptPath": None},
            process={"pid": pid, "startedAt": "2026-11-13T09:00:00Z"},
        ),
    ]
    fake_hls.respond(records)

    monkeypatch.setenv("OPENCODE_SESSION_ID", OPENCODE_ROOT_A)
    assert main(["bind", "oc-a", "--json"]) == 0
    bound_a = json.loads(capsys.readouterr().out)["agent"]["binding"]
    assert (bound_a["state"], bound_a["session_id"]) == ("live", OPENCODE_ROOT_A)

    # Sibling root on the same PID cannot steal oc-a, but can bind its own name.
    monkeypatch.setenv("OPENCODE_SESSION_ID", OPENCODE_ROOT_B)
    assert main(["bind", "oc-a", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "binding_conflict"
    assert main(["bind", "oc-b", "--json"]) == 0
    bound_b = json.loads(capsys.readouterr().out)["agent"]["binding"]
    assert (bound_b["state"], bound_b["session_id"]) == ("live", OPENCODE_ROOT_B)

    # Refreshing bindings never hops oc-a onto sibling root B when root A disappears.
    root_a = opencode_session(OPENCODE_ROOT_A, pid=pid)
    root_b = opencode_session(OPENCODE_ROOT_B, pid=pid)
    stored = Binding(
        "oc-a",
        "opencode",
        "live",
        OPENCODE_ROOT_A,
        None,
        root_a.process_started_at,
        None,
        pid,
        None,
        None,
        None,
        NOW,
    )
    alive_table = {pid: Proc(pid, 1, root_a.process_started_at)}
    missing_root = refresh_bindings([stored], [root_b], alive_table, NOW)[0]
    assert (missing_root.state, missing_root.session_id, missing_root.detail) == (
        "failed",
        OPENCODE_ROOT_A,
        "session no longer listed",
    )
    dead_server = refresh_bindings([stored], [root_a], {}, NOW)[0]
    assert (dead_server.state, dead_server.detail) == ("failed", "server exited")
