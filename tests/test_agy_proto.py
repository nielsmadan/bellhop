import http.server
import importlib.util
import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "agy_proto.py"
SPEC = importlib.util.spec_from_file_location("agy_proto_script", SCRIPT)
assert SPEC is not None
assert SPEC.loader is not None
agy_proto = importlib.util.module_from_spec(SPEC)
sys.modules["agy_proto_script"] = agy_proto
SPEC.loader.exec_module(agy_proto)


@pytest.fixture(autouse=True)
def _scrub_agy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("XDG_RUNTIME_DIR", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN"):
        monkeypatch.delenv(var, raising=False)


@dataclass
class RecordedRequest:
    path: str
    headers: dict[str, str]
    body: dict[str, object]


@dataclass
class FakeAgyServer:
    address: str
    requests: list[RecordedRequest] = field(default_factory=list)
    responder: Callable[[RecordedRequest], tuple[int, str]] | None = None


@pytest.fixture
def fake_server() -> Iterator[FakeAgyServer]:
    state = FakeAgyServer(address="")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw) if raw else {}
            req = RecordedRequest(
                path=self.path,
                headers={k.lower(): v for k, v in self.headers.items()},
                body=body,
            )
            state.requests.append(req)
            if state.responder is not None:
                status, response_body = state.responder(req)
            else:
                status, response_body = _default_response(req)
            payload = response_body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.address = f"127.0.0.1:{server.server_port}"
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _default_response(req: RecordedRequest) -> tuple[int, str]:
    if req.path == "/exa.language_server_pb.LanguageServerService/Heartbeat":
        return 200, "{}"
    if req.path == "/product.v1.ConversationService/ListConversations":
        return 200, json.dumps(
            {
                "conversations": [
                    {
                        "id": "conv-1",
                        "annotations": {"title": "Auth refactor"},
                        "state": {
                            "summary": "Fallback",
                            "runState": "RUN_STATE_IDLE",
                            "updateTime": "2026-12-17T10:00:00Z",
                        },
                    },
                    {
                        "id": "conv-2",
                        "annotations": {},
                        "state": {
                            "summary": "Fixing tests",
                            "runState": "RUN_STATE_RUNNING",
                            "updateTime": "2026-12-17T10:05:00Z",
                        },
                    },
                ]
            }
        )
    if req.path == "/product.v1.ConversationService/GetConversation":
        return 200, json.dumps(
            {
                "id": req.body.get("conversationId"),
                "annotations": {"title": "Auth refactor"},
                "state": {
                    "summary": "Fallback",
                    "runState": "RUN_STATE_RUNNING",
                    "updateTime": "2026-12-17T10:05:00Z",
                },
            }
        )
    if req.path == "/exa.language_server_pb.LanguageServerService/SendUserCascadeMessage":
        return 200, json.dumps(
            {
                "cascadeId": req.body.get("cascadeId"),
                "executionStatus": "EXECUTION_STATUS_QUEUED",
            }
        )
    return 404, json.dumps({"code": "not_found", "message": req.path})


def test_discover_strict_precedence_and_fallbacks(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg"
    home = tmp_path / "home"
    xdg_file = xdg / "antigravity-cli" / "cli-server.json"
    cli_file = home / ".gemini" / "antigravity-cli" / "cli-server.json"
    legacy_file = home / ".gemini" / "antigravity" / "cli-server.json"
    for path in (xdg_file, cli_file, legacy_file):
        path.parent.mkdir(parents=True)

    xdg_file.write_text(json.dumps({"port": 5111, "csrf_token": "xdg-val", "pid": 42}))
    cli_file.write_text(json.dumps({"httpAddress": "http://127.0.0.1:5222/", "csrfToken": "cli"}))
    legacy_file.write_text(json.dumps({"host": "::1", "httpPort": 5333, "token": "leg"}))

    env_all = {
        "HOME": str(home),
        "XDG_RUNTIME_DIR": str(xdg),
        "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:5444",
        "ANTIGRAVITY_CSRF_TOKEN": "env-val",
    }

    flag_val = "flag-val"
    assert agy_proto.discover(
        env_all,
        address="http://127.0.0.1:5555",
        server_json=cli_file,
        token=flag_val,
    ) == agy_proto.ServerEndpoint("127.0.0.1:5555", flag_val, "flag")

    assert agy_proto.discover(env_all, address="127.0.0.1:5555") == agy_proto.ServerEndpoint(
        "127.0.0.1:5555", "env-val", "flag"
    )

    assert agy_proto.discover(env_all, server_json=cli_file) == agy_proto.ServerEndpoint(
        "127.0.0.1:5222", "cli", str(cli_file)
    )

    assert agy_proto.discover(
        env_all, server_json=cli_file, token=flag_val
    ) == agy_proto.ServerEndpoint("127.0.0.1:5222", flag_val, str(cli_file))

    assert agy_proto.discover(env_all) == agy_proto.ServerEndpoint(
        "127.0.0.1:5444", "env-val", "env:ANTIGRAVITY_LS_ADDRESS"
    )

    env_files = {"HOME": str(home), "XDG_RUNTIME_DIR": str(xdg)}
    assert agy_proto.discover(env_files) == agy_proto.ServerEndpoint(
        "127.0.0.1:5111", "xdg-val", str(xdg_file), pid=42
    )

    xdg_file.unlink()
    assert agy_proto.discover(env_files) == agy_proto.ServerEndpoint(
        "127.0.0.1:5222", "cli", str(cli_file)
    )

    cli_file.unlink()
    assert agy_proto.discover(env_files) == agy_proto.ServerEndpoint(
        "[::1]:5333", "leg", str(legacy_file)
    )


def test_discover_ignores_relative_xdg_and_falls_through_corrupt_candidate(tmp_path: Path) -> None:
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    bad_xdg = xdg / "antigravity-cli" / "cli-server.json"
    good_home = home / ".gemini" / "antigravity-cli" / "cli-server.json"
    bad_xdg.parent.mkdir(parents=True)
    good_home.parent.mkdir(parents=True)
    bad_xdg.write_text("{corrupt")
    good_home.write_text(json.dumps({"port": 5666, "csrfToken": "ok"}))

    ep = agy_proto.discover({"HOME": str(home), "XDG_RUNTIME_DIR": str(xdg)})
    assert ep == agy_proto.ServerEndpoint("127.0.0.1:5666", "ok", str(good_home))

    rel_candidates = agy_proto.candidate_server_files({"HOME": str(home), "XDG_RUNTIME_DIR": "."})
    assert all(str(p).startswith(str(home)) for p in rel_candidates)


@pytest.mark.parametrize(
    ("address", "pattern"),
    [
        ("", r"empty server address"),
        ("   ", r"empty server address"),
        ("https://127.0.0.1:5111", r"unsupported scheme"),
        ("HTTPS://127.0.0.1:5111", r"unsupported scheme"),
        ("ws://127.0.0.1:5111", r"unsupported scheme"),
        ("127.0.0.1", r"missing port"),
        ("127.0.0.1:0", r"invalid port"),
        ("127.0.0.1:70000", r"invalid port"),
        ("127.0.0.1:abc", r"invalid port"),
        (":5111", r"invalid server address"),
        ("[::1", r"invalid server address"),
        ("127.0.0.1:5111/extra", r"invalid server address"),
        ("127.0.0.1:5111@127.0.0.1:80", r"userinfo is not allowed"),
        ("example.com:5111", r"refusing non-loopback"),
        ("127.0.0.1:5111\r\n", r"empty|invalid server address"),
    ],
)
def test_discover_rejects_invalid_addresses(tmp_path: Path, address: str, pattern: str) -> None:
    with pytest.raises(agy_proto.ProtoError, match=pattern):
        agy_proto.discover({"HOME": str(tmp_path)}, address=address)


def test_discover_server_json_errors(tmp_path: Path) -> None:
    empty_env = {"HOME": str(tmp_path)}
    with pytest.raises(agy_proto.ProtoError, match="no agy server found"):
        agy_proto.discover(empty_env)

    with pytest.raises(agy_proto.ProtoError, match="cannot read"):
        agy_proto.discover(empty_env, server_json=tmp_path / "missing.json")

    bad_keys = tmp_path / "bad_keys.json"
    bad_keys.write_text(json.dumps({"foo": "bar", "baz": 1, "port": True}))
    with pytest.raises(agy_proto.ProtoError, match="keys: baz, foo, port"):
        agy_proto.discover(empty_env, server_json=bad_keys)

    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(agy_proto.ProtoError, match="invalid UTF-8"):
        agy_proto.discover(empty_env, server_json=bad_utf8)

    bad_list = tmp_path / "list.json"
    bad_list.write_text("[]")
    with pytest.raises(agy_proto.ProtoError, match="expected JSON object"):
        agy_proto.discover(empty_env, server_json=bad_list)

    ep = agy_proto.ServerEndpoint("127.0.0.1:5111", "secret-val", "flag")
    assert "secret-val" not in repr(ep)


def test_heartbeat_and_csrf_header_exclusivity(fake_server: FakeAgyServer) -> None:
    ep = agy_proto.ServerEndpoint(fake_server.address, "secret-val", "flag", pid=99)
    assert agy_proto.heartbeat(ep) == {}
    req = fake_server.requests[-1]
    assert req.headers["content-type"] == "application/json"
    assert req.headers["connect-protocol-version"] == "1"
    assert req.headers["x-codeium-csrf-token"] == "secret-val"
    assert "x-antigravity-csrf-token" not in req.headers
    assert int(req.headers["connect-timeout-ms"]) == 5000

    ep_no_tok = agy_proto.ServerEndpoint(fake_server.address, "", "flag")
    agy_proto.heartbeat(ep_no_tok)
    req2 = fake_server.requests[-1]
    assert "x-codeium-csrf-token" not in req2.headers
    assert "x-antigravity-csrf-token" not in req2.headers


def test_list_and_get_conversations_contracts(fake_server: FakeAgyServer) -> None:
    ep = agy_proto.ServerEndpoint(fake_server.address, "secret-val", "flag")

    convs = agy_proto.list_conversations(ep, page_size=10, include_archived=True)
    assert convs == (
        agy_proto.Conversation(
            id="conv-1",
            title="Auth refactor",
            summary="Fallback",
            run_state="RUN_STATE_IDLE",
            update_time="2026-12-17T10:00:00Z",
        ),
        agy_proto.Conversation(
            id="conv-2",
            title="",
            summary="Fixing tests",
            run_state="RUN_STATE_RUNNING",
            update_time="2026-12-17T10:05:00Z",
        ),
    )
    assert agy_proto.is_busy("RUN_STATE_IDLE") is False
    assert agy_proto.is_busy("RUN_STATE_RUNNING") is True
    assert agy_proto.is_busy("RUN_STATE_CANCELLING") is True
    assert agy_proto.is_busy("RUN_STATE_UNKNOWN") is None

    list_req = fake_server.requests[-1]
    assert list_req.headers["x-antigravity-csrf-token"] == "secret-val"
    assert "x-codeium-csrf-token" not in list_req.headers
    assert list_req.body == {"pageSize": 10, "includeArchived": True}

    conv = agy_proto.get_conversation(ep, "conv-1")
    assert conv == agy_proto.Conversation(
        id="conv-1",
        title="Auth refactor",
        summary="Fallback",
        run_state="RUN_STATE_RUNNING",
        update_time="2026-12-17T10:05:00Z",
    )
    get_req = fake_server.requests[-1]
    assert get_req.headers["x-antigravity-csrf-token"] == "secret-val"
    assert get_req.body == {"conversationId": "conv-1"}


def test_parse_conversation_handles_wrapped_and_json_nulls() -> None:
    wrapped = {
        "conversation": {
            "id": "conv-w",
            "annotations": None,
            "state": {"summary": None, "runState": None, "updateTime": None},
        }
    }
    assert agy_proto.parse_conversation(wrapped) == agy_proto.Conversation(
        id="conv-w", title="", summary="", run_state="", update_time=""
    )
    assert agy_proto.parse_conversations({"conversations": None}) == ()
    with pytest.raises(agy_proto.ProtoError, match="expected list for conversations"):
        agy_proto.parse_conversations({"conversations": "bad"})


def test_send_message_strategies(fake_server: FakeAgyServer) -> None:
    ep = agy_proto.ServerEndpoint(fake_server.address, "secret-val", "flag")

    sent_idle = agy_proto.send_message(ep, "conv-1", "hello idle", mode="idle")
    assert sent_idle["cascadeId"] == "conv-1"
    idle_req = fake_server.requests[-1]
    assert idle_req.headers["x-codeium-csrf-token"] == "secret-val"
    assert "x-antigravity-csrf-token" not in idle_req.headers
    assert idle_req.body == {
        "cascadeId": "conv-1",
        "items": [{"text": "hello idle"}],
        "deliveryStrategy": "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE",
        "blocking": False,
    }

    agy_proto.send_message(ep, "conv-1", "hello now", mode="now", blocking=True)
    now_req = fake_server.requests[-1]
    assert now_req.headers["x-codeium-csrf-token"] == "secret-val"
    assert now_req.body == {
        "cascadeId": "conv-1",
        "items": [{"text": "hello now"}],
        "deliveryStrategy": "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION",
        "blocking": True,
    }


def test_rpc_error_and_validation_edges(fake_server: FakeAgyServer) -> None:
    ep = agy_proto.ServerEndpoint(fake_server.address, "tok", "flag")

    fake_server.responder = lambda _req: (403, '{"code":"permission_denied","message":"bad csrf"}')
    with pytest.raises(agy_proto.ProtoError, match=r"HTTP 403.*bad csrf") as exc_info:
        agy_proto.heartbeat(ep)
    assert exc_info.value.status == 403
    assert exc_info.value.body == '{"code":"permission_denied","message":"bad csrf"}'

    fake_server.responder = lambda _req: (204, "")
    with pytest.raises(agy_proto.ProtoError, match=r"HTTP 204: <empty>"):
        agy_proto.heartbeat(ep)

    fake_server.responder = lambda _req: (200, "")
    assert agy_proto.heartbeat(ep) == {}

    fake_server.responder = lambda _req: (200, "not-json")
    with pytest.raises(agy_proto.ProtoError, match="invalid JSON"):
        agy_proto.heartbeat(ep)

    fake_server.responder = lambda _req: (200, "[]")
    with pytest.raises(agy_proto.ProtoError, match="expected JSON object"):
        agy_proto.heartbeat(ep)

    with pytest.raises(agy_proto.ProtoError, match="timeout must be in"):
        agy_proto.heartbeat(ep, timeout=0.0)

    with pytest.raises(agy_proto.ProtoError, match="timeout must be in"):
        agy_proto.heartbeat(ep, timeout=float("nan"))

    with pytest.raises(agy_proto.ProtoError, match="timeout must be in"):
        agy_proto.heartbeat(ep, timeout=1e12)

    bad_tok_ep = agy_proto.ServerEndpoint(fake_server.address, "bad\r\ntok", "flag")
    with pytest.raises(agy_proto.ProtoError, match="control characters"):
        agy_proto.heartbeat(bad_tok_ep)

    non_latin_ep = agy_proto.ServerEndpoint(fake_server.address, "tok-\u2603", "flag")
    with pytest.raises(agy_proto.ProtoError, match="latin-1"):
        agy_proto.heartbeat(non_latin_ep)


def test_response_size_cap_and_server_file_guards(
    fake_server: FakeAgyServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ep = agy_proto.ServerEndpoint(fake_server.address, "tok", "flag")
    monkeypatch.setattr(agy_proto, "MAX_RESPONSE_BYTES", 8)
    fake_server.responder = lambda _req: (200, '{"big":"payload"}')
    with pytest.raises(agy_proto.ProtoError, match="exceeded 8 bytes"):
        agy_proto.heartbeat(ep)

    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    real_file = tmp_path / "real.json"
    real_file.write_text(json.dumps({"port": 5111}))
    symlink = tmp_path / "link.json"
    symlink.symlink_to(real_file)
    with pytest.raises(agy_proto.ProtoError, match="cannot read"):
        agy_proto.discover({"HOME": str(home)}, server_json=symlink)

    as_dir = tmp_path / "dir.json"
    as_dir.mkdir()
    with pytest.raises(agy_proto.ProtoError, match="not a regular file"):
        agy_proto.discover({"HOME": str(home)}, server_json=as_dir)

    monkeypatch.setattr(agy_proto, "MAX_SERVER_JSON_BYTES", 10)
    with pytest.raises(agy_proto.ProtoError, match="exceeds 10 bytes"):
        agy_proto.discover({"HOME": str(home)}, server_json=real_file)
    monkeypatch.undo()

    bad_tok = xdg / "antigravity-cli" / "cli-server.json"
    good_home = home / ".gemini" / "antigravity-cli" / "cli-server.json"
    bad_tok.parent.mkdir(parents=True)
    good_home.parent.mkdir(parents=True)
    bad_tok.write_text(json.dumps({"port": 5111, "csrfToken": "bad\ntok"}))
    good_home.write_text(json.dumps({"port": 5222, "csrfToken": "good"}))
    discovered = agy_proto.discover({"HOME": str(home), "XDG_RUNTIME_DIR": str(xdg)})
    assert discovered == agy_proto.ServerEndpoint("127.0.0.1:5222", "good", str(good_home))

    monkeypatch.setattr(agy_proto.os, "getuid", lambda: -1)
    with pytest.raises(agy_proto.ProtoError, match=r"no agy server found.*refusing file owned"):
        agy_proto.discover({"HOME": str(home), "XDG_RUNTIME_DIR": str(xdg)})


def test_cli_flag_positions_mutual_exclusion_and_raw_modes(
    fake_server: FakeAgyServer,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = {"HOME": str(tmp_path / "home")}

    assert agy_proto.main(["status", "--address", fake_server.address, "--raw"], env=env) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == {}
    assert err == ""

    assert (
        agy_proto.main(
            ["--address", fake_server.address, "get", "conv-1", "--token", "sub-val"],
            env=env,
        )
        == 0
    )
    out, err = capsys.readouterr()
    assert out == "id=conv-1 run_state=RUN_STATE_RUNNING busy=True title=Auth refactor\n"
    assert err == ""
    assert fake_server.requests[-1].headers["x-antigravity-csrf-token"] == "sub-val"

    fake_server.responder = lambda _req: (200, json.dumps({"conversations": "not-a-list"}))
    assert agy_proto.main(["list", "--address", fake_server.address, "--raw"], env=env) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == {"conversations": "not-a-list"}
    assert err == ""

    with pytest.raises(SystemExit) as exc_split:
        agy_proto.main(
            ["--address", fake_server.address, "status", "--server-json", str(tmp_path / "x")],
            env=env,
        )
    assert exc_split.value.code == 2

    with pytest.raises(SystemExit) as exc_send_raw:
        agy_proto.main(["send", "conv-1", "hi", "--raw"], env=env)
    assert exc_send_raw.value.code == 2

    fake_server.responder = lambda _req: (500, "err\x9b[31mred")
    assert agy_proto.main(["status", "--address", fake_server.address], env=env) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "\\x9b" in err


def test_cli_in_process_flags_raw_and_escaping(
    fake_server: FakeAgyServer,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = {
        "HOME": str(tmp_path / "home"),
        "ANTIGRAVITY_LS_ADDRESS": fake_server.address,
        "ANTIGRAVITY_CSRF_TOKEN": "cli-val",
    }

    assert agy_proto.main(["status"], env=env) == 0
    out, err = capsys.readouterr()
    assert out == f"ok address={fake_server.address} source=env:ANTIGRAVITY_LS_ADDRESS\n"
    assert err == ""

    fake_server.responder = lambda _req: (
        200,
        json.dumps(
            {
                "conversations": [
                    {
                        "id": "conv-x",
                        "annotations": {"title": "bad\ttab\nline"},
                        "state": {"runState": ""},
                    }
                ]
            }
        ),
    )
    assert agy_proto.main(["list", "--limit", "5", "--archived"], env=env) == 0
    out, err = capsys.readouterr()
    assert out == "conv-x\tUNKNOWN\tbad\\x09tab\\x0aline\n"
    assert err == ""
    assert fake_server.requests[-1].body == {"pageSize": 5, "includeArchived": True}

    fake_server.responder = lambda _req: (200, json.dumps({"unexpectedSchema": 123}))
    assert agy_proto.main(["get", "conv-x", "--raw"], env=env) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == {"unexpectedSchema": 123}
    assert err == ""


def test_cli_subprocess_end_to_end(fake_server: FakeAgyServer, tmp_path: Path) -> None:
    env = {
        "HOME": str(tmp_path / "home"),
        "ANTIGRAVITY_LS_ADDRESS": fake_server.address,
        "ANTIGRAVITY_CSRF_TOKEN": "cli-val",
    }

    sent = subprocess.run(
        (sys.executable, str(SCRIPT), "send", "conv-1", "ping from test", "--now"),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert sent.returncode == 0
    assert sent.stderr == ""
    assert json.loads(sent.stdout)["cascadeId"] == "conv-1"
    req = fake_server.requests[-1]
    assert req.headers["x-codeium-csrf-token"] == "cli-val"
    assert req.body == {
        "cascadeId": "conv-1",
        "items": [{"text": "ping from test"}],
        "deliveryStrategy": "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION",
        "blocking": False,
    }

    bad = subprocess.run(
        (sys.executable, str(SCRIPT), "--address", "https://127.0.0.1:9", "status"),
        capture_output=True,
        text=True,
        env={"HOME": str(tmp_path / "home")},
        check=False,
    )
    assert bad.returncode == 1
    assert bad.stdout == ""
    assert "agy-proto: unsupported scheme" in bad.stderr
