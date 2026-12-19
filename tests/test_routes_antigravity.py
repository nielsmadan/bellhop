import itertools
from pathlib import Path

import pytest

from bellhop.antigravity_rpc import NEXT_INVOCATION, WHEN_IDLE
from bellhop.models import PushOutcome, PushResult, Session
from bellhop.routes.antigravity import MEMO_SECONDS, NO_DIRECTORY, AntigravityRoute, Lookups
from conftest import ANTIGRAVITY_PID, ANTIGRAVITY_SESSION, make_session
from fake_antigravity_server import FakeAntigravity, SendMode, antigravity_server, publish

SESSION = make_session(ANTIGRAVITY_SESSION, harness="antigravity", pid=ANTIGRAVITY_PID)
KNOWN = frozenset({ANTIGRAVITY_SESSION})


def stepping_lookups(step: float) -> Lookups:
    ticks = itertools.count()
    return Lookups(clock=lambda: next(ticks) * step)


def route_in(daemon: Path | None, lookups: Lookups | None = None) -> AntigravityRoute:
    return AntigravityRoute(daemon, lookups or stepping_lookups(MEMO_SECONDS))


def unpublished(daemon: Path) -> str:
    return (
        f"no agy server file in {daemon} names pid {ANTIGRAVITY_PID}; only an interactive agy "
        "session publishes one (print, stream-json and --no-server sessions publish none)"
    )


def test_a_published_session_that_knows_the_conversation_is_reachable(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    route = route_in(daemon)
    with antigravity_server(FakeAntigravity(conversations=KNOWN)) as fake:
        publish(daemon, ANTIGRAVITY_PID, fake.port)
        answering = route.reachable(SESSION)
        other = route.reachable(make_session("other", harness="antigravity", pid=ANTIGRAVITY_PID))
    gone = route.reachable(SESSION)

    assert (answering, other, gone) == (True, False, False)


def test_reachable_and_obstacle_share_one_lookup_within_the_memo(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    route = route_in(daemon, Lookups(clock=lambda: 0.0))
    with antigravity_server(FakeAntigravity(conversations=KNOWN)) as fake:
        publish(daemon, ANTIGRAVITY_PID, fake.port)
        route.reachable(SESSION)
        reason = route.obstacle(SESSION)
        route.push(SESSION, "hi", interrupt=False)

    paths = [request.path.rsplit("/", 1)[1] for request in fake.requests]
    assert paths == ["GetConversation", "SendUserCascadeMessage"]
    assert reason == f"agy's language server at 127.0.0.1:{fake.port} answers for this session"


def test_each_conversation_of_a_pid_has_its_own_lookup(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    route = route_in(daemon, Lookups(clock=lambda: 0.0))
    other = make_session("other", harness="antigravity", pid=ANTIGRAVITY_PID)
    with antigravity_server(FakeAntigravity(conversations=KNOWN)) as fake:
        publish(daemon, ANTIGRAVITY_PID, fake.port)
        found = (route.reachable(SESSION), route.reachable(other))

    assert found == (True, False)


def test_a_missing_daemon_directory_means_no_session_published_a_server(tmp_path: Path) -> None:
    daemon = tmp_path / "absent"

    assert route_in(daemon).obstacle(SESSION) == unpublished(daemon)


def test_a_session_without_a_server_file_says_which_sessions_publish_one(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    publish(daemon, 999, 5000)
    route = route_in(daemon)

    assert route.reachable(SESSION) is False
    assert route.obstacle(SESSION) == unpublished(daemon)


def test_an_unreadable_daemon_directory_is_named_as_the_obstacle(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    publish(daemon, ANTIGRAVITY_PID, 5000)
    daemon.chmod(0)
    try:
        reason = route_in(daemon).obstacle(SESSION)
    finally:
        daemon.chmod(0o700)

    assert reason == f"cannot list {daemon}: Permission denied; bellhop needs to read it"


@pytest.mark.parametrize(
    ("session", "daemon", "reason"),
    [
        (
            make_session(ANTIGRAVITY_SESSION, harness="antigravity", pid=None),
            Path("/x"),
            "hooklinesinker reports no pid for this antigravity session",
        ),
        (SESSION, None, NO_DIRECTORY),
    ],
)
def test_an_obstacle_and_a_push_name_what_is_missing(
    session: Session, daemon: Path | None, reason: str
) -> None:
    route = route_in(daemon)

    assert route.obstacle(session) == reason
    assert route.push(session, "hi", interrupt=False) == PushResult("busy", reason)


def test_an_obstacle_names_a_server_that_refuses_or_is_gone(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    route = route_in(daemon)
    with antigravity_server(FakeAntigravity(token="other")) as fake:  # noqa: S106
        publish(daemon, ANTIGRAVITY_PID, fake.port)
        refused = route.obstacle(SESSION)
    gone = route.obstacle(SESSION)

    address = f"127.0.0.1:{fake.port}"
    assert refused == (
        f"agy's language server at {address} refused: "
        "GetConversation answered HTTP 401: invalid CSRF token"
    )
    assert gone == (
        f"agy's language server at {address} did not answer: {address}: Connection refused"
    )


@pytest.mark.parametrize(("interrupt", "strategy"), [(False, WHEN_IDLE), (True, NEXT_INVOCATION)])
def test_a_push_queues_until_idle_or_joins_the_next_invocation(
    tmp_path: Path, interrupt: bool, strategy: str
) -> None:
    daemon = tmp_path / "daemon"
    with antigravity_server(FakeAntigravity()) as fake:
        publish(daemon, ANTIGRAVITY_PID, fake.port)
        result = route_in(daemon).push(SESSION, "[bellhop bh_1 from x] hi", interrupt=interrupt)

    assert result == PushResult("accepted", f"SendUserCascadeMessage {strategy}")
    assert [body["deliveryStrategy"] for body in fake.sent()] == [strategy]


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(400, "rejected"), (404, "rejected"), (499, "rejected"), (500, "busy"), (503, "busy")],
)
def test_an_http_error_maps_to_its_outcome(
    tmp_path: Path, status: int, outcome: PushOutcome
) -> None:
    daemon = tmp_path / "daemon"
    body = '{"code": "x", "message": "it went wrong"}'
    with antigravity_server(FakeAntigravity(send_status=status, send_body=body)) as fake:
        publish(daemon, ANTIGRAVITY_PID, fake.port)
        result = route_in(daemon).push(SESSION, "hi", interrupt=False)

    assert result == PushResult(
        outcome, f"SendUserCascadeMessage answered HTTP {status}: it went wrong"
    )


def test_a_push_without_a_server_file_waits(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    daemon.mkdir()

    result = route_in(daemon).push(SESSION, "hi", interrupt=False)

    assert result == PushResult("busy", unpublished(daemon))


def test_a_push_to_a_closed_port_waits(tmp_path: Path) -> None:
    daemon = tmp_path / "daemon"
    with antigravity_server(FakeAntigravity()) as fake:
        publish(daemon, ANTIGRAVITY_PID, fake.port)
    result = route_in(daemon).push(SESSION, "hi", interrupt=False)

    address = f"127.0.0.1:{fake.port}"
    assert result == PushResult(
        "busy", f"agy's language server is not reachable: {address}: Connection refused"
    )


def test_a_push_without_a_reply_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bellhop.routes.antigravity.PUSH_SECONDS", 0.2)
    daemon = tmp_path / "daemon"
    with antigravity_server(FakeAntigravity(send_delay=0.6)) as fake:
        publish(daemon, ANTIGRAVITY_PID, fake.port)
        result = route_in(daemon).push(SESSION, "hi", interrupt=False)

    assert result == PushResult("unknown", "no reply within 0.2s")


@pytest.mark.parametrize(
    ("send_body", "send_mode", "detail"),
    [
        (
            "[]",
            "reply",
            (
                "the reply could not be read: "
                "SendUserCascadeMessage answered with something other than a JSON object"
            ),
        ),
        (
            "{}",
            "drop",
            (
                "connection dropped after the write: SendUserCascadeMessage: "
                "RemoteDisconnected: Remote end closed connection without response"
            ),
        ),
    ],
)
def test_a_push_whose_reply_is_lost_is_unknown(
    tmp_path: Path, send_body: str, send_mode: SendMode, detail: str
) -> None:
    daemon = tmp_path / "daemon"
    fake = FakeAntigravity(send_body=send_body, send_mode=send_mode)
    with antigravity_server(fake):
        publish(daemon, ANTIGRAVITY_PID, fake.port)
        result = route_in(daemon).push(SESSION, "hi", interrupt=False)

    assert result == PushResult("unknown", detail)
