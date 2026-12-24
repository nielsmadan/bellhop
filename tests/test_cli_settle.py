import pytest

from bellhop.cli import main
from conftest import ALPHA, Bell, FakeTmux, check_golden, payload_message

AGENT = """
tmux_socket = "bellhop-test"

[agents.enki]
harness = "claude"
cwd = "{work}"
command = ["/opt/fleet/claude"]
"""


def send(bell: Bell, text: str, *options: str) -> dict[str, object]:
    _, payload = bell.run("send", ALPHA, text, "--from", "enki", *options)
    return payload_message(payload)


def busy(bell: Bell) -> None:
    bell.route(ALPHA, queues_until_idle=False, busy=True)


def test_settle_reads_what_waits_and_reports_every_known_id(bell: Bell) -> None:
    delivered = send(bell, "delivered")
    busy(bell)
    waiting = send(bell, "waiting")
    held = send(bell, "held", "--urgency", "hold")
    asked = [str(m["id"]) for m in (waiting, held, delivered)]

    code, payload = bell.run("settle", *asked, "bh_ffffffffffff")

    assert code == 0
    assert [(m["id"], m["state"]) for m in payload["messages"]] == list(
        zip(asked, ["read", "read", "sent"], strict=True)
    )
    assert payload["warnings"] == ["unknown message id bh_ffffffffffff"]
    check_golden("settle", payload)


def test_the_log_shows_the_state_settle_left_a_message_in(bell: Bell) -> None:
    busy(bell)
    waiting = str(send(bell, "waiting")["id"])

    delivered = str(send(bell, "delivered", "--urgency", "hold")["id"])
    bell.run("inbox", "--target", ALPHA)

    bell.run("settle", waiting, delivered)
    _, payload = bell.run("log", waiting)
    _, other = bell.run("log", delivered)

    untouched = other["events"]
    assert isinstance(untouched, list)
    assert [e["state"] for e in untouched if e["event"] == "message"] == ["pending"]
    events = payload["events"]
    assert isinstance(events, list)
    assert [e["state"] for e in events if e["event"] == "message"] == ["pending", "read"]


def test_settle_takes_many_ids_at_once_and_again(bell: Bell) -> None:
    busy(bell)
    ids = [str(send(bell, f"item {n}")["id"]) for n in range(60)]

    _, first = bell.run("settle", *ids)
    code, again = bell.run("settle", *ids)

    assert code == 0
    assert [m["id"] for m in first["messages"]] == ids
    assert {m["state"] for m in first["messages"]} == {"read"}
    assert again == first


def test_settle_of_only_unknown_ids_succeeds(bell: Bell) -> None:
    code, payload = bell.run("settle", "bh_ffffffffffff")

    assert (code, payload["messages"]) == (0, [])
    assert payload["warnings"] == ["unknown message id bh_ffffffffffff"]


def test_settle_prints_a_line_per_message(bell: Bell, capsys: pytest.CaptureFixture[str]) -> None:
    busy(bell)
    waiting = str(send(bell, "waiting")["id"])

    assert main(["settle", waiting]) == 0

    assert capsys.readouterr().out == f"{waiting} read -> {ALPHA} (settled before delivery)\n"


def test_a_repeated_key_of_a_settled_message_pushes_nothing(bell: Bell) -> None:
    busy(bell)
    sent = send(bell, "once", "--key", "k")
    bell.run("settle", str(sent["id"]))
    bell.route(ALPHA)

    replay = send(bell, "once", "--key", "k")

    assert (replay["id"], replay["state"]) == (sent["id"], "read")
    assert bell.pushes() == []


def test_a_settled_message_does_not_hold_back_a_younger_one(bell: Bell) -> None:
    busy(bell)
    older = send(bell, "older")
    bell.run("settle", str(older["id"]))
    bell.route(ALPHA)

    younger = send(bell, "younger")

    assert younger["state"] == "sent"
    assert [push["text"].split("] ")[1] for push in bell.pushes()] == ["younger"]


def test_a_settled_hold_leaves_the_inbox(bell: Bell) -> None:
    held = send(bell, "held", "--urgency", "hold")
    bell.run("settle", str(held["id"]))

    _, taken = bell.run("inbox", "--target", "alpha")

    assert taken["messages"] == []


def test_settle_needs_no_hooklinesinker_and_rechecks_no_transcript(bell: Bell) -> None:
    bell.route(ALPHA, echo=True)
    sent = send(bell, "echoed")
    calls = bell.hls.calls()
    bell.hls.fail(1, "boom")

    code, payload = bell.run("settle", str(sent["id"]))

    assert (code, payload["messages"][0]["state"], payload["warnings"]) == (0, "sent", [])
    assert bell.hls.calls() == calls


def test_settle_starts_no_drainer_when_nothing_is_left(
    bell: Bell, drainer_starts: list[str]
) -> None:
    busy(bell)
    sent = send(bell, "waiting")
    drainer_starts.clear()

    bell.run("settle", str(sent["id"]))

    assert drainer_starts == []


def test_settle_starts_the_drainer_only_once_the_message_is_read(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy(bell)
    older = send(bell, "older")
    send(bell, "younger")
    seen: list[list[object]] = []
    monkeypatch.setattr(
        "bellhop.cli.context.start_drainer",
        lambda env: seen.append([m["state"] for m in bell.stored()]),
    )

    bell.run("settle", str(older["id"]))

    assert seen == [["read", "pending"]]


def test_settle_leaves_the_message_that_starts_an_agent_and_takes_the_one_behind_it(
    bell: Bell, fake_tmux: FakeTmux
) -> None:
    work = bell.tmp / "work"
    work.mkdir()
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(AGENT.format(work=work))
    _, first = bell.run("send", "enki", "start on this", "--wake", "--from", "x")
    _, queued = bell.run("send", "enki", "and this", "--wake", "--from", "x")
    ids = [str(payload_message(p)["id"]) for p in (first, queued)]

    _, payload = bell.run("settle", *ids)

    assert [(m["state"], m["route"]) for m in payload["messages"]] == [
        ("pending", "launch"),
        ("read", "none"),
    ]
    assert fake_tmux.sessions() == ["enki"]
