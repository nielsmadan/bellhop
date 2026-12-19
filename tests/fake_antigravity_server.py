import json
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal

TOKEN = "11111111-2222-4333-8444-555555555555"  # noqa: S105
CONVERSATIONS = "/product.v1.ConversationService/"
LANGUAGE_SERVER = "/exa.language_server_pb.LanguageServerService/"


@dataclass(frozen=True)
class Request:
    path: str
    headers: Mapping[str, str]
    body: Mapping[str, object]


type SendMode = Literal["reply", "drop", "garbage"]


@dataclass
class FakeAntigravity:
    port: int = 0
    conversations: frozenset[str] = frozenset()
    token: str = TOKEN
    send_status: int = 200
    send_body: str = "{}"
    send_delay: float = 0.0
    send_mode: SendMode = "reply"
    requests: list[Request] = field(default_factory=list)

    def sent(self) -> list[Mapping[str, object]]:
        return [r.body for r in self.requests if r.path.endswith("/SendUserCascadeMessage")]

    def answer(self, request: Request) -> tuple[int, str]:
        header = (
            "x-antigravity-csrf-token"
            if request.path.startswith(CONVERSATIONS)
            else "x-codeium-csrf-token"
        )
        if request.headers.get(header) != self.token:
            return 401, json.dumps({"code": "unauthenticated", "message": "invalid CSRF token"})
        if request.path == f"{CONVERSATIONS}GetConversation":
            conversation = str(request.body.get("conversationId"))
            if conversation not in self.conversations:
                missing = f"not_found: conversation {conversation} not found"
                return 404, json.dumps({"code": "not_found", "message": missing})
            state = {"runState": "RUN_STATE_IDLE"}
            return 200, json.dumps({"id": conversation, "state": state})
        if request.path == f"{LANGUAGE_SERVER}SendUserCascadeMessage":
            time.sleep(self.send_delay)
            return self.send_status, self.send_body
        return 404, json.dumps({"code": "not_found", "message": request.path})


@contextmanager
def antigravity_server(fake: FakeAntigravity) -> Iterator[FakeAntigravity]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            request = Request(
                self.path,
                {key.lower(): value for key, value in self.headers.items()},
                json.loads(raw) if raw else {},
            )
            fake.requests.append(request)
            status, body = fake.answer(request)
            sending = request.path.endswith("/SendUserCascadeMessage")
            if sending and fake.send_mode == "drop":
                return
            if sending and fake.send_mode == "garbage":
                self.wfile.write(b"NOT HTTP\r\n\r\n")
                return
            data = body.encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.port = server.server_port
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def publish(daemon: Path, pid: int, port: int, token: str = TOKEN) -> Path:
    daemon.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = daemon / f"cli_{port}.json"
    path.write_text(
        json.dumps(
            {
                "pid": pid,
                "httpsPort": 0,
                "httpPort": port,
                "lsVersion": "1.6.1",
                "csrfToken": token,
                "subclientType": "cli",
            }
        )
    )
    path.chmod(0o600)
    return path
