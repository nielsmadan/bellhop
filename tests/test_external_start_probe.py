import fcntl
import importlib.util
import os
import signal
import sqlite3
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bellhop.drain import drain_work
from bellhop.store import insert_message, open_store
from conftest import make_message

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "external_start_probe.py"
SPEC = importlib.util.spec_from_file_location("external_start_probe", SCRIPT)
assert SPEC is not None
assert SPEC.loader is not None
probe = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = probe
SPEC.loader.exec_module(probe)

STALE = 424242


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, number: sent.append((pid, number)))
    monkeypatch.setattr(os, "killpg", lambda pid, number: sent.append((pid, number)))
    monkeypatch.setattr(probe, "LATE_DRAINER_SECONDS", 0)
    monkeypatch.setattr(probe, "GONE_SECONDS", 0)
    return sent


def kept_states(world: Path) -> list[tuple[str]]:
    conn = sqlite3.connect(world / "failed.sqlite")
    try:
        return conn.execute("SELECT state FROM messages").fetchall()
    finally:
        conn.close()


@pytest.fixture
def waiting(tmp_path: Path) -> Path:
    world = tmp_path / "world"
    state = world / "state" / "bellhop"
    state.mkdir(parents=True, mode=0o700)
    conn = open_store(state)
    insert_message(conn, make_message(1, created_at=datetime.now(UTC)))
    conn.close()
    (state / "drain.lock").write_text(f"{STALE}\n")
    return world


def test_a_stale_number_in_the_lock_file_is_never_signalled(
    waiting: Path, signals: list[tuple[int, int]]
) -> None:
    probe.World(waiting).close()

    assert (signals, waiting.exists()) == ([], False)


def test_a_drainer_that_does_not_leave_is_reported_and_its_world_kept(
    waiting: Path, signals: list[tuple[int, int]]
) -> None:
    lock = waiting / "state" / "bellhop" / "drain.lock"
    with lock.open("r+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(probe.Failed, match="a drainer still runs"):
            probe.World(waiting).close(seconds=0)

    assert (signals, lock.read_text()) == ([], f"{STALE}\n")
    assert kept_states(waiting) == [("pending",)]


def test_forgetting_the_work_leaves_a_drainer_nothing_to_do(waiting: Path) -> None:
    state = waiting / "state" / "bellhop"
    conn = open_store(state)
    try:
        before = drain_work(conn, datetime.now(UTC))
        probe.forget_work(state / "bellhop.sqlite")
        assert (before, drain_work(conn, datetime.now(UTC))) == (True, False)
    finally:
        conn.close()


def test_a_kept_world_holds_the_store_as_it_was_before_the_cleanup(
    waiting: Path, signals: list[tuple[int, int]]
) -> None:
    probe.World(waiting).close(keep=True)

    assert kept_states(waiting) == [("pending",)]


@pytest.fixture
def closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[list[bool]]:
    before = {name: signal.getsignal(name) for name in (signal.SIGTERM, signal.SIGINT)}
    kept: list[bool] = []
    monkeypatch.setattr(probe.World, "close", lambda world, *, keep: kept.append(keep))
    monkeypatch.setattr(probe.tempfile, "mkdtemp", lambda **_: str(tmp_path))
    yield kept
    for name, handler in before.items():
        signal.signal(name, handler)


def test_a_signal_during_the_run_still_cleans_up(
    monkeypatch: pytest.MonkeyPatch, closed: list[bool]
) -> None:
    monkeypatch.setattr(probe, "exercise", lambda world: signal.raise_signal(signal.SIGTERM))

    assert (probe.main([]), closed) == (128 + signal.SIGTERM, [False])


def test_a_signal_while_a_failure_is_reported_still_cleans_up(
    monkeypatch: pytest.MonkeyPatch, closed: list[bool]
) -> None:
    def broken(world: object) -> None:
        raise probe.Failed("the first check")

    def interrupted(error: Exception) -> int:
        signal.raise_signal(signal.SIGTERM)
        return 1

    monkeypatch.setattr(probe, "exercise", broken)
    monkeypatch.setattr(probe, "failed", interrupted)

    assert (probe.main([]), closed) == (1, [True])


def test_a_signal_while_a_failed_check_unwinds_does_not_hide_the_failure(
    monkeypatch: pytest.MonkeyPatch, closed: list[bool], capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(world: object) -> None:
        try:
            raise probe.Failed("the first check")
        finally:
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(probe, "exercise", broken)

    assert (probe.main([]), closed) == (1, [True])
    assert "FAILED the first check" in capsys.readouterr().err


def test_a_failure_is_reported_even_when_the_cleanup_fails_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def broken(world: object) -> None:
        raise probe.Failed("the first check")

    def stuck(world: object, *, keep: bool) -> None:
        raise sqlite3.OperationalError(f"cleanup, keep={keep}")

    monkeypatch.setattr(probe, "exercise", broken)
    monkeypatch.setattr(probe.World, "close", stuck)
    monkeypatch.setattr(probe, "on_signals", lambda handler: None)
    monkeypatch.setattr(probe.tempfile, "mkdtemp", lambda **_: str(tmp_path))

    assert probe.main([]) == 1
    said = capsys.readouterr().err
    assert "FAILED the first check" in said
    assert "FAILED cleanup, keep=True" in said
    assert f"kept {tmp_path}" in said


def test_an_installed_bellhop_gets_no_path_to_the_checkout(tmp_path: Path) -> None:
    source = probe.World(tmp_path).env
    installed = probe.World(tmp_path, tmp_path / "bellhop").env

    assert {name: source[name] for name in source.keys() - installed.keys()} == {
        "PYTHONPATH": str(probe.SOURCE)
    }


@pytest.mark.parametrize(
    ("package", "is_installed", "asked_for_installed", "accepted"),
    [
        pytest.param(probe.SOURCE / "bellhop", False, False, True, id="checkout"),
        pytest.param("/env/site-packages/bellhop", True, False, False, id="not-the-checkout"),
        pytest.param("/env/site-packages/bellhop", True, True, True, id="installed"),
        pytest.param(probe.SOURCE / "bellhop", False, True, False, id="editable"),
        pytest.param("/other/src/bellhop", False, True, False, id="another-checkout"),
    ],
)
def test_only_the_build_that_was_asked_for_is_exercised(
    package: object, is_installed: bool, asked_for_installed: bool, accepted: bool
) -> None:
    answer = {"build": f"{package} abc", "installed": is_installed}

    assert (probe.wrong_build(answer, installed=asked_for_installed) is None) is accepted
