"""Run pinned historical source, not a reconstruction of its SQL, on synthetic stores."""

import json
import select
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from bellhop import store
from bellhop.delivery import Channel, confirm_if_seen, push
from bellhop.errors import BellhopError
from bellhop.routes.fake import FakeRoute
from conftest import (
    ALPHA,
    ANTIGRAVITY_SESSION,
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
    root = tmp_path_factory.mktemp("historical")
    versions = {}
    for commit in (V040, V050, V4_STORE):
        archive = root / f"{commit}.tar"
        subprocess.run(
            ["git", "archive", "-o", str(archive), commit, "src/bellhop"],
            cwd=REPO,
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
def waiting_old_tick(old: Historical, path: Path, root: Path, outcome: str) -> Iterator[None]:
    command = old.argv(
        OLD_TICK, str(path), ANTIGRAVITY_SESSION, str(root), NOW.isoformat(), outcome
    )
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

    def defer(conn: sqlite3.Connection) -> None:
        stored = store.insert_message(conn, message)
        deferred = push(conn, stored, session, Channel(route), NOW, interrupt=False)
        assert (deferred.state, deferred.generation) == ("pending", session.generation)

    old = waiting_old_tick(historical[V050], db, native_transcript, outcome)
    if old_first:
        with old, closing(store.connect(db)) as conn:
            defer(conn)
    else:
        with closing(store.connect(db)) as conn:
            defer(conn)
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
        assert reopened.execute("SELECT count(*) FROM antigravity_receipts").fetchone()[0] == 0
        if outcome == "busy":
            current = push(reopened, current, session, Channel(route), NOW, interrupt=False)
        append_native_input(native_transcript, route.pushes[0][1])
        assert current.state == "sent" and current.generation is None
        assert confirm_if_seen(reopened, current, session, None, NOW) == current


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
        sent = push(conn, pending, session, Channel(FakeRoute()), NOW, interrupt=False)
        assert store.awaiting_confirmation(conn, NOW) == [sent] and store.has_work(conn, NOW)
        old = historical[V050]
        baseline = old.argv(
            "from pathlib import Path\nfrom bellhop.store import connect, get_message, has_work\n"
            "conn = connect(Path(sys.argv[1])); m = get_message(conn,sys.argv[2])\n"
            "assert m.transcript_offset is m.transcript is None and not has_work(conn,m.sent_at)",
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
            "from pathlib import Path\nfrom bellhop.store import connect\nconnect(Path(sys.argv[1])).close()",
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
        assert "target_pid" in [col[1] for col in conn.execute("PRAGMA table_info(messages)")]
