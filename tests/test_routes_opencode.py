import itertools
import os
import sys
from pathlib import Path

import pytest

from bellhop.codes import RUNTIME_DIR_UNSAFE
from bellhop.errors import BellhopError, RuntimeDirAbsent
from bellhop.models import PushResult, Session
from bellhop.routes import opencode as opencode_route
from bellhop.routes.opencode import (
    MEMO_SECONDS,
    NO_GENERATION,
    NO_PID,
    OpenCodeProbes,
    OpenCodeRoute,
)
from conftest import (
    OPENCODE_CHILD,
    OPENCODE_ROOT_A,
    OPENCODE_ROOT_B,
    FakeOpenCodePlugin,
    opencode_plugin_server,
    opencode_session,
)


def stepping_probes(step: float) -> OpenCodeProbes:
    ticks = itertools.count()
    return OpenCodeProbes(clock=lambda: next(ticks) * step)


def test_two_roots_sharing_a_pid_are_probed_and_delivered_independently(short_tmp: Path) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin()
    fake.add_root(OPENCODE_ROOT_A, initial=[("msg_a0", "init A")])
    fake.add_root(OPENCODE_ROOT_B, initial=[("msg_b0", "init B")])
    root_a = opencode_session(OPENCODE_ROOT_A)
    root_b = opencode_session(OPENCODE_ROOT_B)
    missing = opencode_session("ses_missing_9999")
    route = OpenCodeRoute(lambda: runtime, OpenCodeProbes(clock=lambda: 0.0))

    with opencode_plugin_server(runtime, fake):
        assert route.reachable(root_a) is True
        assert route.reachable(root_b) is True
        assert route.reachable(missing) is False
        assert route.replaced(missing) is True
        assert route.replaced(root_a) is False

        res_a = route.push(root_a, "[bellhop bh_1 from s] for A", interrupt=False)
        res_b = route.push(root_b, "[bellhop bh_2 from s] for B", interrupt=True)

    assert res_a == PushResult("accepted", "queue", native_id="msg_000001")
    assert res_b == PushResult("accepted", "steer", native_id="msg_000002")
    assert fake.committed[OPENCODE_ROOT_A][-1] == {
        "id": "msg_000001",
        "text": "[bellhop bh_1 from s] for A",
    }
    assert fake.committed[OPENCODE_ROOT_B][-1] == {
        "id": "msg_000002",
        "text": "[bellhop bh_2 from s] for B",
    }
    assert [req[0] for req in fake.requests[:3]] == [
        f"probe {OPENCODE_ROOT_A}",
        f"probe {OPENCODE_ROOT_B}",
        "probe ses_missing_9999",
    ]


def test_child_archived_and_inactive_location_roots_fail_safely(short_tmp: Path) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin(active_dirs={"/work/one"})
    fake.add_root(OPENCODE_ROOT_A, directory="/work/one")
    fake.add_root(OPENCODE_CHILD, directory="/work/one", parent_id=OPENCODE_ROOT_A)
    fake.add_root("ses_archived_1", directory="/work/one", archived=True)
    fake.add_root("ses_other_dir_1", directory="/work/two")
    route = OpenCodeRoute(lambda: runtime, stepping_probes(MEMO_SECONDS))

    with opencode_plugin_server(runtime, fake):
        for sid, expected_word in (
            (OPENCODE_CHILD, "child"),
            ("ses_archived_1", "archived"),
            ("ses_other_dir_1", "does not serve location"),
        ):
            session = opencode_session(sid)
            assert route.reachable(session) is False
            assert expected_word in route.obstacle(session)
            assert route.replaced(session) is True
            pushed = route.push(session, "hi", interrupt=False)
            assert pushed.outcome == "rejected"


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="peer pid check")
def test_mismatched_listener_pid_is_rejected_before_writing(short_tmp: Path) -> None:
    runtime = short_tmp / "rt"
    wrong_pid = os.getpid() + 1
    fake = FakeOpenCodePlugin()
    fake.add_root(OPENCODE_ROOT_A)
    session = opencode_session(OPENCODE_ROOT_A, pid=wrong_pid)
    route = OpenCodeRoute(lambda: runtime, stepping_probes(MEMO_SECONDS))

    with opencode_plugin_server(runtime, fake, pid=wrong_pid):
        lookup = route.lookup(session)
        assert lookup.state == "broken"
        assert lookup.error_code is None
        assert "refused:" not in lookup.detail
        assert f"expected {wrong_pid}" in lookup.detail
        pushed = route.push(session, "must not be written", interrupt=False)

    assert pushed.outcome == "rejected"
    assert f"expected {wrong_pid}" in pushed.detail
    assert fake.requests == []


def test_unverifiable_peer_pid_fails_closed_before_writing(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin()
    fake.add_root(OPENCODE_ROOT_A)
    session = opencode_session(OPENCODE_ROOT_A)
    route = OpenCodeRoute(lambda: runtime, stepping_probes(MEMO_SECONDS))
    monkeypatch.setattr(opencode_route, "peer_pid", lambda _conn: None)

    with opencode_plugin_server(runtime, fake):
        lookup = route.lookup(session)
        assert lookup.state == "broken"
        assert lookup.error_code is None
        assert "cannot verify peer pid" in lookup.detail
        pushed = route.push(session, "must not be written", interrupt=False)

    assert pushed.outcome == "rejected"
    assert "cannot verify peer pid" in pushed.detail
    assert fake.requests == []


def test_checkpoint_and_confirm_swallow_unsafe_runtime_dir_and_reject_inconsistent_cursor(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = opencode_session(OPENCODE_ROOT_A)

    def unsafe() -> Path:
        raise BellhopError("runtime dir mode 0755", code=RUNTIME_DIR_UNSAFE)

    unsafe_route = OpenCodeRoute(unsafe, stepping_probes(MEMO_SECONDS))
    assert unsafe_route.checkpoint(session) is None
    assert unsafe_route.confirm(session, None, None, "env") is False

    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin()
    fake.add_root(OPENCODE_ROOT_A)
    route = OpenCodeRoute(lambda: runtime, stepping_probes(MEMO_SECONDS))
    monkeypatch.setattr(
        fake, "answer", lambda _h, _b: b'ok checkpoint {"count":3,"last_id":null}\n'
    )
    with opencode_plugin_server(runtime, fake):
        assert route.checkpoint(session) is None

    monkeypatch.setattr(
        fake, "answer", lambda _h, _b: b'ok checkpoint {"count":0,"last_id":"msg_1"}\n'
    )
    with opencode_plugin_server(runtime, fake):
        assert route.checkpoint(session) is None


def test_missing_pid_generation_or_invalid_session_id_fails_closed(short_tmp: Path) -> None:
    runtime = short_tmp / "rt"
    route = OpenCodeRoute(lambda: runtime, stepping_probes(MEMO_SECONDS))
    no_pid = Session(
        OPENCODE_ROOT_A,
        "b",
        "opencode",
        None,
        None,
        None,
        "idle",
        opencode_session().observed_at,
        None,
        None,
        None,
        None,
    )
    no_gen = opencode_session(OPENCODE_ROOT_A, started_at=None)
    bad_id = opencode_session("../evil")

    assert route.obstacle(no_pid) == NO_PID
    assert route.push(no_pid, "x", interrupt=False) == PushResult("busy", NO_PID)
    assert route.obstacle(no_gen) == NO_GENERATION
    assert route.push(no_gen, "x", interrupt=False) == PushResult("busy", NO_GENERATION)
    assert route.reachable(bad_id) is False
    assert route.replaced(bad_id) is True
    assert route.push(bad_id, "x", interrupt=False).outcome == "rejected"


def test_absent_socket_and_runtime_dir_report_unpublished(short_tmp: Path) -> None:
    runtime = short_tmp / "rt"
    runtime.mkdir(mode=0o700)
    session = opencode_session(OPENCODE_ROOT_A)
    route = OpenCodeRoute(lambda: runtime, stepping_probes(MEMO_SECONDS))

    assert route.reachable(session) is False
    assert "no bellhop plugin listens" in route.obstacle(session)
    assert route.push(session, "x", interrupt=False).outcome == "busy"

    def absent() -> Path:
        raise RuntimeDirAbsent(short_tmp / "missing")

    missing_route = OpenCodeRoute(absent, stepping_probes(MEMO_SECONDS))
    assert missing_route.reachable(session) is False
    assert "no bellhop plugin listens" in missing_route.obstacle(session)
    assert missing_route.push(session, "x", interrupt=False).outcome == "busy"


@pytest.mark.parametrize("mode", ["drop", "bad_json", "wrong_session"])
def test_unreadable_or_dropped_push_reply_is_unknown(short_tmp: Path, mode: str) -> None:
    runtime = short_tmp / "rt"
    fake = FakeOpenCodePlugin(deliver_mode=mode)
    fake.add_root(OPENCODE_ROOT_A)
    session = opencode_session(OPENCODE_ROOT_A)
    route = OpenCodeRoute(lambda: runtime, stepping_probes(MEMO_SECONDS))

    with opencode_plugin_server(runtime, fake):
        result = route.push(session, "hi", interrupt=False)

    assert result.outcome == "unknown"


def test_wire_mismatch_and_pid_mismatch_in_probe_are_broken(short_tmp: Path) -> None:
    runtime = short_tmp / "rt"
    session = opencode_session(OPENCODE_ROOT_A)
    route = OpenCodeRoute(lambda: runtime, stepping_probes(MEMO_SECONDS))

    old_wire = FakeOpenCodePlugin(wire=1)
    old_wire.add_root(OPENCODE_ROOT_A)
    with opencode_plugin_server(runtime, old_wire):
        assert route.reachable(session) is False
        assert "speaks bellhop wire 1" in route.obstacle(session)

    wrong_reported = FakeOpenCodePlugin(reported_pid=999999)
    wrong_reported.add_root(OPENCODE_ROOT_A)
    with opencode_plugin_server(runtime, wrong_reported):
        assert route.reachable(session) is False
        assert "answered for pid 999999" in route.obstacle(session)
