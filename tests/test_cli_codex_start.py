import json
import os
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bellhop.cli import main
from bellhop.cli.codex_start import (
    FORBIDDEN_COMMAND_OPTIONS,
    FORBIDDEN_SERVER_OPTIONS,
    PROMPT_BYTE_LIMIT,
    check_argv,
    read_prompt_file,
    reservation_lock,
)
from bellhop.cli.info import kept_socket
from bellhop.errors import BellhopError
from bellhop.models import Attempt, Binding
from bellhop.paths import state_dir
from bellhop.store import (
    add_attempt,
    complete_attempt,
    connect,
    get_attempt,
    get_binding,
    put_binding,
)
from bellhop.trace import read_events
from conftest import Bell
from fake_app_server import app_server

THREAD = "9a9a9a9a-0000-4000-8000-000000000070"
BOOTSTRAP = "read your instructions; a message follows"

FAKE_SERVER = """import json, os, pathlib, socket, struct, sys, threading, time
events = pathlib.Path(os.environ["FAKE_EVENTS"])
env_out = pathlib.Path(os.environ["FAKE_SERVER_ENV"])
env_out.write_text(json.dumps({k: os.environ.get(k) for k in ("STARTER_ONLY", "CONFIG_ONLY", "SHARED")}))
with events.open("a") as f:
    f.write(json.dumps({"event": "server_argv", "argv": sys.argv[1:]}) + "\\n")
mode = os.environ.get("FAKE_SERVER_MODE", "ok")
if mode == "exit":
    sys.exit(4)
listen = sys.argv[sys.argv.index("--listen") + 1].removeprefix("unix://")
sock = socket.socket(socket.AF_UNIX)
sock.bind(listen)
sock.listen(8)
if mode == "hang":
    with events.open("a") as f:
        f.write(json.dumps({"event": "server_listening", "mode": "hang"}) + "\\n")
    time.sleep(60)
def unframe(buf):
    if len(buf) < 2:
        return None
    marker = buf[1] & 0x7f
    pos = 2
    if marker == 126:
        if len(buf) < 4:
            return None
        size = struct.unpack(">H", buf[2:4])[0]; pos = 4
    elif marker == 127:
        if len(buf) < 10:
            return None
        size = struct.unpack(">Q", buf[2:10])[0]; pos = 10
    else:
        size = marker
    mask = buf[pos:pos+4] if buf[1] & 0x80 else b""
    pos += len(mask)
    if len(buf) < pos + size:
        return None
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(buf[pos:pos+size])) if mask else buf[pos:pos+size]
    return buf[0] & 0x0f, data, buf[pos+size:]
def frame(payload):
    n = len(payload)
    if n < 126:
        head = bytes([0x81, n])
    elif n < 65536:
        head = bytes([0x81, 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x81, 127]) + struct.pack(">Q", n)
    return head + payload
def handle(conn):
    try:
        buf = b""
        while b"\\r\\n\\r\\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
        _, buf = buf.split(b"\\r\\n\\r\\n", 1)
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\\r\\nUpgrade: websocket\\r\\n\\r\\n")
        while True:
            parsed = unframe(buf)
            if parsed is None:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
                continue
            _, data, buf = parsed
            msg = json.loads(data)
            if "id" not in msg:
                continue
            method = msg["method"]
            if method == "initialize":
                result = {"userAgent": "fake"}
            elif method == "thread/loaded/list":
                result = {"data": []}
            else:
                result = {}
            conn.sendall(frame(json.dumps({"id": msg["id"], "result": result}).encode()))
    finally:
        conn.close()
with events.open("a") as f:
    f.write(json.dumps({"event": "server_ready"}) + "\\n")
stop_at = pathlib.Path(os.environ.get("FAKE_SERVER_DIE", str(events) + ".never"))
def accept_loop():
    while True:
        try:
            c, _ = sock.accept()
        except OSError:
            return
        threading.Thread(target=handle, args=(c,), daemon=True).start()
threading.Thread(target=accept_loop, daemon=True).start()
while not stop_at.exists():
    time.sleep(0.05)
sock.close()
sys.exit(9)
"""

FAKE_TUI = """import json, os, pathlib, signal, sqlite3, sys, time
events = pathlib.Path(os.environ["FAKE_EVENTS"])
env_out = pathlib.Path(os.environ["FAKE_TUI_ENV"])
env_out.write_text(json.dumps({k: os.environ.get(k) for k in ("STARTER_ONLY", "CONFIG_ONLY", "SHARED")}))
with events.open("a") as f:
    f.write(json.dumps({"event": "tui_argv", "argv": sys.argv[1:]}) + "\\n")
marker_file = os.environ.get("FAKE_TUI_STARTED")
if marker_file:
    pathlib.Path(marker_file).write_text("started")
signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))
sleep_s = float(os.environ.get("FAKE_TUI_SLEEP", "0"))
if sleep_s > 0:
    time.sleep(sleep_s)
bind_store = os.environ.get("FAKE_BIND_STORE")
if bind_store:
    with sqlite3.connect(bind_store) as conn:
        conn.execute("UPDATE start_attempts SET state = 'live' WHERE agent = 'coder'")
sys.exit(int(os.environ.get("FAKE_TUI_EXIT", "0")))
"""


def write_config(
    bell: Bell,
    *,
    harness: str = "codex",
    command: list[str] | None = None,
    server_command: list[str] | None = None,
    env: dict[str, str] | None = None,
    unavailable: str | None = None,
) -> Path:
    path = bell.tmp / "config-home" / "bellhop" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["[agents.coder]", f'harness = "{harness}"', f'cwd = "{bell.tmp}"']
    if command is not None:
        lines.append(f"command = {json.dumps(command)}")
    if server_command is not None:
        lines.append(f"server_command = {json.dumps(server_command)}")
    if env is not None:
        pairs = ", ".join(f"{k} = {json.dumps(v)}" for k, v in env.items())
        lines.append(f"env = {{{pairs}}}")
    if unavailable is not None:
        lines.append(f"unavailable = {json.dumps(unavailable)}")
    path.write_text("\n".join(lines) + "\n")
    return path


def announce(bell: Bell, attempt: str = "a1", seconds: int = 60) -> tuple[str, Path]:
    deadline = (datetime.now(UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    code, payload = bell.run(
        "start", "announce", "coder", "--attempt", attempt, "--deadline", deadline
    )
    assert code == 0, payload
    with closing(connect(state_dir(os.environ) / "bellhop.sqlite")) as conn:
        row = get_attempt(conn, "coder", attempt)
    assert row is not None and row.marker is not None and row.app_server_socket is not None
    return row.marker, Path(row.app_server_socket)


def fake_scripts(tmp_path: Path) -> tuple[Path, Path]:
    server = tmp_path / "fake_server.py"
    tui = tmp_path / "fake_tui.py"
    server.write_text(FAKE_SERVER)
    tui.write_text(FAKE_TUI)
    return server, tui


def write_prompt(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def read_events_file(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize(
    ("argv", "forbidden"),
    [
        (["codex", "-c", "model=x"], FORBIDDEN_COMMAND_OPTIONS),
        (["codex", "app-server", "-c", "a=1"], FORBIDDEN_SERVER_OPTIONS),
    ],
)
def test_check_argv_accepts_safe_configurations(argv: list[str], forbidden: frozenset[str]) -> None:
    assert check_argv(argv, what="cmd", forbidden=forbidden) == argv


@pytest.mark.parametrize(
    ("argv", "forbidden", "flagged"),
    [
        (["codex", "--remote", "unix:///x"], FORBIDDEN_COMMAND_OPTIONS, "--remote"),
        (["codex", "--remote=unix:///x"], FORBIDDEN_COMMAND_OPTIONS, "--remote"),
        (["codex", "--no-daemon"], FORBIDDEN_COMMAND_OPTIONS, "--no-daemon"),
        (["codex", "--oss"], FORBIDDEN_COMMAND_OPTIONS, "--oss"),
        (["codex", "--profile", "p"], FORBIDDEN_COMMAND_OPTIONS, "--profile"),
        (["codex", "-pwork"], FORBIDDEN_COMMAND_OPTIONS, "-p"),
        (["codex", "--cloud"], FORBIDDEN_COMMAND_OPTIONS, "--cloud"),
        (["codex", "--"], FORBIDDEN_COMMAND_OPTIONS, "--"),
        (["codex", "--", "--remote"], FORBIDDEN_COMMAND_OPTIONS, "--"),
        (["codex", "app-server", "--listen", "unix:///x"], FORBIDDEN_SERVER_OPTIONS, "--listen"),
        (["codex", "app-server", "--listen=unix:///x"], FORBIDDEN_SERVER_OPTIONS, "--listen"),
        (["codex", "app-server", "--stdio"], FORBIDDEN_SERVER_OPTIONS, "--stdio"),
        (["codex", "app-server", "--"], FORBIDDEN_SERVER_OPTIONS, "--"),
        (["codex", "app-server", "--", "--listen"], FORBIDDEN_SERVER_OPTIONS, "--"),
        (["FOO=1", "codex"], FORBIDDEN_COMMAND_OPTIONS, "program"),
        ([], FORBIDDEN_COMMAND_OPTIONS, "must not be empty"),
        ([""], FORBIDDEN_COMMAND_OPTIONS, "must not be empty"),
    ],
)
def test_check_argv_rejects_route_overrides_and_assignments(
    argv: list[str], forbidden: frozenset[str], flagged: str
) -> None:
    with pytest.raises(BellhopError, match=flagged) as info:
        check_argv(argv, what="cmd", forbidden=forbidden)
    assert info.value.exit_code == 2


def test_read_prompt_file_accepts_marker_only_and_marker_with_phrase(tmp_path: Path) -> None:
    marker = "[bellhop-start 0011]"
    assert read_prompt_file(str(write_prompt(tmp_path / "m.txt", marker)), marker) == marker
    full = f"{marker} {BOOTSTRAP}\n"
    assert read_prompt_file(str(write_prompt(tmp_path / "f.txt", full)), marker) == full
    prefix = f"{marker} ".encode()
    exact_bytes = prefix + "é".encode() * ((PROMPT_BYTE_LIMIT - len(prefix)) // 2)
    if len(exact_bytes) < PROMPT_BYTE_LIMIT:
        exact_bytes += b"a"
    exact_path = tmp_path / "exact.txt"
    exact_path.write_bytes(exact_bytes)
    assert len(exact_bytes) == PROMPT_BYTE_LIMIT
    assert read_prompt_file(str(exact_path), marker) == exact_bytes.decode("utf-8")


def test_read_prompt_file_rejects_multibyte_over_limit(tmp_path: Path) -> None:
    marker = "[bellhop-start 0011]"
    prefix = f"{marker} ".encode()
    over_bytes = prefix + "é".encode() * ((PROMPT_BYTE_LIMIT - len(prefix)) // 2)
    if len(over_bytes) == PROMPT_BYTE_LIMIT:
        over_bytes += b"a"
    else:
        over_bytes += b"aa"
    over_path = tmp_path / "over.txt"
    over_path.write_bytes(over_bytes)
    assert len(over_bytes) == PROMPT_BYTE_LIMIT + 1
    with pytest.raises(BellhopError) as info:
        read_prompt_file(str(over_path), marker)
    assert info.value.exit_code == 2


def test_read_prompt_file_rejects_invalid_inputs_without_echo(tmp_path: Path) -> None:
    marker = "[bellhop-start 0011]"
    canary = "CANARY-NEVER-ECHO"
    missing = tmp_path / "missing.txt"
    directory = tmp_path / "dir"
    directory.mkdir()
    target = write_prompt(tmp_path / "target.txt", f"{marker} {canary}")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    oversized = tmp_path / "big.txt"
    oversized.write_bytes(marker.encode() + b" " + b"x" * PROMPT_BYTE_LIMIT)
    bad_utf8 = tmp_path / "bad.bin"
    bad_utf8.write_bytes(b"\xff\xfe" + canary.encode())
    empty = write_prompt(tmp_path / "empty.txt", "  \n\t ")
    control = write_prompt(tmp_path / "ctrl.txt", f"{marker} {canary}\x07")
    wrong = write_prompt(tmp_path / "wrong.txt", f"[bellhop-start 9999] {canary}")
    no_marker = write_prompt(tmp_path / "plain.txt", canary)

    cases = [
        (missing, 2),
        (directory, 2),
        (link, 2),
        (fifo, 2),
        (oversized, 2),
        (bad_utf8, 2),
        (empty, 2),
        (control, 2),
        (wrong, 1),
        (no_marker, 1),
    ]
    for path, expected_exit in cases:
        with pytest.raises(BellhopError) as info:
            read_prompt_file(str(path), marker)
        assert info.value.exit_code == expected_exit, path.name
        assert canary not in str(info.value), path.name


@pytest.mark.parametrize(
    ("setup_case", "expected_code", "match"),
    [
        ("unknown-agent", 3, "no agent 'coder'"),
        ("wrong-harness", 2, "only for codex agents"),
        ("no-command", 2, "custom-unavail"),
        ("unknown-attempt", 3, "no start attempt"),
        ("expired-attempt", 1, "passed its deadline"),
        ("settled-attempt", 1, "already ended as failed"),
        ("wrong-runtime", 1, "unexpected reserved socket"),
        ("existing-socket", 1, "already exists"),
        ("json-flag", 2, "unrecognized arguments: --json"),
        ("leading-json-flag", 2, "unrecognized arguments: --json"),
        ("extra-arg", 2, "unrecognized arguments: extra"),
    ],
)
def test_codex_start_refuses_invalid_preconditions(
    bell: Bell,
    monkeypatch: pytest.MonkeyPatch,
    setup_case: str,
    expected_code: int,
    match: str,
) -> None:
    prompt = write_prompt(bell.tmp / "p.txt", "[bellhop-start 0000] hi")
    argv = ["codex-start", "coder", "--attempt", "a1", "--prompt-file", str(prompt)]
    if setup_case == "unknown-agent":
        write_config(bell)
        argv[1] = "missing"
        match = "no agent 'missing'"
    elif setup_case == "wrong-harness":
        write_config(bell, harness="claude", command=["/usr/bin/true"])
    elif setup_case == "no-command":
        write_config(bell, command=[], unavailable="custom-unavail")
    elif setup_case == "unknown-attempt":
        write_config(bell, command=["/usr/bin/true"])
    elif setup_case in ("expired-attempt", "settled-attempt", "wrong-runtime", "existing-socket"):
        write_config(bell, command=["/usr/bin/true"])
        marker, sock = announce(bell)
        write_prompt(prompt, f"{marker} {BOOTSTRAP}")
        if setup_case == "expired-attempt":
            with closing(connect(state_dir(os.environ) / "bellhop.sqlite")) as conn:
                conn.execute("UPDATE start_attempts SET deadline = '2026-01-01T00:00:00Z'")
        elif setup_case == "settled-attempt":
            bell.run("start", "fail", "coder", "--attempt", "a1", "--reason", "boom")
        elif setup_case == "wrong-runtime":
            other_rt = bell.tmp / "other-rt"
            other_rt.mkdir(mode=0o700)
            monkeypatch.setenv("BELLHOP_RUNTIME_DIR", str(other_rt))
        elif setup_case == "existing-socket":
            sock.write_text("keep-me")
    elif setup_case == "json-flag":
        argv.append("--json")
    elif setup_case == "leading-json-flag":
        argv.insert(0, "--json")
    elif setup_case == "extra-arg":
        argv.append("extra")

    code = main(argv)
    captured = bell.capsys.readouterr()
    assert code == expected_code
    assert captured.out == ""
    assert match in captured.err
    if setup_case == "existing-socket":
        assert sock.read_text() == "keep-me"


def test_codex_start_refuses_simultaneous_start_on_same_reservation(bell: Bell) -> None:
    write_config(bell, command=["/usr/bin/true"])
    marker, sock = announce(bell)
    prompt = write_prompt(bell.tmp / "p.txt", f"{marker} {BOOTSTRAP}")
    state = state_dir(os.environ)

    with reservation_lock(state, sock):
        code = main(["codex-start", "coder", "--attempt", "a1", "--prompt-file", str(prompt)])

    captured = bell.capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert "already being started" in captured.err


def test_bind_preserves_strict_start_pin_on_same_session(bell: Bell) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    sock = str(bell.tmp / "codex-coder-0123abcd.sock")
    with closing(connect(state_dir(os.environ) / "bellhop.sqlite")) as conn:
        attempt = Attempt(
            agent="coder",
            attempt_id="a1",
            harness="codex",
            state="starting",
            session_id=None,
            marker="[bellhop-start 0011]",
            app_server_socket=sock,
            deadline=now + timedelta(seconds=60),
            announced_at=now,
        )
        assert add_attempt(conn, attempt, now) is None
        live = Binding(
            agent="coder",
            harness="codex",
            state="live",
            session_id=THREAD,
            pid=None,
            process_started_at=now,
            app_server_socket=sock,
            app_server_pid=123,
            tmux_target=None,
            cause="start a1",
            detail=None,
            updated_at=now,
        )
        done = replace(attempt, state="live", session_id=THREAD)
        assert complete_attempt(conn, attempt, done, held=None, binding=live, clock=lambda: now)
        first = get_binding(conn, "coder")
        assert first is not None and first.pinned_socket is True

        rebound = replace(live, app_server_socket="/tmp/other.sock", cause="bind")
        put_binding(conn, replace(rebound, app_server_socket=kept_socket(live, rebound)))
        after_bind = get_binding(conn, "coder")
        assert after_bind is not None and after_bind.pinned_socket is True

        # Ordinary launch with a "start ..." cause on another socket is NOT pinned.
        put_binding(
            conn,
            replace(
                live,
                session_id="other-thread",
                app_server_socket="/tmp/other.sock",
                app_server_pid=456,
                cause="start work",
            ),
        )
        after_launch = get_binding(conn, "coder")
        assert after_launch is not None and after_launch.pinned_socket is False


def test_codex_start_runs_server_then_tui_with_starter_env_and_cleans_up(
    bell: Bell, tmp_path: Path
) -> None:
    server_script, tui_script = fake_scripts(tmp_path)
    events = tmp_path / "events.jsonl"
    server_env_file = tmp_path / "server-env.json"
    tui_env_file = tmp_path / "tui-env.json"
    write_config(
        bell,
        command=[sys.executable, str(tui_script)],
        server_command=[sys.executable, str(server_script)],
        env={"CONFIG_ONLY": "from-config", "SHARED": "from-config"},
    )
    marker, sock = announce(bell)
    prompt_text = f"{marker} -dash {BOOTSTRAP}"
    prompt = write_prompt(tmp_path / "bootstrap.txt", prompt_text)
    env = {
        **os.environ,
        "FAKE_EVENTS": str(events),
        "FAKE_SERVER_ENV": str(server_env_file),
        "FAKE_TUI_ENV": str(tui_env_file),
        "FAKE_BIND_STORE": str(state_dir(os.environ) / "bellhop.sqlite"),
        "FAKE_TUI_EXIT": "7",
        "STARTER_ONLY": "from-starter",
        "SHARED": "from-starter",
    }

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "bellhop",
            "codex-start",
            "coder",
            "--attempt",
            "a1",
            "--prompt-file",
            str(prompt),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 7
    recorded = read_events_file(events)
    assert [row["event"] for row in recorded] == ["server_argv", "server_ready", "tui_argv"]
    assert recorded[0]["argv"] == ["--listen", f"unix://{sock}"]
    assert recorded[2]["argv"] == ["--remote", f"unix://{sock}", "--", prompt_text]
    expected_env = {"STARTER_ONLY": "from-starter", "CONFIG_ONLY": None, "SHARED": "from-starter"}
    assert json.loads(server_env_file.read_text()) == expected_env
    assert json.loads(tui_env_file.read_text()) == expected_env
    assert not sock.exists()
    assert not (state_dir(env) / "codex-coder.log").exists()
    traced = json.dumps(read_events(env, count=20))
    assert BOOTSTRAP not in traced
    assert "-dash" not in traced


def test_codex_start_early_tui_exit_zero_fails_before_binding(bell: Bell, tmp_path: Path) -> None:
    server_script, tui_script = fake_scripts(tmp_path)
    write_config(
        bell,
        command=[sys.executable, str(tui_script)],
        server_command=[sys.executable, str(server_script)],
    )
    marker, sock = announce(bell, attempt="early0", seconds=30)
    prompt = write_prompt(tmp_path / "p-early0.txt", f"{marker} {BOOTSTRAP}")
    env = {
        **os.environ,
        "FAKE_EVENTS": str(tmp_path / "events-early0.jsonl"),
        "FAKE_SERVER_ENV": str(tmp_path / "senv-early0.json"),
        "FAKE_TUI_ENV": str(tmp_path / "tenv-early0.json"),
        "FAKE_TUI_EXIT": "0",
    }

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "bellhop",
            "codex-start",
            "coder",
            "--attempt",
            "early0",
            "--prompt-file",
            str(prompt),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 1
    assert "exited with status 0 before the start attempt bound" in result.stderr
    assert not sock.exists()
    assert (state_dir(env) / "codex-coder.log").exists()


def test_codex_start_failure_modes_never_fall_back_to_tui(bell: Bell, tmp_path: Path) -> None:
    server_script, tui_script = fake_scripts(tmp_path)
    write_config(
        bell,
        command=[sys.executable, str(tui_script)],
        server_command=[sys.executable, str(server_script)],
    )
    for mode, attempt in (("exit", "a1"), ("hang", "a2")):
        events = tmp_path / f"events-{mode}.jsonl"
        marker, sock = announce(bell, attempt=attempt, seconds=5)
        prompt = write_prompt(tmp_path / f"p-{mode}.txt", f"{marker} {BOOTSTRAP}")
        env = {
            **os.environ,
            "FAKE_EVENTS": str(events),
            "FAKE_SERVER_ENV": str(tmp_path / f"senv-{mode}.json"),
            "FAKE_TUI_ENV": str(tmp_path / f"tenv-{mode}.json"),
            "FAKE_SERVER_MODE": mode,
        }
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "bellhop",
                "codex-start",
                "coder",
                "--attempt",
                attempt,
                "--prompt-file",
                str(prompt),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert result.returncode == 1
        recorded = [row["event"] for row in read_events_file(events)]
        assert "server_argv" in recorded
        assert "tui_argv" not in recorded
        assert not sock.exists()
        assert (state_dir(env) / "codex-coder.log").exists()
        assert BOOTSTRAP not in result.stderr
        bell.run("start", "fail", "coder", "--attempt", attempt, "--reason", "cleanup")


def test_codex_start_stops_disconnected_tui_on_deadline_and_server_death(
    bell: Bell, tmp_path: Path
) -> None:
    server_script, tui_script = fake_scripts(tmp_path)
    write_config(
        bell,
        command=[sys.executable, str(tui_script)],
        server_command=[sys.executable, str(server_script)],
    )

    # Case 1: deadline passes while attempt is still starting.
    marker, sock = announce(bell, attempt="exp", seconds=4)
    prompt = write_prompt(tmp_path / "p-exp.txt", f"{marker} {BOOTSTRAP}")
    tui_started_exp = tmp_path / "tui-started-exp"
    env = {
        **os.environ,
        "FAKE_EVENTS": str(tmp_path / "events-exp.jsonl"),
        "FAKE_SERVER_ENV": str(tmp_path / "senv-exp.json"),
        "FAKE_TUI_ENV": str(tmp_path / "tenv-exp.json"),
        "FAKE_TUI_SLEEP": "30",
        "FAKE_TUI_STARTED": str(tui_started_exp),
    }
    started_at = time.monotonic()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "bellhop",
            "codex-start",
            "coder",
            "--attempt",
            "exp",
            "--prompt-file",
            str(prompt),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 1
    assert tui_started_exp.exists()
    assert "deadline passed" in result.stderr
    assert time.monotonic() - started_at < 15
    assert not sock.exists()

    # Case 2: server dies before attempt binds.
    die = tmp_path / "die-now"
    marker2, sock2 = announce(bell, attempt="die", seconds=30)
    prompt2 = write_prompt(tmp_path / "p-die.txt", f"{marker2} {BOOTSTRAP}")
    tui_started = tmp_path / "tui-started"
    env2 = {
        **os.environ,
        "FAKE_EVENTS": str(tmp_path / "events-die.jsonl"),
        "FAKE_SERVER_ENV": str(tmp_path / "senv-die.json"),
        "FAKE_TUI_ENV": str(tmp_path / "tenv-die.json"),
        "FAKE_TUI_SLEEP": "30",
        "FAKE_TUI_STARTED": str(tui_started),
        "FAKE_SERVER_DIE": str(die),
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "bellhop",
            "codex-start",
            "coder",
            "--attempt",
            "die",
            "--prompt-file",
            str(prompt2),
        ],
        env=env2,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        limit = time.monotonic() + 10
        while not tui_started.exists() and time.monotonic() < limit:
            time.sleep(0.05)
        assert tui_started.exists()
        die.write_text("stop")
        _, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    assert proc.returncode == 1
    assert "app server exited" in err
    assert str(state_dir(env2) / "codex-coder.log") in err
    assert not sock2.exists()


def test_start_complete_ignores_unrelated_server_with_same_thread(
    bell: Bell, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BELLHOP_FAKE_ROUTES", raising=False)
    write_config(bell, command=["/usr/bin/true"])
    marker, reserved = announce(bell)
    unrelated = reserved.parent / "codex-other-deadbeef.sock"
    with (
        app_server(reserved, loaded=[THREAD], previews={THREAD: f"{marker} work"}),
        app_server(unrelated, loaded=[THREAD]),
    ):
        bell.sessions(bell.record("codex", THREAD, "codex"))
        code, payload = bell.run(
            "start", "complete", "coder", "--attempt", "a1", "--session", THREAD
        )
        assert code == 0, payload
        with closing(connect(state_dir(os.environ) / "bellhop.sqlite")) as conn:
            assert get_binding(conn, "coder") is not None

    # Reserved server stopped while unrelated still has the thread loaded -> start complete refuses.
    _marker2, reserved2 = announce(bell, attempt="a2")
    monkeypatch.setattr(
        "bellhop.cli.starting.candidates",
        lambda attempt, around: (THREAD,),
    )
    with closing(connect(state_dir(os.environ) / "bellhop.sqlite")) as conn:
        conn.execute("DELETE FROM bindings")
    with app_server(unrelated, loaded=[THREAD]):
        bell.sessions(bell.record("codex", THREAD, "codex"))
        code, payload = bell.run(
            "start", "complete", "coder", "--attempt", "a2", "--session", THREAD
        )
        assert (code, payload["error"]["code"]) == (1, "start_not_ready")
        assert str(reserved2) in payload["error"]["message"]
