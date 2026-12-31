import errno
import fcntl
import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from bellhop.cli import main
from bellhop.cli.context import Context
from bellhop.cli.launching import wait_for_start
from bellhop.cli.presentation import print_json as real_print_json
from bellhop.drain import Deps, State, tick
from bellhop.identity import Proc
from bellhop.launch import (
    START_FAILED,
    Progress,
    agent_lock,
    claude_mcp_config,
    start_checker,
)
from bellhop.models import Binding, Harness
from bellhop.routes.fake import FakeRoute
from bellhop.store import (
    ABANDONED_DETAIL,
    begin_start,
    claim_wake,
    connect,
    finish_start,
    finish_wake_started,
    get_binding,
    get_message,
    get_messages,
    launch_message,
)
from bellhop.tmux import Place, Tmux, TmuxTimeout
from conftest import (
    ALPHA,
    BETA,
    CLAUDE_TRUST,
    NOW,
    STARTED,
    Bell,
    FakeTmux,
    check_golden,
    make_message,
    make_session,
    payload_message,
)

SID = "11111111-2222-4333-8444-555555555555"
CALLER_SECRETS = {
    "CLAUDE_CODE_MESSAGING_SOCKET": "/tmp/cc-socks/1.sock",
    "CLAUDE_CODE_MESSAGING_TOKEN": "t0ken",
    "CLAUDE_CODE_SESSION_ID": "caller-session",
    "CLAUDE_CONFIG_DIR": "/caller/claude",
    "CODEX_HOME": "/caller/codex",
    "CODEX_THREAD_ID": "caller-thread",
    "PI_CODING_AGENT_DIR": "/caller/pi",
    "PI_SESSION_ID": "caller-pi",
    "ANTIGRAVITY_CONVERSATION_ID": "caller-agy",
    "ANTHROPIC_API_KEY": "sk-1",
    "OPENAI_API_KEY": "sk-2",
    "GH_TOKEN": "gh-1",
    "SSH_AUTH_SOCK": "/agent.sock",
    "TMUX": "/tmp/tmux-501/default,1,0",
    "LANG": "en_US.UTF-8",
    "LC_CTYPE": "UTF-8",
    "TMPDIR": "/tmp/u",
}


AGENTS = """
tmux_socket = "bellhop-test"

[agents.enki]
harness = "claude"
cwd = "{work}"
command = ["/opt/fleet/claude"]
env = {{ CLAUDE_CONFIG_DIR = "/fleet/cc" }}

[agents.ninurta]
harness = "claude"
cwd = "{work}"
command = ["/opt/fleet/claude"]

[agents.nanna]
harness = "codex"
cwd = "{work}"
command = ["/opt/fleet/codex"]
env = {{ CODEX_HOME = "/fleet/codex" }}

[agents.utu]
harness = "pi"
"""


@pytest.fixture
def agents(bell: Bell, fake_tmux: FakeTmux) -> Iterator[Bell]:
    work = bell.tmp / "work"
    work.mkdir()
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(AGENTS.format(work=work))
    yield bell


def binding_row(bell: Bell) -> dict[str, object]:
    _, payload = bell.run("agents")
    row = next(row for row in payload["agents"] if row["agent"] == "enki")
    binding = row["binding"]
    assert isinstance(binding, dict)
    return binding


def stored_binding(bell: Bell) -> Binding | None:
    conn = connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    try:
        return get_binding(conn, "enki")
    finally:
        conn.close()


def test_a_wake_starts_a_stopped_agent_in_its_own_tmux_session_and_returns_at_once(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    began = time.monotonic()
    code, payload = agents.run("send", "enki", "look at $(this)", "--wake", "--from", "x")
    took = time.monotonic() - began

    message = payload_message(payload)
    binding = stored_binding(agents)
    assert binding is not None
    argv = fake_tmux.argv("enki")
    assert (code, message["state"], message["route"], took < 2) == (0, "pending", "launch", True)
    assert argv[argv.index("/opt/fleet/claude") :] == [
        "/opt/fleet/claude",
        "--session-id",
        binding.session_id,
        "--mcp-config",
        str(claude_mcp_config()),
        "--",
        f"[bellhop {message['id']} from x] look at $(this)",
    ]
    assert (binding.state, binding.cause, binding.tmux_target) == (
        "starting",
        "send --wake from x",
        f"-S {fake_tmux.directory / 'socket'} enki:%0",
    )
    check_golden("send-wake", payload)


@pytest.mark.parametrize("pane_env", [True, False])
def test_the_launched_agent_gets_none_of_the_callers_session_or_key_variables(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch, pane_env: bool
) -> None:
    monkeypatch.setattr("bellhop.launch.supports_pane_env", lambda: pane_env)
    own = ("HOME", "PATH", "XDG_", "BELLHOP_", "FAKE_")
    for name in [name for name in os.environ if not name.startswith(own)]:
        monkeypatch.delenv(name)
    cache_home = agents.tmp / "cache-home"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    for name, value in CALLER_SECRETS.items():
        monkeypatch.setenv(name, value)

    agents.run("send", "enki", "hi", "--wake")

    argv = fake_tmux.argv("enki")
    start = 4 if pane_env else 2
    names = {arg.split("=", 1)[0] for arg in argv[start : argv.index("/opt/fleet/claude")]}
    assert argv[:2] == ["/usr/bin/env", "-i"]
    assert names == {
        "HOME",
        "PATH",
        "LANG",
        "LC_CTYPE",
        "TMPDIR",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "BELLHOP_RUNTIME_DIR",
        "BELLHOP_HOOKLINESINKER",
        "TERM",
        "CLAUDE_CONFIG_DIR",
    }
    assert f"XDG_CACHE_HOME={cache_home}" in argv
    assert "CLAUDE_CONFIG_DIR=/fleet/cc" in argv
    secrets = set(CALLER_SECRETS) - {"LANG", "LC_CTYPE", "TMPDIR"}
    assert secrets.isdisjoint(fake_tmux.client_env())


def test_wake_without_env_split_still_starts_cleanly(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bellhop.launch.supports_pane_env", lambda: False)
    code, payload = agents.run("send", "enki", "hi", "--wake", "--from", "x")
    argv = fake_tmux.argv("enki")
    assert (code, payload_message(payload)["route"]) == (0, "launch")
    assert argv[:2] == ["/usr/bin/env", "-i"]
    assert argv[2].startswith("BELLHOP_")
    assert argv[argv.index("/opt/fleet/claude") + 1] == "--session-id"


def test_a_live_agent_is_not_started_again(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    agents.run("bind", "enki")

    code, sent = agents.run("send", "enki", "hi", "--wake")
    _, launched = agents.run("launch", "enki", "--prompt", "again")

    assert (code, payload_message(sent)["state"], payload_message(launched)["state"]) == (
        0,
        "sent",
        "sent",
    )
    assert launched["agent"]["binding"]["state"] == "live"
    assert fake_tmux.calls() == []


def test_a_dead_binding_is_replaced_by_a_new_start(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    agents.run("bind", "enki")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setattr("bellhop.cli.context.process_table", dict)

    _, payload = agents.run("send", "enki", "hi", "--wake")

    assert (payload_message(payload)["route"], fake_tmux.sessions()) == ("launch", ["enki"])
    assert binding_row(agents)["state"] == "starting"


def test_a_failed_start_makes_the_next_wake_fail_fast_and_launch_retries(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    agents.run("send", "enki", "first", "--wake")
    conn = connect(agents.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    fake_tmux.show(CLAUDE_TRUST)
    check = start_checker(
        conn, lambda s, b: FakeRoute(), lambda socket: Tmux(socket, fake_tmux.executable)
    )
    deps = Deps(
        conn,
        list,
        lambda s, b: None,
        lambda s, b: None,
        dict,
        lambda: NOW,
        lambda s: None,
        check,
    )
    tick(deps, State())
    conn.close()

    code, failed = agents.run("send", "enki", "second", "--wake")
    retry_code, retried = agents.run("launch", "enki", "--no-wait", "--cause", "ci failed")

    socket = fake_tmux.directory / "socket"
    detail = (
        f"{START_FAILED}: stopped at the trust-folder screen; attach with: "
        f"tmux -S {socket} attach -t =enki"
    )
    assert (code, failed["error"]["code"]) == (1, "launch_failed")
    assert failed["error"]["message"] == (
        f"cannot wake 'enki': {detail}; run `bellhop launch enki` to retry"
    )
    assert (
        retry_code,
        retried["agent"]["binding"]["state"],
        retried["agent"]["binding"]["cause"],
    ) == (
        0,
        "starting",
        "ci failed",
    )
    assert fake_tmux.sessions() == ["enki", "enki-2"]
    assert [(m["state"], m["detail"]) for m in agents.stored()] == [
        ("sent", f"outcome unknown; {detail}"),
        ("failed", detail),
    ]
    check_golden("send-wake-failed", failed, {str(socket): "<tmux-socket>"})
    check_golden(
        "launch-started", retried, {retried["agent"]["binding"]["session_id"]: "<session-id>"}
    )


def test_a_tmux_that_refuses_the_session_fails_the_launch_and_its_message(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    fake_tmux.refuse()

    code, payload = agents.run("send", "enki", "hi", "--wake")

    assert (code, payload["error"]["code"], payload_message(payload)["state"]) == (
        1,
        "launch_failed",
        "failed",
    )
    assert binding_row(agents)["detail"] == (
        f"{START_FAILED}: tmux new-session failed: fake: server refused"
    )


def test_three_close_wakes_make_one_start_and_deliver_in_order(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)
    threads = [
        threading.Thread(target=main, args=(["send", "enki", f"m{n}", "--wake", "--json"],))
        for n in range(3)
    ]
    with agent_lock(os.environ, "enki"):
        for thread in threads:
            thread.start()
        time.sleep(1.0)
        waiting = [thread.is_alive() for thread in threads]
    for thread in threads:
        thread.join(30)
    agents.capsys.readouterr()
    assert waiting == [True, True, True]

    conn = connect(agents.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    route = FakeRoute()
    session = make_session(SID)

    def ready(binding: Binding, sessions: object, now: object) -> Progress:
        return Progress(
            "ready",
            "",
            replace(binding, state="live", session_id=SID, pid=4242, process_started_at=STARTED),
        )

    deps = Deps(
        conn,
        lambda: [session],
        lambda s, b: route,
        lambda s, b: None,
        lambda: {4242: Proc(4242, 1, STARTED)},
        lambda: NOW,
        lambda s: None,
        ready,
    )
    state = State()
    tick(deps, state)
    deps = replace(
        deps,
        now=lambda: NOW + timedelta(seconds=5),
        sessions=lambda: [replace(session, observed_at=NOW + timedelta(seconds=5))],
    )
    tick(deps, state)
    stored = get_messages(conn, [str(m["id"]) for m in agents.stored()])
    conn.close()

    assert fake_tmux.sessions() == ["enki"]
    assert fake_tmux.commands().count("new-session") == 1
    assert [(m.route, m.state) for m in stored] == [
        ("launch", "sent"),
        ("fake", "sent"),
        ("fake", "sent"),
    ]
    assert [text.split("] ", 1)[1] for _, text, _ in route.pushes] == [m.body for m in stored[1:]]


def test_launch_waits_until_the_drainer_has_the_agent_live(
    agents: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bellhop.cli.launching.LAUNCH_POLL_SECONDS", 0.02)
    database = agents.tmp / "state-home" / "bellhop" / "bellhop.sqlite"

    def drainer() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if database.exists():
                conn = connect(database)
                binding = get_binding(conn, "enki")
                if binding is not None and binding.tmux_target is not None:
                    live = replace(binding, state="live", pid=4242, process_started_at=STARTED)
                    finish_start(conn, binding, live, NOW)
                    conn.close()
                    return
                conn.close()
            time.sleep(0.01)

    helper = threading.Thread(target=drainer)
    helper.start()
    code, payload = agents.run("launch", "enki", "--prompt", "hello")
    helper.join(10)

    session_id = payload["agent"]["binding"]["session_id"]
    assert (code, payload["agent"]["binding"]["state"], payload_message(payload)["state"]) == (
        0,
        "live",
        "sent",
    )
    check_golden("launch-live", payload, {session_id: "<session-id>"})


def test_launch_refuses_an_agent_that_is_not_configured(agents: Bell) -> None:
    code, payload = agents.run("launch", "nobody")

    assert (code, payload["error"]["code"]) == (3, "target_not_found")


def test_a_failed_wait_reports_launch_failed_with_the_message(
    agents: Bell, monkeypatch: pytest.MonkeyPatch, fake_tmux: FakeTmux
) -> None:
    fake_tmux.refuse()

    code, payload = agents.run("launch", "enki", "--prompt", "hello")

    assert (code, payload["error"]["code"], payload_message(payload)["state"]) == (
        1,
        "launch_failed",
        "failed",
    )
    check_golden("launch-failed", payload)


def test_a_wake_waits_for_the_agents_lock(agents: Bell, fake_tmux: FakeTmux) -> None:
    with agent_lock(os.environ, "enki"):
        waker = threading.Thread(target=main, args=(["send", "enki", "hi", "--wake", "--json"],))
        waker.start()
        waker.join(1.0)
        during = (waker.is_alive(), fake_tmux.sessions())
    waker.join(30)
    agents.capsys.readouterr()

    assert (during, fake_tmux.sessions()) == ((True, []), ["enki"])


@pytest.mark.parametrize(
    "second",
    [
        ("launch", "enki", "--prompt", "second", "--no-wait", "--from", "ops"),
        ("send", "enki", "second", "--wake", "--from", "ops"),
    ],
)
def test_a_wake_reuses_the_start_that_finished_while_it_waited_for_the_lock(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch, second: tuple[str, ...]
) -> None:
    agents.sessions()
    table: dict[int, Proc] = {}
    monkeypatch.setattr("bellhop.cli.context.process_table", lambda: dict(table))
    flock = fcntl.flock

    def finish_first_launch(fd: int, operation: int) -> None:
        monkeypatch.setattr(fcntl, "flock", flock)
        code, _ = agents.run("launch", "enki", "--no-wait")
        assert code == 0
        session = finish_enki_start(agents)
        agents.sessions(agents.record("claude", session, "enki"))
        table[4242] = Proc(4242, 1, STARTED)
        flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", finish_first_launch)

    code, payload = agents.run(*second)

    assert fake_tmux.sessions() == ["enki"]
    message = payload_message(payload)
    binding = stored_binding(agents)
    assert binding is not None and binding.state == "live"
    assert (code, message["state"], message["route"]) == (0, "sent", "fake")
    assert agents.pushes() == [
        {
            "session_id": binding.session_id,
            "text": f"[bellhop {message['id']} from ops] second",
            "interrupt": False,
        }
    ]


def test_a_wake_keeps_the_binding_that_went_live_during_its_snapshot(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents.sessions()
    code, _ = agents.run("launch", "enki", "--no-wait")
    assert code == 0

    def snapshot_before_agent_went_live() -> dict[int, Proc]:
        finish_enki_start(agents)
        return {}

    monkeypatch.setattr("bellhop.cli.context.process_table", snapshot_before_agent_went_live)

    code, payload = agents.run("send", "enki", "second", "--wake")

    assert fake_tmux.sessions() == ["enki"]
    message = payload_message(payload)
    binding = stored_binding(agents)
    assert binding is not None and binding.state == "live"
    assert (code, message["state"], message["route"]) == (0, "pending", "none")


def test_a_held_message_never_starts_the_agent(agents: Bell, fake_tmux: FakeTmux) -> None:
    code, payload = agents.run("send", "enki", "later", "--urgency", "hold", "--wake")

    assert (code, payload_message(payload)["urgency"], payload_message(payload)["route"]) == (
        0,
        "hold",
        "none",
    )
    assert fake_tmux.calls() == []


def test_a_codex_wake_runs_the_session_wrapper_and_records_its_app_server(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    _, payload = agents.run("send", "nanna", "hi", "--wake", "--from", "x")

    argv = fake_tmux.argv("nanna")
    wrapper = argv.index("_codex_session") - 4
    conn = connect(agents.tmp / "state-home" / "bellhop" / "bellhop.sqlite")
    binding = get_binding(conn, "nanna")
    conn.close()
    assert binding is not None
    socket = str(binding.app_server_socket)
    assert argv[wrapper : wrapper + 6] == [
        sys.executable,
        "-I",
        "-m",
        "bellhop",
        "_codex_session",
        socket,
    ]
    assert argv[-4:] == [
        "/opt/fleet/codex",
        "--remote",
        f"unix://{socket}",
        f"[bellhop {payload_message(payload)['id']} from x] hi",
    ]
    assert "CODEX_HOME=/fleet/codex" in argv


def test_launching_an_agent_without_a_command_is_a_config_error(agents: Bell) -> None:
    code, payload = agents.run("launch", "utu")

    assert (code, payload["error"]["code"]) == (2, "invalid_config")


def test_launching_an_unknown_agent_suggests_close_names(agents: Bell) -> None:
    _, payload = agents.run("launch", "enkii")

    assert payload["error"]["candidates"] == ["enki"]


def test_launch_prints_where_the_agent_runs(
    agents: Bell, fake_tmux: FakeTmux, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["launch", "enki", "--no-wait", "--prompt", "hi", "--from", "ops"])

    first, second = capsys.readouterr().out.splitlines()
    assert (
        code,
        first.split()[:2],
        first.endswith(f"(tmux -S {fake_tmux.directory / 'socket'} enki:%0)"),
    ) == (
        0,
        ["enki", "starting"],
        True,
    )
    assert second.startswith("bh_") and second.endswith(" pending -> enki")


def test_a_launch_prompt_takes_its_sender_and_key_and_a_repeat_starts_nothing(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    _, first = agents.run(
        "launch", "enki", "--no-wait", "--prompt", "hi", "--from", "ops", "--key", "k1"
    )
    _, again = agents.run(
        "launch", "enki", "--no-wait", "--prompt", "hi", "--from", "ops", "--key", "k1"
    )

    assert (payload_message(first)["sender"], payload_message(again)["id"]) == (
        "ops",
        payload_message(first)["id"],
    )
    assert fake_tmux.commands().count("new-session") == 1
    assert again["warnings"] == []


def test_a_launch_key_reused_for_another_prompt_says_so(agents: Bell) -> None:
    _, first = agents.run("launch", "enki", "--no-wait", "--prompt", "hi", "--key", "k1")

    _, again = agents.run("launch", "enki", "--no-wait", "--prompt", "bye", "--key", "k1")

    stored_id = payload_message(first)["id"]
    assert again["warnings"] == [
        f"key 'k1' is already stored for {stored_id} with another target or text"
    ]


def test_a_wake_that_starts_its_agent_warns_that_confirm_does_not_wait(agents: Bell) -> None:
    _, payload = agents.run("send", "enki", "hi", "--wake", "--confirm", "5")

    assert payload["warnings"] == ["--confirm does not wait for a message that starts its agent"]


def test_every_start_kicks_the_drainer_even_after_the_command_already_did(
    agents: Bell, drainer_starts: list[str]
) -> None:
    agents.run("send", "enki", "first", "--wake")
    agents.run("send", "ninurta", "second", "--wake")

    assert len(drainer_starts) == 3


def test_waiting_for_a_start_gives_up_with_a_warning(agents: Bell) -> None:
    agents.run("launch", "enki", "--no-wait")
    ctx = Context(dict(os.environ))
    ticks = iter(range(0, 1000, 10))
    try:
        binding = wait_for_start(
            ctx, "enki", seconds=30, clock=lambda: float(next(ticks)), sleep=lambda s: None
        )
    finally:
        ctx.close()

    assert (binding is not None and binding.state, ctx.warnings) == (
        "starting",
        ["'enki' is still starting after 30s"],
    )


def test_a_tmux_client_never_follows_the_callers_tmux(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMUX", "/tmp/tmux-501/default,1,0")
    monkeypatch.setenv("TMUX_PANE", "%9")

    agents.run("send", "enki", "hi", "--wake")

    assert ["ENV TMUX"] not in [call[-1:] for call in fake_tmux.calls()]
    assert fake_tmux.sessions() == ["enki"]


def database(bell: Bell) -> sqlite3.Connection:
    return connect(bell.tmp / "state-home" / "bellhop" / "bellhop.sqlite")


def finish_enki_start(bell: Bell) -> str:
    with closing(database(bell)) as conn:
        starting = get_binding(conn, "enki")
        assert starting is not None and starting.session_id is not None
        live = replace(starting, state="live", pid=4242, process_started_at=STARTED)
        assert finish_start(conn, starting, live, datetime.now(UTC))
        return starting.session_id


def stale_start(bell: Bell, agent: str, harness: Harness, *, opened: bool) -> str:
    conn = database(bell)
    old = datetime.now(UTC) - timedelta(minutes=5)
    target = f"-L bellhop-test {agent}:%0" if opened else None
    binding = Binding(
        agent, harness, "starting", None, None, None, None, None, target, "launch", None, old
    )
    message = make_message(77, target_kind="agent", target=agent, route="launch", created_at=old)
    begin_start(conn, binding, message, old)
    if opened:
        conn.execute(
            "UPDATE messages SET detail = 'prompt passed to tmux' WHERE id = ?", (message.id,)
        )
        conn.commit()
    conn.close()
    return message.id


@pytest.mark.parametrize(("agent", "harness"), [("enki", "claude"), ("nanna", "codex")])
@pytest.mark.parametrize(
    ("opened", "state", "detail"),
    [
        (True, "sent", f"outcome unknown; {ABANDONED_DETAIL}"),
        (False, "failed", ABANDONED_DETAIL),
    ],
)
def test_a_launch_over_a_stale_start_settles_the_old_prompt_and_keeps_one_new_one(
    agents: Bell, agent: str, harness: Harness, opened: bool, state: str, detail: str
) -> None:
    old = stale_start(agents, agent, harness, opened=opened)

    _, payload = agents.run("launch", agent, "--prompt", "again", "--no-wait")

    conn = database(agents)
    [before] = get_messages(conn, [old])
    current = launch_message(conn, agent)
    conn.close()
    assert (before.state, before.detail) == (state, detail)
    assert current is not None and current.id == payload_message(payload)["id"]


@pytest.mark.parametrize(
    ("agent_config", "reason"),
    [
        ("", "it has no command to start it with"),
        (
            'unavailable = "paused: the provider is out until 14:00"',
            "paused: the provider is out until 14:00",
        ),
        (
            'cwd = "/no/such/dir"\ncommand = ["/opt/fleet/claude"]',
            "its cwd /no/such/dir is not a directory",
        ),
        ('command = ["/opt/fleet/claude"]', "there is no tmux on PATH or at the system locations"),
    ],
)
def test_a_wake_that_cannot_start_stores_its_message_and_leaves_the_binding(
    bell: Bell, monkeypatch: pytest.MonkeyPatch, agent_config: str, reason: str
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'[agents.enki]\nharness = "claude"\n{agent_config}\n')
    monkeypatch.setattr("bellhop.launch.tmux_executable", lambda env: None)

    code, payload = bell.run("send", "enki", "hi", "--wake")
    launch_code, launched = bell.run("launch", "enki")

    assert (code, payload_message(payload)["state"], payload["warnings"]) == (
        0,
        "pending",
        [f"cannot launch 'enki': {reason}; the message waits"],
    )
    assert (launch_code, launched["error"]["code"]) == (2, "invalid_config")
    assert reason in launched["error"]["message"]
    _, listed = bell.run("agents")
    assert [row["binding"] for row in listed["agents"]] == [None]
    if "cwd" in agent_config:
        check_golden("send-wake-cannot-launch", payload)


def test_agent_with_both_command_and_unavailable_ignores_unavailable_on_launch(
    bell: Bell, fake_tmux: FakeTmux
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[agents.enki]\nharness = "claude"\ncommand = ["/opt/fleet/claude"]\n'
        'unavailable = "paused"\n'
        '[agents.other]\nharness = "claude"\ncommand = ["/opt/fleet/claude"]\n'
    )

    code, payload = bell.run("send", "enki", "hi", "--wake")
    assert (code, payload_message(payload)["state"], payload["warnings"]) == (0, "pending", [])
    assert fake_tmux.argv("enki")[0] == "/usr/bin/env"

    other_code, other_payload = bell.run("send", "other", "hi", "--wake")
    assert (other_code, payload_message(other_payload)["state"]) == (0, "pending")


def test_a_body_ending_in_a_semicolon_reaches_the_agent_whole(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    _, payload = agents.run("send", "enki", "run make;", "--wake", "--from", "x")

    assert (
        fake_tmux.argv("enki")[-1] == f"[bellhop {payload_message(payload)['id']} from x] run make;"
    )


@pytest.mark.parametrize(("early", "state"), [(False, "starting"), (True, "failed")])
def test_a_new_session_that_times_out_is_looked_up_before_it_is_called_failed(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch, early: bool, state: str
) -> None:
    monkeypatch.setattr("bellhop.tmux.TMUX_SECONDS", 0.5)
    if early:
        fake_tmux.hang_before_starting()
    else:
        fake_tmux.hang()

    _, payload = agents.run("send", "enki", "hi", "--wake")

    binding = stored_binding(agents)
    assert binding is not None
    assert binding.state == state
    if early:
        assert (payload["error"]["code"], payload_message(payload)["state"]) == (
            "launch_failed",
            "sent",
        )
        assert "attach with: tmux -L bellhop-test attach -t =enki" in str(binding.detail)
    else:
        assert binding.tmux_target == f"-S {fake_tmux.directory / 'socket'} enki:%0"


def test_bind_waits_for_a_start_and_refuses_while_it_runs(
    agents: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents.run("send", "enki", "hi", "--wake")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)

    code, payload = agents.run("bind", "enki")

    assert (code, payload["error"]["code"], payload["error"]["message"]) == (
        1,
        "binding_conflict",
        "'enki' is starting; wait for it to go live, or run `bellhop launch enki`",
    )


def test_a_repeated_launch_key_answers_in_launch_s_shape(agents: Bell) -> None:
    agents.run("launch", "enki", "--no-wait", "--prompt", "hi", "--key", "k9")

    _, again = agents.run("launch", "enki", "--no-wait", "--prompt", "hi", "--key", "k9")

    assert (again["agent"]["agent"], again["agent"]["binding"]["state"]) == ("enki", "starting")


def test_a_list_sessions_timeout_stores_the_wake_without_touching_the_binding(
    agents: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hung(self: Tmux) -> set[str]:
        raise TmuxTimeout("tmux list-sessions gave no answer within 5s", code="launch_failed")

    monkeypatch.setattr(Tmux, "session_names", hung)

    _, payload = agents.run("send", "enki", "hi", "--wake")

    assert (payload_message(payload)["state"], stored_binding(agents), payload["warnings"]) == (
        "pending",
        None,
        ["cannot launch 'enki': tmux list-sessions gave no answer within 5s; the message waits"],
    )


def test_a_new_session_timeout_whose_lookup_also_fails_is_outcome_unknown(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bellhop.tmux.TMUX_SECONDS", 0.5)
    fake_tmux.hang()

    def unanswered(self: Tmux, name: str) -> Place | None:
        raise TmuxTimeout("tmux display-message gave no answer within 0.5s", code="launch_failed")

    monkeypatch.setattr(Tmux, "locate", unanswered)

    _, payload = agents.run("send", "enki", "hi", "--wake")

    binding = stored_binding(agents)
    assert binding is not None
    assert (payload_message(payload)["state"], binding.state) == ("sent", "failed")
    assert "attach with: tmux -L bellhop-test attach -t =enki" in str(binding.detail)


def test_launching_a_live_agent_sends_whatever_its_start_settings_say(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text('[agents.enki]\nharness = "claude"\ncwd = "/no/such/dir"\ncommand = ["/x"]\n')
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "enki")

    code, payload = bell.run("launch", "enki", "--prompt", "hi")

    assert (code, payload_message(payload)["state"]) == (0, "sent")


@pytest.mark.parametrize("cause", ["runtime", "locale", "names", "tmux"])
def test_a_wake_stopped_before_tmux_opens_a_session_stores_its_message(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    agent = "nanna" if cause == "runtime" else "enki"
    if cause == "runtime":
        unsafe = agents.tmp / "runtime-file"
        unsafe.write_text("")
        monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(unsafe))
    if cause == "locale":
        monkeypatch.setenv("LC_BAD-NAME", "x")
    if cause == "names":
        for name in ["enki", *(f"enki-{n}" for n in range(2, 10))]:
            fake_tmux.occupy(name)
    if cause == "tmux":
        broken = agents.tmp / "broken-bin"
        broken.mkdir()
        (broken / "tmux").write_text("#!/no/such/interpreter\n")
        (broken / "tmux").chmod(0o755)
        monkeypatch.setenv("PATH", f"{broken}{os.pathsep}{os.environ['PATH']}")

    code, payload = agents.run("send", agent, "hi", "--wake")

    conn = database(agents)
    binding = get_binding(conn, agent)
    conn.close()
    assert (code, payload_message(payload)["state"], binding) == (0, "pending", None)
    assert payload["warnings"][0].startswith(f"cannot launch '{agent}': ")


def test_bind_waits_for_the_agent_lock(agents: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    monkeypatch.setattr(sys, "stdin", None)
    binder = threading.Thread(target=main, args=(["bind", "enki", "--json"],))
    with agent_lock(os.environ, "enki"):
        binder.start()
        binder.join(1.0)
        waiting = binder.is_alive()
    binder.join(30)
    agents.capsys.readouterr()

    assert (waiting, binding_row(agents)["session_id"]) == (True, ALPHA)


def test_a_wake_with_confirm_says_it_does_not_wait(agents: Bell) -> None:
    _, payload = agents.run("send", "enki", "hi", "--wake", "--from", "x", "--confirm", "5")

    assert payload["warnings"] == ["--confirm does not wait for a message that starts its agent"]
    check_golden("send-wake-confirm", payload)


def test_a_tmux_that_refuses_the_connection_stores_the_wake(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    fake_tmux.refuse_connection()

    code, payload = agents.run("send", "enki", "hi", "--wake")

    assert (code, payload_message(payload)["state"], stored_binding(agents)) == (0, "pending", None)
    assert "Operation not permitted" in payload["warnings"][0]


def test_the_tmux_client_runs_with_the_caller_s_umask(agents: Bell, fake_tmux: FakeTmux) -> None:
    previous = os.umask(0o022)
    try:
        agents.run("send", "enki", "hi", "--wake")
    finally:
        os.umask(previous)

    assert fake_tmux.client_umask() == "0022"


def test_a_send_to_an_agent_that_is_starting_says_nothing_about_waking_it(agents: Bell) -> None:
    agents.run("send", "enki", "first", "--wake")

    code, payload = agents.run("send", "enki", "second")

    assert (code, payload_message(payload)["state"], payload["warnings"]) == (0, "pending", [])


def test_a_cause_with_a_control_character_is_usage(agents: Bell, fake_tmux: FakeTmux) -> None:
    code, payload = agents.run("launch", "enki", "--no-wait", "--cause", "x\x1b[2J")

    assert (code, payload["error"]["code"], fake_tmux.commands()) == (2, "usage", [])


def test_an_antigravity_agent_without_prompt_is_usage(agents: Bell, fake_tmux: FakeTmux) -> None:
    (agents.tmp / "config-home" / "bellhop" / "config.toml").write_text(
        '[agents.ki]\nharness = "antigravity"\ncommand = ["/bin/agy"]\n'
    )

    code, payload = agents.run("launch", "ki", "--no-wait")

    assert (code, payload["error"]["code"], fake_tmux.commands()) == (2, "usage", [])


def test_send_wake_restarts_an_antigravity_agent_after_its_process_ended(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    (agents.tmp / "config-home" / "bellhop" / "config.toml").write_text(
        '[agents.ki]\nharness = "antigravity"\ncommand = ["/bin/agy"]\n'
    )
    ag_sid = "11111111-1111-1111-1111-111111111111"
    agents.sessions(agents.record("antigravity", ag_sid, "ki", pid=8181))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", ag_sid)
    assert agents.run("bind", "ki")[0] == 0
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    agents.sessions()
    monkeypatch.setattr("bellhop.cli.context.process_table", dict)

    code, payload = agents.run("send", "ki", "back again", "--wake")

    assert code == 0
    assert payload_message(payload)["route"] == "launch"
    _, listed = agents.run("agents")
    ki = next(row for row in listed["agents"] if row["agent"] == "ki")
    assert ki["binding"]["state"] == "starting"
    assert fake_tmux.commands().count("new-session") == 1


def test_launch_prompt_to_live_antigravity_agent_keeps_pending_when_sandbox_refuses_route(
    agents: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    (agents.tmp / "config-home" / "bellhop" / "config.toml").write_text(
        '[agents.ki]\nharness = "antigravity"\ncommand = ["/bin/agy"]\n'
    )
    ag_sid = "11111111-1111-1111-1111-111111111111"
    agents.sessions(agents.record("antigravity", ag_sid, "ki", pid=8181))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", ag_sid)
    assert agents.run("bind", "ki")[0] == 0
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.delenv("BELLHOP_FAKE_ROUTES", raising=False)

    def deny_scandir(path: object) -> object:
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr("os.scandir", deny_scandir)

    code = main(["launch", "ki", "--prompt", "hello", "--json"])
    payload = json.loads(agents.capsys.readouterr().out)
    message = payload_message(payload)
    assert (code, message["state"], message["urgency"], message["degraded_from"]) == (
        0,
        "pending",
        "idle",
        None,
    )
    assert len(payload["warnings"]) == 1
    assert "sandbox refused the route" in payload["warnings"][0]


def bind_live_enki(agents: Bell, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    assert agents.run("bind", "enki")[0] == 0
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")


def fail_enki_start(agents: Bell, fake_tmux: FakeTmux) -> None:
    with closing(database(agents)) as conn:
        fake_tmux.show(CLAUDE_TRUST)
        check = start_checker(
            conn, lambda s, b: FakeRoute(), lambda socket: Tmux(socket, fake_tmux.executable)
        )
        deps = Deps(
            conn,
            list,
            lambda s, b: None,
            lambda s, b: None,
            dict,
            lambda: NOW,
            lambda s: None,
            check,
        )
        tick(deps, State())


def bound_wait(monkeypatch: pytest.MonkeyPatch, on_enter: threading.Event | None = None) -> None:
    monkeypatch.setattr("bellhop.cli.launching.LAUNCH_POLL_SECONDS", 0.02)

    def bounded(ctx: Context, agent: str) -> Binding | None:
        if on_enter is not None:
            on_enter.set()
        return wait_for_start(ctx, agent, seconds=5.0)

    monkeypatch.setattr("bellhop.cli.launching.wait_for_start", bounded)


def run_with_helper(
    helper_fn: Callable[[], None], action: Callable[[], tuple[int, dict[str, Any]]]
) -> tuple[int, dict[str, Any]]:
    errors: list[BaseException] = []

    def target() -> None:
        try:
            helper_fn()
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    thread = threading.Thread(target=target)
    thread.start()
    try:
        result = action()
    finally:
        thread.join(10)
    assert not thread.is_alive()
    assert errors == []
    return result


def wait_for_enki_tmux_target(agents: Bell) -> None:
    database_path = agents.tmp / "state-home" / "bellhop" / "bellhop.sqlite"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if database_path.exists():
            with closing(connect(database_path)) as conn:
                binding = get_binding(conn, "enki")
                if binding is not None and binding.tmux_target is not None:
                    return
        time.sleep(0.01)
    raise AssertionError("enki starting binding never recorded tmux_target")


def run_concurrent_launches(
    agents: Bell, monkeypatch: pytest.MonkeyPatch, argvs: Sequence[list[str]]
) -> tuple[list[int], list[dict[str, Any]]]:
    monkeypatch.setattr(sys, "stdin", None)
    out_lock = threading.Lock()
    codes: list[int] = []
    errors: list[BaseException] = []

    def locked_print_json(payload: Mapping[str, object]) -> None:
        with out_lock:
            real_print_json(payload)

    monkeypatch.setattr("bellhop.cli.launching.print_json", locked_print_json)

    def worker(argv: list[str]) -> None:
        try:
            code = main(argv)
            with out_lock:
                codes.append(code)
        except BaseException as error:  # noqa: BLE001
            with out_lock:
                errors.append(error)

    threads = [threading.Thread(target=worker, args=(argv,)) for argv in argvs]
    with agent_lock(os.environ, "enki"):
        for thread in threads:
            thread.start()
        time.sleep(0.3)
        waiting = [thread.is_alive() for thread in threads]
    for thread in threads:
        thread.join(30)
    captured = agents.capsys.readouterr()
    assert waiting == [True] * len(argvs)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert captured.err == ""
    return codes, [json.loads(line) for line in captured.out.splitlines()]


@pytest.mark.parametrize(
    "flags",
    [
        ("--prompt", "a", "--start-prompt", "b"),
        ("--start-prompt", "b", "--prompt", "a"),
        ("--prompt", "", "--start-prompt", "b"),
    ],
)
def test_launch_refuses_combining_prompt_and_start_prompt(
    agents: Bell, fake_tmux: FakeTmux, flags: tuple[str, ...]
) -> None:
    code, payload = agents.run("launch", "enki", *flags)

    assert (code, payload["error"]["code"]) == (2, "usage")
    assert "not allowed with argument" in payload["error"]["message"]
    assert fake_tmux.calls() == []
    assert agents.stored() == []


def test_start_prompt_starts_fresh_agent_with_from_and_cause(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    code, payload = agents.run(
        "launch",
        "enki",
        "--start-prompt",
        "boot up",
        "--from",
        "ops",
        "--cause",
        "fresh start",
        "--no-wait",
    )

    message = payload_message(payload)
    binding = stored_binding(agents)
    assert binding is not None
    argv = fake_tmux.argv("enki")
    assert (
        code,
        payload["agent"]["binding"]["state"],
        payload["agent"]["binding"]["cause"],
        message["route"],
        message["state"],
        message["sender"],
    ) == (0, "starting", "fresh start", "launch", "pending", "ops")
    assert argv[argv.index("/opt/fleet/claude") :] == [
        "/opt/fleet/claude",
        "--session-id",
        binding.session_id,
        "--mcp-config",
        str(claude_mcp_config()),
        "--",
        f"[bellhop {message['id']} from ops] boot up",
    ]


def test_start_prompt_waits_for_fresh_start_to_become_live(
    agents: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound_wait(monkeypatch)

    def drainer() -> None:
        wait_for_enki_tmux_target(agents)
        finish_enki_start(agents)

    code, payload = run_with_helper(
        drainer, lambda: agents.run("launch", "enki", "--start-prompt", "boot")
    )

    message = payload_message(payload)
    assert (
        code,
        payload["agent"]["binding"]["state"],
        message["state"],
        message["route"],
        message["detail"],
    ) == (0, "live", "sent", "launch", "started with this prompt")


def test_start_prompt_satisfies_codex_and_antigravity_first_prompt_requirement(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    (agents.tmp / "config-home" / "bellhop" / "config.toml").write_text(
        'tmux_socket = "bellhop-test"\n'
        '[agents.nanna]\nharness = "codex"\ncommand = ["/bin/codex"]\n'
        '[agents.ki]\nharness = "antigravity"\ncommand = ["/bin/agy"]\n'
    )

    codex_code, codex_payload = agents.run(
        "launch", "nanna", "--start-prompt", "codex boot", "--from", "ops", "--no-wait"
    )
    ag_code, ag_payload = agents.run(
        "launch", "ki", "--start-prompt", "ag boot", "--from", "ops", "--no-wait"
    )

    codex_msg = payload_message(codex_payload)
    ag_msg = payload_message(ag_payload)
    assert (codex_code, codex_msg["route"], ag_code, ag_msg["route"]) == (0, "launch", 0, "launch")
    assert fake_tmux.argv("nanna")[-1] == f"[bellhop {codex_msg['id']} from ops] codex boot"
    assert fake_tmux.argv("ki")[-2:] == [
        "--prompt-interactive",
        f"[bellhop {ag_msg['id']} from ops] ag boot",
    ]


def test_start_prompt_starts_over_dead_binding(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_live_enki(agents, monkeypatch)
    monkeypatch.setattr("bellhop.cli.context.process_table", dict)

    code, payload = agents.run(
        "launch", "enki", "--start-prompt", "after exit", "--from", "ops", "--no-wait"
    )

    message = payload_message(payload)
    assert (code, payload["agent"]["binding"]["state"], message["route"]) == (
        0,
        "starting",
        "launch",
    )
    assert fake_tmux.argv("enki")[-1] == f"[bellhop {message['id']} from ops] after exit"


def test_start_prompt_starts_over_stale_start(agents: Bell) -> None:
    old = stale_start(agents, "enki", "claude", opened=True)

    code, payload = agents.run("launch", "enki", "--start-prompt", "after stale", "--no-wait")

    with closing(database(agents)) as conn:
        [before] = get_messages(conn, [old])
        current = launch_message(conn, "enki")
    assert (code, payload["agent"]["binding"]["state"], payload_message(payload)["route"]) == (
        0,
        "starting",
        "launch",
    )
    assert (before.state, before.detail) == ("sent", f"outcome unknown; {ABANDONED_DETAIL}")
    assert current is not None and current.id == payload_message(payload)["id"]


def test_start_prompt_retries_a_failed_start(agents: Bell, fake_tmux: FakeTmux) -> None:
    assert agents.run("launch", "enki", "--start-prompt", "try 1", "--no-wait")[0] == 0
    fail_enki_start(agents, fake_tmux)

    code, payload = agents.run(
        "launch", "enki", "--start-prompt", "try 2", "--from", "ops", "--no-wait"
    )

    message = payload_message(payload)
    assert (code, payload["agent"]["binding"]["state"], message["route"]) == (
        0,
        "starting",
        "launch",
    )
    assert fake_tmux.sessions() == ["enki", "enki-2"]
    assert fake_tmux.argv("enki-2")[-1] == f"[bellhop {message['id']} from ops] try 2"


def test_start_prompt_skips_delivery_when_agent_is_live(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_live_enki(agents, monkeypatch)
    agents.route(ALPHA, reachable=False, reason="route down")

    code, payload = agents.run(
        "launch", "enki", "--start-prompt", "never send", "--from", "ops", "--cause", "ignored"
    )

    assert (
        code,
        payload["warnings"],
        payload["agent"]["binding"]["state"],
        payload["agent"]["binding"]["cause"],
        payload["agent"]["waiting"],
        payload["message"],
    ) == (0, [], "live", "bind", 0, None)
    assert agents.stored() == []
    assert agents.pushes() == []
    assert fake_tmux.calls() == []


def test_start_prompt_text_output_on_live_agent_prints_only_binding(
    agents: Bell, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bind_live_enki(agents, monkeypatch)

    code = main(["launch", "enki", "--start-prompt", "never send"])
    captured = capsys.readouterr()

    assert (code, captured.err, captured.out.splitlines()) == (
        0,
        "",
        [f"enki live {ALPHA} (tmux -S /sockets/tmux-501/default main:%3)"],
    )
    assert agents.stored() == []


@pytest.mark.parametrize(
    "extra",
    [
        ("--start-prompt", ""),
        ("--start-prompt", "bad\x1b[2J"),
        ("--start-prompt", "ok", "--from", "bad\x1b[2J"),
        ("--start-prompt", "ok", "--cause", "bad\x1b[2J"),
    ],
)
def test_start_prompt_validates_inputs_when_live_or_starting(
    agents: Bell, monkeypatch: pytest.MonkeyPatch, extra: tuple[str, ...]
) -> None:
    bind_live_enki(agents, monkeypatch)
    assert agents.run("launch", "ninurta", "--no-wait")[0] == 0

    live_code, live_payload = agents.run("launch", "enki", *extra)
    starting_code, starting_payload = agents.run("launch", "ninurta", *extra, "--no-wait")

    assert (live_code, live_payload["error"]["code"]) == (2, "usage")
    assert (starting_code, starting_payload["error"]["code"]) == (2, "usage")
    assert agents.stored() == []
    assert agents.pushes() == []


@pytest.mark.parametrize(
    ("second", "expects_warning"),
    [
        (("--no-wait", "--prompt", "", "--key", "k1"), True),
        (("--no-wait", "--key", "k1"), True),
        (("--no-wait", "--start-prompt", "", "--key", "k1"), True),
        (
            (
                "--no-wait",
                "--prompt",
                "hi",
                "--from",
                "bad\x1b[2J",
                "--cause",
                "bad\x1b[2J",
                "--key",
                "k1",
            ),
            False,
        ),
    ],
)
def test_launch_key_replay_keeps_legacy_key_first_semantics(
    agents: Bell, fake_tmux: FakeTmux, second: tuple[str, ...], expects_warning: bool
) -> None:
    first_code, first = agents.run("launch", "enki", "--no-wait", "--prompt", "hi", "--key", "k1")

    replay_code, replay = agents.run("launch", "enki", *second)

    first_id = payload_message(first)["id"]
    expected = (
        [f"key 'k1' is already stored for {first_id} with another target or text"]
        if expects_warning
        else []
    )
    assert (first_code, replay_code, payload_message(replay)["id"], replay["warnings"]) == (
        0,
        0,
        first_id,
        expected,
    )
    assert fake_tmux.commands().count("new-session") == 1
    assert len(agents.stored()) == 1


def test_live_launch_key_replay_keeps_legacy_key_first_semantics_without_new_send(
    agents: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_live_enki(agents, monkeypatch)
    first_code, first = agents.run("launch", "enki", "--prompt", "hi", "--key", "k-live")
    pushes_before = len(agents.pushes())

    empty_code, empty_replay = agents.run("launch", "enki", "--prompt", "", "--key", "k-live")
    bare_code, bare_replay = agents.run("launch", "enki", "--key", "k-live")

    first_id = payload_message(first)["id"]
    warning = f"key 'k-live' is already stored for {first_id} with another target or text"
    assert (first_code, empty_code, bare_code) == (0, 0, 0)
    assert (payload_message(empty_replay)["id"], empty_replay["warnings"]) == (first_id, [warning])
    assert (payload_message(bare_replay)["id"], bare_replay["warnings"]) == (first_id, [warning])
    assert len(agents.pushes()) == pushes_before
    assert len(agents.stored()) == 1


def test_start_prompt_skips_when_codex_app_server_is_still_running(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CODEX_THREAD_ID", BETA)
    assert agents.run("bind", "nanna")[0] == 0
    monkeypatch.delenv("CODEX_THREAD_ID")
    agents.sessions()

    code, payload = agents.run("launch", "nanna", "--start-prompt", "never send")

    assert (code, payload["agent"]["binding"]["state"], payload["message"]) == (0, "failed", None)
    assert payload["warnings"] == [
        (
            "'nanna' has a running codex app server whose thread hooklinesinker no "
            "longer lists; messages wait until it is listed again"
        )
    ]
    assert agents.stored() == []
    assert agents.pushes() == []
    assert fake_tmux.calls() == []


def test_start_prompt_on_already_starting_agent_stores_nothing_with_no_wait(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    first_code, first = agents.run("launch", "enki", "--start-prompt", "first", "--no-wait")
    second_code, second = agents.run(
        "launch", "enki", "--start-prompt", "second", "--from", "ops", "--no-wait"
    )

    first_id = str(payload_message(first)["id"])
    assert (
        first_code,
        second_code,
        second["agent"]["binding"]["state"],
        second["agent"]["waiting"],
        second["message"],
        second["warnings"],
    ) == (0, 0, "starting", 1, None, [])
    assert fake_tmux.commands().count("new-session") == 1
    assert [m["id"] for m in agents.stored()] == [first_id]

    route = FakeRoute()
    session = make_session(SID)

    def ready(binding: Binding, sessions: object, now: object) -> Progress:
        return Progress(
            "ready",
            "",
            replace(binding, state="live", session_id=SID, pid=4242, process_started_at=STARTED),
        )

    with closing(database(agents)) as conn:
        deps = Deps(
            conn,
            lambda: [session],
            lambda s, b: route,
            lambda s, b: None,
            lambda: {4242: Proc(4242, 1, STARTED)},
            lambda: NOW,
            lambda s: None,
            ready,
        )
        state = State()
        tick(deps, state)
        tick(
            replace(
                deps,
                now=lambda: NOW + timedelta(seconds=5),
                sessions=lambda: [replace(session, observed_at=NOW + timedelta(seconds=5))],
            ),
            state,
        )
        live_binding = get_binding(conn, "enki")
        [after_first] = get_messages(conn, [first_id])

    assert live_binding is not None and live_binding.state == "live"
    assert after_first.state == "sent"
    assert route.pushes == []


@pytest.mark.parametrize("succeeds", [True, False], ids=["becomes live", "start fails"])
def test_start_prompt_on_starting_agent_waits_for_in_flight_start_without_storing(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch, succeeds: bool
) -> None:
    entered_wait = threading.Event()
    bound_wait(monkeypatch, on_enter=entered_wait)
    first_code, first = agents.run("launch", "enki", "--start-prompt", "first", "--no-wait")
    assert first_code == 0

    def finish_in_flight() -> None:
        assert entered_wait.wait(timeout=5.0)
        if succeeds:
            finish_enki_start(agents)
        else:
            fail_enki_start(agents, fake_tmux)

    code, payload = run_with_helper(
        finish_in_flight, lambda: agents.run("launch", "enki", "--start-prompt", "second")
    )

    assert fake_tmux.commands().count("new-session") == 1
    assert [m["id"] for m in agents.stored()] == [payload_message(first)["id"]]
    if succeeds:
        assert (code, payload["agent"]["binding"]["state"], payload["message"]) == (0, "live", None)
    else:
        assert (code, payload["error"]["code"]) == (1, "launch_failed")
        assert "message" not in payload


def test_concurrent_start_prompt_launches_start_once_and_drop_losers(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    codes, payloads = run_concurrent_launches(
        agents,
        monkeypatch,
        [
            ["launch", "enki", "--start-prompt", f"boot-{n}", "--no-wait", "--json"]
            for n in range(4)
        ],
    )

    assert codes == [0, 0, 0, 0]
    assert len(payloads) == 4
    assert fake_tmux.sessions() == ["enki"]
    assert fake_tmux.commands().count("new-session") == 1
    assert len(agents.stored()) == 1
    with_message = [p for p in payloads if p["message"] is not None]
    without_message = [p for p in payloads if p["message"] is None]
    assert (len(with_message), len(without_message)) == (1, 3)
    winner = payload_message(with_message[0])
    assert (winner["route"], winner["id"]) == ("launch", agents.stored()[0]["id"])
    assert all(
        p["warnings"] == [] and p["agent"]["binding"]["state"] == "starting"
        for p in without_message
    )


def test_start_prompt_skips_when_first_launch_finishes_while_waiting_for_lock(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents.sessions()
    table: dict[int, Proc] = {}
    monkeypatch.setattr("bellhop.cli.context.process_table", lambda: dict(table))
    flock = fcntl.flock

    def finish_first_launch(fd: int, operation: int) -> None:
        monkeypatch.setattr(fcntl, "flock", flock)
        code, _ = agents.run("launch", "enki", "--no-wait")
        assert code == 0
        session = finish_enki_start(agents)
        agents.sessions(agents.record("claude", session, "enki"))
        table[4242] = Proc(4242, 1, STARTED)
        flock(fd, operation)

    monkeypatch.setattr(fcntl, "flock", finish_first_launch)

    code, payload = agents.run(
        "launch", "enki", "--start-prompt", "never send", "--no-wait", "--from", "ops"
    )

    assert (code, payload["agent"]["binding"]["state"], payload["message"]) == (0, "live", None)
    assert fake_tmux.sessions() == ["enki"]
    assert agents.stored() == []
    assert agents.pushes() == []


def test_start_prompt_skips_when_binding_goes_live_during_snapshot(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents.sessions()
    assert agents.run("launch", "enki", "--no-wait")[0] == 0

    def snapshot_before_agent_went_live() -> dict[int, Proc]:
        finish_enki_start(agents)
        return {}

    monkeypatch.setattr("bellhop.cli.context.process_table", snapshot_before_agent_went_live)

    code, payload = agents.run("launch", "enki", "--start-prompt", "never send", "--no-wait")

    binding = stored_binding(agents)
    assert binding is not None and binding.state == "live"
    assert (code, payload["agent"]["binding"]["state"], payload["message"]) == (0, "live", None)
    assert fake_tmux.sessions() == ["enki"]
    assert agents.stored() == []
    assert agents.pushes() == []


def test_mixed_start_prompt_and_prompt_preserves_prompt_queueing(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    first_code, first = agents.run("launch", "enki", "--start-prompt", "boot", "--no-wait")
    second_code, second = agents.run("launch", "enki", "--prompt", "follow-up", "--no-wait")

    assert (first_code, second_code) == (0, 0)
    assert payload_message(first)["route"] == "launch"
    assert (payload_message(second)["state"], payload_message(second)["route"]) == (
        "pending",
        "none",
    )
    assert [m["body"] for m in agents.stored()] == ["boot", "follow-up"]
    assert fake_tmux.commands().count("new-session") == 1


@pytest.mark.parametrize(
    ("cause", "expected_exit", "expected_code"),
    [
        ("no_command", 2, "invalid_config"),
        ("bad_cwd", 2, "invalid_config"),
        ("no_tmux", 2, "invalid_config"),
        ("no_names", 1, "launch_failed"),
        ("unsafe_runtime", 1, "runtime_dir_unsafe"),
    ],
)
def test_start_prompt_pre_tmux_failures_store_nothing_and_do_not_consume_key(
    agents: Bell,
    fake_tmux: FakeTmux,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
    expected_exit: int,
    expected_code: str,
) -> None:
    agent = "enki"
    if cause == "no_command":
        agent = "utu"
    elif cause == "bad_cwd":
        (agents.tmp / "config-home" / "bellhop" / "config.toml").write_text(
            '[agents.enki]\nharness = "claude"\ncwd = "/no/such/dir"\ncommand = ["/bin/claude"]\n'
        )
    elif cause == "no_tmux":
        monkeypatch.setattr("bellhop.launch.tmux_executable", lambda env: None)
    elif cause == "no_names":
        for name in ["enki", *(f"enki-{n}" for n in range(2, 10))]:
            fake_tmux.occupy(name)
    elif cause == "unsafe_runtime":
        agent = "nanna"
        unsafe = agents.tmp / "runtime-file"
        unsafe.write_text("")
        monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(unsafe))

    code, payload = agents.run(
        "launch", agent, "--start-prompt", "boot", "--key", f"k-{cause}", "--no-wait"
    )

    assert (code, payload["error"]["code"]) == (expected_exit, expected_code)
    assert "message" not in payload
    assert agents.stored() == []
    with closing(database(agents)) as conn:
        assert get_binding(conn, agent) is None


def test_start_prompt_tmux_refusal_returns_launch_failed_with_failed_message(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    fake_tmux.refuse()

    code, payload = agents.run("launch", "enki", "--start-prompt", "boot", "--no-wait")

    message = payload_message(payload)
    assert (code, payload["error"]["code"], message["state"], message["route"]) == (
        1,
        "launch_failed",
        "failed",
        "launch",
    )


def test_start_prompt_key_replays_when_started_and_warns_on_text_or_target_mismatch(
    agents: Bell, fake_tmux: FakeTmux
) -> None:
    first_code, first = agents.run(
        "launch", "enki", "--start-prompt", "boot", "--from", "ops", "--key", "k-start", "--no-wait"
    )
    same_code, same = agents.run(
        "launch", "enki", "--start-prompt", "boot", "--from", "ops", "--key", "k-start", "--no-wait"
    )
    diff_text_code, diff_text = agents.run(
        "launch", "enki", "--start-prompt", "other", "--key", "k-start", "--no-wait"
    )
    diff_target_code, diff_target = agents.run(
        "launch", "ninurta", "--start-prompt", "boot", "--key", "k-start", "--no-wait"
    )

    first_id = payload_message(first)["id"]
    warning = f"key 'k-start' is already stored for {first_id} with another target or text"
    assert (first_code, same_code, diff_text_code, diff_target_code) == (0, 0, 0, 0)
    assert (payload_message(same)["id"], same["warnings"]) == (first_id, [])
    assert (payload_message(diff_text)["id"], diff_text["warnings"]) == (first_id, [warning])
    assert (payload_message(diff_target)["id"], diff_target["warnings"]) == (first_id, [warning])
    assert fake_tmux.sessions() == ["enki"]
    assert fake_tmux.commands().count("new-session") == 1
    assert len(agents.stored()) == 1


def test_skipped_start_prompt_does_not_store_or_consume_key(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_live_enki(agents, monkeypatch)

    live_code, live = agents.run(
        "launch", "enki", "--start-prompt", "boot", "--key", "k-later", "--no-wait"
    )
    assert (live_code, live["message"], live["warnings"]) == (0, None, [])
    assert agents.stored() == []

    monkeypatch.setattr("bellhop.cli.context.process_table", dict)
    start_code, started = agents.run(
        "launch", "enki", "--start-prompt", "boot", "--key", "k-later", "--no-wait"
    )
    assert (start_code, payload_message(started)["route"], payload_message(started)["key"]) == (
        0,
        "launch",
        "k-later",
    )
    assert fake_tmux.commands().count("new-session") == 1

    starting_code, skipped_starting = agents.run(
        "launch", "enki", "--start-prompt", "other", "--key", "k-unused", "--no-wait"
    )
    assert (starting_code, skipped_starting["message"], skipped_starting["warnings"]) == (
        0,
        None,
        [],
    )
    assert [m["key"] for m in agents.stored()] == ["k-later"]


def test_start_prompt_replays_existing_key_even_when_agent_is_live(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_live_enki(agents, monkeypatch)

    sent_code, sent = agents.run("send", "enki", "boot", "--key", "k-existing")
    assert sent_code == 0
    pushes_before = len(agents.pushes())

    replay_code, replay = agents.run(
        "launch", "enki", "--start-prompt", "boot", "--key", "k-existing"
    )
    mismatch_code, mismatch = agents.run(
        "launch", "enki", "--start-prompt", "different", "--key", "k-existing"
    )

    sent_id = payload_message(sent)["id"]
    assert (replay_code, payload_message(replay)["id"], replay["warnings"]) == (0, sent_id, [])
    assert (mismatch_code, payload_message(mismatch)["id"]) == (0, sent_id)
    assert mismatch["warnings"] == [
        f"key 'k-existing' is already stored for {sent_id} with another target or text"
    ]
    assert len(agents.pushes()) == pushes_before
    assert fake_tmux.calls() == []


def test_concurrent_start_prompt_with_same_key_starts_once_and_replays(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    codes, payloads = run_concurrent_launches(
        agents,
        monkeypatch,
        [
            ["launch", "enki", "--start-prompt", "boot", "--key", "k-race", "--no-wait", "--json"]
            for _ in range(3)
        ],
    )

    assert codes == [0, 0, 0]
    assert fake_tmux.commands().count("new-session") == 1
    assert len(agents.stored()) == 1
    stored_id = agents.stored()[0]["id"]
    assert [payload_message(p)["id"] for p in payloads] == [stored_id, stored_id, stored_id]
    assert [p["warnings"] for p in payloads] == [[], [], []]


def test_start_prompt_on_live_antigravity_agent_does_not_probe_or_store_when_sandbox_refuses(
    agents: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    (agents.tmp / "config-home" / "bellhop" / "config.toml").write_text(
        '[agents.ki]\nharness = "antigravity"\ncommand = ["/bin/agy"]\n'
    )
    ag_sid = "11111111-1111-1111-1111-111111111111"
    agents.sessions(agents.record("antigravity", ag_sid, "ki", pid=8181))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", ag_sid)
    assert agents.run("bind", "ki")[0] == 0
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.delenv("BELLHOP_FAKE_ROUTES", raising=False)

    scandir_calls = 0

    def deny_scandir(path: object) -> object:
        nonlocal scandir_calls
        scandir_calls += 1
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr("os.scandir", deny_scandir)

    code, payload = agents.run("launch", "ki", "--start-prompt", "hello")

    assert (
        code,
        scandir_calls,
        payload["agent"]["binding"]["state"],
        payload["message"],
        payload["warnings"],
    ) == (0, 0, "live", None, [])
    assert agents.stored() == []


def test_start_prompt_that_fails_during_wait_returns_launch_failed_with_outcome_unknown(
    agents: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound_wait(monkeypatch)

    def drainer() -> None:
        wait_for_enki_tmux_target(agents)
        fail_enki_start(agents, fake_tmux)

    code, payload = run_with_helper(
        drainer, lambda: agents.run("launch", "enki", "--start-prompt", "boot")
    )

    message = payload_message(payload)
    assert (code, payload["error"]["code"], message["state"], message["route"]) == (
        1,
        "launch_failed",
        "sent",
        "launch",
    )
    assert str(message["detail"]).startswith(f"outcome unknown; {START_FAILED}:")


def test_start_prompt_skips_default_sender_lookup_when_skipped_or_promptless(
    agents: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_live_enki(agents, monkeypatch)
    calls = 0

    def fail_default_sender(ctx: Context) -> str:
        nonlocal calls
        calls += 1
        raise AssertionError("default_sender should not be called")

    monkeypatch.setattr("bellhop.cli.launching.default_sender", fail_default_sender)

    live_code, live_payload = agents.run("launch", "enki", "--start-prompt", "boot")
    bare_code, bare_payload = agents.run("launch", "ninurta", "--no-wait")
    starting_code, starting_payload = agents.run(
        "launch", "ninurta", "--start-prompt", "boot", "--no-wait"
    )

    assert (live_code, live_payload["message"], bare_code, bare_payload["message"]) == (
        0,
        None,
        0,
        None,
    )
    assert (starting_code, starting_payload["message"], calls) == (0, None, 0)


def write_wake_config(bell: Bell, extra: str = "") -> None:
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        '[agents.wrapped]\nharness = "claude"\n'
        'wake_command = ["/bin/wake", "--secret-arg", "token"]\n' + extra
    )


def test_launch_refuses_wake_command_agent_without_printing_args(
    bell: Bell, fake_tmux: FakeTmux
) -> None:
    write_wake_config(bell)

    code, payload = bell.run("launch", "wrapped")

    assert (code, fake_tmux.calls()) == (1, [])
    assert "--secret-arg" not in json.dumps(payload)
    assert "token" not in json.dumps(payload)
    check_golden("launch-wake-command-configured", payload)


def test_send_wake_with_wake_command_enqueues_once_and_joins_active_request(
    bell: Bell, fake_tmux: FakeTmux, drainer_starts: list[str]
) -> None:
    write_wake_config(bell)

    first_code, first = bell.run("send", "wrapped", "one", "--wake", "--key", "k1")
    second_code, second = bell.run("send", "wrapped", "two", "--wake", "--confirm", "5")
    replay_code, replay = bell.run("send", "wrapped", "one", "--wake", "--key", "k1")

    assert (first_code, second_code, replay_code) == (0, 0, 0)
    assert payload_message(first)["state"] == "pending"
    assert payload_message(first)["route"] == "none"
    assert payload_message(replay)["id"] == payload_message(first)["id"]
    assert second["warnings"] == ["--confirm does not wait for a message that starts its agent"]
    assert fake_tmux.calls() == []
    assert len(drainer_starts) >= 1
    with closing(database(bell)) as conn:
        rows = conn.execute("SELECT state FROM wake_requests WHERE agent = 'wrapped'").fetchall()
    assert [row[0] for row in rows] == ["queued"]


def test_send_wake_with_wake_command_uses_live_session_and_ignores_hold(
    bell: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_wake_config(bell)
    _, held = bell.run("send", "wrapped", "later", "--urgency", "hold", "--wake")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "wrapped")

    code, sent = bell.run("send", "wrapped", "live now", "--wake")

    assert (payload_message(held)["urgency"], code, payload_message(sent)["state"]) == (
        "hold",
        0,
        "sent",
    )
    assert fake_tmux.calls() == []


def test_send_wake_after_wake_command_removed_does_not_fall_back_to_builtin_launch(
    bell: Bell, fake_tmux: FakeTmux
) -> None:
    write_wake_config(bell)
    bell.run("send", "wrapped", "first", "--wake")
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.write_text('[agents.wrapped]\nharness = "claude"\ncommand = ["/bin/fallback"]\n')

    code, payload = bell.run("send", "wrapped", "second", "--wake")

    assert (code, payload_message(payload)["state"], fake_tmux.calls()) == (0, "pending", [])
    assert payload["warnings"] == [
        "cannot wake 'wrapped': wake_command is no longer configured; the message waits"
    ]


def test_replayed_key_of_failed_wake_command_returns_launch_failed(bell: Bell) -> None:
    write_wake_config(bell)
    _, first = bell.run("send", "wrapped", "fail me", "--wake", "--key", "wk-fail")
    mid = payload_message(first)["id"]
    with closing(database(bell)) as conn:
        conn.execute(
            "UPDATE messages SET state = 'failed', detail = 'wake failed: quota: full' WHERE id = ?",
            (mid,),
        )
        conn.commit()

    code, replayed = bell.run("send", "wrapped", "fail me", "--wake", "--key", "wk-fail")

    assert (code, replayed["error"]["code"]) == (1, "launch_failed")
    assert "wake failed: quota: full" in replayed["error"]["message"]


def test_launch_after_wake_command_removed_refuses_active_wake(
    bell: Bell, fake_tmux: FakeTmux
) -> None:
    write_wake_config(bell)
    bell.run("send", "wrapped", "first", "--wake")
    config = bell.tmp / "config-home" / "bellhop" / "config.toml"
    config.write_text('[agents.wrapped]\nharness = "claude"\ncommand = ["/bin/fallback"]\n')

    code, payload = bell.run("launch", "wrapped", "--no-wait")

    assert (code, payload["error"]["code"], fake_tmux.calls()) == (1, "start_in_progress", [])
    assert "wake request" in payload["error"]["message"]


def test_send_wake_with_unannounced_started_wake_parks_instead_of_routing_to_live_binding(
    bell: Bell, fake_tmux: FakeTmux, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_wake_config(bell)
    bell.run("send", "wrapped", "first", "--wake")
    future = datetime.now(UTC) + timedelta(minutes=5)
    with closing(database(bell)) as conn:
        claimed = claim_wake(conn, "wrapped", "wk_x", future, datetime.now(UTC))
        assert claimed is not None
        finish_wake_started(
            conn,
            "wrapped",
            claimed.request_id,
            "a-unannounced",
            future,
            future - timedelta(minutes=4),
        )
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", ALPHA)
    bell.run("bind", "wrapped")

    code, second = bell.run("send", "wrapped", "second", "--wake")

    assert (code, payload_message(second)["state"], fake_tmux.calls()) == (0, "pending", [])
    mid = str(payload_message(second)["id"])
    with closing(database(bell)) as conn:
        raw_target = conn.execute("SELECT target FROM messages WHERE id = ?", (mid,)).fetchone()[0]
        stored = get_message(conn, mid)
    assert (stored.target_kind, raw_target) == ("agent", "wrapped/a-unannounced")
