import json
import os
from pathlib import Path

import pytest

from bellhop.antigravity_rpc import (
    NEXT_INVOCATION,
    RESPONSE_LIMIT,
    WHEN_IDLE,
    Server,
    StatusError,
    Strategy,
    Unwritten,
    check_conversation,
    decode,
    parse_server,
    read_server,
    send,
    servers,
)
from bellhop.text import DETAIL_LIMIT
from conftest import ANTIGRAVITY_SESSION
from fake_antigravity_server import (
    TOKEN,
    FakeAntigravity,
    SendMode,
    antigravity_server,
    publish,
)


def server_json(**changes: object) -> str:
    fields: dict[str, object] = {"pid": 76041, "httpPort": 62049, "csrfToken": TOKEN}
    return json.dumps(fields | changes)


def test_a_server_file_gives_pid_port_and_token() -> None:
    found = parse_server(server_json())

    assert found == Server(76041, 62049, TOKEN)
    assert found is not None
    assert found.address == "127.0.0.1:62049"
    assert TOKEN not in repr(found)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        server_json(pid="76041"),
        server_json(pid=True),
        server_json(httpPort=0),
        server_json(httpPort=70000),
        server_json(csrfToken=""),
        server_json(csrfToken="bad token"),
        server_json(csrfToken="bad\ntoken"),
        server_json(csrfToken="tökén"),
    ],
)
def test_a_malformed_server_file_names_no_server(text: str) -> None:
    assert parse_server(text) is None


def test_servers_reads_every_well_formed_cli_file(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    publish(daemon, 100, 5000)
    publish(daemon, 200, 6000)
    (daemon / "cli_1000.json").write_text("not json")
    (daemon / "cli-server.json").write_text(server_json(pid=200, httpPort=7000))

    assert servers(daemon) == [Server(100, 5000, TOKEN), Server(200, 6000, TOKEN)]


def test_servers_lets_a_missing_directory_fail(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        servers(tmp_path / "missing")


def test_a_linked_or_shared_server_file_is_ignored(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    real = publish(daemon, 100, 5000)
    link = daemon / "cli_6000.json"
    link.symlink_to(real)
    hard = daemon / "cli_7000.json"
    os.link(real, hard)

    assert (read_server(link), read_server(hard)) == (None, None)


def test_check_conversation_asks_with_the_conversation_token() -> None:
    with antigravity_server(
        FakeAntigravity(conversations=frozenset({ANTIGRAVITY_SESSION}))
    ) as fake:
        check_conversation(Server(1, fake.port, TOKEN), ANTIGRAVITY_SESSION, timeout=1.0)

    request = fake.requests[0]
    assert request.path == "/product.v1.ConversationService/GetConversation"
    assert request.body == {"conversationId": ANTIGRAVITY_SESSION}
    assert request.headers["x-antigravity-csrf-token"] == TOKEN
    assert request.headers["connect-protocol-version"] == "1"


def test_an_unknown_conversation_is_a_status_error() -> None:
    with (
        antigravity_server(FakeAntigravity()) as fake,
        pytest.raises(StatusError, match="HTTP 404: not_found: conversation") as caught,
    ):
        check_conversation(Server(1, fake.port, TOKEN), ANTIGRAVITY_SESSION, timeout=1.0)

    assert caught.value.status == 404


@pytest.mark.parametrize("strategy", [NEXT_INVOCATION, WHEN_IDLE])
def test_send_names_the_delivery_strategy(strategy: Strategy) -> None:
    with antigravity_server(FakeAntigravity()) as fake:
        server = Server(1, fake.port, TOKEN)
        send(
            server, ANTIGRAVITY_SESSION, "[bellhop bh_1 from x] hi", strategy=strategy, timeout=1.0
        )

    assert fake.sent() == [
        {
            "cascadeId": ANTIGRAVITY_SESSION,
            "items": [{"text": "[bellhop bh_1 from x] hi"}],
            "deliveryStrategy": strategy,
            "blocking": False,
        }
    ]
    assert fake.requests[0].headers["x-codeium-csrf-token"] == TOKEN


def test_a_closed_port_is_unwritten() -> None:
    with antigravity_server(FakeAntigravity()) as fake:
        port = fake.port

    with pytest.raises(Unwritten, match=f"127.0.0.1:{port}: Connection refused"):
        send(Server(1, port, TOKEN), ANTIGRAVITY_SESSION, "hi", strategy=WHEN_IDLE, timeout=1.0)


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("drop", "SendUserCascadeMessage: RemoteDisconnected: "),
        ("garbage", "SendUserCascadeMessage: BadStatusLine: "),
    ],
)
def test_a_broken_reply_is_a_connection_error(mode: SendMode, message: str) -> None:
    with (
        antigravity_server(FakeAntigravity(send_mode=mode)) as fake,
        pytest.raises(ConnectionError, match=message) as caught,
    ):
        send(
            Server(1, fake.port, TOKEN),
            ANTIGRAVITY_SESSION,
            "hi",
            strategy=WHEN_IDLE,
            timeout=1.0,
        )

    assert type(caught.value) is ConnectionError


LONG = "x" * (DETAIL_LIMIT + 5)


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (500, b"plain failure\nsecond line", "M answered HTTP 500: plain failure"),
        (500, b"", "M answered HTTP 500: no body"),
        (503, b'{"code": "unavailable"}', 'M answered HTTP 503: {"code": "unavailable"}'),
        (400, b'{"message": "  bad  \\nmore"}', "M answered HTTP 400: bad"),
        (
            400,
            json.dumps({"message": LONG}).encode(),
            f"M answered HTTP 400: {LONG[:DETAIL_LIMIT]}…",
        ),
    ],
)
def test_decode_names_the_status_and_the_first_line_of_the_error(
    status: int, body: bytes, message: str
) -> None:
    with pytest.raises(StatusError) as caught:
        decode(status, body, "M")

    assert (str(caught.value), caught.value.status) == (message, status)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"[1]", "M answered with something other than a JSON object"),
        (b"{not json", "Expecting property name enclosed in double quotes"),
        (b" " * (RESPONSE_LIMIT + 1), f"M answered with more than {RESPONSE_LIMIT} bytes"),
    ],
)
def test_decode_refuses_a_reply_it_cannot_read(body: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        decode(200, body, "M")


def test_decode_reads_an_empty_reply_as_an_empty_object() -> None:
    assert decode(200, b"", "M") == {}
