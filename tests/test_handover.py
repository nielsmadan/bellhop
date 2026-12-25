import os
import signal
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bellhop.drain import drainer_running
from bellhop.store import get_messages, insert_message
from builds import (
    BEFORE_HANDOVERS,
    Build,
    Machine,
    eventually,
    make_build,
    make_checkout,
    make_machine,
    point,
)
from conftest import make_message, require_detached_signal

MESSAGES = 3
TURNS = 6


def state_of_all(machine: Machine) -> list[tuple[str, str | None]]:
    conn = machine.store()
    try:
        ids = [f"bh_{number:012x}" for number in range(1, MESSAGES + 1)]
        return [(message.state, message.detail) for message in get_messages(conn, ids)]
    finally:
        conn.close()


def waiting(machine: Machine) -> Machine:
    conn = machine.store()
    for number in range(1, MESSAGES + 1):
        insert_message(conn, make_message(number, created_at=datetime.now(UTC)))
    conn.close()
    return machine


def end_drainer(machine: Machine) -> None:
    pid = machine.status().get("pid")
    if isinstance(pid, int) and drainer_running(machine.env):
        os.kill(pid, signal.SIGKILL)
        assert eventually(lambda: not drainer_running(machine.env))


@pytest.fixture
def machine(tmp_path: Path) -> Iterator[Machine]:
    require_detached_signal()
    made = waiting(make_machine(tmp_path / "m"))
    yield made
    end_drainer(made)


@pytest.fixture
def real_store(tmp_path: Path) -> Iterator[Machine]:
    require_detached_signal()
    made = waiting(make_machine(tmp_path / "m", ".local/state"))
    yield made
    end_drainer(made)


@pytest.fixture
def one(tmp_path: Path) -> Build:
    return make_build(tmp_path / "main-1")


@pytest.fixture
def two(tmp_path: Path) -> Build:
    return make_build(tmp_path / "main-2")


def started(machine: Machine, program: Path, build: Build) -> dict[str, object]:
    done = machine.run(program, "status", "bh_000000000001")
    assert done.returncode == 0, done.stderr
    assert eventually(lambda: machine.drains(build))
    return machine.status()


def delivered(machine: Machine) -> bool:
    return len(machine.pushed()) >= MESSAGES and not drainer_running(machine.env)


def test_a_new_build_takes_over_while_messages_wait_and_each_arrives_once(
    machine: Machine, one: Build, two: Build
) -> None:
    machine.install(one)
    before = started(machine, machine.link, one)

    machine.install(two)

    assert eventually(lambda: machine.drains(two))
    after = machine.status()
    assert (after["pid"], after["follows"]) == (before["pid"], str(machine.link))
    assert machine.pushed() == []
    machine.reachable(True)
    assert eventually(lambda: len(machine.pushed()) == MESSAGES)
    assert machine.pushed() == ["body 1", "body 2", "body 3"]
    assert state_of_all(machine) == [("sent", "fake accepted")] * MESSAGES


def test_going_back_to_the_earlier_build_is_a_handover_too(
    machine: Machine, one: Build, two: Build
) -> None:
    machine.install(one)
    first = started(machine, machine.link, one)
    machine.install(two)
    assert eventually(lambda: machine.drains(two))

    machine.install(one)

    assert eventually(lambda: machine.drains(one))
    assert machine.status()["build"] == first["build"]
    assert len(machine.events("handover")) == 2


def test_an_in_place_upgrade_is_a_new_build(machine: Machine, one: Build) -> None:
    machine.install(one)
    before = started(machine, machine.link, one)

    one.change("drain.py", {"PACE = timedelta(seconds=3)": "PACE = timedelta(seconds=2)"})

    assert eventually(lambda: machine.status()["build"] != before["build"])
    assert machine.status()["pid"] == before["pid"]


def test_two_builds_used_in_turn_leave_the_drainer_alone(
    machine: Machine, one: Build, two: Build
) -> None:
    machine.install(one)
    before = started(machine, machine.link, one)

    for turn in range(TURNS):
        build = (one, two)[turn % 2]
        assert machine.run(build.script, "status", "bh_000000000001").returncode == 0
        assert machine.run(build.script, "sessions", "--read-only", "--json").returncode == 0

    assert machine.status()["started_at"] == before["started_at"]
    assert (len(machine.events("start")), machine.events("handover")) == (1, [])


def test_a_read_only_listing_by_a_new_build_starts_and_replaces_nothing(
    machine: Machine, one: Build
) -> None:
    machine.install(one)

    assert machine.run(machine.link, "sessions", "--read-only", "--json").returncode == 0

    assert (drainer_running(machine.env), machine.status()) == (False, {})


def test_a_build_that_fails_right_after_the_handover_is_tried_once_per_command(
    machine: Machine, one: Build, two: Build
) -> None:
    two.change(
        "drain.py",
        {"    conn = open_store(state_dir(env))\n": "    raise SystemExit('cannot open')\n"},
    )
    machine.install(one)
    started(machine, machine.link, one)

    machine.install(two)

    assert eventually(lambda: not drainer_running(machine.env))
    log = machine.state / "drain.log"
    assert log.read_text().count("cannot open") == 1
    assert state_of_all(machine) == [("pending", None)] * MESSAGES
    assert machine.run(machine.link, "status", "bh_000000000001").returncode == 0
    assert eventually(lambda: log.read_text().count("cannot open") == 2)
    machine.install(one)
    started(machine, machine.link, one)
    machine.reachable(True)
    assert eventually(lambda: len(machine.pushed()) == MESSAGES)
    assert machine.pushed() == ["body 1", "body 2", "body 3"]


def test_a_build_that_does_not_start_leaves_the_drainer_in_place(
    machine: Machine, one: Build, two: Build
) -> None:
    two.change("drain.py", {"import fcntl\n": "import fcntl\nimport not_there\n"})
    machine.install(one)
    before = started(machine, machine.link, one)

    machine.install(two)

    assert eventually(lambda: machine.status()["handover_error"])
    status = machine.status()
    assert (status["build"], status["started_at"]) == (before["build"], before["started_at"])
    assert "_drain --build exited 1" in str(status["handover_error"])
    machine.reachable(True)
    assert eventually(lambda: len(machine.pushed()) == MESSAGES)


def test_a_build_from_before_handovers_takes_over_when_it_is_installed_again(
    machine: Machine, one: Build, two: Build
) -> None:
    one.change("cli/__init__.py", BEFORE_HANDOVERS)
    machine.install(two)
    before = started(machine, machine.link, two)

    machine.install(one)

    assert eventually(lambda: machine.drains(one))
    assert machine.status()["pid"] == before["pid"]
    machine.reachable(True)
    assert eventually(lambda: len(machine.pushed()) == MESSAGES)
    assert machine.pushed() == ["body 1", "body 2", "body 3"]


def test_the_real_store_moves_to_the_installed_build_and_never_to_a_worktree(
    real_store: Machine, tmp_path: Path, one: Build, two: Build
) -> None:
    worktree = make_checkout(tmp_path / "worktree")
    path = os.pathsep.join([str(worktree.script.parent), real_store.env["PATH"]])
    real_store.install(two)

    done = real_store.run(one.script, "status", "bh_000000000001", env={"PATH": path})

    assert done.returncode == 0
    assert eventually(lambda: real_store.drains(two))
    assert real_store.status()["follows"] == str(real_store.link)
    worktree_file = worktree.root.parent / "src" / "bellhop" / "text.py"
    worktree_file.write_text(worktree_file.read_text() + "\nEDITED = True\n")
    assert not eventually(lambda: not real_store.drains(two), seconds=2)
    assert len(real_store.events("handover")) == 1


def test_a_link_on_path_that_leads_to_a_checkout_is_refused(
    real_store: Machine, tmp_path: Path, one: Build
) -> None:
    worktree = make_checkout(tmp_path / "worktree")
    point(real_store.link, worktree.script)

    assert real_store.run(one.script, "status", "bh_000000000001").returncode == 0

    assert eventually(lambda: real_store.status().get("handover_error"))
    assert real_store.drains(one)
    assert real_store.status()["handover_error"] == (
        f"{real_store.link} on PATH is not known to be an installed build"
    )
