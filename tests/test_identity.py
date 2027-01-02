import ctypes
import errno
import math
import os
import struct
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from bellhop.errors import BellhopError
from bellhop.identity import (
    KINFO_PROC_SIZE,
    MAX_TABLE_BYTES,
    PID_OFFSET,
    PPID_OFFSET,
    STARTTIME_OFFSET,
    SYSCTL_ATTEMPTS,
    Proc,
    alive,
    ancestors,
    complete,
    identify,
    parse_kinfo_procs,
    parse_lstart,
    parse_table,
    process_table,
)
from conftest import STARTED, make_session


def _pack_proc(pid: int, ppid: int, tv_sec: int, tv_usec: int = 0) -> bytes:
    buf = bytearray(KINFO_PROC_SIZE)
    struct.pack_into("<qi", buf, STARTTIME_OFFSET, tv_sec, tv_usec)
    struct.pack_into("<i", buf, PID_OFFSET, pid)
    struct.pack_into("<i", buf, PPID_OFFSET, ppid)
    return bytes(buf)


def _forbid_ps(*args: object, **kwargs: object) -> None:
    pytest.fail("ps must not be invoked on macOS")


TABLE = {
    1: Proc(1, 0, STARTED - timedelta(days=1)),
    4242: Proc(4242, 1, STARTED),
    5000: Proc(5000, 4242, STARTED + timedelta(minutes=5)),
    6000: Proc(6000, 5000, STARTED + timedelta(minutes=6)),
}


def test_parse_table_reads_ps_utc_output_whatever_the_callers_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    time.tzset()
    try:
        table = parse_table("  42     1 Fri Nov 13 10:00:00 2026\nnot a row\n")
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()

    assert table == {42: Proc(42, 1, datetime(2026, 11, 13, 10, 0, 0, tzinfo=UTC))}
    assert parse_lstart("garbage") is None


def test_the_live_process_table_matches_this_process_start_in_utc() -> None:
    table = process_table()

    assert table is not None
    own = table[os.getpid()]
    assert own.ppid == os.getppid()
    assert own.started is not None
    assert own.started.tzinfo == UTC
    assert own.started.microsecond == 0
    assert abs(datetime.now(UTC) - own.started) < timedelta(hours=1)


def test_a_table_without_the_callers_own_pid_counts_as_unavailable() -> None:
    assert complete(TABLE, 6000) == TABLE
    assert complete(TABLE, 7) is None


def test_parse_kinfo_procs_extracts_pid_ppid_and_whole_second_utc_start() -> None:
    started = datetime(2026, 11, 13, 10, 0, 0, tzinfo=UTC)
    sec = int(started.timestamp())
    raw = b"".join(
        [
            _pack_proc(0, 0, sec, 123),
            _pack_proc(-5, 1, sec, 0),
            _pack_proc(7, -1, sec, 0),
            _pack_proc(42, 1, sec, 999_999),
            _pack_proc(43, 42, 0, 0),
            _pack_proc(44, 42, sec, -1),
            _pack_proc(45, 42, sec, 1_000_000),
            _pack_proc(46, 42, 2**62, 0),
        ]
    )

    assert parse_kinfo_procs(raw) == {
        42: Proc(42, 1, started),
        43: Proc(43, 42, None),
        44: Proc(44, 42, None),
        45: Proc(45, 42, None),
        46: Proc(46, 42, None),
    }


def test_parse_kinfo_procs_rejects_empty_and_misaligned_buffers() -> None:
    assert parse_kinfo_procs(b"") is None
    assert parse_kinfo_procs(b"\x00" * (KINFO_PROC_SIZE - 1)) is None
    assert parse_kinfo_procs(b"\x00" * (KINFO_PROC_SIZE + 1)) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sysctl live read")
def test_darwin_live_process_table_bounds_a_spawned_child_start_and_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    before = math.floor(datetime.now(UTC).timestamp())
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        after = math.floor(datetime.now(UTC).timestamp())
        table = process_table()
    finally:
        child.terminate()
        child.wait(timeout=5)

    assert table is not None
    entry = table[child.pid]
    assert entry.ppid == os.getpid()
    assert entry.started is not None
    assert entry.started.microsecond == 0
    assert before <= int(entry.started.timestamp()) <= after


def _write_size(oldlenp: Any, value: int) -> None:
    ptr = ctypes.cast(oldlenp, ctypes.POINTER(ctypes.c_size_t))
    ptr[0] = value


def _write_bytes(oldp: Any, oldlenp: Any, payload: bytes) -> None:
    buf = ctypes.cast(oldp, ctypes.c_void_p)
    ctypes.memmove(buf, payload, len(payload))
    _write_size(oldlenp, len(payload))


def test_darwin_process_table_retries_on_enomem_churn(monkeypatch: pytest.MonkeyPatch) -> None:
    own = os.getpid()
    sec = int(STARTED.timestamp())
    payload = _pack_proc(1, 0, sec - 10) + _pack_proc(own, 1, sec, 876_543)
    calls: list[bool] = []

    def fake_sysctl(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        is_probe = oldp is None
        calls.append(is_probe)
        if is_probe:
            _write_size(oldlenp, KINFO_PROC_SIZE if len(calls) == 1 else len(payload))
            return 0
        if len(calls) == 2:
            ctypes.set_errno(errno.ENOMEM)
            return -1
        _write_bytes(oldp, oldlenp, payload)
        return 0

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: fake_sysctl)

    table = process_table()

    assert calls == [True, False, True, False]
    assert table == {
        1: Proc(1, 0, STARTED - timedelta(seconds=10)),
        own: Proc(own, 1, STARTED),
    }


@pytest.mark.parametrize(
    "bad_size",
    [0, KINFO_PROC_SIZE - 1, MAX_TABLE_BYTES + KINFO_PROC_SIZE],
    ids=["empty", "misaligned", "above_limit"],
)
def test_darwin_process_table_rejects_invalid_probe_sizes(
    monkeypatch: pytest.MonkeyPatch, bad_size: int
) -> None:
    def probe_size(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        _write_size(oldlenp, bad_size)
        return 0

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: True)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: probe_size)

    assert process_table() is None


@pytest.mark.parametrize(
    "read_size",
    [0, KINFO_PROC_SIZE - 1, 100 * KINFO_PROC_SIZE],
    ids=["empty", "misaligned", "above_capacity"],
)
def test_darwin_process_table_rejects_invalid_read_sizes(
    monkeypatch: pytest.MonkeyPatch, read_size: int
) -> None:
    def bad_read(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        _write_size(oldlenp, KINFO_PROC_SIZE if oldp is None else read_size)
        return 0

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: True)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: bad_read)

    assert process_table() is None


def test_darwin_process_table_handles_libsystem_load_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_cdll(*args: object, **kwargs: object) -> object:
        raise OSError("missing libSystem")

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: True)
    monkeypatch.setattr("bellhop.identity.ctypes.CDLL", failing_cdll)

    assert process_table() is None


def test_darwin_process_table_stops_after_max_enomem_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_count = 0

    def enomem_forever(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        nonlocal read_count
        if oldp is None:
            _write_size(oldlenp, KINFO_PROC_SIZE)
            return 0
        read_count += 1
        ctypes.set_errno(errno.ENOMEM)
        return -1

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: True)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: enomem_forever)

    assert process_table() is None
    assert read_count == SYSCTL_ATTEMPTS


def test_darwin_process_table_does_not_retry_non_enomem_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_count = 0

    def eperm_read(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        nonlocal read_count
        if oldp is None:
            _write_size(oldlenp, KINFO_PROC_SIZE)
            return 0
        read_count += 1
        ctypes.set_errno(errno.EPERM)
        return -1

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: True)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: eperm_read)

    assert process_table() is None
    assert read_count == 1


def test_darwin_process_table_returns_none_when_probe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def bad_probe(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        return -1

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: True)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: bad_probe)

    assert process_table() is None


def test_darwin_process_table_returns_none_when_sysctl_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raising_sysctl(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        raise OSError("sysctl failed")

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: True)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: raising_sysctl)

    assert process_table() is None


def test_darwin_process_table_returns_none_when_abi_is_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: False)

    assert process_table() is None


def test_darwin_process_table_caps_retry_when_probe_stays_at_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def at_limit(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        nonlocal calls
        if oldp is None:
            _write_size(oldlenp, MAX_TABLE_BYTES)
            return 0
        calls += 1
        ctypes.set_errno(errno.ENOMEM)
        return -1

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._darwin_abi_supported", lambda: True)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: at_limit)

    assert process_table() is None
    assert calls == 1


def test_darwin_process_table_requires_own_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _pack_proc(1, 0, int(STARTED.timestamp()))

    def fake_sysctl(
        name: object, namelen: int, oldp: object, oldlenp: object, newp: object, newlen: int
    ) -> int:
        if oldp is None:
            _write_size(oldlenp, len(payload))
            return 0
        _write_bytes(oldp, oldlenp, payload)
        return 0

    monkeypatch.setattr("bellhop.identity.sys.platform", "darwin")
    monkeypatch.setattr("bellhop.identity.subprocess.run", _forbid_ps)
    monkeypatch.setattr("bellhop.identity._load_darwin_sysctl", lambda: fake_sysctl)

    assert process_table() is None


def test_ps_process_table_reads_utc_and_requires_own_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = os.getpid()
    seen: list[tuple[list[str], dict[str, str]]] = []
    outputs = [
        f"  {own}     1 Fri Nov 13 10:00:00 2026\n",
        "  1     0 Fri Nov 13 09:00:00 2026\n",
    ]

    def fake_run(
        argv: list[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        seen.append((argv, env))
        return subprocess.CompletedProcess(argv, 0, stdout=outputs.pop(0), stderr="")

    monkeypatch.setattr("bellhop.identity.sys.platform", "linux")
    monkeypatch.setattr("bellhop.identity.subprocess.run", fake_run)

    table = process_table()
    missing = process_table()

    expected_argv = ["ps", "-A", "-o", "pid=,ppid=,lstart="]
    expected_env = {"PATH": "/bin:/usr/bin", "LC_ALL": "C", "TZ": "UTC0"}
    assert seen == [(expected_argv, expected_env), (expected_argv, expected_env)]
    assert table == {own: Proc(own, 1, datetime(2026, 11, 13, 10, 0, 0, tzinfo=UTC))}
    assert missing is None


def test_a_failing_ps_gives_no_table(monkeypatch: pytest.MonkeyPatch) -> None:
    partial = f"{os.getpid()} 1 Fri Nov 13 10:00:00 2026\n"
    failed = subprocess.CompletedProcess(["ps"], 1, stdout=partial, stderr="ps: denied")
    monkeypatch.setattr("bellhop.identity.sys.platform", "linux")
    monkeypatch.setattr("bellhop.identity.subprocess.run", lambda *a, **k: failed)

    assert process_table() is None


def test_a_ps_that_times_out_gives_no_table(monkeypatch: pytest.MonkeyPatch) -> None:
    def hang(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(["ps"], 5)

    monkeypatch.setattr("bellhop.identity.sys.platform", "linux")
    monkeypatch.setattr("bellhop.identity.subprocess.run", hang)

    assert process_table() is None


def test_ancestors_walk_up_to_init_and_stop_on_cycles() -> None:
    assert [proc.pid for proc in ancestors(6000, TABLE)] == [6000, 5000, 4242, 1]
    assert [proc.pid for proc in ancestors(7, {7: Proc(7, 8, None), 8: Proc(8, 7, None)})] == [7, 8]


def test_alive_needs_the_same_start_time() -> None:
    assert alive(4242, STARTED, TABLE) is True
    assert alive(4242, STARTED + timedelta(seconds=5), TABLE) is False
    assert alive(31337, None, TABLE) is False


def test_the_harness_variable_wins_when_hls_lists_it() -> None:
    session = make_session("c1", pid=999)

    assert identify({"CLAUDE_CODE_SESSION_ID": "c1"}, [session], TABLE, 6000) == session


def test_an_antigravity_conversation_variable_names_its_session() -> None:
    session = make_session("a1", harness="antigravity", pid=999)
    env = {"ANTIGRAVITY_CONVERSATION_ID": "a1"}

    assert identify(env, [make_session("a1"), session], TABLE, 6000) == session


def test_a_variable_hls_does_not_list_is_exit_3() -> None:
    with pytest.raises(BellhopError) as caught:
        identify({"CODEX_THREAD_ID": "x9"}, [make_session("c1")], TABLE, 6000)

    assert str(caught.value) == "CODEX_THREAD_ID=x9 is not a live session hooklinesinker lists"
    assert (caught.value.code, caught.value.exit_code) == ("caller_unknown", 3)


def test_two_listed_variables_pick_the_nearest_ancestor() -> None:
    outer = make_session("c1", pid=4242)
    inner = make_session("p1", harness="pi", pid=5000, process_started_at=TABLE[5000].started)
    env = {"CLAUDE_CODE_SESSION_ID": "c1", "PI_SESSION_ID": "p1"}

    assert identify(env, [outer, inner], TABLE, 6000) == inner


def test_without_a_variable_the_process_tree_decides() -> None:
    mine = make_session("c1", pid=4242)
    other = make_session("c2", pid=777)

    assert identify({}, [other, mine], TABLE, 6000) == mine


def test_a_reused_pid_with_another_start_time_is_not_the_caller() -> None:
    reused = make_session("c1", pid=4242, process_started_at=STARTED - timedelta(hours=1))

    with pytest.raises(BellhopError, match="not inside a session hooklinesinker knows"):
        identify({}, [reused], TABLE, 6000)


def test_two_sessions_on_the_same_process_are_ambiguous() -> None:
    first = make_session("x1", harness="codex")
    second = make_session("x2", harness="codex")

    with pytest.raises(BellhopError) as caught:
        identify({}, [first, second], TABLE, 6000)

    assert caught.value.exit_code == 3
    assert caught.value.candidates == ["x1 (codex, title-x1)", "x2 (codex, title-x2)"]


def test_an_unlisted_session_variable_is_exit_3_even_when_another_is_listed() -> None:
    env = {"CLAUDE_CODE_SESSION_ID": "c1", "CODEX_THREAD_ID": "not-listed"}

    with pytest.raises(BellhopError) as caught:
        identify(env, [make_session("c1")], TABLE, 6000)

    assert caught.value.code == "caller_unknown"
    assert (
        str(caught.value) == "CODEX_THREAD_ID=not-listed is not a live session hooklinesinker lists"
    )


def test_opencode_session_id_disambiguates_roots_sharing_a_pid() -> None:
    root_a = make_session("ses_a", harness="opencode", pid=4242)
    root_b = make_session("ses_b", harness="opencode", pid=4242)

    assert identify({"OPENCODE_SESSION_ID": "ses_b"}, [root_a, root_b], TABLE, 6000) == root_b
