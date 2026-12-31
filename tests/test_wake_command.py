import json
import os
import selectors
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bellhop.config import AgentConfig
from bellhop.models import Attempt, Binding
from bellhop.store import (
    ATTEMPT_EXPIRED_REASON,
    active_wake,
    add_attempt,
    claim_wake,
    complete_attempt,
    connect,
    enqueue_wake,
    expire_waits,
    fail_active_wake,
    finish_wake_deferred,
    finish_wake_failed,
    finish_wake_running,
    finish_wake_started,
    get_attempt,
    get_binding,
    get_message,
    has_work,
    orphaned,
    prune,
    settle_pending,
)
from bellhop.wake import (
    REPLY_LIMIT,
    WakeAlreadyRunning,
    WakeDeferred,
    WakeFailed,
    WakeStarted,
    _next_events,
    parse_reply,
    request_line,
    run_wake,
    run_wake_until,
)
from conftest import NOW, make_message

REQ = "wk_0123456789abcdef01234567"
FUTURE = datetime(2026, 11, 14, 9, 5, 0, tzinfo=UTC)
DEADLINE = datetime(2026, 11, 14, 9, 0, 30, tzinfo=UTC)


def test_request_line_contains_only_bounded_protocol_fields() -> None:
    line = request_line("demo", REQ, DEADLINE)
    assert line.endswith("\n")
    assert len(line.splitlines()) == 1
    assert json.loads(line) == {
        "schema_version": 1,
        "agent": "demo",
        "request_id": REQ,
        "deadline": "2026-11-14T09:00:30Z",
    }


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param(
            {
                "schema_version": 1,
                "request_id": REQ,
                "outcome": "started",
                "attempt_id": "a1",
                "deadline": "2026-11-14T09:05:00Z",
            },
            WakeStarted("a1", FUTURE),
            id="started",
        ),
        pytest.param(
            {
                "schema_version": 1,
                "request_id": REQ,
                "outcome": "already_running",
                "session_id": "sess-1",
            },
            WakeAlreadyRunning("sess-1"),
            id="already-running",
        ),
        pytest.param(
            {
                "schema_version": 1,
                "request_id": REQ,
                "outcome": "deferred",
                "retry_at": "2026-11-14T09:04:59.2Z",
            },
            WakeDeferred(FUTURE),
            id="deferred-rounds-up",
        ),
        pytest.param(
            {
                "schema_version": 1,
                "request_id": REQ,
                "outcome": "deferred",
                "retry_at": "2026-11-14T09:04:59.0000001Z",
            },
            WakeDeferred(FUTURE),
            id="deferred-rounds-up-sub-microsecond",
        ),
        pytest.param(
            {
                "schema_version": 1,
                "request_id": REQ,
                "outcome": "deferred",
                "retry_at": "2026-11-14T09:05:00.00000000Z",
            },
            WakeDeferred(FUTURE),
            id="deferred-zero-fraction-unchanged",
        ),
        pytest.param(
            {
                "schema_version": 1,
                "request_id": REQ,
                "outcome": "deferred",
                "retry_at": "2026-11-14T09:05:00+00:00",
            },
            WakeDeferred(FUTURE),
            id="deferred-plus-zero-utc",
        ),
        pytest.param(
            {
                "schema_version": 1,
                "request_id": REQ,
                "outcome": "failed",
                "reason": "quota",
                "message": "limit\x1b[31m reached\nmore detail",
            },
            WakeFailed("quota", "limit\\u001b[31m reached"),
            id="failed",
        ),
    ],
)
def test_parse_reply_accepts_all_v1_outcomes(payload: dict[str, object], expected: object) -> None:
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    assert parse_reply(raw, request_id=REQ, invoked_at=NOW) == expected


def test_parse_reply_accepts_crlf_line_ending() -> None:
    payload = {
        "schema_version": 1,
        "request_id": REQ,
        "outcome": "already_running",
        "session_id": "sess-crlf",
    }
    raw = (json.dumps(payload) + "\r\n").encode("utf-8")
    assert parse_reply(raw, request_id=REQ, invoked_at=NOW) == WakeAlreadyRunning("sess-crlf")


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        pytest.param(b"\xff\xfe", "UTF-8", id="invalid-utf8"),
        pytest.param(b"", "one JSON line", id="empty"),
        pytest.param(b"{}\n{}\n", "one JSON line", id="two-lines"),
        pytest.param(b"{}\n\n", "one JSON line", id="trailing-blank-line"),
        pytest.param(b"not-json", "valid JSON", id="bad-json"),
        pytest.param(b"[]", "JSON object", id="not-object"),
        pytest.param(
            json.dumps({"schema_version": True, "request_id": REQ, "outcome": "failed"}).encode(),
            "schema_version",
            id="bool-schema-version",
        ),
        pytest.param(
            json.dumps({"schema_version": 2, "request_id": REQ, "outcome": "failed"}).encode(),
            "schema_version",
            id="wrong-schema-version",
        ),
        pytest.param(
            json.dumps({"schema_version": 1, "request_id": "other", "outcome": "failed"}).encode(),
            "request_id",
            id="wrong-request-id",
        ),
        pytest.param(
            json.dumps({"schema_version": 1, "request_id": REQ, "outcome": "maybe"}).encode(),
            "unknown wake outcome",
            id="unknown-outcome",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "started",
                    "attempt_id": "bad/id",
                    "deadline": "2026-11-14T09:05:00Z",
                }
            ).encode(),
            "attempt_id",
            id="bad-attempt-id",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "started",
                    "attempt_id": "a1",
                    "deadline": "2026-11-14T09:05:00+02:00",
                }
            ).encode(),
            "UTC",
            id="started-non-utc",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "started",
                    "attempt_id": "a1",
                    "deadline": "2026-11-14T09:00:00Z",
                }
            ).encode(),
            "future",
            id="started-not-future",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "already_running",
                    "session_id": " ",
                }
            ).encode(),
            "session_id",
            id="blank-session-id",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "deferred",
                    "retry_at": "2026-11-14 09:05:00Z",
                }
            ).encode(),
            "RFC 3339",
            id="deferred-space-separator",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "deferred",
                    "retry_at": "20261114T090500Z",
                }
            ).encode(),
            "RFC 3339",
            id="deferred-compact-iso",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "deferred",
                    "retry_at": "2026-11-14T09:05:00-00:00",
                }
            ).encode(),
            "UTC",
            id="deferred-minus-zero-utc",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "deferred",
                    "retry_at": "2026-11-14T08:59:59Z",
                }
            ).encode(),
            "future",
            id="deferred-past",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "failed",
                    "reason": "bad\nline",
                    "message": "oops",
                }
            ).encode(),
            "reason",
            id="failed-control-reason",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "failed",
                    "reason": "oops",
                    "message": "   ",
                }
            ).encode(),
            "message",
            id="failed-blank-message",
        ),
        pytest.param(
            (
                '{"schema_version":1,"request_id":"'
                + REQ
                + '","outcome":"already_running","session_id":"bad\\ud800"}'
            ).encode("ascii"),
            "session_id",
            id="already-running-lone-surrogate",
        ),
        pytest.param(
            (
                '{"schema_version":1,"request_id":"'
                + REQ
                + '","outcome":"failed","reason":"bad\\ud800","message":"oops"}'
            ).encode("ascii"),
            "reason",
            id="failed-reason-lone-surrogate",
        ),
        pytest.param(
            (
                '{"schema_version":1,"request_id":"'
                + REQ
                + '","outcome":"failed","reason":"oops","message":"bad\\ud800"}'
            ).encode("ascii"),
            "UTF-8",
            id="failed-message-lone-surrogate",
        ),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 1,
                    "request_id": REQ,
                    "outcome": "deferred",
                    "retry_at": "9999-12-31T23:59:59.1Z",
                }
            ).encode(),
            "RFC 3339",
            id="deferred-round-up-overflow",
        ),
    ],
)
def test_parse_reply_rejects_malformed_replies(raw: bytes, fragment: str) -> None:
    reply = parse_reply(raw, request_id=REQ, invoked_at=NOW)
    assert isinstance(reply, WakeFailed)
    assert reply.reason == "invalid_reply"
    assert fragment in reply.message


def write_script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_run_wake_passes_only_allowlisted_env_and_stdin_json(tmp_path: Path) -> None:
    seen = tmp_path / "seen.json"
    script = write_script(
        tmp_path / "wake.py",
        "import json, os, sys\n"
        f"open({str(seen)!r}, 'w').write(json.dumps({{'req': json.loads(sys.stdin.readline()), 'env': sorted(os.environ)}}))\n"
        "req = json.loads(open(" + repr(str(seen)) + ").read())['req']\n"
        "print(json.dumps({'schema_version': 1, 'request_id': req['request_id'], "
        "'outcome': 'already_running', 'session_id': 's1'}))\n",
    )
    agent = AgentConfig("demo", "claude", cwd=tmp_path, wake_command=(str(script), "--secret-arg"))
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "BELLHOP_RUNTIME_DIR": str(tmp_path / "rt"),
        "OPENAI_API_KEY": "sk-secret",
        "CLAUDE_CODE_SESSION_ID": "caller-1",
        "CUSTOM_SECRET": "nope",
    }

    reply = run_wake(agent, REQ, env=env, now=NOW, timeout=5.0)

    assert reply == WakeAlreadyRunning("s1")
    recorded = json.loads(seen.read_text())
    assert recorded["req"] == {
        "schema_version": 1,
        "agent": "demo",
        "request_id": REQ,
        "deadline": "2026-11-14T09:00:05Z",
    }
    assert {"PATH", "HOME", "XDG_STATE_HOME", "BELLHOP_RUNTIME_DIR"} <= set(recorded["env"])
    assert set(recorded["env"]) - {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"} == {
        "PATH",
        "HOME",
        "XDG_STATE_HOME",
        "BELLHOP_RUNTIME_DIR",
    }
    assert {"OPENAI_API_KEY", "CLAUDE_CODE_SESSION_ID", "CUSTOM_SECRET"}.isdisjoint(recorded["env"])


def test_run_wake_handles_nonzero_timeout_overflow_and_exec_error_without_leaking_args(
    tmp_path: Path,
) -> None:
    wrapper_arg = "--very-secret-wrapper-arg"
    nonzero = write_script(
        tmp_path / "nz.py",
        "import sys\nsys.stderr.write('secret-stderr-arg\\n')\nsys.exit(3)\n",
    )
    slow = write_script(tmp_path / "slow.py", "import time\ntime.sleep(5)\n")
    noisy = write_script(
        tmp_path / "noisy.py", f"import sys\nsys.stdout.write('x' * {REPLY_LIMIT + 10})\n"
    )
    missing = tmp_path / "missing-wake"

    nz_reply = run_wake(
        AgentConfig("demo", "claude", wake_command=(str(nonzero), wrapper_arg)),
        REQ,
        env={},
        now=NOW,
        timeout=5.0,
    )
    slow_reply = run_wake(
        AgentConfig("demo", "claude", wake_command=(str(slow), wrapper_arg)),
        REQ,
        env={},
        now=NOW,
        timeout=0.3,
    )
    noisy_reply = run_wake(
        AgentConfig("demo", "claude", wake_command=(str(noisy), wrapper_arg)),
        REQ,
        env={},
        now=NOW,
        timeout=5.0,
    )
    miss_reply = run_wake(
        AgentConfig("demo", "claude", wake_command=(str(missing), wrapper_arg)),
        REQ,
        env={},
        now=NOW,
        timeout=5.0,
    )

    assert isinstance(nz_reply, WakeFailed) and nz_reply.reason == "exit_nonzero"
    assert nz_reply.message == f"wake command {nonzero} exited with status 3"
    assert "secret-stderr-arg" not in nz_reply.message
    assert isinstance(slow_reply, WakeFailed) and slow_reply.reason == "timeout"
    assert isinstance(noisy_reply, WakeFailed) and noisy_reply.reason == "invalid_reply"
    assert isinstance(miss_reply, WakeFailed) and miss_reply.reason == "exec_error"
    for reply in (nz_reply, slow_reply, noisy_reply, miss_reply):
        assert wrapper_arg not in reply.message


def test_run_wake_handles_past_deadline_missing_cwd_and_inherited_grandchild_stdout(
    tmp_path: Path,
) -> None:
    stop = tmp_path / "stop"
    holder = write_script(
        tmp_path / "holder.py",
        "import pathlib, sys, time\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "deadline = time.monotonic() + 5\n"
        "while time.monotonic() < deadline and not p.exists():\n"
        "    time.sleep(0.02)\n",
    )
    wrapper = write_script(
        tmp_path / "spawn_holder.py",
        "import json, subprocess, sys\n"
        "req = json.loads(sys.stdin.readline())\n"
        f"subprocess.Popen([sys.executable, {str(holder)!r}, {str(stop)!r}], "
        "stdin=subprocess.DEVNULL)\n"
        "print(json.dumps({'schema_version': 1, 'request_id': req['request_id'], "
        "'outcome': 'already_running', 'session_id': 's-holder'}), flush=True)\n",
    )
    past_reply = run_wake_until(
        AgentConfig("demo", "claude", wake_command=(str(wrapper),)),
        REQ,
        env={},
        now=NOW,
        deadline=NOW,
        wall_clock=lambda: NOW,
    )
    bad_cwd_reply = run_wake(
        AgentConfig("demo", "claude", cwd=tmp_path / "missing-dir", wake_command=(str(wrapper),)),
        REQ,
        env={},
        now=NOW,
        timeout=5.0,
    )
    try:
        holder_reply = run_wake(
            AgentConfig("demo", "claude", cwd=tmp_path, wake_command=(str(wrapper),)),
            REQ,
            env={},
            now=NOW,
            timeout=2.0,
        )
    finally:
        stop.touch()

    assert isinstance(past_reply, WakeFailed) and past_reply.reason == "timeout"
    assert isinstance(bad_cwd_reply, WakeFailed) and bad_cwd_reply.reason == "invalid_config"
    assert holder_reply == WakeAlreadyRunning("s-holder")


def test_store_invoking_timeout_parks_onto_open_attempt(tmp_path: Path) -> None:
    db = tmp_path / "bellhop.sqlite"
    with closing(connect(db)) as conn:
        msg = make_message(1, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", msg, "wk_1", NOW)
        claim_wake(conn, "demo", "wk_1x", DEADLINE, NOW)
        add_attempt(
            conn,
            Attempt("demo", "a-open", "claude", "starting", "s1", None, None, FUTURE, NOW),
            NOW,
        )
        expire_waits(conn, DEADLINE)
        raw_target = conn.execute("SELECT target FROM messages WHERE id = ?", (msg.id,)).fetchone()[
            0
        ]
        stored = get_message(conn, msg.id)
        wake = active_wake(conn, "demo")
        assert (stored.state, raw_target) == ("pending", "demo/a-open")
        assert wake is not None and (wake.state, wake.attempt_id) == ("started", "a-open")


def test_store_wake_lifecycle_delayed_expiry_deferral_and_prune(tmp_path: Path) -> None:
    db = tmp_path / "bellhop.sqlite"
    with closing(connect(db)) as conn:
        m1 = make_message(1, target_kind="agent", target="demo", wake=True)
        stored, parked_id, created = enqueue_wake(conn, "demo", m1, "wk_1", NOW)
        assert (stored.id, parked_id, created) == (m1.id, None, True)
        assert has_work(conn, NOW) and orphaned(conn) == 1

        m2 = make_message(2, target_kind="agent", target="demo", wake=True)
        _, parked_id2, created2 = enqueue_wake(conn, "demo", m2, "wk_2", NOW)
        assert (parked_id2, created2) == (None, False)

        claimed = claim_wake(conn, "demo", "wk_x", DEADLINE, NOW)
        assert claimed is not None and claimed.request_id == "wk_1" and claimed.state == "invoking"

        # Deferred persists and does not claim before retry_at.
        finish_wake_deferred(conn, "demo", "wk_1", FUTURE, NOW)
        assert claim_wake(conn, "demo", "wk_retry", DEADLINE, NOW + timedelta(seconds=60)) is None
        retried = claim_wake(conn, "demo", "wk_retry", FUTURE + timedelta(seconds=30), FUTURE)
        assert retried is not None and retried.request_id == "wk_retry"

        # Started without an announced attempt parks both messages and expires at deadline.
        finish_wake_started(conn, "demo", "wk_retry", "a1", FUTURE + timedelta(seconds=60), FUTURE)
        assert get_message(conn, m1.id).state == "pending"
        assert has_work(conn, FUTURE) and orphaned(conn) == 2

        m3 = make_message(3, target_kind="agent", target="demo", wake=True)
        _, parked_id3, created3 = enqueue_wake(conn, "demo", m3, "wk_3", FUTURE)
        assert (parked_id3, created3) == ("a1", False)

        expire_waits(conn, FUTURE + timedelta(seconds=60))
        for mid in (m1.id, m2.id, m3.id):
            msg = get_message(conn, mid)
            assert (msg.state, msg.detail) == (
                "failed",
                f"start failed: attempt a1: {ATTEMPT_EXPIRED_REASON}",
            )
        assert active_wake(conn, "demo") is None

        # Invoking timeout across restart fails pending wake messages.
        m4 = make_message(4, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", m4, "wk_4", NOW)
        claim_wake(conn, "demo", "wk_4x", DEADLINE, NOW)
        expire_waits(conn, DEADLINE)
        assert get_message(conn, m4.id).state == "failed"

        # Settling before retry leaves no work and does not claim.
        m5 = make_message(5, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", m5, "wk_5", NOW)
        claim_wake(conn, "demo", "wk_5x", DEADLINE, NOW)
        finish_wake_deferred(conn, "demo", "wk_5", FUTURE, NOW)
        settle_pending(conn, [m5.id], NOW)
        assert not has_work(conn, NOW) and orphaned(conn) == 0
        assert claim_wake(conn, "demo", "wk_6", FUTURE + timedelta(seconds=30), FUTURE) is None
        assert active_wake(conn, "demo") is None

        # Prune removes old finished wake rows.
        assert prune(conn, FUTURE + timedelta(days=31), FUTURE + timedelta(days=31)) >= 0
        assert conn.execute("SELECT count(*) FROM wake_requests").fetchone()[0] == 0


def test_store_already_running_and_started_with_existing_attempt(tmp_path: Path) -> None:
    db = tmp_path / "bellhop.sqlite"
    with closing(connect(db)) as conn:
        m1 = make_message(1, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", m1, "wk_1", NOW)
        claim_wake(conn, "demo", "wk_1x", DEADLINE, NOW)
        finish_wake_running(conn, "demo", "wk_1", "sess-live", NOW)
        moved = get_message(conn, m1.id)
        assert (moved.target_kind, moved.target, moved.handed_from, moved.addressee) == (
            "session",
            "sess-live",
            "demo",
            ("agent", "demo"),
        )

        # Failed attempt already recorded before started reply is processed.
        add_attempt(
            conn,
            Attempt("demo", "af", "claude", "failed", "s1", None, None, FUTURE, NOW, "boom"),
            NOW,
        )
        m2 = make_message(2, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", m2, "wk_2", NOW)
        claim_wake(conn, "demo", "wk_2x", DEADLINE, NOW)
        finish_wake_started(conn, "demo", "wk_2", "af", FUTURE, NOW)
        assert get_message(conn, m2.id).detail == "start failed: attempt af: boom"

        # Already-live attempt readdresses to the session instead of parking forever.
        add_attempt(
            conn,
            Attempt("demo", "al", "claude", "live", "sess-ok", None, None, FUTURE, NOW),
            NOW,
        )
        m3 = make_message(3, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", m3, "wk_3", NOW)
        claim_wake(conn, "demo", "wk_3x", DEADLINE, NOW)
        finish_wake_started(conn, "demo", "wk_3", "al", FUTURE, NOW)
        live = get_message(conn, m3.id)
        assert (live.target_kind, live.target, live.handed_from) == ("session", "sess-ok", "demo")

        # Active wake failure helper and failed reply helper.
        m4 = make_message(4, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", m4, "wk_4", NOW)
        fail_active_wake(
            conn, "demo", "wk_4", "config_changed", "wake failed: config_changed: gone", NOW
        )
        assert get_message(conn, m4.id).detail == "wake failed: config_changed: gone"

        m5 = make_message(5, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", m5, "wk_5", NOW)
        claim_wake(conn, "demo", "wk_5x", DEADLINE, NOW)
        finish_wake_failed(conn, "demo", "wk_5", "quota", "wake failed: quota: full", NOW)
        assert get_message(conn, m5.id).detail == "wake failed: quota: full"


def test_next_events_times_out_after_leader_exit_when_stderr_stays_readable() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    read_fd, write_fd = os.pipe()
    selector = selectors.DefaultSelector()
    try:
        proc.wait(timeout=5)
        os.write(write_fd, b"x" * 16)
        selector.register(read_fd, selectors.EVENT_READ, "err")
        events, failure = _next_events(proc, selector, proc.stdin, deadline=1.0, clock=lambda: 1.0)
        assert (events, failure) == (None, "timeout")
    finally:
        selector.close()
        os.close(read_fd)
        os.close(write_fd)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def test_store_started_deadline_enforced_across_delayed_announce_and_completion(
    tmp_path: Path,
) -> None:
    db = tmp_path / "bellhop.sqlite"
    wake_end = NOW + timedelta(seconds=30)
    attempt_end = NOW + timedelta(seconds=120)
    with closing(connect(db)) as conn:
        # Late completion without a drainer tick fails waiting wake but keeps the external attempt valid.
        m1 = make_message(1, target_kind="agent", target="demo", wake=True)
        enqueue_wake(conn, "demo", m1, "wk_late", NOW)
        claim_wake(conn, "demo", "wk_late_x", DEADLINE, NOW)
        finish_wake_started(conn, "demo", "wk_late", "a-late", wake_end, NOW)
        delayed = Attempt(
            "demo", "a-late", "claude", "starting", "s-late", None, None, attempt_end, NOW
        )
        add_attempt(conn, delayed, NOW + timedelta(seconds=10))
        live_late = Attempt(
            "demo", "a-late", "claude", "live", "s-late", None, None, attempt_end, NOW
        )
        binding_late = Binding(
            "demo",
            "claude",
            "live",
            "s-late",
            101,
            NOW,
            None,
            None,
            None,
            "start a-late",
            None,
            NOW + timedelta(seconds=45),
        )
        assert complete_attempt(
            conn,
            delayed,
            live_late,
            held=None,
            binding=binding_late,
            clock=lambda: NOW + timedelta(seconds=45),
        )
        assert get_message(conn, m1.id).state == "failed"
        assert (
            get_message(conn, m1.id).detail
            == f"start failed: attempt a-late: {ATTEMPT_EXPIRED_REASON}"
        )
        bound = get_binding(conn, "demo")
        assert bound is not None and bound.session_id == "s-late"
        assert active_wake(conn, "demo") is None

        # Valid completion before started.deadline hands waiting wake over cleanly.
        m2 = make_message(2, target_kind="agent", target="early", wake=True)
        enqueue_wake(conn, "early", m2, "wk_early", NOW)
        claim_wake(conn, "early", "wk_early_x", DEADLINE, NOW)
        finish_wake_started(conn, "early", "wk_early", "a-early", wake_end, NOW)
        early_attempt = Attempt(
            "early", "a-early", "claude", "starting", "s-early", None, None, attempt_end, NOW
        )
        add_attempt(conn, early_attempt, NOW + timedelta(seconds=5))
        early_binding = Binding(
            "early",
            "claude",
            "live",
            "s-early",
            102,
            NOW,
            None,
            None,
            None,
            "start a-early",
            None,
            NOW + timedelta(seconds=20),
        )
        assert complete_attempt(
            conn,
            early_attempt,
            Attempt("early", "a-early", "claude", "live", "s-early", None, None, attempt_end, NOW),
            held=None,
            binding=early_binding,
            clock=lambda: NOW + timedelta(seconds=20),
        )
        moved = get_message(conn, m2.id)
        assert (moved.state, moved.target_kind, moved.target) == ("pending", "session", "s-early")

        # Existing attempt with later deadline keeps started.deadline; expiry does not cancel attempt.
        existing = Attempt(
            "both", "a-both", "claude", "starting", "s-both", None, None, attempt_end, NOW
        )
        add_attempt(conn, existing, NOW)
        m3 = make_message(3, target_kind="agent", target="both", wake=True)
        enqueue_wake(conn, "both", m3, "wk_both", NOW)
        conn.execute(
            "INSERT INTO wake_requests (agent, request_id, state, deadline, updated_at) "
            "VALUES ('both', 'wk_both', 'invoking', ?, ?)",
            (DEADLINE.strftime("%Y-%m-%dT%H:%M:%SZ"), NOW.strftime("%Y-%m-%dT%H:%M:%SZ")),
        )
        conn.commit()
        recorded = finish_wake_started(conn, "both", "wk_both", "a-both", wake_end, NOW)
        assert recorded is not None and recorded.deadline == wake_end
        expire_waits(conn, NOW + timedelta(seconds=45))
        assert get_message(conn, m3.id).state == "failed"
        kept = get_attempt(conn, "both", "a-both")
        assert kept is not None and kept.state == "starting"
        assert active_wake(conn, "both") is None
