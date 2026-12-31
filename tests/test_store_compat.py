"""Run pinned historical source, not a reconstruction of its SQL, on synthetic stores."""

import json
import os
import select
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from bellhop import store
from bellhop.delivery import Channel, confirm_if_seen, push
from bellhop.errors import BellhopError
from bellhop.models import Binding, Message
from bellhop.routes.fake import FakeRoute
from conftest import (
    ALPHA,
    NOW,
    Bell,
    FakeTmux,
    append_native_input,
    make_message,
    native_session,
    snapshot_files,
)

REPO = Path(__file__).resolve().parents[1]
V040 = "0a511706523643f7854092e6c1a3987fb036db02"
V050 = "c04cd56e82386fe3f088dd07721aeb2a8c142c80"
V070 = "8f05b701dc89a2f3bfb273618cf6e107ac89d9b5"
V4_STORE = "7fc83433e99824067455140aaaa29cca2bc73df6"


@dataclass(frozen=True)
class Historical:
    source: Path

    def argv(self, script: str, *args: str) -> list[str]:
        bootstrap = (
            f"import sys; sys.path.insert(0, {str(self.source)!r})\n"
            f"import bellhop.store; assert bellhop.store.__file__.startswith({str(self.source)!r})\n"
        )
        return [sys.executable, "-I", "-c", bootstrap + script, *args]

    def cli(self, *args: str) -> dict[str, Any]:
        command = self.argv(
            "import bellhop.cli.context as ctx; ctx.start_drainer = lambda env: 1\n"
            "import bellhop.tmux; bellhop.tmux.SYSTEM_TMUX = ()\n"
            "from bellhop.cli import main; sys.exit(main(sys.argv[1:]))",
            *args,
            "--json",
        )
        result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
        payload: dict[str, Any] = json.loads(result.stdout)
        return payload


@pytest.fixture(scope="session")
def historical(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Historical]:
    # Portable regressions in test_store.py run even when CI has only the current commit.
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    for commit in (V040, V050, V070, V4_STORE):
        probe = subprocess.run(
            ["git", "cat-file", "-e", f"{commit}^{{tree}}"],
            cwd=REPO,
            env=env,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if probe.returncode:
            pytest.skip(
                f"historical integration requires local git object {commit}; use a full checkout"
            )
    root = tmp_path_factory.mktemp("historical")
    versions = {}
    for commit in (V040, V050, V070, V4_STORE):
        archive = root / f"{commit}.tar"
        subprocess.run(
            ["git", "archive", "-o", str(archive), commit, "src/bellhop"],
            cwd=REPO,
            env=env,
            check=True,
            timeout=10,
        )
        with tarfile.open(archive) as source:
            source.extractall(root / commit, filter="data")
        versions[commit] = Historical(root / commit / "src")
    return versions


OLD_TICK = """
from datetime import datetime
from pathlib import Path
from bellhop.drain import Deps, State, tick
from bellhop.models import Session
from bellhop.routes.fake import FakeRoute
from bellhop.store import connect, schema_version
from bellhop.transcripts import PlainTranscripts
path, sid, root, stamp, outcome = sys.argv[1:]
now = datetime.fromisoformat(stamp)
session = Session(sid, 'binding', 'antigravity', 'restarted', None, Path(root), 'idle', now,
                  9876, now, None, None)
with connect(Path(path)) as conn:
    assert schema_version(conn) == 3
    print('open', flush=True)
    input()
    route = FakeRoute(outcomes=[outcome])
    tick(Deps(conn, lambda: [session], lambda *_: route, lambda *_: PlainTranscripts(),
              lambda: {}, lambda: now, lambda _: None), State())
    assert len(route.pushes) == 1, route.pushes
"""


@contextmanager
def old_at_barrier(command: list[str]) -> Iterator[None]:
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as child:
        try:
            assert child.stdout and select.select([child.stdout], [], [], 10)[0]
            assert child.stdout.readline().strip() == "open"
            yield
            child.communicate(input="continue\n", timeout=10)
            assert child.returncode == 0
        finally:
            child.kill()


@pytest.mark.parametrize("outcome", ["accepted", "busy"])
@pytest.mark.parametrize("old_first", [True, False], ids=["old-first", "new-first"])
def test_old_drainer_winning_previously_pinned_retry(
    tmp_path: Path,
    historical: dict[str, Historical],
    native_transcript: Path,
    old_first: bool,
    outcome: str,
) -> None:
    db = tmp_path / store.FILE_NAME
    session = native_session(native_transcript)
    message = make_message(1, harness="antigravity", target=session.session_id)
    route = FakeRoute(outcomes=["busy"])

    def defer(conn: sqlite3.Connection) -> Message:
        stored = store.insert_message(conn, message)
        deferred = push(conn, stored, session, Channel(route), NOW, interrupt=False)
        assert (deferred.state, deferred.generation) == ("pending", session.generation)
        return deferred

    old = old_at_barrier(
        historical[V050].argv(
            OLD_TICK, str(db), session.session_id, str(native_transcript), NOW.isoformat(), outcome
        )
    )
    if old_first:
        with old, closing(store.connect(db)) as conn:
            pinned_snapshot = defer(conn)
    else:
        with closing(store.connect(db)) as conn:
            pinned_snapshot = defer(conn)
            with old:
                pass

    with closing(store.connect(db)) as reopened:
        current = store.get_message(reopened, message.id)
        assert current.state == ("sent" if outcome == "accepted" else "pending")
        assert (current.generation, current.transcript_prefix, current.envelope_waiting) == (
            None,
            None,
            None,
        )
        assert current.transcript is None and current.transcript_offset is None
        assert reopened.execute("SELECT count(*) FROM antigravity_receipts").fetchone()[0] == 0
        if outcome == "busy":
            # Even a new drainer holding its pre-legacy read cannot retire or re-pin this row.
            store.fail_replaced_retry(reopened, pinned_snapshot, NOW)
            current = push(reopened, pinned_snapshot, session, Channel(route), NOW, interrupt=False)
        append_native_input(native_transcript, route.pushes[0][1])
        assert current.state == "sent" and current.generation is None
        assert confirm_if_seen(reopened, current, session, None, NOW) == current


def test_old_claim_losing_to_a_new_claim_leaves_its_evidence_intact(
    tmp_path: Path, historical: dict[str, Historical], native_transcript: Path
) -> None:
    db = tmp_path / store.FILE_NAME
    session = native_session(native_transcript)
    with closing(store.connect(db)) as conn:
        pending = store.insert_message(
            conn, make_message(1, harness="antigravity", target=session.session_id)
        )
        command = historical[V050].argv(
            "from pathlib import Path\nfrom bellhop.store import connect, oldest_pending, claim, Push\n"
            "conn = connect(Path(sys.argv[1])); m = oldest_pending(conn, 'session', sys.argv[2])\n"
            "assert m.state == 'pending'\nprint('open', flush=True); input()\n"
            "assert not claim(conn, m.id, Push(m.target, 'old', 0, Path('/old')), m.created_at)",
            str(db),
            session.session_id,
        )
        route = FakeRoute()
        with old_at_barrier(command):
            sent = push(conn, pending, session, Channel(route), NOW, interrupt=False)
        assert store.get_message(conn, pending.id) == sent
        append_native_input(native_transcript, route.pushes[0][1])
        assert confirm_if_seen(conn, sent, session, None, NOW).state == "confirmed"


def test_a_0_5_0_bellhop_neither_claims_nor_resends_a_settled_message(
    bell: Bell, historical: dict[str, Historical]
) -> None:
    bell.route(ALPHA, queues_until_idle=False, busy=True)
    args = ("send", ALPHA, "once", "--key", "k", "--from", "tester")
    message_id = bell.run(*args)[1]["message"]["id"]
    old = historical[V050]
    claimer = old.argv(
        "from pathlib import Path\n"
        "from bellhop.store import connect, oldest_pending, claim, Push\n"
        "conn = connect(Path(sys.argv[1])); m = oldest_pending(conn, 'session', sys.argv[2])\n"
        "assert m.id == sys.argv[3]\nprint('open', flush=True); input()\n"
        "assert not claim(conn, m.id, Push(m.target, 'old'), m.created_at)",
        str(bell.tmp / "state-home" / "bellhop" / store.FILE_NAME),
        ALPHA,
        message_id,
    )

    with old_at_barrier(claimer):
        assert bell.run("settle", message_id)[0] == 0
    bell.route(ALPHA)
    replay = old.cli(*args)["message"]

    assert (replay["id"], replay["state"]) == (message_id, "read")
    assert bell.pushes() == []


def test_binary_rollback_can_send_and_launch_and_old_readers_can_list(
    bell: Bell,
    fake_tmux: FakeTmux,
    historical: dict[str, Historical],
    native_transcript: Path,
) -> None:
    path = bell.tmp / "state-home" / "bellhop" / store.FILE_NAME
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f'tmux_socket = "test"\n[agents.runner]\nharness = "claude"\ncwd = "{bell.tmp}"\ncommand = ["/fixture/claude"]\n'
    )
    with closing(store.connect(path)) as conn:
        session = native_session(native_transcript)
        pending = store.insert_message(
            conn, make_message(1, harness="antigravity", target=session.session_id)
        )
    before = snapshot_files(path.parent)
    assert bell.run("agents", "--read-only")[0] == 0
    assert bell.run("sessions", "--read-only", "--no-probe")[0] == 0
    assert snapshot_files(path.parent) == before
    with closing(store.connect(path)) as conn:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='antigravity_receipts'"
        ).fetchall()
        sent = push(conn, pending, session, Channel(FakeRoute()), NOW, interrupt=False)
        assert store.awaiting_confirmation(conn, NOW) == [sent] and store.has_work(conn, NOW)
        old = historical[V050]
        baseline = old.argv(
            "from pathlib import Path\nfrom bellhop.store import connect, get_message, has_work\n"
            "conn = connect(Path(sys.argv[1])); m = get_message(conn,sys.argv[2])\n"
            "assert m.transcript_offset is m.transcript is None and not has_work(conn, m.sent_at)\n"
            "stock = connect(Path(sys.argv[1]).with_name('stock.sqlite'))\n"
            "ddl = \"SELECT sql FROM sqlite_schema WHERE name IN ('messages','bindings') ORDER BY name\"\n"
            "assert [r[0] for r in conn.execute(ddl)] == [r[0] for r in stock.execute(ddl)]",
            str(path),
            sent.id,
        )
        subprocess.run(baseline, check=True, timeout=10)
        assert (
            old.cli("send", ALPHA, "ordinary rollback send", "--from", "tester")["message"]["state"]
            == "sent"
        )
        assert old.cli("launch", "runner", "--no-wait")["agent"]["binding"]["state"] == "starting"
        assert fake_tmux.sessions() == ["runner"]
        store.insert_message(conn, make_message(2, target=ALPHA, urgency="hold"))
        before = snapshot_files(path.parent)
        for version in (V050, V040):
            reader = historical[version]
            assert reader.cli("agents", "--read-only")["agents"][0]["agent"] == "runner"
            rows = reader.cli("sessions", "--read-only", "--no-probe")["sessions"]
            assert next(row for row in rows if row["session_id"] == ALPHA)["pending"] == 1
        assert snapshot_files(path.parent) == before
        assert store.get_message(conn, sent.id) == sent


def test_persisted_v4_store_is_refused_and_never_relabeled(
    tmp_path: Path, historical: dict[str, Historical]
) -> None:
    path = tmp_path / store.FILE_NAME
    subprocess.run(
        historical[V4_STORE].argv(
            "from pathlib import Path\nfrom datetime import datetime, UTC\n"
            "from bellhop.models import ProcessGeneration\nfrom bellhop.store import connect, claim, Push\n"
            "conn = connect(Path(sys.argv[1])); now = datetime.now(UTC)\n"
            'conn.execute("INSERT INTO messages (id,target_kind,target,harness,sender,body,urgency,state,created_at) "'
            "\"VALUES ('v4','session','root','antigravity','s','b','idle','pending',?)\", (now.isoformat(),))\n"
            "assert claim(conn, 'v4', Push('root','route',2,Path('/captured'), ProcessGeneration(73,'exact'), 'digest',0), now)\n"
            "conn.close()",
            str(path),
        ),
        check=True,
        timeout=10,
    )
    with pytest.raises(BellhopError, match="schema version 4; this bellhop reads up to 3"):
        store.connect(path)
    with pytest.raises(BellhopError, match="schema version 4; this bellhop reads up to 3"):
        store.read_listing(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT value FROM meta").fetchone() == ("4",)
        assert conn.execute(
            "SELECT state, target_pid, target_started_at, transcript_prefix, envelope_waiting, transcript, transcript_offset FROM messages"
        ).fetchone() == ("sending", 73, "exact", "digest", 0, "/captured", 2)


def test_a_busy_antigravity_agent_message_drops_its_pin_for_an_older_writer_while_session_keeps_it(
    tmp_path: Path, historical: dict[str, Historical], native_transcript: Path
) -> None:
    session = native_session(native_transcript)
    db_agent_old = tmp_path / "agent-old.sqlite"
    with closing(store.connect(db_agent_old)) as conn:
        agent_msg = store.insert_message(
            conn, make_message(1, target_kind="agent", target="ki", harness="antigravity")
        )
        busy = push(
            conn,
            agent_msg,
            session,
            Channel(FakeRoute(outcomes=["busy"])),
            NOW,
            interrupt=False,
        )
        assert (busy.state, busy.generation) == ("pending", None)
    subprocess.run(
        historical[V050].argv(
            "from pathlib import Path\n"
            "from bellhop.store import connect, oldest_pending, claim, record_outcome, Push\n"
            "from bellhop.models import PushResult\n"
            "conn = connect(Path(sys.argv[1]))\n"
            "m = oldest_pending(conn, 'agent', 'ki')\n"
            "assert m is not None and m.id == sys.argv[2]\n"
            "assert claim(conn, m.id, Push(sys.argv[3], 'old'), m.created_at)\n"
            "assert record_outcome(conn, m.id, PushResult('accepted', 'old ok'), m.created_at).state == 'sent'\n",
            str(db_agent_old),
            agent_msg.id,
            session.session_id,
        ),
        check=True,
        timeout=10,
    )

    db_agent_new = tmp_path / "agent-new.sqlite"
    with closing(store.connect(db_agent_new)) as conn:
        msg_two = store.insert_message(
            conn, make_message(1, target_kind="agent", target="ki", harness="antigravity")
        )
        route = FakeRoute(outcomes=["busy", "accepted"])
        busy_two = push(conn, msg_two, session, Channel(route), NOW, interrupt=False)
        assert (busy_two.state, busy_two.generation) == ("pending", None)
        sent_two = push(conn, busy_two, session, Channel(route), NOW, interrupt=False)
        assert (sent_two.state, sent_two.generation) == ("sent", session.generation)
        append_native_input(native_transcript, route.pushes[-1][1])
        assert confirm_if_seen(conn, sent_two, session, None, NOW).state == "confirmed"

    db_session = tmp_path / "session.sqlite"
    with closing(store.connect(db_session)) as conn:
        sess_msg = store.insert_message(
            conn,
            make_message(
                1, target_kind="session", target=session.session_id, harness="antigravity"
            ),
        )
        busy_sess = push(
            conn,
            sess_msg,
            session,
            Channel(FakeRoute(outcomes=["busy"])),
            NOW,
            interrupt=False,
        )
        assert (busy_sess.state, busy_sess.generation) == ("pending", session.generation)


def announced(bell: Bell, *, deadline: str = "2099-01-01T00:00:00Z") -> Path:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f'tmux_socket = "test"\n[agents.runner]\nharness = "claude"\ncwd = "{bell.tmp}"\n'
        'command = ["/fixture/claude"]\n'
    )
    identity = ("--attempt", "a1", "--session", "new", "--deadline", deadline)
    assert bell.run("start", "announce", "runner", *identity)[0] == 0
    return bell.tmp / "state-home" / "bellhop" / store.FILE_NAME


@pytest.mark.parametrize("version", [V070, V050, V040], ids=["0.7.0", "0.5.0", "0.4.0"])
@pytest.mark.parametrize(
    "command",
    [("launch", "runner", "--no-wait"), ("send", "runner", "x", "--wake", "--from", "t")],
    ids=["launch", "wake"],
)
def test_an_older_bellhop_opens_no_second_session_during_an_attempt(
    bell: Bell,
    fake_tmux: FakeTmux,
    historical: dict[str, Historical],
    version: str,
    command: tuple[str, ...],
) -> None:
    announced(bell)

    with pytest.raises(subprocess.CalledProcessError) as refused:
        historical[version].cli(*command)

    error = json.loads(refused.value.stdout)["error"]
    assert "an external start of this agent is in progress" in error["message"]
    assert (fake_tmux.sessions(), bell.stored()) == ([], [])


def test_an_older_bellhop_launches_again_once_the_attempt_failed(
    bell: Bell, fake_tmux: FakeTmux, historical: dict[str, Historical]
) -> None:
    announced(bell)
    bell.run("start", "fail", "runner", "--attempt", "a1", "--reason", "crashed")

    launched = historical[V050].cli("launch", "runner", "--no-wait")

    assert launched["agent"]["binding"]["state"] == "starting"
    assert fake_tmux.sessions() == ["runner"]


OLD_DRAINER = """
from datetime import UTC, datetime
from pathlib import Path
from bellhop.drain import Deps, State, tick
from bellhop.models import Session
from bellhop.routes.fake import FakeRoute
from bellhop.store import connect
from bellhop.transcripts import PlainTranscripts
now = datetime.now(UTC)
session = Session('late', 'binding', 'claude', 't', None, None, 'idle', now, None, None, None, None)
with connect(Path(sys.argv[1])) as conn:
    route, state = FakeRoute(), State()
    deps = Deps(conn, lambda: [session], lambda *_: route, lambda *_: PlainTranscripts(),
                lambda: None, lambda: datetime.now(UTC), lambda _: None)
    tick(deps, state)
    print('open', flush=True)
    input()
    for _ in range(3):
        tick(deps, state)
    assert [text.split('] ')[1] for _, text, _ in route.pushes] == ['for anyone'], route.pushes
"""


@pytest.mark.parametrize("version", [V070, V050, V040], ids=["0.7.0", "0.5.0", "0.4.0"])
def test_an_older_drainer_open_across_expiry_never_hands_a_wake_to_the_replacement(
    bell: Bell, historical: dict[str, Historical], version: str
) -> None:
    path = announced(bell)
    wake = bell.run("send", "runner", "for a1", "--wake", "--from", "t")[1]["message"]["id"]
    bell.run("send", "runner", "for anyone", "--from", "t")

    drainer = old_at_barrier(historical[version].argv(OLD_DRAINER, str(path)))
    with drainer, closing(store.connect(path)) as conn:
        conn.execute("UPDATE start_attempts SET deadline = '2026-01-01T00:00:00Z'")
        conn.execute(
            """INSERT INTO bindings (agent, harness, state, session_id, updated_at)
            VALUES ('runner', 'claude', 'live', 'late', '2026-11-14T09:00:00Z')"""
        )

    found = bell.run("status", wake)[1]["messages"][0]
    assert (found["state"], found["detail"]) == (
        "failed",
        "start failed: attempt a1: the deadline passed before the start completed",
    )


OLD_REBOUND = """
from datetime import UTC, datetime
from pathlib import Path
from bellhop.drain import Deps, State, tick
from bellhop.models import Session
from bellhop.routes.fake import FakeRoute
from bellhop.store import connect
from bellhop.transcripts import PlainTranscripts
now = datetime.now(UTC)
def session(name):
    return Session(name, name, 'claude', name, None, None, 'idle', now, None, None, None, None)
with connect(Path(sys.argv[1])) as conn:
    route, present = FakeRoute(), [session('late')]
    deps = Deps(conn, lambda: present, lambda *_: route, lambda *_: PlainTranscripts(),
                lambda: None, lambda: datetime.now(UTC), lambda _: None)
    tick(deps, State())
    assert route.pushes == [], route.pushes
    present.append(session('new'))
    tick(deps, State())
    assert [name for name, _, _ in route.pushes] == ['new'], route.pushes
"""


@pytest.mark.parametrize("version", [V070, V050, V040], ids=["0.7.0", "0.5.0", "0.4.0"])
def test_an_older_drainer_delivers_a_completed_wake_only_to_its_own_session(
    bell: Bell, historical: dict[str, Historical], version: str
) -> None:
    path = announced(bell)
    bell.run("send", "runner", "for a1", "--wake", "--from", "t")
    with closing(store.connect(path)) as conn:
        before = store.get_attempt(conn, "runner", "a1")
        assert before is not None
        bound = Binding(
            "runner", "claude", "live", "new", None, None, None, None, None, "start a1", None, NOW
        )
        assert store.complete_attempt(
            conn,
            before,
            replace(before, state="live"),
            held=None,
            binding=bound,
            clock=lambda: NOW,
        )
        conn.execute("UPDATE bindings SET session_id = 'late'")

    argv = historical[version].argv(OLD_REBOUND, str(path))
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)

    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("version", [V070, V050, V040], ids=["0.7.0", "0.5.0", "0.4.0"])
def test_an_older_drainer_handles_wake_command_handoff_without_following_agent(
    bell: Bell, historical: dict[str, Historical], version: str
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('[agents.wrapped]\nharness = "claude"\nwake_command = ["/bin/wake"]\n')
    path = bell.tmp / "state-home" / "bellhop" / store.FILE_NAME
    bell.run("send", "wrapped", "for exact", "--wake", "--from", "t")
    with closing(store.connect(path)) as conn:
        assert store.schema_version(conn) == 3
        store.claim_wake(conn, "wrapped", "wk_x", NOW, NOW)
        active = store.active_wake(conn, "wrapped")
        assert active is not None
        store.finish_wake_running(conn, "wrapped", active.request_id, "new", NOW)
        conn.execute(
            """INSERT INTO bindings (agent, harness, state, session_id, updated_at)
            VALUES ('wrapped', 'claude', 'live', 'late', '2026-11-14T09:00:00Z')"""
        )

    argv = historical[version].argv(OLD_REBOUND, str(path))
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)

    assert done.returncode == 0, done.stderr
