import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from bellhop.cli.waking import server_alive
from bellhop.codes import INVALID_CONFIG, USAGE
from bellhop.codex_session import parse
from bellhop.config import AgentConfig, Config
from bellhop.drain import drainer_starts
from bellhop.errors import BellhopError
from bellhop.identity import Proc
from bellhop.launch import (
    START_FAILED,
    STARTUP,
    Look,
    StartSetup,
    check_start,
    child_env,
    claude_mcp_config,
    decide,
    find_thread,
    plan_start,
    reachable,
    scrubbed,
    start_checker,
    supports_pane_env,
)
from bellhop.models import AgentHarness, Binding, Session
from bellhop.routes.fake import FakeRoute
from bellhop.store import begin_start, connect, settle_pending
from bellhop.tmux import Tmux, tmux_executable
from conftest import (
    CLAUDE_TRUST,
    NOW,
    STARTED,
    FakeTmux,
    make_message,
    make_session,
)
from fake_app_server import app_server

CLAUDE = AgentConfig(
    "enki", "claude", Path("/work"), ("/opt/fleet/claude",), {"CLAUDE_CONFIG_DIR": "/fleet/cc"}
)
CODEX = AgentConfig(
    "nanna",
    "codex",
    Path("/work"),
    ("/opt/fleet/codex",),
    {"CODEX_HOME": "/fleet/codex"},
    ("/opt/fleet/codex", "app-server"),
)
PI = AgentConfig("utu", "pi", None, ("/opt/fleet/pi",))
CALLER = {
    "HOME": "/home/u",
    "PATH": "/usr/bin",
    "LANG": "en_US.UTF-8",
    "LC_CTYPE": "UTF-8",
    "TMPDIR": "/tmp/u",
    "XDG_STATE_HOME": "/state",
    "BELLHOP_RUNTIME_DIR": "/rt",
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
}
SID = "11111111-2222-4333-8444-555555555555"
HINT = "tmux attach -t =enki"
CLAUDE_READY = "❯ \n  ? for shortcuts\n"


def starting(**changes: object) -> Binding:
    base = Binding(
        "enki", "claude", "starting", SID, None, None, None, None, "enki:%0", "launch", None, NOW
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def look(pane: str | None = CLAUDE_READY, **changes: object) -> Look:
    base = Look(pane, HINT, [make_session(SID, pid=5151)], None, lambda session, binding: True)
    return replace(base, **changes)  # type: ignore[arg-type]


def test_the_child_environment_is_the_allowlist_plus_the_agents_own_env() -> None:
    assert child_env(CALLER, CLAUDE) == {
        "HOME": "/home/u",
        "PATH": "/usr/bin",
        "LANG": "en_US.UTF-8",
        "LC_CTYPE": "UTF-8",
        "TMPDIR": "/tmp/u",
        "XDG_STATE_HOME": "/state",
        "BELLHOP_RUNTIME_DIR": "/rt",
        "TERM": "tmux-256color",
        "CLAUDE_CONFIG_DIR": "/fleet/cc",
    }


def test_the_child_runs_under_env_minus_i_so_no_shell_or_server_environment_applies() -> None:
    argv = scrubbed(
        {"B": "two words", "A": "$(touch x)"},
        ["/opt/a b", "'quoted' ; rm -rf ~"],
        pane_env=True,
    )

    assert argv == [
        "/usr/bin/env",
        "-i",
        "-S",
        "TMUX=${TMUX} TMUX_PANE=${TMUX_PANE}",
        "A=$(touch x)",
        "B=two words",
        "/opt/a b",
        "'quoted' ; rm -rf ~",
    ]


def env_split_available() -> bool:
    result = subprocess.run(
        ["/usr/bin/env", "-i", "-S", "X=${X}", "/usr/bin/env"],
        env={"X": "a b"},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=5,
    )
    return result.returncode == 0 and result.stdout == b"X=a b\n"


def test_unsupported_env_uses_the_original_clean_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "bellhop.launch.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, "", "unsupported"),
    )
    supported = supports_pane_env()
    assert supported is False
    assert scrubbed(
        {"TMUX": "configured", "TMUX_PANE": "configured", "KEPT": "ok"},
        ["/bin/agent", "$(literal)"],
        pane_env=supported,
    ) == ["/usr/bin/env", "-i", "KEPT=ok", "/bin/agent", "$(literal)"]


def test_the_installed_env_supports_pane_substitution() -> None:
    if not env_split_available() and os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.skip("installed env lacks pane substitution")
    assert supports_pane_env()


def test_probe_with_non_text_diagnostic_uses_clean_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_env = tmp_path / "env"
    fake_env.write_bytes(b"#!/bin/sh\nprintf '\\377' >&2\nexit 1\n")
    fake_env.chmod(0o755)
    with monkeypatch.context() as patch:
        patch.setattr("bellhop.launch.ENV_PROGRAM", str(fake_env))
        supported = supports_pane_env()
    assert supported is False
    assert scrubbed(
        {"TMUX": "configured", "TMUX_PANE": "configured", "KEPT": "ok"},
        ["/bin/agent", "$(literal)"],
        pane_env=supported,
    ) == ["/usr/bin/env", "-i", "KEPT=ok", "/bin/agent", "$(literal)"]


@pytest.mark.parametrize(
    "pane",
    [
        {},
        {"TMUX": "socket with spaces,1,0"},
        {"TMUX_PANE": "%8"},
        {"TMUX": "", "TMUX_PANE": ""},
        {"TMUX": "socket with spaces,1,0", "TMUX_PANE": "%8"},
        {"TMUX": "$(literal);'\\\"", "TMUX_PANE": "%8"},
    ],
)
def test_pane_identity_is_taken_only_from_the_new_pane(pane: dict[str, str]) -> None:
    if not env_split_available():
        pytest.skip("installed env lacks pane substitution")
    code = "import json,os,sys; print(json.dumps([dict(os.environ),sys.argv[1:]]))"
    env = {
        "PATH": "/bin",
        "TMUX": "configured",
        "TMUX_PANE": "configured",
        "KEPT": "a b",
        "ENV": "configured",
    }
    args = [sys.executable, "-I", "-S", "-c", code, "$(literal)", "two words", "semi;"]
    result = subprocess.run(
        scrubbed(env, args, pane_env=True),
        env=pane | {"UNWANTED": "sentinel", "ENV": "bad"},
        text=True,
        capture_output=True,
        check=True,
        timeout=5,
    )
    child, argv = json.loads(result.stdout)
    expected = {"PATH": "/bin", "KEPT": "a b", "ENV": "configured"} | {
        k: pane.get(k, "") for k in ("TMUX", "TMUX_PANE")
    }
    assert {k: child[k] for k in expected} == expected
    assert {k for k in ("TMUX", "TMUX_PANE", "UNWANTED") if k in child} == {"TMUX", "TMUX_PANE"}
    assert argv == ["$(literal)", "two words", "semi;"]
    raw = subprocess.run(
        scrubbed(env, ["/usr/bin/env"], pane_env=True),
        env=pane | {"UNWANTED": "sentinel", "ENV": "bad"},
        text=True,
        capture_output=True,
        check=True,
        timeout=5,
    )
    assert dict(line.split("=", 1) for line in raw.stdout.splitlines()) == expected


@pytest.mark.parametrize("disposition", [signal.SIG_DFL, signal.SIG_IGN])
def test_pane_launch_preserves_inherited_sigpipe(disposition: signal.Handlers) -> None:
    if not env_split_available():
        pytest.skip("installed env lacks pane substitution")
    command = ["/bin/sh", "-c", 'kill -s PIPE "$$"; printf survived']

    def run(pane_env: bool) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            scrubbed({}, command, pane_env=pane_env),
            env={"TMUX": "synthetic,1,0", "TMUX_PANE": "%7"},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
            restore_signals=False,
            preexec_fn=lambda: signal.signal(signal.SIGPIPE, disposition),
        )

    original, pane = run(False), run(True)
    expected = (-signal.SIGPIPE, b"") if disposition == signal.SIG_DFL else (0, b"survived")
    assert (original.returncode, original.stdout) == expected
    assert (pane.returncode, pane.stdout) == expected


def test_pane_identity_comes_from_a_disposable_tmux_server(tmp_path: Path, short_tmp: Path) -> None:
    if not env_split_available():
        pytest.skip("installed env lacks pane substitution")
    tmux = shutil.which("tmux", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    if tmux is None:
        pytest.skip("tmux unavailable")
    socket = short_tmp / "tmux.sock"
    output = tmp_path / "result.json"
    code = (
        "import json,os,sys; p=sys.argv[1]; "
        "open(p+'.tmp','w').write(json.dumps([os.getenv('TMUX'),os.getenv('TMUX_PANE')])); "
        "os.replace(p+'.tmp',p)"
    )
    argv = scrubbed(
        {"TMUX": "configured", "TMUX_PANE": "configured"},
        [sys.executable, "-I", "-S", "-c", code, str(output)],
        pane_env=True,
    )
    base = [tmux, "-S", str(socket), "-f", "/dev/null"]
    try:
        result = subprocess.run(
            [*base, "new-session", "-d", "-P", "-F", "#{pane_id} #{socket_path}", "--", *argv],
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(tmp_path),
                "TMUX": "caller",
                "TMUX_PANE": "%99",
            },
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        pane, path = result.stdout.strip().split(" ", 1)
        deadline = time.monotonic() + 5
        while not output.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        identity = json.loads(output.read_text())
        assert identity[0].startswith(f"{path},")
        assert identity[1] == pane
    finally:
        subprocess.run(
            [*base, "kill-server"],
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
            capture_output=True,
            check=False,
            timeout=5,
        )


def test_a_command_that_starts_with_an_assignment_is_refused() -> None:
    with pytest.raises(BellhopError) as raised:
        scrubbed({}, ["X=1", "/bin/claude"], pane_env=True)

    assert raised.value.code == INVALID_CONFIG


def test_claude_gets_its_session_id_the_relay_config_and_the_prompt_after_dashes() -> None:
    start = plan_start(
        CLAUDE, "[bellhop bh_1 from x] hi", runtime_dir=Path, python="py", new_id=lambda: SID
    )

    assert (start.argv, start.session_id, start.socket) == (
        [
            "/opt/fleet/claude",
            "--session-id",
            SID,
            "--mcp-config",
            str(claude_mcp_config()),
            "--",
            "[bellhop bh_1 from x] hi",
        ],
        SID,
        None,
    )
    assert claude_mcp_config().is_file()


def test_pi_gets_its_session_id_and_the_prompt() -> None:
    start = plan_start(PI, None, runtime_dir=Path, python="py", new_id=lambda: SID)

    assert start.argv == ["/opt/fleet/pi", "--session-id", SID]


def test_codex_runs_its_own_app_server_and_tui_under_the_session_wrapper() -> None:
    start = plan_start(
        CODEX,
        "[bellhop bh_1 from x] hi",
        runtime_dir=lambda: Path("/rt"),
        python="/py",
        token=lambda: "abcd",
        new_id=lambda: SID,
    )
    socket = Path("/rt/codex-nanna-abcd.sock")

    assert start.argv[:5] == ["/py", "-I", "-m", "bellhop", "_codex_session"]
    plan = parse(start.argv[5:])
    assert plan is not None
    assert (plan.socket, plan.server, plan.tui, start.socket, start.session_id) == (
        socket,
        ["/opt/fleet/codex", "app-server", "--listen", f"unix://{socket}"],
        ["/opt/fleet/codex", "--remote", f"unix://{socket}", "[bellhop bh_1 from x] hi"],
        socket,
        None,
    )


def test_codex_without_a_prompt_cannot_be_launched() -> None:
    with pytest.raises(BellhopError) as raised:
        plan_start(CODEX, None, runtime_dir=Path, python="py", new_id=lambda: SID)

    assert raised.value.code == USAGE
    assert "--prompt or --start-prompt" in str(raised.value)


@pytest.mark.parametrize(
    ("binding", "retry", "server_alive", "decision"),
    [
        (None, False, False, "start"),
        (starting(state="live"), False, False, "send"),
        (starting(), False, False, "queue"),
        (starting(state="failed", detail=f"{START_FAILED}: x"), False, False, "fail"),
        (starting(state="failed", detail=f"{START_FAILED}: x"), True, False, "start"),
        (starting(state="failed", detail="process exited"), False, False, "start"),
        (
            starting(harness="codex", state="failed", detail="app server exited"),
            False,
            True,
            "send",
        ),
        (
            starting(harness="codex", state="failed", detail="app server exited"),
            False,
            False,
            "start",
        ),
    ],
)
def test_what_a_wake_does_follows_the_agents_binding(
    binding: Binding | None, retry: bool, server_alive: bool, decision: str
) -> None:
    assert decide(binding, retry=retry, server_alive=server_alive, now=NOW) == decision


def test_a_start_is_ready_once_hls_lists_it_and_its_route_answers() -> None:
    progress = check_start(starting(), look(), NOW)

    assert (progress.state, progress.binding.state, progress.binding.pid) == ("ready", "live", 5151)
    assert progress.binding.process_started_at == STARTED


def test_a_codex_start_takes_its_thread_from_the_app_server_and_keeps_no_pid() -> None:
    binding = starting(harness="codex", session_id=None, app_server_socket="/rt/c.sock")
    thread = make_session("thread-1", harness="codex", pid=6161)

    progress = check_start(
        binding,
        look("› \n? for shortcuts\nContext 1% used\n", sessions=[thread], thread="thread-1"),
        NOW,
    )

    assert progress.binding == replace(
        binding,
        state="live",
        session_id="thread-1",
        app_server_pid=6161,
        process_started_at=STARTED,
    )


@pytest.mark.parametrize(
    ("changes", "detail"),
    [
        ({"sessions": []}, f"waiting for hooklinesinker to list {SID}"),
        ({"reachable": lambda session, binding: False}, "waiting for its route to answer"),
        (
            {"sessions": [], "pane": "Do you want to proceed?\n"},
            "a permission prompt is open",
        ),
    ],
)
def test_a_start_waits_while_it_is_not_listed_or_not_reachable(
    changes: dict[str, object], detail: str
) -> None:
    progress = check_start(starting(), look(**changes), NOW)  # type: ignore[arg-type]

    assert (progress.state, progress.detail, progress.binding) == ("waiting", detail, starting())


def test_a_codex_start_waits_for_its_thread() -> None:
    binding = starting(harness="codex", session_id=None)

    progress = check_start(binding, look(sessions=[]), NOW)

    assert progress.detail == "waiting for the codex app server to open the thread"


@pytest.mark.parametrize(
    ("pane", "detail"),
    [
        (CLAUDE_TRUST, f"stopped at the trust-folder screen; attach with: {HINT}"),
        (
            "Select login method:\n",
            f"stopped at a login screen (Select login method); attach with: {HINT}",
        ),
        (None, "the agent's tmux pane closed before it was ready"),
    ],
)
def test_a_start_that_stops_at_a_screen_fails_at_once_with_how_to_attach(
    pane: str | None, detail: str
) -> None:
    progress = check_start(starting(), look(pane, sessions=[]), NOW)

    assert (progress.state, progress.binding.state, progress.binding.detail) == (
        "failed",
        "failed",
        f"{START_FAILED}: {detail}",
    )


def test_a_start_not_ready_after_90_seconds_fails_with_how_to_attach() -> None:
    progress = check_start(starting(), look(sessions=[]), NOW + timedelta(seconds=91))

    assert progress.binding.detail == (
        f"{START_FAILED}: not ready after 90s (waiting for hooklinesinker to list {SID}); "
        f"attach with: {HINT}"
    )


def test_the_checker_reads_the_pane_of_the_agents_tmux_session(
    tmp_path: Path, fake_tmux: FakeTmux
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    fake_tmux.show(CLAUDE_TRUST)
    check = start_checker(
        conn, lambda s, b: FakeRoute(), lambda socket: Tmux(socket, fake_tmux.executable)
    )

    progress = check(starting(tmux_target="-L bellhop-test enki:%0"), [], NOW)
    conn.close()

    assert progress.binding.detail == (
        f"{START_FAILED}: stopped at the trust-folder screen; attach with: "
        "tmux -L bellhop-test attach -t =enki"
    )
    assert fake_tmux.calls()[-1] == ["-L", "bellhop-test", "capture-pane", "-p", "-J", "-t", "%0"]


def test_the_launched_codex_thread_is_the_one_whose_preview_is_the_prompt(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    previews = {
        "t-extra": "",
        "t-other": "[bellhop bh_999 from x] no",
        "t-ours": "[bellhop bh_1 from x] hi",
    }

    with app_server(path, loaded=list(previews), previews=previews):
        found = find_thread(path, "bh_1")

    assert found == "t-ours"


def test_an_app_server_that_does_not_answer_has_no_thread_yet(short_tmp: Path) -> None:
    assert find_thread(short_tmp / "missing.sock", "bh_1") is None


def test_find_thread_prefers_a_prompt_match_over_an_empty_non_ephemeral_thread(
    short_tmp: Path,
) -> None:
    path = short_tmp / "app.sock"
    previews = {"t-empty": "", "t-prompt": "[bellhop bh_1 from x] hi"}
    ephemeral = {"t-empty": False, "t-prompt": False}

    with app_server(path, loaded=["t-empty", "t-prompt"], previews=previews, ephemeral=ephemeral):
        found = find_thread(path, "bh_1", allow_empty_preview=True)

    assert found == "t-prompt"


def test_find_thread_empty_preview_fallback_is_opt_in(short_tmp: Path) -> None:
    path = short_tmp / "app.sock"
    with app_server(path, loaded=["t-ours"], ephemeral={"t-ours": False}):
        strict = find_thread(path, "bh_1")
        naming = find_thread(path, "bh_1", allow_empty_preview=True)

    assert (strict, naming) == (None, "t-ours")


@pytest.mark.parametrize("settled", [False, True], ids=["waiting", "settle asked"])
def test_the_checker_finds_a_codex_thread_through_its_app_server(
    short_tmp: Path, tmp_path: Path, fake_tmux: FakeTmux, settled: bool
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    socket = short_tmp / "app.sock"
    binding = starting(harness="codex", session_id=None, app_server_socket=str(socket))
    begin_start(
        conn, binding, make_message(1, target_kind="agent", target="enki", route="launch"), NOW
    )
    if settled:
        settle_pending(conn, ["bh_000000000001"], NOW)
    fake_tmux.show("› Ask Codex\n? for shortcuts\nContext 1% used\n")
    check = start_checker(
        conn, lambda s, b: FakeRoute(), lambda socket: Tmux(socket, fake_tmux.executable)
    )
    thread = make_session("t-ours", harness="codex", pid=6161)

    with app_server(
        socket, loaded=["t-ours"], previews={"t-ours": "[bellhop bh_000000000001 from x] hi"}
    ):
        progress = check(binding, [thread], NOW)
    conn.close()

    assert (progress.state, progress.binding.session_id, progress.binding.app_server_pid) == (
        "ready",
        "t-ours",
        6161,
    )


def test_the_checker_waits_while_a_codex_thread_preview_is_empty_then_completes_on_prompt(
    short_tmp: Path, tmp_path: Path, fake_tmux: FakeTmux
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    socket = short_tmp / "app.sock"
    binding = starting(harness="codex", session_id=None, app_server_socket=str(socket))
    begin_start(
        conn, binding, make_message(1, target_kind="agent", target="enki", route="launch"), NOW
    )
    fake_tmux.show("› Ask Codex\n? for shortcuts\nContext 1% used\n")
    check = start_checker(
        conn, lambda s, b: FakeRoute(), lambda socket: Tmux(socket, fake_tmux.executable)
    )
    thread = make_session("t-ours", harness="codex", pid=6161)

    with app_server(socket, loaded=["t-ours"], ephemeral={"t-ours": False}) as server:
        waiting = check(binding, [thread], NOW)
        server.previews["t-ours"] = "[bellhop bh_000000000001 from x] hi"
        ready = check(binding, [thread], NOW + timedelta(seconds=1))
    conn.close()

    assert (waiting.state, waiting.binding.session_id, waiting.detail) == (
        "waiting",
        None,
        "waiting for the codex app server to open the thread",
    )
    assert (ready.state, ready.binding.session_id, ready.binding.app_server_pid) == (
        "ready",
        "t-ours",
        6161,
    )


@pytest.mark.parametrize(("after", "state"), [(10, "waiting"), (91, "failed")])
def test_a_start_whose_tmux_session_is_not_recorded_yet_waits_then_fails(
    tmp_path: Path, after: int, state: str
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    check = start_checker(conn, lambda s, b: FakeRoute(), Tmux)

    progress = check(starting(tmux_target=None), [], NOW + timedelta(seconds=after))
    conn.close()

    assert progress.state == state


def test_a_route_that_cannot_be_checked_is_not_reachable() -> None:
    class Unsafe(FakeRoute):
        def reachable(self, session: Session) -> bool:
            raise BellhopError("runtime directory is unsafe", code="runtime_dir_unsafe")

    assert reachable(lambda s, b: Unsafe(), make_session(SID), starting()) is False


def test_a_start_still_waits_just_inside_its_90_seconds() -> None:
    progress = check_start(starting(), look(sessions=[]), NOW + timedelta(seconds=89))

    assert progress.state == "waiting"


def test_a_listed_and_reachable_start_is_ready_whatever_its_first_prompt_says() -> None:
    pane = "❯ [bellhop bh_1 from x] the deploy said: Please run /login and Invalid API key\n"

    assert check_start(starting(), look(pane), NOW).state == "ready"


def test_a_start_left_starting_past_its_deadline_can_be_started_again_by_launch() -> None:
    stale = NOW + STARTUP + timedelta(seconds=31)

    assert (
        decide(starting(), retry=True, server_alive=False, now=stale),
        decide(starting(), retry=False, server_alive=False, now=stale),
        decide(starting(), retry=True, server_alive=False, now=NOW + STARTUP),
    ) == ("start", "queue", "queue")


@pytest.mark.parametrize(("after", "state"), [(10, "waiting"), (91, "failed")])
def test_a_tmux_that_does_not_answer_waits_then_fails_the_start(
    tmp_path: Path, after: int, state: str
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    broken = Tmux("bellhop-test", str(tmp_path / "no-tmux"))
    check = start_checker(conn, lambda s, b: FakeRoute(), lambda socket: broken)

    progress = check(starting(), [], NOW + timedelta(seconds=after))
    conn.close()

    assert (progress.state, "tmux did not run" in progress.detail) == (state, True)


def test_a_codex_server_is_alive_only_while_its_recorded_process_runs() -> None:
    binding = starting(
        harness="codex", state="failed", app_server_pid=6161, process_started_at=STARTED
    )
    running = {6161: Proc(6161, 1, STARTED)}

    assert (
        server_alive(binding, running),
        server_alive(binding, {}),
        server_alive(replace(binding, app_server_pid=None), running),
    ) == (True, False, False)


def test_a_listed_start_waiting_for_its_route_is_never_failed_by_its_pane_text() -> None:
    pane = "❯ [bellhop bh_1 from x] the deploy said: Please run /login\n"

    progress = check_start(starting(), look(pane, reachable=lambda s, b: False), NOW)

    assert (progress.state, progress.detail) == ("waiting", "waiting for its route to answer")


def test_a_start_setup_keeps_the_callers_environment_out_of_its_repr() -> None:
    setup = StartSetup({"GH_TOKEN": "secret-value"}, Tmux(), Path, "py", str)

    assert "secret-value" not in repr(setup)


@pytest.mark.parametrize(
    ("configured", "target"),
    [
        ("", "-S {tmp}/foreign.sock enki:%0"),
        ("", "-S {tmp}/tmux-{other}/default enki:%0"),
        ("", "-S {tmp}/tmux-{uid}/other enki:%0"),
        ("named", "-S {tmp}/tmux-{uid}/default enki:%0"),
        ("{tmp}/pinned/tmux-{uid}/default", "-S {tmp}/tmux-{uid}/default enki:%0"),
        ("fleet", "-L other enki:%0"),
        ("", "-L other enki:%0"),
    ],
)
def test_the_drainer_never_contacts_a_tmux_server_a_starting_row_chooses(
    tmp_path: Path, fake_tmux: FakeTmux, configured: str, target: str
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    env = {"PATH": str(Path(fake_tmux.executable).parent), "TMUX_TMPDIR": str(tmp_path)}
    parts = {"tmp": tmp_path, "uid": os.getuid(), "other": os.getuid() + 1}
    config = Config(Path("/c/config.toml"), tmux_socket=configured.format(**parts))
    check = drainer_starts(conn, lambda s, b: FakeRoute(), env, lambda: config)

    progress = check(starting(tmux_target=target.format(**parts)), [], NOW)
    conn.close()

    assert progress.state == "failed"
    assert progress.detail.endswith("is not the configured one")
    assert fake_tmux.calls() == []


@pytest.mark.parametrize("target", ["-L fleet enki:%0", "-S {tmp}/tmux-{uid}/fleet enki:%0"])
def test_the_drainer_checks_a_start_on_the_configured_server_however_it_is_spelled(
    tmp_path: Path, fake_tmux: FakeTmux, target: str
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    fake_tmux.show(CLAUDE_TRUST)
    env = {"PATH": str(Path(fake_tmux.executable).parent), "TMUX_TMPDIR": str(tmp_path)}
    config = Config(Path("/c/config.toml"), tmux_socket="fleet")
    check = drainer_starts(conn, lambda s, b: FakeRoute(), env, lambda: config)

    progress = check(starting(tmux_target=target.format(tmp=tmp_path, uid=os.getuid())), [], NOW)
    conn.close()

    assert progress.detail.startswith(f"{START_FAILED}: stopped at the trust-folder screen")


def test_without_tmux_on_path_the_drainer_tries_the_system_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = tmp_path / "usr-bin-tmux"
    system.write_text("#!/bin/sh\n")
    system.chmod(0o755)
    monkeypatch.setattr("bellhop.tmux.SYSTEM_TMUX", (str(tmp_path / "absent"), str(system)))

    assert tmux_executable({"PATH": str(tmp_path / "empty")}) == str(system)


def test_tmux_on_path_wins_over_the_system_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_path = tmp_path / "bin" / "tmux"
    on_path.parent.mkdir()
    on_path.write_text("#!/bin/sh\n")
    on_path.chmod(0o755)
    system = tmp_path / "usr-bin-tmux"
    system.write_text("#!/bin/sh\n")
    system.chmod(0o755)
    monkeypatch.setattr("bellhop.tmux.SYSTEM_TMUX", (str(system),))

    assert tmux_executable({"PATH": str(on_path.parent)}) == str(on_path)


def test_a_start_bellhop_cannot_make_fails() -> None:
    binding = starting(harness=cast(AgentHarness, "droid"))

    progress = check_start(binding, look(sessions=[]), NOW)

    assert (progress.state, progress.binding.detail) == (
        "failed",
        f"{START_FAILED}: bellhop cannot start droid sessions",
    )


def _ag_transcript(root: Path, session_id: str, envelope: str) -> Path:
    path = root / "brain" / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{envelope}\n</USER_REQUEST>",
    }
    path.write_text(json.dumps(record) + "\n")
    return path.resolve()


@pytest.mark.parametrize("command", [("agy",), ("agy", "--model", "gemini-3")])
def test_launching_an_antigravity_agent_requires_a_prompt_and_uses_prompt_interactive(
    command: tuple[str, ...],
) -> None:
    agent = AgentConfig("ki", "antigravity", command=command)
    with pytest.raises(BellhopError) as missing:
        plan_start(agent, None, runtime_dir=Path, python="py", new_id=str)

    start = plan_start(agent, "hello", runtime_dir=Path, python="py", new_id=str)

    assert missing.value.code == "usage"
    assert "--prompt or --start-prompt" in str(missing.value)
    assert (start.argv, start.session_id, start.socket) == (
        [*command, "--prompt-interactive", "hello"],
        None,
        None,
    )


def test_an_antigravity_start_becomes_live_with_the_conversation_of_its_own_pane(
    tmp_path: Path, fake_tmux: FakeTmux
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    real_sock = (tmp_path / "real.sock").resolve()
    real_sock.touch()
    link_sock = tmp_path / "link.sock"
    link_sock.symlink_to(real_sock)
    binding = starting(
        harness="antigravity",
        session_id=None,
        tmux_target=f"-S {link_sock} ki:%7",
    )
    begin_start(
        conn, binding, make_message(1, target_kind="agent", target="ki", route="launch"), NOW
    )
    fake_tmux.show("Antigravity CLI 1.6.2\n" + "─" * 25 + "\n> ")
    check = start_checker(
        conn, lambda s, b: FakeRoute(), lambda socket: Tmux(socket, fake_tmux.executable)
    )
    ours = make_session(
        "ag-ours",
        harness="antigravity",
        pid=8181,
        process_started_at=NOW,
        tmux_socket=str(real_sock),
        tmux_pane="%7",
        observed_at=NOW + timedelta(seconds=1),
    )

    progress = check(binding, [ours], NOW + timedelta(seconds=2))
    conn.close()

    assert (progress.state, progress.binding.session_id, progress.binding.pid) == (
        "ready",
        "ag-ours",
        8181,
    )


def test_an_antigravity_start_ignores_other_panes_sockets_harnesses_and_older_conversations(
    tmp_path: Path, fake_tmux: FakeTmux
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    sock = (tmp_path / "tmux.sock").resolve()
    sock.touch()
    other_sock = (tmp_path / "other.sock").resolve()
    other_sock.touch()
    binding = starting(
        harness="antigravity",
        session_id=None,
        tmux_target=f"-S {sock} ki:%7",
    )
    begin_start(
        conn, binding, make_message(1, target_kind="agent", target="ki", route="launch"), NOW
    )
    fake_tmux.show("Antigravity CLI 1.6.2\n" + "─" * 25 + "\n> ")
    check = start_checker(
        conn, lambda s, b: FakeRoute(), lambda socket: Tmux(socket, fake_tmux.executable)
    )
    other_pane = make_session(
        "ag-other",
        harness="antigravity",
        pid=8182,
        process_started_at=NOW,
        tmux_socket=str(sock),
        tmux_pane="%8",
    )
    other_socket = make_session(
        "ag-other-sock",
        harness="antigravity",
        pid=8183,
        process_started_at=NOW,
        tmux_socket=str(other_sock),
        tmux_pane="%7",
    )
    other_harness = make_session(
        "cl-same-pane",
        harness="claude",
        pid=8184,
        process_started_at=NOW,
        tmux_socket=str(sock),
        tmux_pane="%7",
    )
    older_same_pane = make_session(
        "ag-old",
        harness="antigravity",
        pid=8180,
        process_started_at=NOW - timedelta(seconds=10),
        tmux_socket=str(sock),
        tmux_pane="%7",
    )

    waiting_other_pane = check(binding, [other_pane], NOW + timedelta(seconds=5))
    waiting_other_sock = check(binding, [other_socket], NOW + timedelta(seconds=5))
    waiting_other_harness = check(binding, [other_harness], NOW + timedelta(seconds=5))
    waiting_older = check(binding, [older_same_pane], NOW + timedelta(seconds=5))
    timed_out = check(
        binding,
        [other_pane, other_socket, other_harness, older_same_pane],
        NOW + timedelta(seconds=91),
    )
    conn.close()

    assert (
        waiting_other_pane.state,
        waiting_other_sock.state,
        waiting_other_harness.state,
        waiting_older.state,
    ) == ("waiting", "waiting", "waiting", "waiting")
    assert timed_out.state == "failed"
    assert "waiting for hooklinesinker to list the antigravity session" in timed_out.detail


def test_an_antigravity_start_waits_for_a_readable_prompt_transcript_when_two_share_a_pane(
    tmp_path: Path, fake_tmux: FakeTmux
) -> None:
    conn = connect(tmp_path / "s.sqlite")
    sock = (tmp_path / "tmux.sock").resolve()
    sock.touch()
    binding = starting(
        agent="ki",
        harness="antigravity",
        session_id=None,
        tmux_target=f"-S {sock} ki:%7",
    )
    begin_start(
        conn, binding, make_message(1, target_kind="agent", target="ki", route="launch"), NOW
    )
    fake_tmux.show("Antigravity CLI 1.6.2\n" + "─" * 25 + "\n> ")
    check = start_checker(
        conn, lambda s, b: FakeRoute(), lambda socket: Tmux(socket, fake_tmux.executable)
    )
    sid_prompted = "11111111-1111-1111-1111-111111111111"
    sid_cleared = "22222222-2222-2222-2222-222222222222"
    first = make_session(
        sid_prompted,
        harness="antigravity",
        pid=8181,
        process_started_at=NOW,
        tmux_socket=str(sock),
        tmux_pane="%7",
        observed_at=NOW + timedelta(seconds=1),
    )
    cleared = make_session(
        sid_cleared,
        harness="antigravity",
        pid=8181,
        process_started_at=NOW,
        tmux_socket=str(sock),
        tmux_pane="%7",
        observed_at=NOW + timedelta(seconds=3),
    )

    waits = check(binding, [first, cleared], NOW + timedelta(seconds=4))
    readable = replace(
        first,
        transcript_path=_ag_transcript(
            tmp_path, sid_prompted, "[bellhop bh_000000000001 from x] hi"
        ),
    )
    picked_prompted = check(binding, [readable, cleared], NOW + timedelta(seconds=5))
    conn.close()

    assert (waits.state, waits.binding.session_id) == ("waiting", None)
    assert (picked_prompted.state, picked_prompted.binding.session_id) == ("ready", sid_prompted)


ANTIGRAVITY_SIGN_IN = "You are currently not signed in.\nSelect login method:\n"


def test_antigravity_folder_trust_fails_immediately() -> None:
    pane = "Do you trust the contents of this project?\n> Yes, I trust this folder\n"
    progress = check_start(
        starting(harness="antigravity", session_id=None), look(pane, sessions=[]), NOW
    )

    assert progress.state == "failed"
    assert "stopped at the trust-folder screen" in progress.detail


def test_antigravity_can_finish_signing_in_during_startup() -> None:
    binding = starting(harness="antigravity", session_id=None)
    initial = check_start(binding, look(ANTIGRAVITY_SIGN_IN, sessions=[]), NOW)
    assert initial.state == "waiting"
    session = make_session(SID, harness="antigravity", pid=5151)
    ready = check_start(
        initial.binding, look("", thread=SID, sessions=[session]), NOW + timedelta(seconds=1)
    )
    assert (ready.state, ready.binding.state, ready.binding.session_id) == ("ready", "live", SID)


def test_antigravity_sign_in_grace_runs_from_the_original_start() -> None:
    binding = starting(harness="antigravity", session_id=None)
    screen = look(ANTIGRAVITY_SIGN_IN, sessions=[])
    waiting = check_start(binding, screen, NOW + timedelta(seconds=19))
    assert waiting.state == "waiting"
    failed = check_start(waiting.binding, screen, NOW + timedelta(seconds=20))
    assert failed.state == "failed"
    assert failed.detail == (
        f"{START_FAILED}: stopped at a login screen (You are currently not signed in); "
        f"attach with: {HINT}"
    )
