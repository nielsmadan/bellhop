import errno
import json
import os
import select
import signal
import socket as pysock
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bellhop.build import LOOK_EVERY, Followed, Look, Successor
from bellhop.config import AgentConfig, Config, config_path, watched_config
from bellhop.drain import (
    MAX_WAKE_THREADS,
    PACE,
    Deps,
    DrainLock,
    DrainStatus,
    State,
    StatusFile,
    acquire_or_wait,
    backoff,
    can_connect_unix,
    drainer_argv,
    drainer_env,
    drainer_ready,
    drainer_running,
    drainer_starts,
    give_way,
    lock_owner,
    lock_path,
    read_status,
    replacing,
    reporting_sessions,
    rotate_log,
    run,
    start_drainer,
    status_path,
    taking_over,
    tick,
    work_left,
    write_status,
)
from bellhop.drain import main as drain_main
from bellhop.errors import HlsUnavailable
from bellhop.identity import Proc
from bellhop.launch import STARTUP, Progress, StartCheck, expired, failure, start_checker
from bellhop.models import (
    Attempt,
    Binding,
    Harness,
    Phase,
    ProcessGeneration,
    PushResult,
    Session,
    TargetKind,
)
from bellhop.paths import state_dir
from bellhop.routes.codex import CodexRoute, Probes
from bellhop.routes.fake import FakeRoute
from bellhop.routes.opencode import OpenCodeProbes, OpenCodeRoute
from bellhop.store import (
    ABANDONED_DETAIL,
    REPLACED_DETAIL,
    Push,
    active_wake,
    add_attempt,
    begin_start,
    claim,
    connect,
    enqueue_wake,
    get_binding,
    get_message,
    insert_message,
    put_binding,
    record_launch_server,
    record_outcome,
    save_binding_unless,
    settle_pending,
)
from bellhop.tmux import Tmux
from bellhop.trace import quiet
from bellhop.transcripts import PlainTranscripts
from bellhop.transcripts.codex import CodexTranscripts
from bellhop.transcripts.opencode import OpenCodeTranscripts
from bellhop.wake import WakeAlreadyRunning, WakeDeferred, WakeFailed
from conftest import (
    FAKE_HLS,
    NOW,
    OPENCODE_ROOT_A,
    OPENCODE_ROOT_B,
    STARTED,
    Bell,
    FakeHls,
    FakeOpenCodePlugin,
    FakeTmux,
    make_message,
    make_session,
    opencode_plugin_server,
    opencode_session,
    payload_message,
    require_detached_signal,
)
from fake_app_server import app_server

ENKI = Binding("enki", "claude", "live", "s1", 4242, STARTED, None, None, None, "bind", None, NOW)


def never(existing: object) -> bool:
    return False


SLEEP_LIMIT = 10_000


@dataclass
class World:
    conn: sqlite3.Connection
    sessions: list[Session]
    route: FakeRoute = field(default_factory=FakeRoute)
    table: dict[int, Proc] = field(default_factory=lambda: {4242: Proc(4242, 1, STARTED)})
    clock: list[datetime] = field(default_factory=lambda: [NOW])
    sleeps: list[float] = field(default_factory=list)
    failures: int = 0
    reader: PlainTranscripts | None = None

    def listed(self) -> Sequence[Session]:
        if self.failures:
            self.failures -= 1
            raise HlsUnavailable(
                "hooklinesinker sessions --json gave no answer within 5s (2 attempts)"
            )
        return list(self.sessions)

    def sleep(self, seconds: float) -> None:
        assert len(self.sleeps) < SLEEP_LIMIT, "the drainer never ran out of work"
        self.sleeps.append(seconds)
        self.clock[0] += timedelta(seconds=seconds)

    @property
    def deps(self) -> Deps:
        return Deps(
            conn=self.conn,
            sessions=self.listed,
            routes=lambda session, binding: self.route,
            readers=lambda session, binding: self.reader,
            table=lambda: self.table,
            now=lambda: self.clock[0],
            sleep=self.sleep,
        )

    def advance(self, seconds: float) -> None:
        self.clock[0] += timedelta(seconds=seconds)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    conn = connect(tmp_path / "bellhop.sqlite")
    yield World(conn, [make_session("s1")])
    conn.close()


def pushed_bodies(world: World) -> list[str]:
    return [text.split("] ", 1)[1] for _, text, _ in world.route.pushes]


class OpenLock:
    def __init__(self, on_release: object = None) -> None:
        self.on_release = on_release
        self.held = True

    def try_acquire(self) -> bool:
        self.held = True
        return True

    def release(self) -> None:
        self.held = False
        if callable(self.on_release):
            self.on_release()
            self.on_release = None


def test_pushes_in_order_and_paces_until_observed_at_advances(world: World) -> None:
    world.sessions = [make_session("s1", harness="codex")]
    for number in (1, 2, 3):
        insert_message(world.conn, make_message(number, created_at=NOW))
    state = State()

    tick(world.deps, state)
    tick(world.deps, state)
    assert pushed_bodies(world) == ["body 1"]

    world.sessions = [replace(world.sessions[0], observed_at=NOW + timedelta(seconds=1))]
    tick(world.deps, state)
    assert pushed_bodies(world) == ["body 1", "body 2"]

    world.advance(3)
    tick(world.deps, state)
    assert pushed_bodies(world) == ["body 1", "body 2", "body 3"]


@pytest.mark.parametrize("phase", ["permission", "compacting", "unknown"])
def test_holds_while_the_session_is_busy(world: World, phase: str) -> None:
    insert_message(world.conn, make_message(1, created_at=NOW))
    world.sessions = [make_session("s1", phase=phase)]

    tick(world.deps, State())

    assert world.route.pushes == []


def test_a_route_that_does_not_queue_waits_for_an_idle_answer(world: World) -> None:
    insert_message(world.conn, make_message(1, created_at=NOW))
    world.route = FakeRoute(queues_until_idle=False, busy_answer=True)
    tick(world.deps, State())
    assert world.route.pushes == []

    world.route.busy_answer = False
    tick(world.deps, State())
    assert pushed_bodies(world) == ["body 1"]


def test_a_busy_outcome_keeps_the_message_for_a_later_tick(world: World) -> None:
    stored = insert_message(world.conn, make_message(1, created_at=NOW))
    world.route = FakeRoute(outcomes=["busy", "accepted"])
    state = State()

    tick(world.deps, state)
    assert get_message(world.conn, stored.id).state == "pending"
    world.advance(3)
    tick(world.deps, state)
    assert get_message(world.conn, stored.id).state == "sent"


def test_replaced_busy_target_does_not_block_the_next_unattempted_message(world: World) -> None:
    first, second = [
        insert_message(world.conn, make_message(n, harness="antigravity")) for n in (1, 2)
    ]
    pin = ProcessGeneration(4242, "2026-11-13T09:00:00Z")
    session = replace(world.sessions[0], harness="antigravity", generation=pin)
    world.sessions = [session]
    world.route = FakeRoute(outcomes=["busy", "accepted"])
    state = State()
    tick(world.deps, state)
    assert get_message(world.conn, first.id).generation == pin
    world.sessions = [replace(session, generation=replace(pin, started_at="2026-11-13T09:01:00Z"))]
    world.advance(60)
    tick(world.deps, state)
    retired = get_message(world.conn, first.id)
    assert (retired.state, retired.detail) == ("failed", "session replaced in its process")
    tick(world.deps, state)
    assert get_message(world.conn, second.id).state == "sent"
    assert pushed_bodies(world) == ["body 1", "body 2"]


def test_survives_hls_failing_for_several_ticks(world: World) -> None:
    insert_message(world.conn, make_message(1, created_at=NOW))
    world.failures = 3

    assert run(world.deps, OpenLock()) == 0

    assert world.sleeps[:3] == [2.0, 4.0, 8.0]
    assert pushed_bodies(world) == ["body 1"]


def test_a_vanished_session_with_a_live_pid_keeps_its_messages(world: World) -> None:
    stored = insert_message(world.conn, make_message(1, created_at=NOW))
    world.route = FakeRoute(outcomes=["busy"] * 10)
    state = State()
    tick(world.deps, state)
    world.sessions = []

    for _ in range(4):
        tick(world.deps, state)
    assert get_message(world.conn, stored.id).state == "pending"

    world.table = {}
    tick(world.deps, state)
    failed = get_message(world.conn, stored.id)
    assert (failed.state, failed.detail) == ("failed", "session gone")


def test_a_fresh_drainer_keeps_messages_for_a_session_it_never_saw(world: World) -> None:
    stored = insert_message(world.conn, make_message(1, created_at=NOW))
    world.sessions = []
    world.table = {}
    state = State()

    for _ in range(4):
        tick(world.deps, state)

    assert get_message(world.conn, stored.id).state == "pending"


def test_a_vanished_session_keeps_its_messages_while_ps_is_unavailable(world: World) -> None:
    stored = insert_message(world.conn, make_message(1, created_at=NOW))
    world.route = FakeRoute(outcomes=["busy"] * 10)
    state = State()
    tick(world.deps, state)
    world.sessions = []
    unavailable = replace(world.deps, table=lambda: None)

    for _ in range(4):
        tick(unavailable, state)

    assert get_message(world.conn, stored.id).state == "pending"


def test_a_vanished_session_with_a_dead_pid_fails_on_the_third_clean_poll(world: World) -> None:
    stored = insert_message(world.conn, make_message(1, created_at=NOW))
    world.route = FakeRoute(outcomes=["busy"] * 10)
    state = State()
    tick(world.deps, state)
    world.sessions = []
    world.table = {}

    tick(world.deps, state)
    world.failures = 1
    with pytest.raises(HlsUnavailable):
        tick(world.deps, state)
    tick(world.deps, state)
    assert get_message(world.conn, stored.id).state == "pending"

    tick(world.deps, state)
    failed = get_message(world.conn, stored.id)
    assert (failed.state, failed.detail) == ("failed", "session gone")


def test_session_messages_expire_at_24_hours_and_agent_messages_do_not(world: World) -> None:
    old = insert_message(world.conn, make_message(1, created_at=NOW - timedelta(hours=25)))
    agent = insert_message(
        world.conn,
        make_message(2, target_kind="agent", target="enki", created_at=NOW - timedelta(days=3)),
    )
    world.route = FakeRoute(is_reachable=False)

    tick(world.deps, State())

    assert (get_message(world.conn, old.id).state, get_message(world.conn, old.id).detail) == (
        "failed",
        "expired",
    )
    assert get_message(world.conn, agent.id).state == "pending"


def test_an_agent_target_drains_once_a_binding_appears(world: World) -> None:
    insert_message(world.conn, make_message(1, target_kind="agent", target="enki", created_at=NOW))
    state = State()
    tick(world.deps, state)
    assert world.route.pushes == []

    save_binding_unless(
        world.conn,
        ENKI,
        never,
    )
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 1"]


def test_a_now_message_drained_over_a_non_interrupting_route_reports_the_degrade(
    world: World,
) -> None:
    stored = insert_message(
        world.conn, make_message(1, target_kind="agent", target="enki", urgency="now")
    )
    save_binding_unless(world.conn, ENKI, never)
    world.route = FakeRoute(can_interrupt=False)

    tick(world.deps, State())

    after = get_message(world.conn, stored.id)
    assert (after.state, after.degraded_from) == ("sent", "now")
    assert world.route.pushes[0][2] is False


def test_one_target_failing_does_not_stop_the_others(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    class BrokenForS1(PlainTranscripts):
        def size(self, session: Session) -> int | None:
            if session.session_id == "s1":
                raise OSError("transcript unreadable")
            return None

    world.sessions = [make_session("s1"), make_session("s2", pid=4343)]
    world.reader = BrokenForS1()
    insert_message(world.conn, make_message(1))
    insert_message(world.conn, make_message(2, target="s2"))
    state = State()

    tick(world.deps, state)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 2"]
    assert (
        capsys.readouterr().err == "bellhop: drainer: session s1: OSError: transcript unreadable\n"
    )


def test_two_addresses_of_one_session_share_its_pacing(world: World) -> None:
    save_binding_unless(world.conn, ENKI, never)
    insert_message(world.conn, make_message(1, target_kind="agent", target="enki"))
    insert_message(world.conn, make_message(2))
    world.route = FakeRoute(queues_until_idle=False, busy_answer=False)

    tick(world.deps, State())

    assert pushed_bodies(world) == ["body 1"]


def test_the_drainer_sweeps_a_claim_left_by_a_crashed_sender(world: World) -> None:
    stored = insert_message(world.conn, make_message(1))
    claim(world.conn, stored.id, Push("s1", "fake", None), NOW)
    world.advance(31)

    tick(world.deps, State())

    after = get_message(world.conn, stored.id)
    assert (after.state, after.detail) == ("sent", "outcome unknown")
    assert world.route.pushes == []


def test_a_session_message_under_24_hours_old_keeps_waiting(world: World) -> None:
    young = insert_message(world.conn, make_message(1, created_at=NOW - timedelta(hours=23)))
    world.route = FakeRoute(is_reachable=False)

    tick(world.deps, State())

    assert get_message(world.conn, young.id).state == "pending"


def test_ps_runs_only_when_a_binding_or_a_vanished_session_needs_it(world: World) -> None:
    calls: list[int] = []

    def table() -> dict[int, Proc]:
        calls.append(1)
        return world.table

    insert_message(world.conn, make_message(1))
    counted = replace(world.deps, table=table)
    tick(counted, State())
    assert calls == []

    save_binding_unless(world.conn, ENKI, never)
    tick(counted, State())
    assert calls == [1]


def test_the_drainer_confirms_from_the_transcript(world: World, tmp_path: Path) -> None:
    transcript = tmp_path / "t.txt"
    transcript.write_text("")
    world.sessions = [make_session("s1", transcript_path=transcript)]
    world.reader = PlainTranscripts()
    world.route = FakeRoute(echo=True)
    stored = insert_message(world.conn, make_message(1, created_at=NOW))

    assert run(world.deps, OpenLock()) == 0

    assert get_message(world.conn, stored.id).state == "confirmed"


def test_an_unconfirmed_message_stops_being_checked_after_ten_minutes(
    world: World, tmp_path: Path
) -> None:
    transcript = tmp_path / "t.txt"
    transcript.write_text("")
    world.sessions = [make_session("s1", transcript_path=transcript)]
    world.reader = PlainTranscripts()
    stored = insert_message(world.conn, make_message(1, created_at=NOW))

    assert run(world.deps, OpenLock()) == 0

    assert get_message(world.conn, stored.id).state == "sent"
    assert world.clock[0] - NOW >= timedelta(minutes=10)


def test_work_arriving_while_the_lock_is_released_is_not_lost(world: World) -> None:
    def concurrent_send() -> None:
        insert_message(world.conn, make_message(9, created_at=world.clock[0]))

    assert run(world.deps, OpenLock(on_release=concurrent_send)) == 0

    assert pushed_bodies(world) == ["body 9"]


def test_another_drainer_taking_the_lock_ends_this_one(world: World) -> None:
    class Taken(OpenLock):
        def try_acquire(self) -> bool:
            return False

    lock = Taken(on_release=lambda: insert_message(world.conn, make_message(9, created_at=NOW)))

    assert run(world.deps, lock) == 0

    assert world.route.pushes == []


def test_a_binding_follows_its_process_to_a_new_session_id(world: World) -> None:
    save_binding_unless(
        world.conn,
        Binding(
            "enki", "claude", "live", "old", 4242, STARTED, None, None, None, "bind", None, NOW
        ),
        never,
    )
    insert_message(world.conn, make_message(1, target_kind="agent", target="enki", created_at=NOW))

    tick(world.deps, State())

    assert world.route.pushes[0][0] == "s1"


@pytest.fixture
def process_env(tmp_path: Path) -> dict[str, str]:
    hls_output = tmp_path / "sessions.json"
    record = FakeHls.record(
        "claude", "s1", process={"pid": os.getpid(), "startedAt": "2026-11-13T09:00:00Z"}
    )
    hls_output.write_text(json.dumps({"protocol": 1, "sessions": [record], "problems": []}))
    routes = tmp_path / "routes.json"
    routes.write_text(
        json.dumps(
            {"log": str(tmp_path / "pushes.jsonl"), "default": {"outcomes": ["busy"] * 1000}}
        )
    )
    env = dict(os.environ)
    env.update(
        {
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "BELLHOP_HOOKLINESINKER": str(FAKE_HLS),
            "FAKE_HLS_OUTPUT": str(hls_output),
            "BELLHOP_FAKE_ROUTES": str(routes),
        }
    )
    conn = connect(tmp_path / "state" / "bellhop" / "bellhop.sqlite")
    insert_message(conn, make_message(1, created_at=datetime.now(UTC)))
    conn.close()
    return env


def drainer_pid(env: dict[str, str]) -> int | None:
    deadline = time.monotonic() + 10
    path = Path(env["XDG_STATE_HOME"]) / "bellhop" / "drain.lock"
    while time.monotonic() < deadline:
        text = path.read_text().strip() if path.exists() else ""
        if text.isdigit() and alive_pid(int(text)):
            return int(text)
        time.sleep(0.1)
    return None


def alive_pid(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def stop(pid: int | None) -> None:
    assert pid not in {os.getpid(), os.getppid()}
    if pid is not None and alive_pid(pid):
        os.kill(pid, signal.SIGKILL)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            deadline = time.monotonic() + 5
            while alive_pid(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
        assert not alive_pid(pid), f"drainer {pid} still alive after SIGKILL"


def test_two_drainers_started_together_leave_one_running(process_env: dict[str, str]) -> None:
    command = [sys.executable, "-m", "bellhop", "_drain"]
    first = subprocess.Popen(command, env=process_env, stderr=subprocess.DEVNULL)
    second = subprocess.Popen(command, env=process_env, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while first.poll() is None and second.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        codes = sorted(code for code in (first.poll(), second.poll()) if code is not None)
        assert codes == [0]
        assert drainer_pid(process_env) in {first.pid, second.pid}
    finally:
        for proc in (first, second):
            if proc.poll() is None:
                proc.kill()
            proc.wait(5)


def test_a_detached_drainer_is_started_and_restarted_after_a_kill(
    process_env: dict[str, str],
) -> None:
    require_detached_signal()
    spawned: list[int | None] = []
    started = time.monotonic()
    spawned.append(start_drainer(process_env))
    try:
        assert spawned[0] is not None
        assert time.monotonic() - started < 2
        assert drainer_pid(process_env) == spawned[0]
        ready_deadline = time.monotonic() + 5
        while not drainer_ready(process_env) and time.monotonic() < ready_deadline:
            time.sleep(0.05)
        assert drainer_ready(process_env)
        assert start_drainer(process_env) is None
        stop(spawned[0])
        deadline = time.monotonic() + 5
        while drainer_running(process_env) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not drainer_running(process_env)

        spawned.append(start_drainer(process_env))
        assert spawned[1] is not None
        assert drainer_pid(process_env) == spawned[1]
    finally:
        for pid in spawned:
            stop(pid)


def test_a_python_without_spawn_sessions_still_detaches_the_drainer(
    process_env: dict[str, str],
) -> None:
    require_detached_signal()

    def spawn(path: str, argv: list[str], env: dict[str, str], **options: Any) -> int:
        if "setsid" in options:
            raise NotImplementedError("posix_spawn: setsid unavailable on this platform")
        return os.posix_spawn(path, argv, env, **options)

    pid = start_drainer(process_env, spawn)
    try:
        assert pid is not None
        assert drainer_pid(process_env) == pid
        assert os.getsid(pid) == pid
    finally:
        stop(pid)


def test_the_drainer_keeps_none_of_the_callers_inherited_descriptors(
    process_env: dict[str, str],
) -> None:
    require_detached_signal()
    read_end, write_end = os.pipe()
    os.set_inheritable(write_end, True)
    pid = start_drainer(process_env)
    try:
        os.close(write_end)
        ready, _, _ = select.select([read_end], [], [], 5)
        assert ready == [read_end]
        assert os.read(read_end, 1) == b""
        assert pid is not None and alive_pid(pid)
    finally:
        os.close(read_end)
        stop(pid)


def test_the_drainer_never_imports_from_the_callers_directory(
    process_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_detached_signal()
    planted = tmp_path / "planted"
    planted.mkdir()
    marker = tmp_path / "imported"
    (planted / "json.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.chdir(planted)

    pid = start_drainer(process_env)
    try:
        assert pid is not None
        assert drainer_pid(process_env) == pid
        assert marker.exists() is False
    finally:
        stop(pid)


def test_the_drainer_drops_the_callers_session_identity() -> None:
    env = {
        "PATH": "/bin",
        "XDG_STATE_HOME": "/s",
        "CLAUDE_CODE_SESSION_ID": "c1",
        "CODEX_THREAD_ID": "t1",
        "PI_SESSION_ID": "p1",
        "ANTIGRAVITY_CONVERSATION_ID": "a1",
        "CLAUDE_CODE_MESSAGING_TOKEN": "secret",
        "CODEX_HOME": "/c",
    }

    assert drainer_env(env) == {"PATH": "/bin", "XDG_STATE_HOME": "/s", "CODEX_HOME": "/c"}
    assert drainer_argv("/py")[:2] == ["/py", "-I"]


def test_a_large_drain_log_is_rotated_before_a_start(tmp_path: Path) -> None:
    log = tmp_path / "drain.log"
    log.write_text("x" * 11)

    rotate_log(log, limit=10)

    assert (log.exists(), (tmp_path / "drain.log.1").read_text()) == (False, "x" * 11)


def test_the_lock_file_is_private_whatever_the_umask(tmp_path: Path) -> None:
    previous = os.umask(0o022)
    try:
        lock = DrainLock(tmp_path / "state" / "drain.lock")
        lock.close()
    finally:
        os.umask(previous)

    assert (tmp_path / "state" / "drain.lock").stat().st_mode & 0o777 == 0o600


def test_the_drainer_exits_when_only_messages_to_unbound_agents_wait(world: World) -> None:
    stored = insert_message(world.conn, make_message(1, target_kind="agent", target="nanna"))

    assert run(world.deps, OpenLock()) == 0

    assert get_message(world.conn, stored.id).state == "pending"
    assert world.sleeps == []


def test_a_bound_agents_message_is_work_for_the_drainer(world: World) -> None:
    insert_message(world.conn, make_message(1, target_kind="agent", target="enki"))
    save_binding_unless(world.conn, ENKI, never)

    assert run(world.deps, OpenLock()) == 0

    assert pushed_bodies(world) == ["body 1"]


def test_session_messages_expire_while_hls_stays_down(world: World) -> None:
    stored = insert_message(world.conn, make_message(1, created_at=NOW - timedelta(hours=30)))
    world.failures = 10**6

    assert run(world.deps, OpenLock()) == 0

    expired = get_message(world.conn, stored.id)
    assert (expired.state, expired.detail) == ("failed", "expired")
    assert world.sleeps == [2.0]


def test_the_backoff_stays_at_ten_seconds_however_long_hls_is_down() -> None:
    assert [backoff(n) for n in (1, 2, 3, 4, 5000)] == [2.0, 4.0, 8.0, 10.0, 10.0]


def test_the_route_gets_the_binding_of_the_session_it_delivers_to(world: World) -> None:
    given: list[tuple[str, str | None]] = []

    def finder(session: Session, binding: Binding | None) -> FakeRoute:
        given.append((session.session_id, binding.agent if binding else None))
        return world.route

    save_binding_unless(world.conn, ENKI, never)
    save_binding_unless(world.conn, replace(ENKI, agent="s1", session_id="elsewhere"), never)
    insert_message(world.conn, make_message(1))

    tick(replace(world.deps, routes=finder), State())

    assert given == [("s1", "enki")]
    assert pushed_bodies(world) == ["body 1"]


def test_failing_a_gone_sessions_messages_is_traced(world: World) -> None:
    insert_message(world.conn, make_message(1))
    world.route = FakeRoute(is_reachable=False, is_replaced=True)
    seen: list[tuple[str, dict[str, object]]] = []

    tick(
        replace(world.deps, trace=lambda event, /, **fields: seen.append((event, fields))), State()
    )

    assert seen == [
        (
            "fail",
            {
                "target": "s1",
                "kind": "session",
                "detail": "session replaced in its process",
                "messages": 1,
            },
        )
    ]


def test_a_replaced_session_fails_its_messages_and_an_agent_waits(world: World) -> None:
    to_session = insert_message(world.conn, make_message(1))
    to_agent = insert_message(world.conn, make_message(2, target_kind="agent", target="enki"))
    save_binding_unless(world.conn, ENKI, never)
    world.route = FakeRoute(is_reachable=False, is_replaced=True)

    tick(world.deps, State())

    failed = get_message(world.conn, to_session.id)
    assert (failed.state, failed.detail) == ("failed", "session replaced in its process")
    assert get_message(world.conn, to_agent.id).state == "pending"


@pytest.mark.parametrize("phase", ["idle", "permission", "compacting", "unknown"])
def test_a_replaced_session_fails_its_messages_whatever_its_last_phase(
    world: World, phase: str
) -> None:
    world.sessions = [make_session("s1", phase=phase)]
    stored = insert_message(world.conn, make_message(1))
    world.route = FakeRoute(is_replaced=True)

    tick(world.deps, State())

    failed = get_message(world.conn, stored.id)
    assert (failed.state, failed.detail) == ("failed", "session replaced in its process")
    assert world.route.pushes == []


def test_a_session_hls_dropped_from_a_live_process_fails_once_replaced(world: World) -> None:
    stored = insert_message(world.conn, make_message(1, created_at=NOW))
    world.route = FakeRoute(outcomes=["busy"] * 10)
    state = State()
    tick(world.deps, state)
    world.sessions = []
    world.route = FakeRoute(is_replaced=True)

    tick(world.deps, state)
    tick(world.deps, state)
    assert get_message(world.conn, stored.id).state == "pending"

    tick(world.deps, state)
    failed = get_message(world.conn, stored.id)
    assert (failed.state, failed.detail) == ("failed", "session replaced in its process")


@pytest.mark.parametrize(
    "route",
    [
        FakeRoute(queues_until_idle=False, busy_answer=True),
        FakeRoute(queues_until_idle=True),
    ],
    ids=["codex-like, turn running", "pi-like"],
)
def test_a_waiting_now_message_is_pushed_as_an_interrupt(world: World, route: FakeRoute) -> None:
    world.sessions = [make_session("s1", phase="working")]
    insert_message(world.conn, make_message(1, urgency="now"))
    world.route = route

    tick(world.deps, State())

    assert [interrupt for _, _, interrupt in route.pushes] == [True]


def test_a_waiting_now_message_still_waits_out_a_permission_prompt(world: World) -> None:
    world.sessions = [make_session("s1", phase="permission")]
    stored = insert_message(world.conn, make_message(1, urgency="now"))

    tick(world.deps, State())

    assert get_message(world.conn, stored.id).state == "pending"
    assert world.route.pushes == []


def test_a_message_to_a_stopped_codex_agent_does_not_keep_the_drainer(world: World) -> None:
    stopped = Binding(
        "nanna", "codex", "live", "gone-thread", None, None, None, None, None, "bind", None, NOW
    )
    save_binding_unless(world.conn, stopped, never)
    insert_message(world.conn, make_message(1, target_kind="agent", target="nanna"))

    assert run(world.deps, OpenLock()) == 0

    assert world.route.pushes == []


STARTING = replace(ENKI, state="starting", pid=None, process_started_at=None, tmux_target="enki:%0")


def launched(world: World, number: int = 1) -> None:
    message = make_message(number, target_kind="agent", target="enki", route="launch")
    begin_start(world.conn, STARTING, message, NOW)


def checked(progress: str, **changes: object) -> StartCheck:
    def check(binding: Binding, sessions: Sequence[Session], now: datetime) -> Progress:
        if progress == "waiting" and expired(binding, now):
            return failure(binding, "not ready", now)
        return Progress(progress, "checked", replace(binding, **changes))  # type: ignore[arg-type]

    return check


def test_a_ready_start_goes_live_marks_its_prompt_sent_and_drains_the_queue(world: World) -> None:
    launched(world)
    insert_message(world.conn, make_message(2, target_kind="agent", target="enki"))
    deps = replace(
        world.deps, starts=checked("ready", state="live", pid=4242, process_started_at=STARTED)
    )

    tick(deps, State())

    first, second = (
        get_message(world.conn, "bh_000000000001"),
        get_message(world.conn, "bh_000000000002"),
    )
    assert (first.state, first.route, first.session_id) == ("sent", "launch", "s1")
    assert (second.state, pushed_bodies(world)) == ("sent", ["body 2"])
    assert get_binding(world.conn, "enki") == replace(
        STARTING, state="live", pid=4242, process_started_at=STARTED
    )


def test_a_codex_start_retries_readiness_after_the_wrapper_records_its_server(world: World) -> None:
    path = "/rt/codex-enki-abcdef01.sock"
    start = replace(STARTING, harness="codex", session_id=None, app_server_socket=path)
    message = make_message(1, target_kind="agent", target="enki", route="launch")
    begin_start(world.conn, start, message, NOW)
    world.sessions = [make_session("thread", harness="codex")]

    def ready(binding: Binding, sessions: Sequence[Session], now: datetime) -> Progress:
        record_launch_server(world.conn, path, 4242, STARTED)
        return Progress(
            "ready",
            "",
            replace(
                binding,
                state="live",
                session_id="thread",
                app_server_pid=4242,
                process_started_at=STARTED,
            ),
        )

    deps = replace(world.deps, starts=ready)
    state = State()
    tick(deps, state)
    pinned = replace(start, app_server_pid=4242, process_started_at=STARTED)
    assert get_binding(world.conn, "enki") == pinned
    assert get_message(world.conn, message.id).state == "pending"

    tick(deps, state)
    assert get_binding(world.conn, "enki") == replace(pinned, state="live", session_id="thread")
    assert get_message(world.conn, message.id).state == "sent"


def test_a_start_that_fails_after_its_pane_opened_leaves_its_prompt_outcome_unknown(
    world: World,
) -> None:
    launched(world)
    insert_message(world.conn, make_message(2, target_kind="agent", target="enki"))
    deps = replace(world.deps, starts=checked("failed", state="failed", detail="start failed: x"))

    tick(deps, State())

    first, second = (
        get_message(world.conn, "bh_000000000001"),
        get_message(world.conn, "bh_000000000002"),
    )
    assert (first.state, first.detail, second.state) == (
        "sent",
        "outcome unknown; start failed: x",
        "pending",
    )
    assert world.route.pushes == []


def test_a_waiting_codex_start_keeps_the_thread_it_found(world: World) -> None:
    launched(world)
    deps = replace(world.deps, starts=checked("waiting", session_id="thread-1"))

    tick(deps, State())

    binding = get_binding(world.conn, "enki")
    assert binding is not None
    assert (binding.state, binding.session_id) == ("starting", "thread-1")


def test_a_start_replaced_meanwhile_is_left_alone(world: World) -> None:
    launched(world)

    def rebound(binding: Binding, sessions: Sequence[Session], now: datetime) -> Progress:
        save_binding_unless(world.conn, ENKI, never)
        return Progress("failed", "x", replace(binding, state="failed", detail="start failed: x"))

    tick(replace(world.deps, starts=rebound), State())

    message = get_message(world.conn, "bh_000000000001")
    assert get_binding(world.conn, "enki") == ENKI
    assert (message.state, message.detail) == ("failed", ABANDONED_DETAIL)


def test_a_start_check_that_raises_is_reported_and_other_targets_still_drain(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    launched(world)
    insert_message(world.conn, make_message(2))

    def broken(binding: Binding, sessions: Sequence[Session], now: datetime) -> Progress:
        raise RuntimeError("pane went missing")

    tick(replace(world.deps, starts=broken), State())

    assert pushed_bodies(world) == ["body 2"]
    assert "drainer: agent enki: RuntimeError: pane went missing" in capsys.readouterr().err


def test_a_starting_binding_keeps_the_drainer_running(world: World) -> None:
    save_binding_unless(world.conn, STARTING, never)
    calls: list[int] = []

    def ready_later(binding: Binding, sessions: Sequence[Session], now: datetime) -> Progress:
        calls.append(1)
        if len(calls) < 3:
            return Progress("waiting", "w", binding)
        return Progress(
            "ready", "", replace(binding, state="live", pid=4242, process_started_at=STARTED)
        )

    assert run(replace(world.deps, starts=ready_later), OpenLock()) == 0
    assert len(calls) == 3


@pytest.mark.parametrize(("after", "state"), [(10, "starting"), (91, "failed")])
def test_a_start_check_that_keeps_raising_fails_the_start_at_its_deadline(
    world: World, after: int, state: str
) -> None:
    launched(world)

    def broken(binding: Binding, sessions: Sequence[Session], now: datetime) -> Progress:
        raise RuntimeError("tmux hung")

    world.advance(after)
    tick(replace(world.deps, starts=broken), State())

    binding = get_binding(world.conn, "enki")
    assert binding is not None
    assert binding.state == state


@pytest.mark.parametrize(("after", "state"), [(10, "starting"), (91, "failed")])
def test_a_start_fails_at_its_deadline_even_while_hls_is_unavailable(
    world: World, after: int, state: str
) -> None:
    launched(world)
    world.failures = 1
    world.advance(after)

    with pytest.raises(HlsUnavailable):
        tick(replace(world.deps, starts=checked("waiting")), State())

    binding = get_binding(world.conn, "enki")
    assert binding is not None
    assert binding.state == state


def test_a_start_prompt_is_confirmed_from_the_new_session_s_transcript(
    world: World, tmp_path: Path
) -> None:
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("")
    world.sessions = [make_session("s1", transcript_path=transcript)]
    world.reader = PlainTranscripts()
    launched(world)
    deps = replace(
        world.deps, starts=checked("ready", state="live", pid=4242, process_started_at=STARTED)
    )
    state = State()
    tick(deps, state)
    transcript.write_text("[bellhop bh_000000000001 from enki] body 1\n")

    tick(deps, state)

    message = get_message(world.conn, "bh_000000000001")
    assert (message.state, message.transcript_offset, message.transcript) == (
        "confirmed",
        0,
        transcript,
    )


def test_a_start_prompt_of_unknown_outcome_is_never_confirmed(world: World, tmp_path: Path) -> None:
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("[bellhop bh_000000000001 from enki] body 1\n")
    world.sessions = [make_session("s1", transcript_path=transcript)]
    world.reader = PlainTranscripts()
    launched(world)
    state = State()
    tick(
        replace(world.deps, starts=checked("failed", state="failed", detail="start failed: x")),
        state,
    )

    tick(world.deps, state)

    message = get_message(world.conn, "bh_000000000001")
    assert (message.state, message.detail) == ("sent", "outcome unknown; start failed: x")


def test_the_drainer_checks_a_start_on_the_server_it_was_recorded_on(
    world: World, fake_tmux: FakeTmux
) -> None:
    config = Config(Path("/c/config.toml"), tmux_socket="/srv/tmux/fleet")
    check = drainer_starts(world.conn, lambda s, b: world.route, dict(os.environ), lambda: config)

    check(replace(STARTING, tmux_target="-S /srv/tmux/fleet enki:%3"), [], NOW)

    assert fake_tmux.calls()[-1][:2] == ["-S", "/srv/tmux/fleet"]


def spawned_drainer(
    caller: dict[str, str], *, called_by: str | None = None
) -> tuple[list[str], dict[str, str]]:
    spawned: list[tuple[list[str], dict[str, str]]] = []

    def spawn(path: str, argv: list[str], env: dict[str, str], **options: Any) -> int:
        spawned.append((argv, env))
        return 1

    start_drainer(caller, spawn, called_by=called_by)
    ((argv, env),) = spawned
    return argv, env


@pytest.mark.parametrize(
    ("setting", "drainer_root", "launch_root"),
    [
        pytest.param("", "private", "", id="private-drainer"),
        pytest.param("", "", "", id="ordinary-default"),
        pytest.param("", "custom", "custom", id="custom-root"),
        pytest.param("named", "private", "", id="named-server"),
        pytest.param("absolute", "private", "custom", id="absolute-socket"),
    ],
)
def test_a_shared_drainer_requires_an_exact_server_before_finishing_a_wake(
    bell: Bell,
    fake_tmux: FakeTmux,
    short_tmp: Path,
    setting: str,
    drainer_root: str,
    launch_root: str,
) -> None:
    default = short_tmp / "ordinary"
    bell.monkeypatch.delenv("TMUX_TMPDIR", raising=False)
    bell.monkeypatch.setattr("bellhop.tmux.DEFAULT_TMPDIR", str(default))
    root = short_tmp / launch_root if launch_root else default
    address = root / f"tmux-{os.getuid()}" / (setting or "default")
    ambiguous = drainer_root != launch_root and setting != "absolute"
    if setting == "absolute":
        address = short_tmp / "chosen.sock"
        setting = str(address)
    address.parent.mkdir(parents=True, exist_ok=True)
    (fake_tmux.directory / "socket-path").write_text(str(address))
    fake_tmux.show("ready\n")
    config = config_path(os.environ)
    config.parent.mkdir(parents=True)
    agent = '[agents.builder]\nharness = "claude"\ncommand = ["/fixture/claude"]\n'
    config.write_text(f'tmux_socket = "{setting}"\n{agent}' if setting else agent)
    caller = dict(os.environ)
    if drainer_root:
        (short_tmp / drainer_root).mkdir(exist_ok=True)
        caller["TMUX_TMPDIR"] = str(short_tmp / drainer_root)
    argv, env = spawned_drainer(caller)
    if launch_root:
        bell.monkeypatch.setenv("TMUX_TMPDIR", str(root))
    code, payload = bell.run("send", "builder", "start", "--from", "tester", "--wake")
    message = payload_message(payload)
    assert (code, message["state"]) == (0, "pending")
    message_id = str(message["id"])
    db = state_dir(env) / "bellhop.sqlite"
    with closing(connect(db)) as conn:
        binding = get_binding(conn, "builder")
    assert binding is not None and binding.session_id is not None
    assert (binding.state, binding.tmux_target) == ("starting", f"-S {address} builder:%0")
    bell.sessions(
        bell.record(
            "claude",
            binding.session_id,
            "builder",
            tmux={"socket": str(address), "sessionName": "builder", "pane": "%0"},
        )
    )

    def check_starts(deps: Deps, lock: DrainLock, state: State | None = None) -> int:
        current = State()
        tick(deps, current)
        if ambiguous:
            assert get_binding(deps.conn, "builder") == binding
            assert get_message(deps.conn, message_id).state == "pending"
            assert fake_tmux.commands() == ["list-sessions", "new-session"]
            config.write_text(f'tmux_socket = "{address}"\n{agent}')
            tick(deps, current)
        return 0

    with pysock.socket(pysock.AF_UNIX) as server, bell.monkeypatch.context() as child:
        server.bind(str(address))
        child.setattr(os, "environ", env)
        child.setattr("bellhop.drain.run", check_starts)
        child.setattr("bellhop.drain.process_table", dict)
        child.chdir(bell.tmp)
        assert argv[4] == "_drain"
        assert drain_main(env, argv[5:]) == 0

    with closing(connect(db)) as conn:
        result = get_binding(conn, "builder")
        first = get_message(conn, message_id)
    assert result is not None
    assert (result.state, result.detail, first.state, first.detail) == (
        "live",
        None,
        "sent",
        "started with this prompt",
    )
    assert fake_tmux.commands() == ["list-sessions", "new-session", "capture-pane"]
    assert fake_tmux.calls()[-1] == ["-S", str(address), "capture-pane", "-p", "-J", "-t", "%0"]
    assert bell.pushes() == []


@pytest.mark.parametrize("custom_running", [False, True])
def test_a_different_root_stays_unverified_until_the_original_deadline(
    world: World,
    short_tmp: Path,
    fake_tmux: FakeTmux,
    monkeypatch: pytest.MonkeyPatch,
    custom_running: bool,
) -> None:
    monkeypatch.setattr("bellhop.tmux.DEFAULT_TMPDIR", str(short_tmp / "ordinary"))
    relative = Path(f"tmux-{os.getuid()}") / "default"
    ordinary = short_tmp / "ordinary" / relative
    custom = short_tmp / "custom" / relative
    ordinary.parent.mkdir(parents=True)
    custom.parent.mkdir(parents=True)
    (fake_tmux.directory / "socket-path").write_text(str(ordinary))
    fake_tmux.occupy("enki")
    binding = replace(STARTING, tmux_target=f"-S {ordinary} enki:%9")
    prompt = make_message(1, target_kind="agent", target="enki", route="launch")
    begin_start(world.conn, binding, prompt, NOW)
    queued = insert_message(world.conn, make_message(2, target_kind="agent", target="enki"))
    world.sessions = [
        make_session("s1", tmux_socket=str(ordinary), tmux_session="enki", tmux_pane="%9")
    ]
    env = {**os.environ, "TMUX_TMPDIR": str(short_tmp / "custom")}
    config = Config(short_tmp / "config.toml")
    check = drainer_starts(world.conn, world.deps.routes, env, lambda: config)
    deps = replace(world.deps, starts=check)
    state = State()

    with pysock.socket(pysock.AF_UNIX) as standard, pysock.socket(pysock.AF_UNIX) as other:
        standard.bind(str(ordinary))
        standard.listen()
        if custom_running:
            other.bind(str(custom))
            other.listen()
        progress = check(binding, world.sessions, NOW)
        assert progress.state == "waiting"
        assert "cannot verify" in progress.detail
        tick(deps, state)
        world.advance(STARTUP.total_seconds())
        tick(deps, state)
        assert get_binding(world.conn, "enki") == binding
        assert get_message(world.conn, prompt.id).state == "pending"
        world.advance(1)
        tick(deps, state)

    failed = get_binding(world.conn, "enki")
    assert failed is not None and failed.state == "failed"
    assert failed.detail == f"start failed: not ready after 90s ({progress.detail})"
    first = get_message(world.conn, prompt.id)
    assert (first.state, first.detail) == ("sent", f"outcome unknown; {failed.detail}")
    assert get_message(world.conn, queued.id).state == "pending"
    assert fake_tmux.calls() == []
    assert world.route.pushes == []


def sent_at(world: World, minutes_ago: int, transcript: Path) -> str:
    message = insert_message(world.conn, make_message(1, created_at=NOW))
    then = NOW - timedelta(minutes=minutes_ago)
    claim(world.conn, message.id, Push("s1", "fake", 0, transcript), then)
    record_outcome(world.conn, message.id, PushResult("accepted", "ok"), then)
    return message.id


@pytest.mark.parametrize(("phase", "state"), [("working", "confirmed"), ("idle", "sent")])
def test_a_message_sent_before_a_long_turn_is_confirmed_while_the_session_works(
    world: World, tmp_path: Path, phase: str, state: str
) -> None:
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("[bellhop bh_000000000001 from enki] body 1\n")
    world.sessions = [make_session("s1", transcript_path=transcript, phase=phase)]
    world.reader = PlainTranscripts()
    message_id = sent_at(world, 15, transcript)

    tick(world.deps, State())

    assert get_message(world.conn, message_id).state == state


def test_the_drainer_keeps_running_while_it_watches_a_working_session(
    world: World, tmp_path: Path
) -> None:
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("")
    world.sessions = [make_session("s1", transcript_path=transcript, phase="working")]
    world.reader = PlainTranscripts()
    sent_at(world, 15, transcript)
    state = State()
    tick(world.deps, state)

    assert work_left(world.deps, state) is True


def test_the_drainer_outlasts_the_confirm_window_while_the_session_keeps_working(
    world: World, tmp_path: Path
) -> None:
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("")
    world.sessions = [make_session("s1", transcript_path=transcript, phase="working")]
    world.reader = PlainTranscripts()
    message_id = sent_at(world, 0, transcript)
    world.advance(9 * 60 + 58.4)

    def slow_tick(seconds: float) -> None:
        world.sleep(seconds)
        world.advance(1.4)
        if world.clock[0] > NOW + timedelta(minutes=12):
            transcript.write_text("[bellhop bh_000000000001 from enki] body 1\n")

    assert run(replace(world.deps, sleep=slow_tick), OpenLock()) == 0
    assert get_message(world.conn, message_id).state == "confirmed"


def test_a_session_hls_cannot_place_does_not_hold_a_message_open(
    world: World, tmp_path: Path
) -> None:
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("")
    world.sessions = [make_session("s1", transcript_path=transcript, phase="unknown")]
    world.reader = PlainTranscripts()
    message_id = sent_at(world, 15, transcript)
    transcript.write_text("[bellhop bh_000000000001 from enki] body 1\n")

    tick(world.deps, State())

    assert get_message(world.conn, message_id).state == "sent"


def test_the_drainer_reports_the_hooklinesinker_selected_from_current_config(
    tmp_path: Path, fake_hls: FakeHls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BELLHOP_HOOKLINESINKER")
    config = config_path(os.environ)
    config.parent.mkdir(parents=True)
    config.write_text(f"hooklinesinker_path = {json.dumps(str(fake_hls.path))}\n")
    path = tmp_path / "drain.status.json"
    status = StatusFile(path, DrainStatus(4242, "2026-11-14T09:00:00+00:00", None))
    listed = reporting_sessions(os.environ, watched_config(os.environ), status)
    fake_hls.fail(3, "ledger locked")
    with pytest.raises(HlsUnavailable):
        listed()
    failing = json.loads(path.read_text())
    helper = tmp_path / "replacement-hooklinesinker"
    helper.symlink_to(fake_hls.path)
    config.write_text(f"hooklinesinker_path = {json.dumps(str(helper))}\n")
    fake_hls.fail(0, "")
    fake_hls.respond([FakeHls.record("claude", "s1")])

    assert [session.session_id for session in listed()] == ["s1"]

    assert failing["hooklinesinker"] == str(fake_hls.path)
    assert (failing["hls_ok"], failing["last_error"]) == (
        False,
        "hooklinesinker sessions --json exited 3: ledger locked",
    )
    healthy = json.loads(path.read_text())
    assert (healthy["hooklinesinker"], healthy["hls_ok"], healthy["last_error"]) == (
        str(helper),
        True,
        None,
    )


def test_a_status_file_that_cannot_be_written_does_not_stop_the_drainer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "missing" / "drain.status.json"

    write_status(path, DrainStatus(4242, "2026-11-14T09:00:00+00:00", None))

    assert capsys.readouterr().err.startswith(f"bellhop: drainer: cannot write {path}: ")


def test_the_drainer_logs_to_a_fresh_file_in_place_of_a_planted_link(
    process_env: dict[str, str], tmp_path: Path
) -> None:
    require_detached_signal()
    target = tmp_path / "zshrc"
    target.write_text("mine\n")
    log = tmp_path / "state" / "bellhop" / "drain.log"
    log.symlink_to(target)
    pid = start_drainer({**process_env, "FAKE_HLS_EXIT": "3"})
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (log.exists() and "exited 3" in log.read_text()):
            time.sleep(0.1)
        logged = log.exists() and "exited 3" in log.read_text()
    finally:
        stop(pid)

    assert (logged, target.read_text(), log.is_symlink()) == (True, "mine\n", False)


@dataclass
class HookedRoute(FakeRoute):
    before_claim: Callable[[], object] = lambda: None
    during_push: Callable[[], object] = lambda: None

    def reachable(self, session: Session) -> bool:
        self.before_claim()
        return super().reachable(session)

    def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
        self.during_push()
        return super().push(session, text, interrupt=interrupt)


def two_waiting(world: World) -> None:
    world.sessions = [make_session("s1", harness="codex")]
    insert_message(world.conn, make_message(1))
    insert_message(world.conn, make_message(2))


FIRST = "bh_000000000001"


def test_a_message_settled_before_the_claim_is_not_pushed_and_does_not_pace(world: World) -> None:
    two_waiting(world)
    world.route = HookedRoute(before_claim=lambda: settle_pending(world.conn, [FIRST], NOW))
    state = State()

    tick(world.deps, state)
    assert world.route.pushes == []
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 2"]
    assert get_message(world.conn, FIRST).state == "read"


def test_a_message_settled_during_its_push_is_delivered_and_paces(world: World) -> None:
    two_waiting(world)
    during: list[str] = []

    def settle() -> None:
        during.extend(m.state for m in settle_pending(world.conn, [FIRST], NOW))

    world.route = HookedRoute(during_push=settle)
    state = State()

    tick(world.deps, state)
    tick(world.deps, state)

    assert during == ["sending"]
    assert pushed_bodies(world) == ["body 1"]
    assert get_message(world.conn, FIRST).state == "sent"


def test_a_claim_lost_to_another_sender_still_paces(world: World) -> None:
    two_waiting(world)
    world.route = HookedRoute(
        before_claim=lambda: claim(world.conn, FIRST, Push("s1", "fake"), NOW)
    )
    state = State()

    tick(world.deps, state)
    tick(world.deps, state)

    assert world.route.pushes == []


def test_a_push_answered_busy_still_paces(world: World) -> None:
    two_waiting(world)
    world.route = FakeRoute(outcomes=["busy", "accepted"])
    state = State()

    tick(world.deps, state)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 1"]
    assert get_message(world.conn, FIRST).state == "pending"


def test_a_message_settled_during_a_busy_push_can_be_settled_again(world: World) -> None:
    insert_message(world.conn, make_message(1))
    world.route = HookedRoute(
        outcomes=["busy"], during_push=lambda: settle_pending(world.conn, [FIRST], NOW)
    )
    state = State()

    tick(world.deps, state)
    assert get_message(world.conn, FIRST).state == "pending"
    settle_pending(world.conn, [FIRST], NOW)
    world.advance(3)
    tick(world.deps, state)

    assert get_message(world.conn, FIRST).state == "read"
    assert pushed_bodies(world) == ["body 1"]


def test_settled_messages_do_not_keep_the_drainer_running(world: World) -> None:
    two_waiting(world)
    settle_pending(world.conn, [FIRST, "bh_000000000002"], NOW)

    assert run(world.deps, OpenLock()) == 0

    assert (world.sleeps, world.route.pushes) == ([], [])


def test_a_start_still_goes_live_after_its_queue_is_settled(world: World) -> None:
    launched(world)
    insert_message(world.conn, make_message(2, target_kind="agent", target="enki"))
    settle_pending(world.conn, [FIRST, "bh_000000000002"], NOW)
    deps = replace(
        world.deps, starts=checked("ready", state="live", pid=4242, process_started_at=STARTED)
    )

    tick(deps, State())

    assert get_message(world.conn, FIRST).state == "sent"
    assert get_message(world.conn, "bh_000000000002").state == "read"
    assert world.route.pushes == []


def numbered(number: int) -> str:
    return f"bh_{number:012x}"


def state_of(world: World, number: int) -> str:
    return get_message(world.conn, numbered(number)).state


def turn(world: World, phase: Phase, *, at: int = 0, harness: Harness | None = None) -> None:
    current = world.sessions[0]
    world.sessions = [
        replace(
            current,
            phase=phase,
            observed_at=NOW + timedelta(seconds=at),
            harness=harness or current.harness,
        )
    ]


@pytest.mark.parametrize("harness", ["claude", "pi"])
def test_a_text_settled_while_its_session_is_mid_turn_never_arrives(
    world: World, harness: Harness
) -> None:
    turn(world, "working", harness=harness)
    insert_message(world.conn, make_message(1))
    state = State()

    tick(world.deps, state)
    assert (world.route.pushes, state_of(world, 1)) == ([], "pending")
    settle_pending(world.conn, [numbered(1)], NOW)
    turn(world, "idle", at=60)
    tick(world.deps, state)

    assert (world.route.pushes, state_of(world, 1)) == ([], "read")


def test_an_idle_claude_gets_every_waiting_text_in_one_tick_in_send_order(world: World) -> None:
    for agent in ("enki", "nanna"):
        save_binding_unless(world.conn, replace(ENKI, agent=agent), never)
    turn(world, "working")
    addresses = ["s1", "enki", "nanna", "s1", "enki", "nanna"]
    for number, target in enumerate(addresses, start=1):
        kind: TargetKind = "session" if target == "s1" else "agent"
        insert_message(world.conn, make_message(number, target_kind=kind, target=target))
    state = State()

    tick(world.deps, state)
    assert world.route.pushes == []
    turn(world, "idle", at=60)
    tick(world.deps, state)

    assert pushed_bodies(world) == [f"body {number}" for number in range(1, 7)]


def test_a_pi_gets_one_text_per_idle_moment_and_the_rest_can_be_settled(world: World) -> None:
    turn(world, "working", harness="pi")
    for number in (1, 2, 3):
        insert_message(world.conn, make_message(number))
    state = State()

    tick(world.deps, state)
    assert world.route.pushes == []
    turn(world, "idle", at=60)
    tick(world.deps, state)
    tick(world.deps, state)
    turn(world, "working", at=61)
    tick(world.deps, state)
    settle_pending(world.conn, [numbered(2), numbered(3)], NOW)
    turn(world, "idle", at=120)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 1"]


def test_a_pi_gets_its_waiting_texts_in_order_one_each_time_it_goes_idle(world: World) -> None:
    turn(world, "idle", harness="pi")
    for number in (1, 2):
        insert_message(world.conn, make_message(number))
    state = State()

    tick(world.deps, state)
    turn(world, "working", at=1)
    world.advance(60)
    tick(world.deps, state)
    assert pushed_bodies(world) == ["body 1"]
    turn(world, "idle", at=61)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 1", "body 2"]


@pytest.mark.parametrize("phase", ["working", "permission", "compacting", "unknown"])
@pytest.mark.parametrize(("harness", "minutes"), [("claude", 30), ("pi", 60)])
def test_a_text_is_handed_over_at_the_limit_whatever_the_phase_says(
    world: World, harness: Harness, minutes: int, phase: Phase
) -> None:
    turn(world, phase, harness=harness)
    insert_message(world.conn, make_message(1, created_at=NOW))
    state = State()

    world.advance(minutes * 60 - 1)
    tick(world.deps, state)
    assert world.route.pushes == []
    world.advance(1)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 1"]


@pytest.mark.parametrize(("harness", "handed"), [("claude", [1, 2]), ("pi", [1])])
def test_past_the_limit_claude_takes_the_whole_queue_and_pi_only_the_old_texts(
    world: World, harness: Harness, handed: list[int]
) -> None:
    turn(world, "working", harness=harness)
    insert_message(world.conn, make_message(1, created_at=NOW))
    insert_message(world.conn, make_message(2, created_at=NOW + timedelta(minutes=29)))
    state = State()

    world.advance(60 * 60 if harness == "pi" else 30 * 60)
    tick(world.deps, state)
    world.advance(3)
    tick(world.deps, state)

    assert pushed_bodies(world) == [f"body {number}" for number in handed]


def test_a_claude_that_only_waits_for_background_agents_gets_its_texts(world: World) -> None:
    world.sessions = [make_session("s1", phase="working", background_tasks=1)]
    insert_message(world.conn, make_message(1))

    tick(world.deps, State())

    assert pushed_bodies(world) == ["body 1"]


def test_a_now_text_reaches_a_busy_claude_while_idle_texts_wait(world: World) -> None:
    turn(world, "working")
    insert_message(world.conn, make_message(1))
    insert_message(world.conn, make_message(2, urgency="now"))
    state = State()

    tick(world.deps, state)
    world.advance(3)
    tick(world.deps, state)

    assert [(text.split("] ", 1)[1], interrupt) for _, text, interrupt in world.route.pushes] == [
        ("body 2", True)
    ]
    assert state_of(world, 1) == "pending"


def test_a_stuck_now_text_does_not_keep_an_idle_one_past_the_limit(world: World) -> None:
    turn(world, "permission")
    insert_message(world.conn, make_message(1, urgency="now"))
    insert_message(world.conn, make_message(2, created_at=NOW))
    state = State()

    tick(world.deps, state)
    assert world.route.pushes == []
    world.advance(30 * 60)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 2"]
    assert state_of(world, 1) == "pending"


def test_a_busy_answer_stops_the_group_and_the_rest_follow_in_order(world: World) -> None:
    for number in (1, 2, 3):
        insert_message(world.conn, make_message(number))
    world.route = FakeRoute(outcomes=["accepted", "busy"])
    state = State()

    tick(world.deps, state)
    assert [state_of(world, n) for n in (1, 2, 3)] == ["sent", "pending", "pending"]
    turn(world, "working", at=1)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 1", "body 2", "body 2", "body 3"]


def test_a_group_whose_first_push_is_busy_is_not_released(world: World) -> None:
    for number in (1, 2):
        insert_message(world.conn, make_message(number))
    world.route = FakeRoute(outcomes=["busy"])
    state = State()

    tick(world.deps, state)
    turn(world, "working", at=1)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 1"]


def test_texts_waiting_for_an_ended_session_fail_and_an_agents_wait_for_its_next(
    world: World,
) -> None:
    save_binding_unless(world.conn, ENKI, never)
    turn(world, "working")
    insert_message(world.conn, make_message(1))
    insert_message(world.conn, make_message(2, target_kind="agent", target="enki"))
    state = State()
    tick(world.deps, state)

    world.sessions, world.table = [], {}
    for _ in range(3):
        tick(world.deps, state)

    gone = get_message(world.conn, numbered(1))
    assert (gone.state, gone.detail, state_of(world, 2)) == ("failed", "session gone", "pending")
    assert world.route.pushes == []

    world.sessions = [make_session("s2")]
    world.table = {4242: Proc(4242, 1, STARTED)}
    save_binding_unless(world.conn, replace(ENKI, session_id="s2"), lambda existing: False)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 2"]


@pytest.mark.parametrize("harness", ["codex", "antigravity"])
def test_a_working_codex_or_antigravity_session_is_not_held(world: World, harness: Harness) -> None:
    turn(world, "working", harness=harness)
    insert_message(world.conn, make_message(1, harness=harness))

    tick(world.deps, State())

    assert pushed_bodies(world) == ["body 1"]


def test_waiting_codex_messages_enter_once_when_the_thread_keeps_failing(
    world: World, short_tmp: Path, tmp_path: Path
) -> None:
    transcript = tmp_path / "rollout.jsonl"
    transcript.touch()
    turn(world, "working", harness="codex")
    world.sessions[0] = replace(world.sessions[0], transcript_path=transcript)
    for number in (1, 2):
        insert_message(world.conn, make_message(number, harness="codex", sender="sender"))

    def probe_clock() -> float:
        return world.clock[0].timestamp()

    path = short_tmp / "app.sock"
    route = CodexRoute(path, Probes(clock=probe_clock))
    reader = CodexTranscripts(None)
    deps = replace(
        world.deps, routes=lambda session, binding: route, readers=lambda session, binding: reader
    )
    state = State()
    with app_server(path, loaded=["s1"], running_turn="turn-0") as server:
        tick(deps, state)
        assert [state_of(world, n) for n in (1, 2)] == ["pending", "pending"]
        server.raw_status = {"type": "systemError"}

        for number in (1, 2):
            world.advance(4)
            tick(deps, state)
            assert state_of(world, number) == "sent"
            starts = [params for method, params in server.calls if method == "turn/start"]
            assert len(starts) == number
            text = f"[bellhop {numbered(number)} from sender] body {number}"
            assert starts[-1]["input"] == [{"type": "text", "text": text, "text_elements": []}]
            record = {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
            with transcript.open("a") as out:
                out.write(json.dumps(record) + "\n")

        world.advance(4)
        tick(deps, state)
        assert [state_of(world, n) for n in (1, 2)] == ["confirmed", "confirmed"]
        assert server.methods().count("turn/start") == 2


def test_a_text_settled_as_it_is_handed_over_does_not_pace_the_session(world: World) -> None:
    insert_message(world.conn, make_message(1))
    world.route = HookedRoute(before_claim=lambda: settle_pending(world.conn, [FIRST], NOW))
    state = State()

    tick(world.deps, state)
    insert_message(world.conn, make_message(2))
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 2"]


def test_a_text_settled_as_its_group_is_handed_over_does_not_release_the_group(
    world: World,
) -> None:
    for number in (1, 2):
        insert_message(world.conn, make_message(number))
    world.route = HookedRoute(
        outcomes=["busy"], before_claim=lambda: settle_pending(world.conn, [FIRST], NOW)
    )
    state = State()

    tick(world.deps, state)
    turn(world, "working", at=1)
    tick(world.deps, state)

    assert pushed_bodies(world) == ["body 2"]
    assert (state_of(world, 1), state_of(world, 2)) == ("read", "pending")


NEXT = Successor(
    "/main-2/bellhop bbb",
    ("/main-2/bin/python", "-I", "-m", "bellhop", "_drain"),
    "/opt/bin/bellhop",
)


class HandedOver(BaseException):
    pass


@dataclass
class Install:
    world: World
    done: bool = False
    seen: list[tuple[datetime, list[str]]] = field(default_factory=list)

    def install(self) -> None:
        self.done = True

    def successor(self, now: datetime) -> Successor | None:
        return NEXT if self.done else None

    def hand_over(self, successor: Successor) -> None:
        rows = self.world.conn.execute("SELECT state FROM messages ORDER BY seq").fetchall()
        self.seen.append((self.world.clock[0], [row["state"] for row in rows]))
        raise HandedOver

    def deps(self) -> Deps:
        return replace(self.world.deps, successor=self.successor, hand_over=self.hand_over)


def test_a_build_installed_during_a_push_takes_over_after_it_and_its_pace(world: World) -> None:
    install = Install(world)
    world.route = HookedRoute(during_push=install.install)
    two_waiting(world)
    lock = OpenLock()

    with pytest.raises(HandedOver):
        run(install.deps(), lock)

    assert install.seen == [(NOW + PACE, ["sent", "pending"])]
    assert lock.held is True
    install.done = False
    assert run(install.deps(), lock, taking_over(world.clock[0])) == 0
    assert pushed_bodies(world) == ["body 1", "body 2"]


def test_a_start_begun_before_a_handover_is_completed_after_it(world: World) -> None:
    install = Install(world)
    launched(world)

    def installing(binding: Binding, sessions: Sequence[Session], now: datetime) -> Progress:
        install.install()
        return Progress("waiting", "checked", binding)

    with pytest.raises(HandedOver):
        run(replace(install.deps(), starts=installing), OpenLock())

    assert get_binding(world.conn, "enki") == STARTING
    ready = checked("ready", state="live", pid=4242, process_started_at=STARTED)
    deps = replace(world.deps, starts=ready)
    assert run(deps, OpenLock(), taking_over(world.clock[0])) == 0
    started = get_binding(world.conn, "enki")
    assert (started is not None and started.state, get_message(world.conn, FIRST).state) == (
        "live",
        "sent",
    )


def test_a_drainer_without_work_exits_and_hands_over_to_nobody(world: World) -> None:
    install = Install(world, done=True)

    assert run(install.deps(), OpenLock()) == 0

    assert install.seen == []


def test_a_handover_that_does_not_happen_leaves_the_drainer_delivering(world: World) -> None:
    tried: list[Successor] = []
    two_waiting(world)

    def successor(now: datetime) -> Successor | None:
        return NEXT if not tried else None

    assert run(replace(world.deps, successor=successor, hand_over=tried.append), OpenLock()) == 0

    assert (tried, pushed_bodies(world)) == ([NEXT], ["body 1", "body 2"])


class FullDisk:
    def write(self, text: str) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    def flush(self) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.parametrize("step", ["look", "handover"])
def test_a_look_or_handover_that_fails_on_a_full_disk_leaves_the_drainer_delivering(
    world: World, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    traced: list[object] = []
    two_waiting(world)

    def full(*given: object) -> None:
        print("cannot write", file=sys.stderr, flush=True)

    def trace(event: str, /, **fields: object) -> None:
        traced.append((event, fields.get("error")))

    failing = {"successor": full} if step == "look" else {"hand_over": full}
    deps = replace(world.deps, successor=lambda now: NEXT, trace=trace)
    monkeypatch.setattr(sys, "stderr", FullDisk())

    assert run(replace(deps, **failing), OpenLock()) == 0  # type: ignore[arg-type]

    assert pushed_bodies(world) == ["body 1", "body 2"]
    assert traced == [("error", "handover: OSError: [Errno 28] No space left on device")]


def test_a_clock_set_back_does_not_stretch_the_wait_before_a_handover(world: World) -> None:
    install = Install(world)

    def install_and_set_the_clock_back() -> None:
        install.install()
        world.advance(-3600)

    world.route = HookedRoute(during_push=install_and_set_the_clock_back)
    two_waiting(world)

    with pytest.raises(HandedOver):
        run(install.deps(), OpenLock())

    assert max(world.sleeps) == PACE.total_seconds()


@pytest.mark.parametrize(("handed_over", "state"), [(True, "confirmed"), (False, "sent")])
def test_a_drainer_that_takes_over_watches_older_messages_to_a_working_session(
    world: World, tmp_path: Path, handed_over: bool, state: str
) -> None:
    transcript = tmp_path / "s1.jsonl"
    transcript.write_text("[bellhop bh_000000000001 from enki] body 1\n")
    world.sessions = [make_session("s1", transcript_path=transcript, phase="working")]
    world.reader = PlainTranscripts()
    message_id = sent_at(world, 15, transcript)

    assert run(world.deps, OpenLock(), taking_over(NOW) if handed_over else None) == 0

    assert get_message(world.conn, message_id).state == state


def is_free(path: Path, inherited: int | None = None) -> bool:
    lock = DrainLock(path, inherited)
    try:
        return lock.try_acquire()
    finally:
        lock.close()


@pytest.fixture
def handing(tmp_path: Path) -> Iterator[tuple[DrainLock, StatusFile]]:
    lock = DrainLock(tmp_path / "drain.lock")
    assert lock.try_acquire()
    status = DrainStatus(4242, "2026-11-14T09:00:00+00:00", None, build="/main-1/bellhop aaa")
    yield lock, StatusFile(tmp_path / "drain.status.json", status)
    lock.close()


def test_the_next_build_gets_the_held_lock_and_the_environment(
    handing: tuple[DrainLock, StatusFile], tmp_path: Path
) -> None:
    lock, status = handing
    ran: list[tuple[str, list[str], dict[str, str], bool]] = []

    def execute(path: str, argv: list[str], env: Any) -> None:
        ran.append((path, argv, env, os.get_inheritable(lock.handle.fileno())))

    env = {"PATH": "/p", "PYTHONPATH": "/worktree/src", "TMUX_TMPDIR": "/private-root"}
    replacing(lock, env, status, quiet, execute)(NEXT)

    descriptor = str(lock.handle.fileno())
    options = ["--from", "/opt/bin/bellhop", "--lock", descriptor, "--expect", NEXT.build]
    assert ran == [
        (NEXT.argv[0], [*NEXT.argv, *options], {"PATH": "/p", "TMUX_TMPDIR": "/private-root"}, True)
    ]
    assert is_free(tmp_path / "drain.lock") is False


def test_a_build_from_before_handovers_gets_only_the_command_it_knows(
    handing: tuple[DrainLock, StatusFile],
) -> None:
    lock, status = handing
    ran: list[tuple[list[str], bool]] = []

    def execute(path: str, argv: list[str], env: Any) -> None:
        ran.append((argv, os.get_inheritable(lock.handle.fileno())))

    older = Successor("before", ("/opt/bin/bellhop", "_drain"), takes_lock=False)
    replacing(lock, {}, status, quiet, execute)(older)

    assert ran == [(["/opt/bin/bellhop", "_drain"], False)]


def test_a_handover_the_system_refuses_keeps_the_lock_and_is_reported(
    handing: tuple[DrainLock, StatusFile], tmp_path: Path
) -> None:
    lock, status = handing
    missing = str(tmp_path / "gone" / "python")

    replacing(lock, {}, status, quiet)(replace(NEXT, argv=(missing,)))

    reported = json.loads((tmp_path / "drain.status.json").read_text())
    assert reported["handover_error"] == f"{missing} does not start: No such file or directory"
    assert os.get_inheritable(lock.handle.fileno()) is False
    assert is_free(tmp_path / "drain.lock") is False


def test_a_handover_that_fails_in_any_way_keeps_the_lock_from_children(
    handing: tuple[DrainLock, StatusFile], tmp_path: Path
) -> None:
    lock, status = handing

    def execute(path: str, argv: list[str], env: Any) -> None:
        raise RuntimeError("not expected")

    with pytest.raises(RuntimeError, match="not expected"):
        replacing(lock, {}, status, quiet, execute)(NEXT)

    assert os.get_inheritable(lock.handle.fileno()) is False
    assert is_free(tmp_path / "drain.lock") is False


def test_an_inherited_lock_stays_held_and_is_kept_from_children(tmp_path: Path) -> None:
    path = tmp_path / "drain.lock"
    held = DrainLock(path)
    assert held.try_acquire()

    passed_on = os.dup(held.handle.fileno())
    os.set_inheritable(passed_on, True)
    held.close()

    taken = DrainLock(path, passed_on)
    try:
        assert is_free(path) is False
        assert (taken.handle.fileno(), taken.try_acquire()) == (passed_on, True)
        assert os.get_inheritable(passed_on) is False
    finally:
        taken.close()


def test_a_descriptor_that_is_not_the_lock_is_not_used(tmp_path: Path) -> None:
    path = tmp_path / "drain.lock"
    held = DrainLock(path)
    assert held.try_acquire()
    try:
        with (tmp_path / "other").open("w") as other:
            assert is_free(path, other.fileno()) is False
        assert is_free(path, 9_999) is False
    finally:
        held.close()


def test_the_drainer_is_told_the_path_the_command_was_called_by(
    process_env: dict[str, str], tmp_path: Path
) -> None:
    script = tmp_path / "bin" / "bellhop"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    through, _ = spawned_drainer(process_env, called_by=str(script))
    direct, _ = spawned_drainer(process_env, called_by=str(tmp_path / "pytest"))

    assert (through[4:], direct[4:]) == (["_drain", "--from", str(script)], ["_drain"])


def test_a_status_from_a_newer_build_is_read_without_the_fields_it_added(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path)}
    path = status_path(env)
    path.parent.mkdir()
    status = {"pid": 7, "started_at": "t", "hooklinesinker": None, "added_later": 1}
    path.write_text(json.dumps(status))

    assert read_status(env) == DrainStatus(7, "t", None)


def test_a_refused_drainer_leaves_after_one_pass_and_next_delivers_in_order(
    world: World, tmp_path: Path
) -> None:
    world.sessions = [make_session("s1", harness="claude", pid=4242)]
    insert_message(world.conn, make_message(1, target="s1", body="first"))
    insert_message(world.conn, make_message(2, target="s1", body="second"))

    refusals: list[str] = []
    traced: list[tuple[str, dict[str, object]]] = []
    recorded_status: list[Sequence[str]] = []

    def emit(event: str, /, **fields: object) -> None:
        traced.append((event, fields))

    class RefusingRoute(FakeRoute):
        def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
            refusals.append("claude-socket: /tmp/4242.sock: Operation not permitted")
            return PushResult("busy", "claude's messaging socket: Operation not permitted")

    lock_file = tmp_path / "drain.lock"
    lock1 = DrainLock(lock_file)
    assert lock1.try_acquire()
    deps1 = replace(
        world.deps,
        routes=lambda s, b: RefusingRoute(),
        trace=emit,
        refused=refusals,
        on_refused=lambda reasons: recorded_status.append(list(reasons)),
    )
    code1 = run(deps1, lock1)

    assert code1 == 0
    assert world.sleeps == []
    assert recorded_status == [["claude-socket: /tmp/4242.sock: Operation not permitted"]]
    assert any(event == "refused" for event, _ in traced)
    assert [get_message(world.conn, f"bh_{n:012x}").state for n in (1, 2)] == [
        "pending",
        "pending",
    ]
    lock1.close()

    # Second drainer acquires the freed lock and delivers each message once, in order.
    lock2 = DrainLock(lock_file)
    assert lock2.try_acquire()
    code2 = run(world.deps, lock2)
    lock2.close()

    assert code2 == 0
    assert [get_message(world.conn, f"bh_{n:012x}").state for n in (1, 2)] == ["sent", "sent"]
    assert [body for _, body, _ in world.route.pushes] == [
        "[bellhop bh_000000000001 from enki] first",
        "[bellhop bh_000000000002 from enki] second",
    ]


def test_a_drainer_refused_by_one_route_delivers_through_another_before_leaving(
    world: World, tmp_path: Path
) -> None:
    world.sessions = [
        make_session("s1", harness="claude", pid=4242),
        make_session("s2", harness="pi", pid=4343),
    ]
    insert_message(world.conn, make_message(1, target="s1", body="blocked"))
    insert_message(world.conn, make_message(2, target="s2", body="allowed"))

    refusals: list[str] = []

    class RefusingRoute(FakeRoute):
        def reachable(self, session: Session) -> bool:
            refusals.append("claude-relay: Operation not permitted")
            return False

    lock = DrainLock(tmp_path / "drain.lock")
    assert lock.try_acquire()
    deps = replace(
        world.deps,
        routes=lambda s, b: RefusingRoute() if s.session_id == "s1" else world.route,
        refused=refusals,
    )
    code = run(deps, lock)
    lock.close()

    assert code == 0
    assert world.sleeps == []
    assert get_message(world.conn, "bh_000000000001").state == "pending"
    assert get_message(world.conn, "bh_000000000002").state == "sent"


def test_a_refused_drainer_leaves_instead_of_handing_over(world: World, tmp_path: Path) -> None:
    world.sessions = [make_session("s1", harness="claude", pid=4242)]
    insert_message(world.conn, make_message(1, target="s1", body="hi"))

    refusals: list[str] = []
    handed_over: list[Successor] = []
    calls = [0]

    class RefusingRoute(FakeRoute):
        def reachable(self, session: Session) -> bool:
            refusals.append("codex-app-server: Operation not permitted")
            return False

    def next_successor(now: datetime) -> Successor | None:
        calls[0] += 1
        return Successor("b2", ("/bin/true",)) if calls[0] > 1 else None

    lock = DrainLock(tmp_path / "drain.lock")
    assert lock.try_acquire()
    deps = replace(
        world.deps,
        routes=lambda s, b: RefusingRoute(),
        successor=next_successor,
        hand_over=handed_over.append,
        refused=refusals,
    )
    code = run(deps, lock)
    lock.close()

    assert code == 0
    assert handed_over == []
    assert world.sleeps == []


def test_a_refused_drainer_started_again_makes_no_loop(world: World, tmp_path: Path) -> None:
    world.sessions = [make_session("s1", harness="claude", pid=4242)]
    insert_message(world.conn, make_message(1, target="s1", body="hi"))

    refusals: list[str] = []

    class RefusingRoute(FakeRoute):
        def reachable(self, session: Session) -> bool:
            refusals.append("claude-relay: Operation not permitted")
            return False

    lock_file = tmp_path / "drain.lock"
    for _ in range(3):
        refusals.clear()
        lock = DrainLock(lock_file)
        assert lock.try_acquire()
        deps = replace(world.deps, routes=lambda s, b: RefusingRoute(), refused=refusals)
        assert run(deps, lock) == 0
        lock.close()
    assert world.sleeps == []


def test_a_start_refused_tmux_stays_starting_and_next_drainer_completes_it(
    world: World, tmp_path: Path, fake_tmux: FakeTmux
) -> None:
    binding = Binding(
        "enki",
        "claude",
        "starting",
        "s1",
        None,
        None,
        None,
        None,
        "-L bellhop-test enki:%0",
        "launch",
        None,
        NOW - timedelta(seconds=120),
    )
    begin_start(world.conn, binding, make_message(1, target_kind="agent", target="enki"), NOW)
    world.sessions = [make_session("s1", harness="claude", pid=4242)]
    fake_tmux.show("Claude Code\n")
    fake_tmux.refuse_connection()

    refusals: list[str] = []
    checker1 = start_checker(
        world.conn,
        lambda s, b: world.route,
        lambda socket: Tmux(socket, fake_tmux.executable),
        on_refusal=refusals.append,
    )
    lock_file = tmp_path / "drain.lock"
    lock1 = DrainLock(lock_file)
    assert lock1.try_acquire()
    deps1 = replace(world.deps, starts=checker1, refused=refusals)
    assert run(deps1, lock1) == 0
    lock1.close()

    still_starting = get_binding(world.conn, "enki")
    assert still_starting is not None
    assert still_starting.state == "starting"
    assert len(refusals) == 1

    # Remove tmux refusal: next drainer completes the start.
    (fake_tmux.directory / "refused").unlink()
    checker2 = start_checker(
        world.conn,
        lambda s, b: world.route,
        lambda socket: Tmux(socket, fake_tmux.executable),
    )
    lock2 = DrainLock(lock_file)
    assert lock2.try_acquire()
    deps2 = replace(world.deps, starts=checker2)
    assert run(deps2, lock2) == 0
    lock2.close()

    live = get_binding(world.conn, "enki")
    assert live is not None
    assert live.state == "live"


def test_sandbox_exec_refused_drainer_leaves_and_next_delivers(
    process_env: dict[str, str], short_tmp: Path, tmp_path: Path
) -> None:
    if sys.platform != "darwin":
        pytest.skip("sandbox-exec is macOS-only")
    profile = tmp_path / "deny-unix.sb"
    profile.write_text("(version 1)\n(allow default)\n(deny network-outbound (remote unix))\n")
    sandboxed = ["sandbox-exec", "-f", str(profile)]
    probe = subprocess.run([*sandboxed, "/usr/bin/true"], capture_output=True, check=False)
    if probe.returncode != 0:
        pytest.skip("cannot nest sandbox-exec inside this sandbox")

    record = FakeHls.record(
        "pi", "s1", process={"pid": os.getpid(), "startedAt": "2026-11-13T09:00:00Z"}
    )
    Path(process_env["FAKE_HLS_OUTPUT"]).write_text(
        json.dumps({"protocol": 1, "sessions": [record], "problems": []})
    )
    env = {name: value for name, value in process_env.items() if name != "BELLHOP_FAKE_ROUTES"}
    env["BELLHOP_RUNTIME_DIR"] = str(short_tmp)
    store = Path(env["XDG_STATE_HOME"]) / "bellhop" / "bellhop.sqlite"
    delivered: list[bytes] = []

    def serve(server: pysock.socket) -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(4096)
                if data.startswith(b"ping"):
                    conn.sendall(b'ok pong {"wire":2,"session":"s1"}\n')
                else:
                    delivered.append(data)
                    conn.sendall(b"ok delivered\n")

    drain = [sys.executable, "-I", "-m", "bellhop", "_drain"]
    with pysock.socket(pysock.AF_UNIX) as server:
        server.bind(str(short_tmp / f"pi-{os.getpid()}.sock"))
        server.listen(8)
        threading.Thread(target=serve, args=(server,), daemon=True).start()

        refused = subprocess.run(
            [*sandboxed, *drain], env=env, capture_output=True, text=True, timeout=20, check=False
        )
        status = read_status(env)
        assert (refused.returncode, delivered) == (0, [])
        assert status is not None
        assert "Operation not permitted" in (status.refused or "")
        assert is_free(store.parent / "drain.lock")

        second = subprocess.Popen(drain, env=env, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 15
            while not delivered and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(2)
        finally:
            second.terminate()
            second.wait(5)
    assert len(delivered) == 1
    assert b"body 1" in delivered[0]


def test_a_refused_drainer_with_a_held_idle_message_leaves_after_one_pass(
    world: World, tmp_path: Path
) -> None:
    world.sessions = [make_session("s1", harness="pi", pid=4242, phase="working")]
    insert_message(world.conn, make_message(1, target="s1", urgency="idle", body="held"))

    refusals: list[str] = []

    class RefusingRoute(FakeRoute):
        def reachable(self, session: Session) -> bool:
            refusals.append("pi-extension: Operation not permitted")
            return False

    lock = DrainLock(tmp_path / "drain.lock")
    assert lock.try_acquire()
    deps = replace(world.deps, routes=lambda s, b: RefusingRoute(), refused=refusals)
    code = run(deps, lock)
    lock.close()

    assert code == 0
    assert world.sleeps == []
    assert get_message(world.conn, "bh_000000000001").state == "pending"


def test_can_connect_unix_detects_refusal_and_ignores_unwritable_runtime_dir(
    short_tmp: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert can_connect_unix(tmp_path / "missing") is None

    monkeypatch.setattr("socket.socket.connect", lambda self, address: None)
    assert can_connect_unix(short_tmp) is None

    def deny(self: Any, address: Any) -> None:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr("socket.socket.connect", deny)
    found = can_connect_unix(short_tmp)
    assert found is not None
    assert "Operation not permitted" in found


def test_drainer_starts_wires_on_refusal_from_tmux(
    world: World, tmp_path: Path, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_tmux.refuse_connection()
    monkeypatch.setenv("PATH", f"{fake_tmux.directory / 'bin'}{os.pathsep}{os.environ['PATH']}")
    binding = Binding(
        "enki",
        "claude",
        "starting",
        "s1",
        None,
        None,
        None,
        None,
        "-L bellhop-test enki:%0",
        "launch",
        None,
        NOW,
    )
    refused: list[str] = []
    checker = drainer_starts(
        world.conn,
        lambda s, b: world.route,
        os.environ,
        lambda: Config(Path("/c"), tmux_socket="bellhop-test"),
        on_refusal=refused.append,
    )

    progress = checker(binding, [], NOW)

    assert progress.state == "waiting"
    assert len(refused) == 1
    assert "Operation not permitted" in refused[0]


def _claude_socket_setup(
    process_env: dict[str, str],
    short_tmp: Path,
    tmp_path: Path,
    sid: str,
    *,
    phase: Phase = "idle",
) -> tuple[dict[str, str], list[bytes], pysock.socket]:
    home = short_tmp / "h"
    sessions_dir = home / ".claude" / "sessions"
    sessions_dir.mkdir(parents=True)
    (home / ".claude").chmod(0o700)
    sessions_dir.chmod(0o700)
    (home / ".claude" / "settings.json").write_text('{"crossSessionInbound":"accept"}')
    pid = os.getpid()
    sock = short_tmp / f"{pid}.sock"
    (sessions_dir / f"{pid}.json").write_text(
        json.dumps({"pid": pid, "sessionId": sid, "messagingSocketPath": str(sock)})
    )
    got: list[bytes] = []
    srv = pysock.socket(pysock.AF_UNIX)
    srv.bind(str(sock))
    srv.listen(8)

    def serve() -> None:
        while True:
            try:
                conn_sock, _ = srv.accept()
            except OSError:
                return
            with conn_sock:
                data = b""
                while chunk := conn_sock.recv(65536):
                    data += chunk
                got.append(data)

    threading.Thread(target=serve, daemon=True).start()
    runtime = short_tmp / "rt"
    runtime.mkdir(mode=0o700)
    out = tmp_path / "hls.json"
    rec = FakeHls.record(
        "claude", sid, phase=phase, process={"pid": pid, "startedAt": "2026-11-13T09:00:00Z"}
    )
    out.write_text(json.dumps({"protocol": 1, "sessions": [rec], "problems": []}))
    inherited = {
        name: value
        for name, value in process_env.items()
        if not name.startswith("CLAUDE") and name != "BELLHOP_FAKE_ROUTES"
    }
    env = {
        **inherited,
        "HOME": str(home),
        "BELLHOP_RUNTIME_DIR": str(runtime),
        "BELLHOP_HOOKLINESINKER": str(FAKE_HLS),
        "FAKE_HLS_OUTPUT": str(out),
    }
    return env, got, srv


def test_claude_socket_refused_then_delivered_once_in_order(
    process_env: dict[str, str], short_tmp: Path, tmp_path: Path
) -> None:
    if sys.platform != "darwin":
        pytest.skip("sandbox-exec is macOS-only")
    profile = tmp_path / "deny-remote-unix.sb"
    profile.write_text("(version 1)\n(allow default)\n(deny network-outbound (remote unix))\n")
    probe = subprocess.run(
        ["sandbox-exec", "-f", str(profile), "/usr/bin/true"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0 and "sandbox_apply: Operation not permitted" in probe.stderr:
        pytest.skip("cannot nest sandbox-exec inside this sandbox")

    sid = "11111111-1111-1111-1111-111111111111"
    env, got, srv = _claude_socket_setup(process_env, short_tmp, tmp_path, sid)
    conn = connect(Path(env["XDG_STATE_HOME"]) / "bellhop" / "bellhop.sqlite")
    for n in (2, 3, 4):
        insert_message(conn, make_message(n, target=sid, created_at=datetime.now(UTC)))

    def user_texts() -> list[str]:
        return [
            json.loads(line)["message"]["content"]
            for data in got
            for line in data.decode().splitlines()
            if json.loads(line)["type"] == "user"
        ]

    drain_cmd = [sys.executable, "-I", "-m", "bellhop", "_drain"]
    try:
        refused = subprocess.run(
            ["sandbox-exec", "-f", str(profile), *drain_cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert refused.returncode == 0
        assert "claude-socket" in refused.stderr
        assert got == []
        assert is_free(Path(env["XDG_STATE_HOME"]) / "bellhop" / "drain.lock")
        assert [get_message(conn, f"bh_{n:012x}").state for n in (2, 3, 4)] == ["pending"] * 3

        drainer = subprocess.Popen(drain_cmd, env=env, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 12
            while len(user_texts()) < 3 and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(1.5)
        finally:
            drainer.terminate()
            drainer.wait(5)
        assert [text.split("] ")[-1][-6:] for text in user_texts()] == [
            "body 2",
            "body 3",
            "body 4",
        ]
    finally:
        conn.close()
        srv.close()


def test_claude_socket_refused_with_held_idle_message_leaves(
    process_env: dict[str, str], short_tmp: Path, tmp_path: Path
) -> None:
    if sys.platform != "darwin":
        pytest.skip("sandbox-exec is macOS-only")
    profile = tmp_path / "deny-remote-unix.sb"
    profile.write_text("(version 1)\n(allow default)\n(deny network-outbound (remote unix))\n")
    probe = subprocess.run(
        ["sandbox-exec", "-f", str(profile), "/usr/bin/true"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0 and "sandbox_apply: Operation not permitted" in probe.stderr:
        pytest.skip("cannot nest sandbox-exec inside this sandbox")

    sid = "11111111-1111-1111-1111-111111111111"
    env, got, srv = _claude_socket_setup(process_env, short_tmp, tmp_path, sid, phase="working")
    conn = connect(Path(env["XDG_STATE_HOME"]) / "bellhop" / "bellhop.sqlite")
    insert_message(conn, make_message(2, target=sid, urgency="idle", created_at=datetime.now(UTC)))
    drain_cmd = [sys.executable, "-I", "-m", "bellhop", "_drain"]
    try:
        refused = subprocess.run(
            ["sandbox-exec", "-f", str(profile), *drain_cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert refused.returncode == 0
        assert got == []
        assert is_free(Path(env["XDG_STATE_HOME"]) / "bellhop" / "drain.lock")
        assert get_message(conn, "bh_000000000002").state == "pending"
    finally:
        conn.close()
        srv.close()


def test_a_drainer_that_cannot_run_hooklinesinker_leaves_after_consecutive_failures(
    world: World, tmp_path: Path
) -> None:
    insert_message(world.conn, make_message(1, created_at=NOW))
    starting = Binding(
        "enki",
        "claude",
        "starting",
        "s-start",
        None,
        None,
        None,
        None,
        "-L bellhop-test enki:%0",
        "launch",
        None,
        NOW,
    )
    begin_start(world.conn, starting, make_message(2, target_kind="agent", target="enki"), NOW)
    calls = 0
    events: list[tuple[str, dict[str, object]]] = []

    def failing_sessions() -> Sequence[Session]:
        nonlocal calls
        calls += 1
        if calls > 15:
            raise AssertionError("drainer kept retrying past consecutive failure limit")
        raise HlsUnavailable("hooklinesinker not found")

    def record_trace(event: str, /, **fields: object) -> None:
        events.append((event, fields))

    lock_file = tmp_path / "drain.lock"
    lock1 = DrainLock(lock_file)
    probe = DrainLock(lock_file)
    try:
        assert lock1.try_acquire()
        deps1 = replace(
            world.deps,
            sessions=failing_sessions,
            trace=record_trace,
        )
        assert run(deps1, lock1) == 0
        assert probe.try_acquire()
        probe.release()
    finally:
        probe.close()
        lock1.close()

    assert calls == 10
    assert world.sleeps == [2.0, 4.0, 8.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0]
    assert get_message(world.conn, "bh_000000000001").state == "pending"
    still_starting = get_binding(world.conn, "enki")
    assert still_starting is not None and still_starting.state == "starting"
    assert [name for name, _ in events] == ["hls", "hls_leave"]
    assert events[1][1] == {"error": "hooklinesinker not found", "failures": 10}

    lock2 = DrainLock(lock_file)
    try:
        assert lock2.try_acquire()
        deps2 = replace(
            world.deps,
            starts=lambda b, s, n: Progress(
                "ready", "ok", replace(b, state="live", session_id="s1")
            ),
        )
        assert run(deps2, lock2) == 0
    finally:
        lock2.close()
    assert get_message(world.conn, "bh_000000000001").state == "sent"
    assert get_message(world.conn, "bh_000000000002").state == "sent"
    assert len(world.route.pushes) == 2


def test_non_consecutive_hooklinesinker_failures_do_not_end_the_drainer(
    world: World, tmp_path: Path
) -> None:
    insert_message(world.conn, make_message(1, created_at=NOW))
    world.route = FakeRoute(outcomes=["busy", "accepted"])
    calls = 0

    def flaky_sessions() -> Sequence[Session]:
        nonlocal calls
        calls += 1
        if calls in {6, 13}:
            return world.sessions
        raise HlsUnavailable("hooklinesinker busy")

    lock = DrainLock(tmp_path / "drain.lock")
    try:
        assert lock.try_acquire()
        deps = replace(world.deps, sessions=flaky_sessions)
        assert run(deps, lock) == 0
    finally:
        lock.close()

    assert calls == 13
    assert get_message(world.conn, "bh_000000000001").state == "sent"


def test_main_wires_on_refusal_into_drainer_starts(
    process_env: dict[str, str], fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_tmux.refuse_connection()
    env = {
        **process_env,
        "PATH": f"{fake_tmux.directory / 'bin'}{os.pathsep}{process_env['PATH']}",
    }
    config_file = config_path(env)
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text('tmux_socket = "bellhop-test"\n')
    binding = Binding(
        "enki",
        "claude",
        "starting",
        "s1",
        None,
        None,
        None,
        None,
        "-L bellhop-test enki:%0",
        "launch",
        None,
        NOW,
    )
    recorded: list[str] = []

    def fake_run(deps: Deps, lock: DrainLock, state: State | None = None) -> int:
        deps.starts(binding, [], deps.now())
        recorded.extend(deps.refused)
        return 0

    monkeypatch.setattr("bellhop.drain.probe_runtime_socket", lambda given_env, cfg: None)
    monkeypatch.setattr("bellhop.drain.run", fake_run)

    cwd = os.getcwd()
    try:
        assert drain_main(env) == 0
    finally:
        os.chdir(cwd)

    assert len(recorded) == 1
    assert "Operation not permitted" in recorded[0]


def test_a_refused_drainer_with_unheld_busy_message_still_probes_route(
    world: World, tmp_path: Path
) -> None:
    world.sessions = [make_session("s1", harness="codex", pid=4242, phase="working")]
    insert_message(world.conn, make_message(1, target="s1", urgency="idle", body="wait"))
    refusals: list[str] = []

    class RefusingRoute(FakeRoute):
        def reachable(self, session: Session) -> bool:
            refusals.append("codex: Operation not permitted")
            return False

    lock = DrainLock(tmp_path / "drain.lock")
    try:
        assert lock.try_acquire()
        deps = replace(
            world.deps,
            routes=lambda s, b: RefusingRoute(queues_until_idle=False),
            refused=refusals,
        )
        code = run(deps, lock)
    finally:
        lock.close()

    assert code == 0
    assert world.sleeps == []
    assert refusals == ["codex: Operation not permitted"]
    assert get_message(world.conn, "bh_000000000001").state == "pending"


def test_main_takes_the_initial_look_before_reading_the_build(
    process_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher_path = tmp_path / "bin" / "bellhop"
    current_look: list[Look] = [((str(launcher_path), (1, 1, 1, 1)),)]
    upgraded_look: Look = ((str(launcher_path), (2, 2, 2, 2)),)

    def fake_build_of() -> str:
        current_look[0] = upgraded_look
        return "build-1"

    asked: list[bool] = []

    def fake_successor_of(target: Followed, given_env: dict[str, str]) -> Successor:
        asked.append(True)
        return Successor("build-2", ("/py",))

    seen: list[Successor | None] = []

    def fake_run(deps: Deps, lock: DrainLock, state: State | None = None) -> int:
        first_at = deps.now() + LOOK_EVERY + timedelta(seconds=1)
        seen.append(deps.successor(first_at))
        seen.append(deps.successor(first_at + LOOK_EVERY + timedelta(seconds=1)))
        return 0

    monkeypatch.setattr("bellhop.drain.follows", lambda given_env, came: Followed(launcher_path))
    monkeypatch.setattr("bellhop.drain.leads_here", lambda target, executable: True)
    monkeypatch.setattr("bellhop.drain.look", lambda targets: current_look[0])
    monkeypatch.setattr("bellhop.drain.build_of", fake_build_of)
    monkeypatch.setattr("bellhop.drain.successor_of", fake_successor_of)
    monkeypatch.setattr("bellhop.drain.run", fake_run)

    cwd = os.getcwd()
    try:
        assert drain_main(process_env, ["--from", str(launcher_path)]) == 0
    finally:
        os.chdir(cwd)

    assert asked == [True]
    assert seen == [None, Successor("build-2", ("/py",))]


def test_antigravity_start_prompt_confirms_with_receipt_and_stays_sent_without_it(
    tmp_path: Path, world: World
) -> None:
    from bellhop.transcripts.antigravity import root_path  # noqa: PLC0415

    sid_ok = "11111111-1111-1111-1111-111111111111"
    transcript = (
        tmp_path / "brain" / sid_ok / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("")
    resolved = transcript.resolve()
    gen = ProcessGeneration(8181, "2026-11-13T09:00:00Z")
    session = replace(
        world.sessions[0],
        session_id=sid_ok,
        harness="antigravity",
        pid=8181,
        generation=gen,
        transcript_path=resolved,
    )
    assert root_path(session) == resolved
    starting = Binding(
        "ki", "antigravity", "starting", None, None, None, None, None, None, "launch", None, NOW
    )
    begin_start(
        world.conn,
        starting,
        make_message(1, target_kind="agent", target="ki", harness="antigravity", route="launch"),
        NOW,
    )
    live = replace(starting, state="live", session_id=sid_ok, pid=8181)
    world.sessions = [session]
    deps = replace(world.deps, starts=lambda b, s, now: Progress("ready", "", live))

    tick(deps, State())
    sent = get_message(world.conn, FIRST)
    assert (sent.state, sent.generation, sent.transcript) == ("sent", gen, resolved)

    record = {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n[bellhop {FIRST} from sender] body 1\n</USER_REQUEST>",
    }
    transcript.write_text(json.dumps(record) + "\n")
    tick(deps, State())
    assert get_message(world.conn, FIRST).state == "confirmed"

    sid_no_root = "22222222-2222-2222-2222-222222222222"
    starting_two = replace(starting, agent="ki2")
    begin_start(
        world.conn,
        starting_two,
        make_message(2, target_kind="agent", target="ki2", harness="antigravity", route="launch"),
        NOW,
    )
    live_two = replace(starting_two, state="live", session_id=sid_no_root, pid=8282)
    world.sessions = [replace(session, session_id=sid_no_root, transcript_path=None)]
    deps_two = replace(world.deps, starts=lambda b, s, now: Progress("ready", "", live_two))
    tick(deps_two, State())
    assert get_message(world.conn, make_message(2).id).state == "sent"


def test_drainer_delivers_pending_antigravity_agent_message_after_process_replacement(
    tmp_path: Path, world: World
) -> None:
    sid_one = "11111111-1111-1111-1111-111111111111"
    sid_two = "22222222-2222-2222-2222-222222222222"
    t1 = tmp_path / "brain" / sid_one / ".system_generated" / "logs" / "transcript_full.jsonl"
    t2 = tmp_path / "brain" / sid_two / ".system_generated" / "logs" / "transcript_full.jsonl"
    for p in (t1, t2):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    g1 = ProcessGeneration(8181, "2026-11-13T09:00:00Z")
    g2 = ProcessGeneration(8282, "2026-11-13T09:05:00Z")
    s1 = replace(
        world.sessions[0],
        session_id=sid_one,
        harness="antigravity",
        pid=8181,
        generation=g1,
        transcript_path=t1.resolve(),
    )
    s2 = replace(
        world.sessions[0],
        session_id=sid_two,
        harness="antigravity",
        pid=8282,
        generation=g2,
        transcript_path=t2.resolve(),
    )
    b1 = Binding(
        "ki", "antigravity", "live", sid_one, 8181, NOW, None, None, None, "bind", None, NOW
    )
    save_binding_unless(world.conn, b1, lambda _: False)
    insert_message(
        world.conn, make_message(1, target_kind="agent", target="ki", harness="antigravity")
    )
    world.sessions = [s1]
    world.table = {8181: Proc(8181, 1, NOW)}
    world.route = FakeRoute(outcomes=["busy", "accepted"])
    state = State()
    tick(world.deps, state)
    assert get_message(world.conn, FIRST).state == "pending"

    b2 = replace(b1, session_id=sid_two, pid=8282)
    save_binding_unless(world.conn, b2, lambda _: False)
    world.sessions = [s2]
    world.table = {8282: Proc(8282, 1, NOW)}
    deps = replace(world.deps, now=lambda: NOW + timedelta(seconds=5))
    tick(deps, state)
    sent = get_message(world.conn, FIRST)
    assert (sent.state, sent.session_id, sent.generation) == ("sent", sid_two, g2)
    t2.write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "content": f"<USER_REQUEST>\n{world.route.pushes[-1][1]}\n</USER_REQUEST>",
            }
        )
        + "\n"
    )
    tick(deps, state)
    assert get_message(world.conn, FIRST).state == "confirmed"


def test_outside_start_delivers_when_refused_drainer_holds_lock(
    process_env: dict[str, str],
) -> None:
    require_detached_signal()
    lock = DrainLock(lock_path(process_env))
    assert lock.try_acquire()
    lock.record_owner()
    write_status(
        status_path(process_env),
        DrainStatus(os.getpid(), NOW.isoformat(), None, ready=False),
    )
    spawned: int | None = None
    try:
        spawned = start_drainer(process_env)
        assert spawned is not None
        time.sleep(0.15)
        lock.release()
        lock.close()

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if lock_owner(process_env) == spawned:
                break
            time.sleep(0.05)
        assert lock_owner(process_env) == spawned
    finally:
        lock.close()
        stop(spawned)


def test_healthy_running_drainer_skips_start_and_second_waiter_leaves(
    process_env: dict[str, str],
) -> None:
    lock = DrainLock(lock_path(process_env))
    assert lock.try_acquire()
    lock.record_owner()
    write_status(
        status_path(process_env),
        DrainStatus(os.getpid(), NOW.isoformat(), "/bin/hls", hls_ok=True, ready=True),
    )
    try:
        assert start_drainer(process_env) is None
        sleeps: list[float] = []
        other = DrainLock(lock_path(process_env))
        try:
            assert (
                acquire_or_wait(other, lambda: drainer_ready(process_env), sleep=sleeps.append)
                is False
            )
            assert sleeps == []
        finally:
            other.close()
    finally:
        lock.close()


def test_drainer_ready_handles_stale_missing_and_older_status(tmp_path: Path) -> None:
    env = {"XDG_STATE_HOME": str(tmp_path)}
    lock = DrainLock(lock_path(env))
    try:
        assert lock.try_acquire()
        lock.record_owner()
        # Missing status file -> not ready, no error.
        assert drainer_ready(env) is False

        # Stale status from another pid -> not ready.
        write_status(
            status_path(env),
            DrainStatus(os.getpid() + 1, NOW.isoformat(), "/bin/hls", hls_ok=True, ready=True),
        )
        assert drainer_ready(env) is False

        # Current pid with ready=False -> not ready.
        write_status(
            status_path(env),
            DrainStatus(os.getpid(), NOW.isoformat(), "/bin/hls", hls_ok=True, ready=False),
        )
        assert drainer_ready(env) is False

        # Older bellhop without ready field (ready=None) -> treated as ready.
        write_status(
            status_path(env),
            DrainStatus(os.getpid(), NOW.isoformat(), "/bin/hls", hls_ok=True, ready=None),
        )
        assert drainer_ready(env) is True
    finally:
        lock.close()


def test_refusal_on_first_push_never_marks_drainer_ready(world: World) -> None:
    insert_message(world.conn, make_message(1))
    ready_calls: list[bool] = []
    refused: list[str] = []

    class RefusingRoute(FakeRoute):
        def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
            refused.append("claude-socket: /tmp/x.sock: Operation not permitted")
            return PushResult("busy", "Operation not permitted")

    world.route = RefusingRoute()
    deps = replace(
        world.deps,
        refused=refused,
        on_ready=lambda: ready_calls.append(True),
    )

    class SingleLock:
        def try_acquire(self) -> bool:
            return True

        def release(self) -> None:
            pass

    assert run(deps, SingleLock()) == 0
    assert ready_calls == []
    assert get_message(world.conn, FIRST).state == "pending"


def test_outside_waiter_first_sandboxed_waiter_after_delivers_once(
    process_env: dict[str, str], short_tmp: Path, tmp_path: Path
) -> None:
    require_detached_signal()
    pushes_log = tmp_path / "pushes.jsonl"
    Path(process_env["BELLHOP_FAKE_ROUTES"]).write_text(
        json.dumps({"log": str(pushes_log), "default": {"outcomes": ["accepted"]}})
    )
    bad_sock = short_tmp / f"claude-{os.getpid()}.sock"
    with pysock.socket(pysock.AF_UNIX) as sock_server:
        sock_server.bind(str(bad_sock))
        sock_server.listen(1)
        bad_sock.chmod(0o000)

        lock = DrainLock(lock_path(process_env))
        assert lock.try_acquire()
        lock.record_owner()
        write_status(
            status_path(process_env),
            DrainStatus(os.getpid(), NOW.isoformat(), None, ready=False),
        )
        outside: int | None = None
        sandboxed: subprocess.Popen[bytes] | None = None
        try:
            outside = start_drainer(process_env)
            assert outside is not None
            time.sleep(0.05)
            bad_env = {
                name: value for name, value in process_env.items() if name != "BELLHOP_FAKE_ROUTES"
            }
            bad_env["BELLHOP_RUNTIME_DIR"] = str(short_tmp)
            sandboxed = subprocess.Popen(
                [sys.executable, "-I", "-m", "bellhop", "_drain"],
                env=bad_env,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.1)
            lock.release()
            lock.close()

            deadline = time.monotonic() + 5
            sent = None
            while time.monotonic() < deadline:
                check = connect(state_dir(process_env) / "bellhop.sqlite")
                try:
                    sent = get_message(check, FIRST)
                finally:
                    check.close()
                if sent.state == "sent":
                    break
                time.sleep(0.05)
            assert sent is not None and sent.state == "sent"
            assert len(pushes_log.read_text().splitlines()) == 1
        finally:
            bad_sock.chmod(0o600)
            lock.close()
            stop(outside)
            if sandboxed is not None:
                if sandboxed.poll() is None:
                    sandboxed.kill()
                sandboxed.wait(5)


def test_waiter_behaviour_on_release_ready_and_timeout() -> None:
    class FakeLock:
        def __init__(self, acquire_on: int | None) -> None:
            self.calls = 0
            self.acquire_on = acquire_on

        def try_acquire(self) -> bool:
            self.calls += 1
            return self.acquire_on is not None and self.calls >= self.acquire_on

        def release(self) -> None:
            pass

    now = [0.0]

    def advance(dt: float) -> None:
        now[0] += dt

    # 1. Refused holder releases lock -> waiter acquires it.
    assert (
        acquire_or_wait(
            FakeLock(acquire_on=3),
            lambda: False,
            timeout=1.0,
            poll=0.05,
            clock=lambda: now[0],
            sleep=advance,
        )
        is True
    )

    # 2. Holder becomes ready -> waiter exits immediately.
    ready = [False]
    sleeps: list[float] = []

    def flip_ready(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt
        ready[0] = True

    assert (
        acquire_or_wait(
            FakeLock(acquire_on=None),
            lambda: ready[0],
            timeout=1.0,
            poll=0.05,
            clock=lambda: now[0],
            sleep=flip_ready,
        )
        is False
    )
    assert len(sleeps) == 1

    # 3. Timeout expires while holder stays unready -> waiter exits cleanly.
    sleeps.clear()
    now[0] = 0.0

    def record_sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    assert (
        acquire_or_wait(
            FakeLock(acquire_on=None),
            lambda: False,
            timeout=0.15,
            poll=0.05,
            clock=lambda: now[0],
            sleep=record_sleep,
        )
        is False
    )
    assert len(sleeps) == 3


def test_drainer_confirms_opencode_roots_and_fails_deleted_root_on_shared_pid(
    world: World, short_tmp: Path
) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin(auto_commit=False)
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_a0", "init A")])
    fake.add_root(OPENCODE_ROOT_B, initial=[("msg_b0", "init B")])
    root_a = opencode_session(OPENCODE_ROOT_A)
    root_b = opencode_session(OPENCODE_ROOT_B)
    route = OpenCodeRoute(lambda: runtime, OpenCodeProbes(clock=lambda: 0.0))
    reader = OpenCodeTranscripts(route.checkpoint, route.confirm)
    world.sessions = [root_a, root_b]
    deps = replace(world.deps, routes=lambda s, b: route, readers=lambda s, b: reader)
    state = State()

    msg_a = insert_message(
        world.conn, make_message(1, harness="opencode", target=OPENCODE_ROOT_A, body="for A")
    )
    msg_b = insert_message(
        world.conn, make_message(2, harness="opencode", target=OPENCODE_ROOT_B, body="for B")
    )

    with opencode_plugin_server(runtime, fake):
        tick(deps, state)
        assert get_message(world.conn, msg_a.id).state == "sent"
        assert get_message(world.conn, msg_b.id).state == "sent"

        fake.commit_inbox(OPENCODE_ROOT_A)
        tick(deps, state)
        assert get_message(world.conn, msg_a.id).state == "confirmed"
        assert get_message(world.conn, msg_b.id).state == "sent"

        fake.commit_inbox(OPENCODE_ROOT_B)
        tick(deps, state)
        assert get_message(world.conn, msg_b.id).state == "confirmed"

        fake.roots.pop(OPENCODE_ROOT_A)
        stale_a = insert_message(
            world.conn,
            make_message(3, harness="opencode", target=OPENCODE_ROOT_A, body="after delete"),
        )
        fresh_route = OpenCodeRoute(lambda: runtime, OpenCodeProbes(clock=lambda: 10.0))
        fresh_deps = replace(deps, routes=lambda s, b: fresh_route)
        tick(fresh_deps, state)
        failed = get_message(world.conn, stale_a.id)
        assert (failed.state, failed.detail) == ("failed", REPLACED_DETAIL)


def wait_wake_threads(state: State, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    for thread in list(state.wake_threads.values()):
        thread.join(max(0.0, deadline - time.monotonic()))
        assert not thread.is_alive()


def test_drainer_slow_wake_does_not_block_unrelated_delivery_or_handover(world: World) -> None:
    cfg = Config(
        Path("/c/config.toml"),
        agents={
            "slow": AgentConfig("slow", "claude", wake_command=("/bin/wake",)),
        },
    )
    entered = threading.Event()
    release = threading.Event()
    handovers: list[object] = []

    def invoke(agent: AgentConfig, request_id: str, now: datetime) -> WakeFailed:
        entered.set()
        assert release.wait(5.0)
        return WakeFailed("declined", "later")

    unrelated = make_session("other")
    world.sessions = [unrelated]
    route = FakeRoute()
    deps = replace(
        world.deps,
        routes=lambda s, b: route,
        config=lambda: cfg,
        wakes=invoke,
        successor=lambda now: Successor("next", ("/bin/next",)),
        hand_over=handovers.append,
    )
    state = State()
    slow_msg = make_message(1, target_kind="agent", target="slow", wake=True)
    enqueue_wake(world.conn, "slow", slow_msg, "wk_1", NOW)
    fast_msg = insert_message(world.conn, make_message(2, target="other", body="urgent"))

    tick(deps, state)
    assert entered.wait(5.0)
    assert work_left(deps, state)
    give_way(deps, state)
    assert handovers == []
    assert get_message(world.conn, fast_msg.id).state == "sent"
    assert get_message(world.conn, slow_msg.id).state == "pending"

    release.set()
    wait_wake_threads(state)
    tick(deps, state)
    assert get_message(world.conn, slow_msg.id).detail == "wake failed: declined: later"
    assert active_wake(world.conn, "slow") is None
    give_way(deps, state)
    assert len(handovers) == 1


def test_drainer_wake_already_running_outcomes(world: World) -> None:
    cfg = Config(
        Path("/c/config.toml"),
        agents={
            "ok": AgentConfig("ok", "claude", wake_command=("/bin/wake",)),
            "miss": AgentConfig("miss", "claude", wake_command=("/bin/wake",)),
            "wrong": AgentConfig("wrong", "claude", wake_command=("/bin/wake",)),
            "unreach": AgentConfig("unreach", "claude", wake_command=("/bin/wake",)),
            "noroute": AgentConfig("noroute", "claude", wake_command=("/bin/wake",)),
        },
    )
    live_claude = make_session("live-c", harness="claude")
    live_codex = make_session("live-x", harness="codex")
    live_unreach = make_session("live-u", harness="claude")
    live_noroute = make_session("live-n", harness="claude")
    world.sessions = [live_claude, live_codex, live_unreach, live_noroute]
    replies = {
        "ok": WakeAlreadyRunning("live-c"),
        "miss": WakeAlreadyRunning("nope"),
        "wrong": WakeAlreadyRunning("live-x"),
        "unreach": WakeAlreadyRunning("live-u"),
        "noroute": WakeAlreadyRunning("live-n"),
    }
    good_route = FakeRoute()
    bad_route = FakeRoute(is_reachable=False)

    def find_route(session: Session, binding: Binding | None) -> FakeRoute | None:
        if session.session_id == "live-n":
            return None
        if session.session_id == "live-u":
            return bad_route
        return good_route

    deps = replace(
        world.deps,
        routes=find_route,
        config=lambda: cfg,
        wakes=lambda agent, request_id, now: replies[agent.name],
    )
    state = State()
    messages = {}
    for index, name in enumerate(replies, start=1):
        msg = make_message(index, target_kind="agent", target=name, wake=True)
        enqueue_wake(world.conn, name, msg, f"wk_{name}", NOW)
        messages[name] = msg.id

    tick(deps, state)
    wait_wake_threads(state)
    tick(deps, state)

    assert get_message(world.conn, messages["ok"]).state == "sent"
    assert get_binding(world.conn, "ok") is None
    assert "session_not_found" in str(get_message(world.conn, messages["miss"]).detail)
    assert "harness_mismatch" in str(get_message(world.conn, messages["wrong"]).detail)
    assert "not_reachable" in str(get_message(world.conn, messages["unreach"]).detail)
    assert "no_route" in str(get_message(world.conn, messages["noroute"]).detail)


def test_drainer_wake_config_removed_and_deferred_early_live_and_codex_skip(world: World) -> None:
    cfg_holder: list[Config] = [
        Config(
            Path("/c/config.toml"),
            agents={
                "drop": AgentConfig("drop", "claude", wake_command=("/bin/wake",)),
                "early": AgentConfig("early", "claude", wake_command=("/bin/wake",)),
                "codex": AgentConfig("codex", "codex", wake_command=("/bin/wake",)),
            },
        )
    ]
    calls: list[str] = []

    def invoke(agent: AgentConfig, request_id: str, now: datetime) -> WakeDeferred:
        calls.append(agent.name)
        return WakeDeferred(now + timedelta(minutes=5))

    world.sessions = [make_session("s-early")]
    put_binding(
        world.conn,
        Binding(
            "codex", "codex", "failed", "t1", None, STARTED, "/s.sock", 4242, None, None, None, NOW
        ),
    )
    deps = replace(
        world.deps,
        routes=lambda s, b: FakeRoute(),
        table=lambda: {4242: Proc(4242, 1, STARTED)},
        config=lambda: cfg_holder[0],
        wakes=invoke,
    )
    state = State()
    drop_msg = make_message(1, target_kind="agent", target="drop", wake=True)
    enqueue_wake(world.conn, "drop", drop_msg, "wk_drop", NOW)
    early_msg = make_message(2, target_kind="agent", target="early", wake=True)
    enqueue_wake(world.conn, "early", early_msg, "wk_early", NOW)
    codex_msg = make_message(3, target_kind="agent", target="codex", wake=True)
    enqueue_wake(world.conn, "codex", codex_msg, "wk_codex", NOW)

    tick(deps, state)
    wait_wake_threads(state)
    tick(deps, state)
    assert sorted(calls) == ["drop", "early"]

    # Remove wake_command for drop while deferred.
    cfg_holder[0] = Config(Path("/c/config.toml"), agents={})
    # Bring early live before retry_at.
    put_binding(
        world.conn,
        Binding(
            "early", "claude", "live", "s-early", 4242, STARTED, None, None, None, "bind", None, NOW
        ),
    )
    tick(deps, state)

    assert "config_changed" in str(get_message(world.conn, drop_msg.id).detail)
    assert get_message(world.conn, early_msg.id).state == "sent"
    assert active_wake(world.conn, "early") is None
    assert get_message(world.conn, codex_msg.id).state == "pending"
    assert sorted(calls) == ["drop", "early"]


def test_drainer_bounds_concurrent_wake_threads(world: World) -> None:
    total = MAX_WAKE_THREADS + 2
    cfg = Config(
        Path("/c/config.toml"),
        agents={
            f"a{n}": AgentConfig(f"a{n}", "claude", wake_command=("/bin/wake",))
            for n in range(total)
        },
    )
    started = threading.Event()
    release = threading.Event()
    started_count = 0
    count_lock = threading.Lock()

    def invoke(agent: AgentConfig, request_id: str, now: datetime) -> WakeFailed:
        nonlocal started_count
        with count_lock:
            started_count += 1
            if started_count == MAX_WAKE_THREADS:
                started.set()
        assert release.wait(5.0)
        return WakeFailed("done", "ok")

    deps = replace(world.deps, config=lambda: cfg, wakes=invoke)
    state = State()
    for n in range(total):
        enqueue_wake(
            world.conn,
            f"a{n}",
            make_message(n + 1, target_kind="agent", target=f"a{n}", wake=True),
            f"wk_{n}",
            NOW,
        )

    tick(deps, state)
    assert started.wait(5.0)
    assert len(state.wake_threads) == MAX_WAKE_THREADS

    release.set()
    wait_wake_threads(state)
    tick(deps, state)
    wait_wake_threads(state)
    assert started_count == total


def test_drainer_wake_failure_after_concurrent_bind_keeps_message_for_live_session(
    world: World,
) -> None:
    cfg = Config(
        Path("/c/config.toml"),
        agents={"race": AgentConfig("race", "claude", wake_command=("/bin/wake",))},
    )
    entered = threading.Event()
    release = threading.Event()

    def invoke(agent: AgentConfig, request_id: str, now: datetime) -> WakeFailed:
        entered.set()
        assert release.wait(5.0)
        return WakeFailed("declined", "raced")

    live = make_session("s-race", phase="working")
    world.sessions = [live]
    deps = replace(
        world.deps,
        routes=lambda s, b: FakeRoute(),
        config=lambda: cfg,
        wakes=invoke,
    )
    state = State()
    msg = make_message(1, target_kind="agent", target="race", wake=True)
    enqueue_wake(world.conn, "race", msg, "wk_race", NOW)

    tick(deps, state)
    assert entered.wait(5.0)
    put_binding(
        world.conn,
        Binding(
            "race", "claude", "live", "s-race", 4242, STARTED, None, None, None, "bind", None, NOW
        ),
    )
    release.set()
    wait_wake_threads(state)
    tick(deps, state)

    assert get_message(world.conn, msg.id).state == "pending"
    assert active_wake(world.conn, "race") is None


def test_drainer_wake_failed_parks_onto_open_attempt(world: World) -> None:
    cfg = Config(
        Path("/c/config.toml"),
        agents={"open": AgentConfig("open", "claude", wake_command=("/bin/wake",))},
    )
    entered = threading.Event()
    release = threading.Event()

    def invoke(agent: AgentConfig, request_id: str, now: datetime) -> WakeFailed:
        entered.set()
        assert release.wait(5.0)
        return WakeFailed("declined", "after announce")

    deps = replace(world.deps, config=lambda: cfg, wakes=invoke)
    state = State()
    msg = make_message(1, target_kind="agent", target="open", wake=True)
    enqueue_wake(world.conn, "open", msg, "wk_open", NOW)

    tick(deps, state)
    assert entered.wait(5.0)
    add_attempt(
        world.conn,
        Attempt(
            "open",
            "a-race",
            "claude",
            "starting",
            "s-open",
            None,
            None,
            NOW + timedelta(minutes=5),
            NOW,
        ),
        NOW,
    )
    release.set()
    wait_wake_threads(state)
    tick(deps, state)

    raw_target = world.conn.execute(
        "SELECT target FROM messages WHERE id = ?", (msg.id,)
    ).fetchone()[0]
    stored = get_message(world.conn, msg.id)
    wake = active_wake(world.conn, "open")
    assert (stored.state, raw_target) == ("pending", "open/a-race")
    assert wake is not None and (wake.state, wake.attempt_id) == ("started", "a-race")


def test_drainer_wake_already_running_reuses_sessions_respects_refusal_and_passes_env(
    world: World,
) -> None:
    cfg = Config(
        Path("/c/config.toml"),
        agents={
            "with-env": AgentConfig(
                "with-env",
                "claude",
                wake_command=("/bin/wake",),
                env={"CLAUDE_CONFIG_DIR": "/custom/claude"},
            ),
            "no-env": AgentConfig("no-env", "claude", wake_command=("/bin/wake",)),
            "not-home": AgentConfig(
                "not-home", "claude", wake_command=("/bin/wake",), env={"MY_FLAG": "1"}
            ),
            "refused": AgentConfig("refused", "claude", wake_command=("/bin/wake",)),
            "dead": AgentConfig("dead", "claude", wake_command=("/bin/wake",)),
        },
    )
    sessions = [
        make_session("s-env"),
        make_session("s-noenv"),
        make_session("s-nothome"),
        make_session("s-ref"),
        make_session("s-dead"),
    ]
    world.sessions = sessions
    session_calls = 0

    def list_sessions() -> Sequence[Session]:
        nonlocal session_calls
        session_calls += 1
        return sessions

    seen_bindings: dict[str, Binding | None] = {}
    refusals: list[str] = ["unrelated startup refusal"]

    class RefusingRoute(FakeRoute):
        def reachable(self, session: Session) -> bool:
            refusals.append("unix connect: refused")
            return False

    refusing_route = RefusingRoute()
    dead_route = FakeRoute(is_reachable=False)
    good_route = FakeRoute()

    def find_route(session: Session, binding: Binding | None) -> FakeRoute:
        seen_bindings.setdefault(session.session_id, binding)
        if session.session_id == "s-ref":
            return refusing_route
        if session.session_id == "s-dead":
            return dead_route
        return good_route

    replies = {
        "with-env": WakeAlreadyRunning("s-env"),
        "no-env": WakeAlreadyRunning("s-noenv"),
        "not-home": WakeAlreadyRunning("s-nothome"),
        "refused": WakeAlreadyRunning("s-ref"),
        "dead": WakeAlreadyRunning("s-dead"),
    }
    deps = replace(
        world.deps,
        sessions=list_sessions,
        routes=find_route,
        config=lambda: cfg,
        refused=refusals,
        wakes=lambda agent, request_id, now: replies[agent.name],
    )
    state = State()
    ids = {}
    for idx, name in enumerate(replies, start=1):
        msg = make_message(idx, target_kind="agent", target=name, wake=True)
        enqueue_wake(world.conn, name, msg, f"wk_{name}", NOW)
        ids[name] = msg.id

    tick(deps, state)
    wait_wake_threads(state)
    before = session_calls
    tick(deps, state)

    assert session_calls == before + 5
    assert seen_bindings["s-env"] is not None and seen_bindings["s-env"].agent == "with-env"
    assert seen_bindings["s-noenv"] is None
    assert seen_bindings["s-nothome"] is None
    assert get_message(world.conn, ids["with-env"]).state == "sent"
    assert get_message(world.conn, ids["no-env"]).state == "sent"
    assert get_message(world.conn, ids["not-home"]).state == "sent"
    assert "not_reachable" in str(get_message(world.conn, ids["dead"]).detail)
    assert get_message(world.conn, ids["refused"]).state == "pending"
    saved = active_wake(world.conn, "refused")
    assert saved is not None and (saved.state, saved.reason, saved.detail, saved.deadline) == (
        "queued",
        "already_running",
        "s-ref",
        None,
    )

    def fail_if_called(agent: AgentConfig, request_id: str, now: datetime) -> WakeFailed:
        raise AssertionError("unsandboxed drainer must not re-invoke wake_command")

    outside = replace(
        world.deps,
        now=lambda: NOW + timedelta(seconds=60),
        sessions=list_sessions,
        routes=lambda session, binding: good_route,
        config=lambda: cfg,
        refused=[],
        wakes=fail_if_called,
    )
    fresh_state = State()
    tick(outside, fresh_state)
    tick(outside, fresh_state)

    assert get_message(world.conn, ids["refused"]).state == "sent"
    assert active_wake(world.conn, "refused") is None


def test_drainer_wake_rereads_clock_and_skips_process_table_for_claude(world: World) -> None:
    cfg = Config(
        Path("/c/config.toml"),
        agents={"clock": AgentConfig("clock", "claude", wake_command=("/bin/wake",))},
    )
    ticks = [NOW, NOW + timedelta(seconds=10)]
    seen_invoked: list[datetime] = []
    table_calls = 0

    def clock() -> datetime:
        return ticks.pop(0) if ticks else NOW + timedelta(seconds=10)

    def read_table() -> dict[int, Proc]:
        nonlocal table_calls
        table_calls += 1
        return {}

    def invoke(agent: AgentConfig, request_id: str, now: datetime) -> WakeFailed:
        seen_invoked.append(now)
        return WakeFailed("done", "ok")

    deps = replace(world.deps, now=clock, table=read_table, config=lambda: cfg, wakes=invoke)
    state = State()
    msg = make_message(1, target_kind="agent", target="clock", wake=True)
    enqueue_wake(world.conn, "clock", msg, "wk_clock", NOW)

    tick(deps, state)
    wait_wake_threads(state)

    assert seen_invoked == [NOW + timedelta(seconds=10)]
    assert table_calls == 0
