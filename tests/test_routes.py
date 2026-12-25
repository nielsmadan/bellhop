import errno
import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from bellhop.errors import BellhopError
from bellhop.models import Binding
from bellhop.routes import RouteSetup, route_finder, session_sockets
from bellhop.routes.antigravity import AntigravityRoute, Lookups
from bellhop.routes.claude import ClaudeRoute, ClaudeSocketRoute
from bellhop.routes.codex import CodexRoute, Probes
from bellhop.routes.endpoint import EndpointRoute, Pongs
from bellhop.routes.fake import FakeRoute
from bellhop.transcripts import PlainTranscripts, ReaderSetup, reader_finder
from conftest import make_session

BINDING = Binding(
    "nanna", "codex", "live", "x1", None, None, None, 4242, None, "bind", None, datetime.now(UTC)
)


def unused() -> Path:
    raise AssertionError("the runtime directory is not needed here")


def test_the_real_finder_routes_every_harness(tmp_path: Path, short_tmp: Path) -> None:
    find = route_finder(
        RouteSetup(
            runtime_dir=lambda: short_tmp, codex_home=lambda session, binding: tmp_path / ".codex"
        )
    )
    bound = replace(BINDING, app_server_socket="/tmp/per-session.sock")
    pi = find(make_session("p1", harness="pi", pid=11), None)
    claude = find(make_session("c1", harness="claude", pid=22), None)

    assert isinstance(pi, EndpointRoute)
    assert isinstance(claude, ClaudeRoute)
    assert isinstance(claude.relay, EndpointRoute)
    assert (pi.name, pi.socket(make_session("p1", harness="pi", pid=11))) == (
        "pi-extension",
        short_tmp / "pi-11.sock",
    )
    assert (claude.name, claude.relay.socket(make_session("c1", harness="claude", pid=22))) == (
        "claude-relay",
        short_tmp / "claude-22.sock",
    )
    assert find(make_session("x1", harness="codex"), None) == CodexRoute(
        tmp_path / ".codex" / "app-server-control" / "app-server-control.sock"
    )
    assert find(make_session("x1", harness="codex"), bound) == CodexRoute(
        Path("/tmp/per-session.sock")
    )
    antigravity = find(make_session("a1", harness="antigravity"), None)
    assert antigravity == AntigravityRoute(None)


def test_antigravity_routes_from_one_finder_share_their_lookups(tmp_path: Path) -> None:
    setup = RouteSetup(
        runtime_dir=lambda: tmp_path, antigravity_daemon_dir=lambda session: tmp_path / "daemon"
    )
    find = route_finder(setup)
    first = find(make_session("a1", harness="antigravity"), None)
    second = find(make_session("a2", harness="antigravity"), None)

    assert isinstance(first, AntigravityRoute)
    assert isinstance(second, AntigravityRoute)
    assert first.lookups is second.lookups is setup.antigravity_lookups


def test_the_fake_route_takes_outcomes_in_order_and_logs_pushes(tmp_path: Path) -> None:
    config = tmp_path / "routes.json"
    log = tmp_path / "pushes.jsonl"
    config.write_text(json.dumps({"log": str(log), "default": {"outcomes": ["busy", "accepted"]}}))
    find = route_finder(RouteSetup(runtime_dir=unused, fake_routes=config))
    session = make_session("s1")

    first = find(session, None)
    assert first is not None
    assert first.push(session, "one", interrupt=False).outcome == "busy"
    second = find(session, None)
    assert second is not None
    assert second.push(session, "two", interrupt=True).outcome == "accepted"
    assert [json.loads(line)["text"] for line in log.read_text().splitlines()] == ["one", "two"]


def test_the_fake_route_can_be_absent_per_session(tmp_path: Path) -> None:
    config = tmp_path / "routes.json"
    config.write_text(json.dumps({"sessions": {"s1": {"none": True}}}))

    setup = RouteSetup(runtime_dir=unused, fake_routes=config)
    assert route_finder(setup)(make_session("s1"), None) is None


def test_an_echoing_fake_route_writes_the_transcript_the_plain_reader_reads(tmp_path: Path) -> None:
    transcript = tmp_path / "t.txt"
    transcript.write_text("before [bellhop bh_1 from x]\n")
    session = make_session("s1", transcript_path=transcript)
    reader = PlainTranscripts()
    offset = reader.size(session)
    assert offset is not None

    FakeRoute(echo=True).push(session, "[bellhop bh_1 from enki] hi", interrupt=False)

    assert reader.contains(session, "[bellhop bh_1 from", since=offset) is True
    assert reader.contains(session, "[bellhop bh_2 from", since=0) is False
    assert isinstance(
        reader_finder(ReaderSetup(tmp_path, fake=True))(session, None), PlainTranscripts
    )


def test_only_links_into_codex_s_socket_directory_count_as_session_servers(tmp_path: Path) -> None:
    daemons = tmp_path / f"codex-daemon-{os.getuid()}"
    daemons.mkdir()
    (tmp_path / "codex-11.sock").symlink_to(daemons / "abc")
    (tmp_path / "codex-22.sock").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "codex-33.sock").touch()
    (tmp_path / "claude-44.sock").symlink_to(daemons / "def")

    assert session_sockets(lambda: tmp_path) == (tmp_path / "codex-11.sock",)


def test_a_runtime_dir_that_cannot_be_used_has_no_session_servers() -> None:
    def refuse() -> Path:
        raise BellhopError("runtime directory /x is not a directory", code="runtime_dir_unsafe")

    assert session_sockets(refuse) == ()


@pytest.mark.parametrize("harness", ["claude", "pi"])
@pytest.mark.parametrize("err", [errno.EPERM, errno.EACCES])
def test_endpoint_route_records_refusal_only_for_own_socket_eperm_or_eacces(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, harness: str, err: int
) -> None:
    refused: list[str] = []
    route = EndpointRoute(
        harness, f"{harness}-route", lambda: short_tmp, Pongs(on_refusal=refused.append)
    )
    session = make_session("s1", harness=harness, pid=42)
    sock = short_tmp / f"{harness}-42.sock"
    sock.touch()

    def deny(self: Any, address: Any) -> None:
        raise PermissionError(err, os.strerror(err))

    monkeypatch.setattr("socket.socket.connect", deny)
    monkeypatch.setattr("bellhop.errors.own_unix_socket", lambda path: path == sock)

    assert route.reachable(session) is False
    assert len(refused) == 1
    assert str(sock) in refused[0]

    refused.clear()
    assert route.push(session, "hi", interrupt=False).outcome == "busy"
    assert len(refused) == 1


@pytest.mark.parametrize(
    ("err", "own"),
    [(errno.ENOENT, False), (errno.ECONNREFUSED, True), (errno.EACCES, False)],
)
def test_endpoint_route_ignores_gone_refused_conn_and_foreign_sockets(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, err: int, own: bool
) -> None:
    refused: list[str] = []
    route = EndpointRoute("pi", "pi-extension", lambda: short_tmp, Pongs(on_refusal=refused.append))
    session = make_session("s1", harness="pi", pid=42)
    sock = short_tmp / "pi-42.sock"
    sock.touch()

    def fail_connect(self: Any, address: Any) -> None:
        raise OSError(err, os.strerror(err))

    monkeypatch.setattr("socket.socket.connect", fail_connect)
    monkeypatch.setattr("bellhop.errors.own_unix_socket", lambda path: own)

    assert route.reachable(session) is False
    assert route.push(session, "hi", interrupt=False).outcome == "busy"
    assert refused == []


def test_claude_socket_route_records_refusal_on_connect_and_ignores_other_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_dir = tmp_path / ".claude"
    sessions = claude_dir / "sessions"
    sessions.mkdir(parents=True)
    claude_dir.chmod(0o700)
    sessions.chmod(0o700)
    (claude_dir / "settings.json").write_text(json.dumps({"crossSessionInbound": "accept"}))
    sock = tmp_path / "42.sock"
    sock.touch()
    sid = "11111111-1111-1111-1111-111111111111"
    (sessions / "42.json").write_text(
        json.dumps({"pid": 42, "sessionId": sid, "messagingSocketPath": str(sock)})
    )
    monkeypatch.setattr("bellhop.routes.claude.owned_socket", lambda path: path.resolve())
    monkeypatch.setattr("bellhop.errors.own_unix_socket", lambda path: True)

    refused: list[str] = []
    route = ClaudeSocketRoute(lambda _: claude_dir, on_refusal=refused.append)
    session = make_session(sid, harness="claude", pid=42)

    def fail_with(err: int) -> None:
        def fail_connect(self: Any, address: Any) -> None:
            raise OSError(err, os.strerror(err))

        monkeypatch.setattr("socket.socket.connect", fail_connect)

    fail_with(errno.ECONNREFUSED)
    assert route.push(session, "hi", interrupt=False).outcome == "busy"
    assert refused == []

    fail_with(errno.EPERM)
    assert route.push(session, "hi", interrupt=False).outcome == "busy"
    assert len(refused) == 1
    assert "Operation not permitted" in refused[0]


def test_claude_socket_route_ignores_eacces_on_foreign_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_dir = tmp_path / ".claude"
    sessions = claude_dir / "sessions"
    sessions.mkdir(parents=True)
    settings = claude_dir / "settings.json"
    settings.write_text("{}")

    def deny_read(self: Path, *args: Any, **kwargs: Any) -> str:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))

    monkeypatch.setattr(Path, "read_text", deny_read)
    own_box = [False]
    monkeypatch.setattr("bellhop.routes.claude.own_path", lambda path: own_box[0])

    refused: list[str] = []
    route = ClaudeSocketRoute(lambda _: claude_dir, on_refusal=refused.append)
    session = make_session("11111111-1111-1111-1111-111111111111", harness="claude", pid=42)

    assert route.reachable(session) is False
    assert refused == []

    own_box[0] = True
    assert route.reachable(session) is False
    assert len(refused) == 1
    assert str(settings) in refused[0]


def test_codex_route_records_refusal_only_for_own_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = tmp_path / "codex.sock"
    sock.touch()
    tmp_path.chmod(0o700)
    monkeypatch.setattr("bellhop.codex_rpc.owned_socket", lambda path: path.resolve())

    def deny(self: Any, address: Any) -> None:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr("socket.socket.connect", deny)

    refused: list[str] = []
    own_box = [True]
    monkeypatch.setattr("bellhop.errors.own_unix_socket", lambda path: own_box[0])
    route = CodexRoute(sock, Probes(on_refusal=refused.append))
    session = make_session("t1", harness="codex", pid=42)
    assert route.reachable(session) is False
    assert len(refused) == 1

    # Foreign-owned socket is not a drainer refusal.
    refused.clear()
    own_box[0] = False
    route2 = CodexRoute(sock, Probes(on_refusal=refused.append))
    assert route2.reachable(session) is False
    assert refused == []


def test_antigravity_route_records_refusal_on_loopback_or_daemon_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    (daemon / "cli_9999.json").write_text(
        json.dumps({"pid": 42, "httpPort": 9999, "csrfToken": "tok"})
    )
    session = make_session("ag1", harness="antigravity", pid=42)

    refused: list[str] = []
    route = AntigravityRoute(daemon, Lookups(on_refusal=refused.append))

    def fail_connect(self: Any) -> None:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr("http.client.HTTPConnection.connect", fail_connect)
    assert route.reachable(session) is False
    assert len(refused) == 1

    # Connection refused (dead server) is not a drainer refusal.
    refused.clear()

    def conn_refused(self: Any) -> None:
        raise ConnectionRefusedError(errno.ECONNREFUSED, os.strerror(errno.ECONNREFUSED))

    monkeypatch.setattr("http.client.HTTPConnection.connect", conn_refused)
    route2 = AntigravityRoute(daemon, Lookups(on_refusal=refused.append))
    assert route2.reachable(session) is False
    assert refused == []

    # Permission denied listing daemon dir is also a refusal.
    def deny_scandir(path: Any) -> Any:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))

    monkeypatch.setattr("os.scandir", deny_scandir)
    route3 = AntigravityRoute(daemon, Lookups(on_refusal=refused.append))
    assert route3.reachable(session) is False
    assert len(refused) == 1
