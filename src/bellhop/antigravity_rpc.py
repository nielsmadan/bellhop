import http.client
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatch
from http import HTTPStatus
from pathlib import Path
from typing import Literal

from bellhop.files import read_private
from bellhop.text import first_line, reason

CONVERSATIONS = "product.v1.ConversationService"
LANGUAGE_SERVER = "exa.language_server_pb.LanguageServerService"
CSRF_HEADERS: Mapping[str, str] = {
    CONVERSATIONS: "x-antigravity-csrf-token",
    LANGUAGE_SERVER: "x-codeium-csrf-token",
}
SERVER_FILES = "cli_*.json"
HOST = "127.0.0.1"
FILE_LIMIT = 64 << 10
RESPONSE_LIMIT = 4 << 20
MAX_PID = 1 << 31
MAX_PORT = 65535
type Strategy = Literal[
    "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION", "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE"
]
NEXT_INVOCATION: Strategy = "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION"
WHEN_IDLE: Strategy = "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE"


class StatusError(Exception):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class Unwritten(ConnectionError):
    pass


@dataclass(frozen=True)
class Server:
    pid: int
    port: int
    token: str = field(repr=False)

    @property
    def address(self) -> str:
        return f"{HOST}:{self.port}"


def _number(value: object, low: int, high: int) -> int | None:
    return value if type(value) is int and low <= value <= high else None


def _token(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value if value.isascii() and value.isprintable() and " " not in value else None


def parse_server(text: str) -> Server | None:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    pid = _number(data.get("pid"), 1, MAX_PID)
    port = _number(data.get("httpPort"), 1, MAX_PORT)
    token = _token(data.get("csrfToken"))
    if pid is None or port is None or token is None:
        return None
    return Server(pid, port, token)


def read_server(path: Path) -> Server | None:
    try:
        return parse_server(read_private(path, FILE_LIMIT))
    except OSError:
        return None


def server_files(daemon_dir: Path) -> list[Path]:
    with os.scandir(daemon_dir) as entries:
        return sorted(Path(e.path) for e in entries if fnmatch(e.name, SERVER_FILES))


def servers(daemon_dir: Path) -> list[Server]:
    found = (read_server(path) for path in server_files(daemon_dir))
    return [server for server in found if server is not None]


def headers(server: Server, service: str, *, timeout: float) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "Connect-Timeout-Ms": str(max(1, int(timeout * 1000))),
        CSRF_HEADERS[service]: server.token,
    }


def error_message(body: str) -> str:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return first_line(body) or "no body"
    message = data.get("message") if isinstance(data, dict) else None
    return first_line(message) if isinstance(message, str) else first_line(body)


def decode(status: int, body: bytes, method: str) -> dict[str, object]:
    if len(body) > RESPONSE_LIMIT:
        raise ValueError(f"{method} answered with more than {RESPONSE_LIMIT} bytes")
    text = body.decode("utf-8", errors="replace")
    if status != HTTPStatus.OK:
        raise StatusError(f"{method} answered HTTP {status}: {error_message(text)}", status)
    data = json.loads(text) if text.strip() else {}
    if isinstance(data, dict):
        return data
    raise ValueError(f"{method} answered with something other than a JSON object")


def call(
    server: Server,
    service: str,
    method: str,
    payload: Mapping[str, object],
    *,
    timeout: float,
) -> dict[str, object]:
    connection = http.client.HTTPConnection(HOST, server.port, timeout=timeout)
    try:
        try:
            connection.connect()
        except OSError as error:
            raise Unwritten(f"{server.address}: {reason(error)}") from error
        connection.request(
            "POST",
            f"/{service}/{method}",
            body=json.dumps(payload).encode(),
            headers=headers(server, service, timeout=timeout),
        )
        response = connection.getresponse()
        return decode(response.status, response.read(RESPONSE_LIMIT + 1), method)
    except http.client.HTTPException as error:
        raise ConnectionError(f"{method}: {type(error).__name__}: {error}") from error
    finally:
        connection.close()


def check_conversation(server: Server, conversation: str, *, timeout: float) -> None:
    call(
        server,
        CONVERSATIONS,
        "GetConversation",
        {"conversationId": conversation},
        timeout=timeout,
    )


def send(
    server: Server, conversation: str, text: str, *, strategy: Strategy, timeout: float
) -> None:
    payload = {
        "cascadeId": conversation,
        "items": [{"text": text}],
        "deliveryStrategy": strategy,
        "blocking": False,
    }
    call(server, LANGUAGE_SERVER, "SendUserCascadeMessage", payload, timeout=timeout)
