"""Exercise `bellhop start` through the real CLI and drainer in a private, synthetic world.

Everything lives in a temporary folder: home, XDG folders, runtime folder, store and transcripts.
hooklinesinker, tmux, the agents and the routes are fakes from tests/. `--bellhop PATH` exercises an
installed bellhop instead of this checkout; only the fake Codex server still uses the checkout's
WebSocket framing then.
"""

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from fake_app_server import app_server  # noqa: E402

FAKES = ROOT / "tests" / "fakes"
SOURCE = ROOT / "src"
EXAMPLE = ROOT / "docs" / "examples" / "external_start.py"
CODEX_EXAMPLE = ROOT / "docs" / "examples" / "codex_external_start.py"
CODEX_BOOTSTRAP = "read your instructions; a message follows"
WORK_TABLES = ("messages", "bindings", "start_attempts")
CHILD_SECONDS = 10.0
DRAINER_SECONDS = 30.0
LATE_DRAINER_SECONDS = 2.5
GONE_SECONDS = 0.5
CLAUDE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
CODEX = "33333333-3333-4333-8333-333333333333"
AGY = "44444444-4444-4444-8444-444444444444"
CODEX_STRICT = "55555555-5555-4555-8555-555555555555"
SESSION_VARIABLE = {
    "claude": "CLAUDE_CODE_SESSION_ID",
    "codex": "CODEX_THREAD_ID",
    "antigravity": "ANTIGRAVITY_CONVERSATION_ID",
}
FAKE_AGENT = """
import json, os, pathlib, subprocess, sys, time
world = pathlib.Path(os.environ["PROBE_WORLD"])
session = sys.argv[sys.argv.index("--session-id") + 1]
started = subprocess.run(["ps", "-o", "lstart=", "-p", str(os.getpid())], capture_output=True,
                         text=True, env={"TZ": "UTC0", "LC_ALL": "C", "PATH": "/bin:/usr/bin"}).stdout
stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.strptime(" ".join(started.split()), "%a %b %d %H:%M:%S %Y"))
transcript = world / "example.txt"
transcript.touch()
record = {"protocol": 1, "bindingId": "e", "agent": "claude", "phase": "idle", "running": True,
          "observedAt": stamp, "session": {"id": session, "cwd": str(world), "title": "example",
          "transcriptPath": str(transcript)}, "process": {"pid": os.getpid(), "startedAt": stamp}}
(world / "hls.json").write_text(json.dumps({"protocol": 1, "sessions": [record], "problems": []}))
env = {**os.environ, "CLAUDE_CODE_SESSION_ID": session}
who = subprocess.run(["bellhop", "whoami", "--json"], env=env, capture_output=True, text=True)
(world / "example-whoami.json").write_text(who.stdout)
while world.exists() and not (world / "example-stop").exists():
    time.sleep(0.05)
"""


class Failed(Exception):
    pass


class Interrupted(BaseException):
    pass


def end(child: subprocess.Popen[str]) -> bool:
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=CHILD_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=CHILD_SECONDS)
    if child.stdout is not None:
        child.stdout.close()
    if child.stderr is not None:
        child.stderr.close()
    return child.poll() is not None


def try_lock(path: Path) -> int | None:
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    return descriptor


def copy_store(store: Path, copy: Path) -> None:
    with (
        contextlib.closing(sqlite3.connect(store, timeout=5)) as conn,
        contextlib.closing(sqlite3.connect(copy)) as kept,
    ):
        conn.backup(kept)


def forget_work(store: Path) -> None:
    with contextlib.closing(sqlite3.connect(store, timeout=5)) as conn, conn:
        query = "SELECT name FROM sqlite_master WHERE type = 'table'"
        present = {name for (name,) in conn.execute(query)}
        for table in WORK_TABLES:
            if table in present:
                conn.execute(f"DELETE FROM {table}")  # noqa: S608


@dataclass
class World:
    path: Path
    installed: Path | None = None
    children: list[subprocess.Popen[str]] = field(default_factory=list)

    @property
    def state(self) -> Path:
        return self.path / "state" / "bellhop"

    @property
    def store(self) -> Path:
        return self.state / "bellhop.sqlite"

    @property
    def env(self) -> dict[str, str]:
        home = self.path / "home"
        return {
            "PATH": f"{self.path / 'bin'}:/usr/bin:/bin",
            "HOME": str(home),
            "TMPDIR": str(self.path / "tmp"),
            "BELLHOP_RUNTIME_DIR": str(self.path / "rt"),
            "BELLHOP_HOOKLINESINKER": str(FAKES / "hooklinesinker"),
            "FAKE_HLS_OUTPUT": str(self.path / "hls.json"),
            "BELLHOP_FAKE_ROUTES": str(self.path / "routes.json"),
            "PROBE_WORLD": str(self.path),
            **({"PYTHONPATH": str(SOURCE)} if self.installed is None else {}),
            **{
                f"XDG_{name}_HOME": str(self.path / name.lower())
                for name in ("CONFIG", "STATE", "DATA", "CACHE")
            },
        }

    def own(
        self,
        *argv: str,
        env: Mapping[str, str] | None = None,
        stdout: int | None = subprocess.PIPE,
        stderr: int | None = None,
        pass_fds: Sequence[int] = (),
    ) -> subprocess.Popen[str]:
        child = subprocess.Popen(
            argv,
            env={**self.env, **(env or {})},
            cwd=self.path,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            text=True,
            pass_fds=pass_fds,
        )
        self.children.append(child)
        return child

    def spawn(self, *argv: str, env: Mapping[str, str] | None = None) -> subprocess.Popen[str]:
        return self.own(str(self.path / "bin" / "bellhop"), *argv, "--json", env=env)

    def run(self, *argv: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        out, _ = self.spawn(*argv, env=env).communicate(timeout=30)
        payload: dict[str, Any] = json.loads(out)
        return payload

    def start(self, action: str, agent: str, attempt: str, *more: str, **env: str) -> Any:
        return self.run("start", action, agent, "--attempt", attempt, *more, env=env)

    def show(self, *records: dict[str, object]) -> None:
        payload = {"protocol": 1, "sessions": list(records), "problems": []}
        (self.path / "hls.json").write_text(json.dumps(payload))

    def route(self, *, reachable: bool) -> None:
        settings = {"reachable": reachable, "echo": True}
        log = str(self.path / "pushes.jsonl")
        (self.path / "routes.json").write_text(json.dumps({"log": log, "default": settings}))

    def pushes(self) -> list[tuple[str, str]]:
        log = self.path / "pushes.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [(row["session_id"], row["text"].split("] ", 1)[1]) for row in rows]

    def message(self, message_id: str) -> tuple[str, str | None]:
        found = self.run("status", message_id)["messages"][0]
        return found["state"], found["detail"]

    def check(self, what: str, got: object, wanted: object) -> None:
        if got != wanted:
            raise Failed(f"{what}\n  wanted {wanted!r}\n  got    {got!r}")
        print(f"ok  {what}", flush=True)

    def drainer_builds(self) -> list[str]:
        trace = self.state / "trace.jsonl"
        rows = [json.loads(line) for line in trace.read_text().splitlines()]
        return [row["build"] for row in rows if (row["src"], row["event"]) == ("drain", "start")]

    def wait_for_lock(self, seconds: float) -> int:
        deadline = time.monotonic() + seconds
        while (held := try_lock(self.state / "drain.lock")) is None:
            if time.monotonic() >= deadline:
                raise Failed(f"a drainer still runs after {seconds:g}s in {self.path}")
            time.sleep(0.1)
        return held

    @contextlib.contextmanager
    def locked(self) -> Iterator[int]:
        held = self.wait_for_lock(DRAINER_SECONDS)
        try:
            yield held
        finally:
            os.close(held)

    def own_drainer(self, held: int) -> subprocess.Popen[str]:
        command = (str(self.path / "bin" / "bellhop"), "_drain", "--lock", str(held))
        return self.own(*command, stdout=subprocess.DEVNULL, pass_fds=(held,))

    def quiet_drainer(self, seconds: float) -> int:
        deadline = time.monotonic() + seconds
        while True:
            with contextlib.suppress(sqlite3.OperationalError):
                forget_work(self.store)
            try:
                return self.wait_for_lock(1)
            except Failed:
                if time.monotonic() >= deadline:
                    raise

    @property
    def copy(self) -> Path:
        return self.path / "failed.sqlite"

    def leave_drainers(self, seconds: float) -> None:
        held = self.quiet_drainer(seconds)
        try:
            # A drainer that a command started just now waits 1.5 s for the lock, then leaves.
            time.sleep(LATE_DRAINER_SECONDS)
        finally:
            os.close(held)

    def close(self, *, keep: bool = False, seconds: float = DRAINER_SECONDS) -> None:
        (self.path / "example-stop").touch()
        stuck = [child.pid for child in self.children if not end(child)]
        problems = [f"processes {stuck} did not end"] if stuck else []
        if self.store.exists():
            try:
                copy_store(self.store, self.copy)
            except sqlite3.Error as error:
                problems.append(f"the store was not copied: {error}")
            try:
                self.leave_drainers(seconds)
            except Failed as error:
                problems.append(str(error))
        if problems:
            raise Failed("; ".join(problems))
        if not keep:
            shutil.rmtree(self.path)
            time.sleep(GONE_SECONDS)
            if self.path.exists():
                raise Failed(f"a late drainer created {self.path} again")


def wrong_build(answer: Mapping[str, Any], *, installed: bool) -> str | None:
    build = str(answer.get("build"))
    package = Path(build.rpartition(" ")[0])
    if not installed:
        return None if package == SOURCE / "bellhop" else f"{build} is not this checkout"
    if answer.get("installed") is not True or package.is_relative_to(SOURCE):
        return f"{build} is not an installed package"
    return None


def identify(world: World) -> str:
    asked = world.own(str(world.path / "bin" / "bellhop"), "_drain", "--build")
    out, _ = asked.communicate(timeout=30)
    try:
        answer = json.loads(out)
    except ValueError:
        raise Failed("this bellhop does not say which build it is") from None
    problem = wrong_build(answer, installed=world.installed is not None)
    if problem is not None:
        raise Failed(problem)
    print(f"bellhop: {answer['build']}", flush=True)
    return str(answer["build"])


def eventually(look: Callable[[], object], wanted: object, seconds: float = 15.0) -> object:
    deadline = time.monotonic() + seconds
    while (got := look()) != wanted and time.monotonic() < deadline:
        time.sleep(0.2)
    return got


def later(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


def outcome(reply: dict[str, Any]) -> object:
    if reply["status"] == "error":
        return reply["error"]["code"]
    attempt = reply["attempt"]
    return attempt["state"], attempt["session_id"]


def agent_name(world: World, harness: str, session: str) -> object:
    return world.run("whoami", env={SESSION_VARIABLE[harness]: session})["session"]["agent"]


@contextlib.contextmanager
def process() -> Iterator[tuple[int, str]]:
    child = subprocess.Popen(["/bin/sleep", "300"])
    try:
        text = subprocess.run(
            ["/bin/ps", "-o", "lstart=", "-p", str(child.pid)],
            env={"TZ": "UTC0", "LC_ALL": "C"},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        started = datetime.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y")
        yield child.pid, started.strftime("%Y-%m-%dT%H:%M:%SZ")
    finally:
        child.kill()
        child.wait()


def record(
    world: World, harness: str, session: str, owner: tuple[int, str], transcript: Path | None = None
) -> dict[str, object]:
    path = transcript or world.path / f"{session}.txt"
    path.touch()
    return {
        "protocol": 1,
        "bindingId": session,
        "agent": harness,
        "phase": "idle",
        "running": True,
        "observedAt": owner[1],
        "session": {
            "id": session,
            "cwd": str(world.path),
            "title": session[:4],
            "transcriptPath": str(path),
        },
        "process": {"pid": owner[0], "startedAt": owner[1]},
    }


def known_session(world: World) -> None:
    deadline = later(120)
    announce = ("--session", CLAUDE, "--deadline", deadline)
    world.show()
    world.route(reachable=False)
    first = world.start("announce", "known", "k1", *announce)
    world.check(
        "announce reserves a start",
        (outcome(first), first["replayed"]),
        (("starting", CLAUDE), False),
    )
    again = world.start("announce", "known", "k1", *announce)
    world.check(
        "a repeat is a replay", (again["attempt"], again["replayed"]), (first["attempt"], True)
    )
    rival = world.start("announce", "known", "k2", "--session", OTHER, "--deadline", deadline)
    world.check(
        "a competitor is refused by name",
        (outcome(rival), rival["attempt"]["attempt_id"]),
        ("start_in_progress", "k1"),
    )
    world.check(
        "launch is refused", world.run("launch", "known")["error"]["code"], "start_in_progress"
    )
    wake = world.run("send", "known", "queued wake", "--wake", "--from", "probe")["message"]["id"]
    with process() as owner:
        world.show(record(world, "claude", CLAUDE, owner), record(world, "claude", OTHER, owner))
        world.check("whoami names the agent early", agent_name(world, "claude", CLAUDE), "known")
        world.check("whoami leaves another session alone", agent_name(world, "claude", OTHER), None)
        done = ("--session", CLAUDE)
        world.check(
            "an unready session is refused",
            outcome(world.start("complete", "known", "k1", *done)),
            "start_not_ready",
        )
        world.check(
            "it stays identified, not live",
            outcome(world.start("status", "known", "k1")),
            ("starting", CLAUDE),
        )
        world.check("nothing was pushed before readiness", world.pushes(), [])
        world.route(reachable=True)
        world.check(
            "another session is refused",
            outcome(world.start("complete", "known", "k1", "--session", OTHER)),
            "attempt_mismatch",
        )
        world.check(
            "complete binds",
            outcome(world.start("complete", "known", "k1", *done)),
            ("live", CLAUDE),
        )
        world.check(
            "the wake arrives once",
            eventually(lambda: (world.message(wake)[0], world.pushes()), None, 4),
            ("confirmed", [(CLAUDE, "queued wake")]),
        )
        world.check(
            "a repeated complete is harmless",
            outcome(world.start("complete", "known", "k1", *done)),
            ("live", CLAUDE),
        )
        world.check(
            "a late failure changes nothing",
            outcome(world.start("fail", "known", "k1", "--reason", "late")),
            "attempt_settled",
        )
        world.check(
            "a reachable agent is not started again",
            outcome(
                world.start("announce", "known", "k3", "--session", OTHER, "--deadline", deadline)
            ),
            "already_running",
        )


def ended_attempts(world: World) -> None:
    world.show()

    def stored() -> object:
        with contextlib.closing(sqlite3.connect(world.store)) as conn:
            query = "SELECT state FROM messages WHERE id = ?"
            return conn.execute(query, (wake,)).fetchone()[0]

    def drainers() -> int:
        return len(world.drainer_builds())

    with world.locked() as held:
        world.start("announce", "ends", "e1", "--session", CLAUDE, "--deadline", later(12))
        wake = world.run("send", "ends", "never", "--wake", "--from", "probe")["message"]["id"]
        before = drainers()
        drainer = world.own_drainer(held)
        world.check("a drainer runs", eventually(drainers, before + 1), before + 1)
        world.check("it runs with the wake waiting", (drainer.poll(), stored()), (None, "pending"))
        drainer.terminate()
        interrupted = drainer.wait(timeout=CHILD_SECONDS)
    world.check(
        "it is interrupted before the deadline",
        (interrupted, stored()),
        (-signal.SIGTERM, "pending"),
    )
    world.run("agents")
    world.check(
        "the drainer fails a wake at the deadline", eventually(stored, "failed", 25), "failed"
    )
    world.check("another drainer did it", drainers() > before + 1, True)
    world.check(
        "the wake says why",
        world.message(wake)[1],
        "start failed: attempt e1: the deadline passed before the start completed",
    )
    world.check(
        "status reports the expiry",
        outcome(world.start("status", "ends", "e1")),
        ("failed", CLAUDE),
    )
    world.start("announce", "ends", "e2", "--session", OTHER, "--deadline", later(120))
    late = ("--session", CLAUDE)
    world.check(
        "a late success is refused",
        outcome(world.start("complete", "ends", "e1", *late)),
        "attempt_expired",
    )
    world.check(
        "the newer attempt still stands",
        outcome(world.start("status", "ends", "e2")),
        ("starting", OTHER),
    )
    wake = world.run("send", "ends", "never", "--wake", "--from", "probe")["message"]["id"]
    for _ in range(2):
        world.check(
            "fail settles, and may be repeated",
            outcome(world.start("fail", "ends", "e2", "--reason", "crashed")),
            ("failed", OTHER),
        )
    world.check(
        "its wake fails with it",
        world.message(wake),
        ("failed", "start failed: attempt e2: crashed"),
    )


def concurrent_announcements(world: World) -> None:
    deadline = later(120)
    starts = [
        world.spawn(
            *("start", "announce", "race", "--attempt", f"r{n}", "--deadline", deadline),
            *("--session", f"race-{n}"),
        )
        for n in range(5)
    ]
    replies = [json.loads(start.communicate(timeout=60)[0]) for start in starts]
    codes = sorted(str(r["error"]["code"]) if r["status"] == "error" else "ok" for r in replies)
    world.check("one of five announcements wins", codes, ["ok", *["start_in_progress"] * 4])


def codex_marker(world: World) -> None:
    real = {"BELLHOP_FAKE_ROUTES": ""}
    announced = world.start("announce", "coder", "c1", "--deadline", later(120), **real)["attempt"]
    with contextlib.closing(sqlite3.connect(world.store)) as conn:
        query = "SELECT app_server_socket FROM start_attempts WHERE agent = 'coder'"
        socket = Path(conn.execute(query).fetchone()[0])
    with process() as owner, app_server(socket, loaded=[CODEX]) as server:
        world.show(record(world, "codex", CODEX, owner))
        world.check(
            "a codex start is unidentified before its text",
            outcome(world.start("status", "coder", "c1", **real)),
            ("starting", None),
        )
        server.previews[CODEX] = f"{announced['marker']} do the work"
        world.check(
            "the marker identifies the thread",
            outcome(world.start("status", "coder", "c1", **real)),
            ("starting", CODEX),
        )
        who = world.run("whoami", env={**real, "CODEX_THREAD_ID": CODEX})["session"]["agent"]
        world.check("whoami names the codex agent early", who, "coder")
        done = world.start("complete", "coder", "c1", "--session", CODEX, **real)
        world.check("complete binds the thread", outcome(done), ("live", CODEX))
        sent = world.run("send", "coder", "hello", "--from", "probe", env=real)["message"]
        world.check(
            "delivery uses its server", (sent["state"], sent["route"]), ("sent", "codex-app-server")
        )
        world.check("one turn was started", server.methods().count("turn/start"), 1)


def antigravity_marker(world: World) -> None:
    announced = world.start("announce", "gravity", "g1", "--deadline", later(120))["attempt"]
    logs = world.path.resolve() / "brain" / AGY / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    transcript = logs / "transcript_full.jsonl"
    with process() as owner:
        world.show(record(world, "antigravity", AGY, owner, transcript))
        world.check(
            "a conversation without the marker is refused",
            outcome(world.start("complete", "gravity", "g1", "--session", AGY)),
            "start_not_ready",
        )
        text = f"<USER_REQUEST>\n{announced['marker']} do the work\n</USER_REQUEST>"
        entry = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "content": text}
        transcript.write_text(json.dumps(entry) + "\n")
        world.check("whoami names it early", agent_name(world, "antigravity", AGY), "gravity")
        world.check(
            "complete binds the conversation",
            outcome(world.start("complete", "gravity", "g1", "--session", AGY)),
            ("live", AGY),
        )


def require_message(reply: dict[str, Any], what: str) -> dict[str, Any]:
    message = reply.get("message")
    if reply.get("status") != "ok" or not isinstance(message, dict):
        raise Failed(f"{what} failed: {reply}")
    return message


def _write_codex_strict_fixtures(world: World) -> tuple[Path, Path, Path]:
    server_script = world.path / "codex-fake-server.py"
    tui_script = world.path / "codex-fake-tui.py"
    tui_events = world.path / "codex-tui-events.jsonl"
    server_script.write_text(
        f"""import pathlib, sys, time
sys.path.insert(0, {str(ROOT / "tests")!r})
from fake_app_server import app_server
listen = sys.argv[sys.argv.index("--listen") + 1].removeprefix("unix://")
world = pathlib.Path({str(world.path)!r})
stop = world / "codex-server-stop"
marker_file = world / "codex-preview.txt"
with app_server(pathlib.Path(listen), loaded=[{CODEX_STRICT!r}]) as server:
    while not stop.exists():
        if marker_file.exists():
            server.previews[{CODEX_STRICT!r}] = marker_file.read_text()
        turns = server.methods().count("turn/start")
        if turns:
            (world / "codex-server-turns").write_text(str(turns))
        time.sleep(0.05)
"""
    )
    tui_script.write_text(
        f"""import json, pathlib, signal, sys, time
world = pathlib.Path({str(world.path)!r})
with pathlib.Path({str(tui_events)!r}).open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))
while not (world / "codex-tui-stop").exists():
    time.sleep(0.05)
"""
    )
    config = world.path / "config" / "bellhop" / "config.toml"
    config.write_text(
        config.read_text()
        + f'\n[agents.coder_strict]\nharness = "codex"\ncwd = "{world.path}"\n'
        + f"command = [{json.dumps(sys.executable)}, {json.dumps(str(tui_script))}]\n"
        + f"server_command = [{json.dumps(sys.executable)}, {json.dumps(str(server_script))}]\n"
    )
    daemon_dir = world.path / f"codex-daemon-{os.getuid()}"
    daemon_dir.mkdir(mode=0o700, exist_ok=True)
    unrelated_target = daemon_dir / "ctrl.sock"
    unrelated_sock = world.path / "rt" / "codex-unrelated-deadbeef.sock"
    unrelated_sock.parent.mkdir(mode=0o700, exist_ok=True)
    unrelated_sock.unlink(missing_ok=True)
    unrelated_sock.symlink_to(unrelated_target)
    return tui_events, unrelated_target, unrelated_sock


def codex_start_flow(world: World) -> None:
    real = {"BELLHOP_FAKE_ROUTES": ""}
    tui_events, unrelated_target, unrelated_sock = _write_codex_strict_fixtures(world)
    try:
        with process() as owner, app_server(unrelated_target, loaded=[CODEX_STRICT]) as control:
            world.check(
                "unrelated control server is discoverable",
                Path(os.readlink(unrelated_sock)).parent.name,
                f"codex-daemon-{os.getuid()}",
            )
            world.show()
            starter = world.own(
                sys.executable, str(CODEX_EXAMPLE), "coder_strict", env=real, stdout=None
            )
            try:
                world.check(
                    "codex-start launched the configured tui",
                    eventually(tui_events.exists, True, 15.0),
                    True,
                )
                with contextlib.closing(sqlite3.connect(world.store)) as conn:
                    row = conn.execute(
                        "SELECT attempt_id, marker, app_server_socket FROM start_attempts WHERE agent = 'coder_strict'"
                    ).fetchone()
                if row is None:
                    raise Failed("coder_strict attempt row missing from store")
                attempt_id, marker, reserved = row
                args = json.loads(tui_events.read_text().splitlines()[0])
                world.check(
                    "codex-start uses --remote <reserved> -- <bootstrap>",
                    (args[:2], args[-2], args[-1]),
                    (["--remote", f"unix://{reserved}"], "--", f"{marker} {CODEX_BOOTSTRAP}\n"),
                )
                before = world.start("status", "coder_strict", attempt_id, **real)["attempt"]
                world.check(
                    "unidentified before marker",
                    (before["state"], before["session_id"]),
                    ("starting", None),
                )

                def attempt_status() -> tuple[object, object]:
                    attempt = world.start("status", "coder_strict", attempt_id, **real)["attempt"]
                    return attempt["state"], attempt["session_id"]

                (world.path / "codex-preview.txt").write_text(f"{marker} {CODEX_BOOTSTRAP}")
                world.check(
                    "identified before hls listing, not bound",
                    eventually(attempt_status, ("starting", CODEX_STRICT), 10.0),
                    ("starting", CODEX_STRICT),
                )
                rows = {row["agent"]: row for row in world.run("agents", env=real)["agents"]}
                world.check(
                    "identified attempt is not yet bound", rows["coder_strict"]["binding"], None
                )
                world.show(record(world, "codex", CODEX_STRICT, owner))
                world.check(
                    "complete binds exact codex thread",
                    eventually(attempt_status, ("live", CODEX_STRICT), 15.0),
                    ("live", CODEX_STRICT),
                )
                world.check(
                    "reserved server received zero turns before send",
                    (world.path / "codex-server-turns").exists(),
                    False,
                )
                sent_reply = world.run(
                    "send", "coder_strict", "strict hello", "--from", "probe", env=real
                )
                sent = require_message(sent_reply, "send to coder_strict")
                world.check(
                    "delivery uses codex-app-server",
                    (sent["state"], sent["route"]),
                    ("sent", "codex-app-server"),
                )
                world.check(
                    "reserved server received one turn",
                    eventually((world.path / "codex-server-turns").exists, True, 5.0),
                    True,
                )
                world.check(
                    "reserved server turn count is exactly one",
                    (world.path / "codex-server-turns").read_text(),
                    "1",
                )
                world.check(
                    "unrelated control server received zero turns",
                    control.methods().count("turn/start"),
                    0,
                )
            finally:
                (world.path / "codex-tui-stop").touch()
                (world.path / "codex-server-stop").touch()
                try:
                    starter.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    starter.terminate()
                    try:
                        starter.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        starter.kill()
                        starter.wait(timeout=5)
                    if sys.exc_info()[0] is None:
                        raise
            world.check("codex example exits with tui", starter.returncode, 0)
            world.check("reserved socket removed after exit", Path(reserved).exists(), False)
            world.check("unrelated control server socket untouched", unrelated_sock.exists(), True)
            lost = world.run(
                "send", "coder_strict", "after server lost", "--from", "probe", env=real
            )
            world.check(
                "lost reserved server fails closed without routing to control server",
                (
                    lost.get("status"),
                    (lost.get("error") or {}).get("code"),
                    control.methods().count("turn/start"),
                ),
                ("error", "no_route", 0),
            )
    finally:
        unrelated_sock.unlink(missing_ok=True)


def codex_start_failures(world: World) -> None:
    real = {"BELLHOP_FAKE_ROUTES": ""}
    tui_mark = world.path / "bad-tui-ran"
    bad_tui = world.path / "bad-tui.py"
    bad_tui.write_text(f"import pathlib; pathlib.Path({str(tui_mark)!r}).write_text('ran')\n")
    bad_srv = world.path / "bad-srv.py"
    bad_srv.write_text("import sys; sys.exit(5)\n")
    sleep_mark = world.path / "sleep-tui-started"
    sleep_tui = world.path / "sleep-tui.py"
    sleep_tui.write_text(
        f"import pathlib, signal, sys, time; pathlib.Path({str(sleep_mark)!r}).write_text('ran'); "
        "signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0)); time.sleep(30)\n"
    )
    ok_srv = world.path / "codex-fake-server.py"
    config = world.path / "config" / "bellhop" / "config.toml"
    config.write_text(
        config.read_text()
        + f'\n[agents.coder_fail]\nharness = "codex"\ncwd = "{world.path}"\n'
        + f"command = [{json.dumps(sys.executable)}, {json.dumps(str(bad_tui))}]\n"
        + f"server_command = [{json.dumps(sys.executable)}, {json.dumps(str(bad_srv))}]\n"
        + f'\n[agents.coder_exp]\nharness = "codex"\ncwd = "{world.path}"\n'
        + f"command = [{json.dumps(sys.executable)}, {json.dumps(str(sleep_tui))}]\n"
        + f"server_command = [{json.dumps(sys.executable)}, {json.dumps(str(ok_srv))}]\n"
    )
    announced = world.start("announce", "coder_fail", "cf1", "--deadline", later(30), **real)[
        "attempt"
    ]
    pf = world.path / "cf1.txt"
    pf.write_text(f"{announced['marker']} {CODEX_BOOTSTRAP}\n")
    proc = world.own(
        str(world.path / "bin" / "bellhop"),
        "codex-start",
        "coder_fail",
        "--attempt",
        "cf1",
        "--prompt-file",
        str(pf),
        env=real,
    )
    proc.communicate(timeout=30)
    world.check(
        "server failure exits nonzero without fallback",
        (proc.returncode, tui_mark.exists()),
        (1, False),
    )
    bad_pf = world.path / "cf1-bad.txt"
    bad_pf.write_text(f"no marker {CODEX_BOOTSTRAP}\n")
    proc2 = world.own(
        str(world.path / "bin" / "bellhop"),
        "codex-start",
        "coder_fail",
        "--attempt",
        "cf1",
        "--prompt-file",
        str(bad_pf),
        env=real,
    )
    proc2.communicate(timeout=30)
    world.check(
        "missing marker refused without fallback", (proc2.returncode, tui_mark.exists()), (1, False)
    )
    with contextlib.closing(sqlite3.connect(world.store)) as conn:
        sock = Path(
            conn.execute(
                "SELECT app_server_socket FROM start_attempts WHERE agent = 'coder_fail' AND attempt_id = 'cf1'"
            ).fetchone()[0]
        )
    sock.write_text("existing")
    proc3 = world.own(
        str(world.path / "bin" / "bellhop"),
        "codex-start",
        "coder_fail",
        "--attempt",
        "cf1",
        "--prompt-file",
        str(pf),
        env=real,
    )
    proc3.communicate(timeout=30)
    world.check(
        "pre-existing socket untouched and refused",
        (proc3.returncode, sock.read_text(), tui_mark.exists()),
        (1, "existing", False),
    )
    exp = world.start("announce", "coder_exp", "ce1", "--deadline", later(5), **real)["attempt"]
    exp_pf = world.path / "ce1.txt"
    exp_pf.write_text(f"{exp['marker']} {CODEX_BOOTSTRAP}\n")
    with contextlib.closing(sqlite3.connect(world.store)) as conn:
        exp_sock = Path(
            conn.execute(
                "SELECT app_server_socket FROM start_attempts WHERE agent = 'coder_exp' AND attempt_id = 'ce1'"
            ).fetchone()[0]
        )
    (world.path / "codex-server-stop").unlink(missing_ok=True)
    proc4 = world.own(
        str(world.path / "bin" / "bellhop"),
        "codex-start",
        "coder_exp",
        "--attempt",
        "ce1",
        "--prompt-file",
        str(exp_pf),
        env=real,
        stderr=subprocess.PIPE,
    )
    _, err4 = proc4.communicate(timeout=20)
    world.check(
        "uncompleted codex-start stops tui at deadline",
        (proc4.returncode, sleep_mark.exists(), "deadline passed" in err4, exp_sock.exists()),
        (1, True, True, False),
    )


def example_starter(world: World) -> None:
    script = world.path / "agent.py"
    script.write_text(FAKE_AGENT)
    world.show()
    starter = world.own(
        *(sys.executable, str(EXAMPLE), "sample", sys.executable, str(script)), stdout=None
    )
    try:

        def bound() -> object:
            rows = {row["agent"]: row for row in world.run("agents")["agents"]}
            return (rows["sample"]["binding"] or {}).get("state")

        world.check("the example starter binds its agent", eventually(bound, "live"), "live")
        who = json.loads((world.path / "example-whoami.json").read_text())
        world.check("its agent knew its name at once", who["session"]["agent"], "sample")
    finally:
        (world.path / "example-stop").touch()
        starter.wait(timeout=30)
    world.check("the example ends with its agent", starter.returncode, 0)


def built_in_start(world: World) -> None:
    world.show()
    sent = world.run("send", "legacy", "first prompt", "--wake", "--from", "probe")["message"]
    world.check("a wake without an attempt still launches", sent["route"], "launch")
    opened = sorted(path.name for path in (world.path / "sessions").iterdir())
    world.check("exactly one tmux session was opened", opened, ["legacy"])


def prepare(world: World) -> None:
    for name in ("bin", "home", "tmp", "config/bellhop"):
        (world.path / name).mkdir(parents=True)
    (world.path / "bin" / "tmux").symlink_to(FAKES / "launch-tmux")
    (world.path / "bin" / "hooklinesinker").symlink_to(FAKES / "hooklinesinker")
    command = world.path / "bin" / "bellhop"
    if world.installed is not None:
        command.symlink_to(world.installed)
    else:
        command.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m bellhop "$@"\n')
        command.chmod(0o755)
    harnesses = {"coder": "codex", "gravity": "antigravity"}
    names = ("known", "ends", "race", "coder", "gravity", "sample", "legacy")
    (world.path / "config" / "bellhop" / "config.toml").write_text(
        "".join(
            f'[agents.{name}]\nharness = "{harnesses.get(name, "claude")}"\n'
            f'cwd = "{world.path}"\ncommand = ["/usr/bin/true"]\n'
            for name in names
        )
    )


def on_signals(handler: Callable[[int, FrameType | None], None] | signal.Handlers) -> None:
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, handler)


def stop(number: int, _frame: FrameType | None) -> None:
    on_signals(signal.SIG_IGN)
    raise Interrupted(number)


def exercise(world: World) -> None:
    prepare(world)
    build = identify(world)
    world.route(reachable=True)
    for part in (
        known_session,
        ended_attempts,
        concurrent_announcements,
        codex_marker,
        codex_start_flow,
        codex_start_failures,
        antigravity_marker,
        example_starter,
        built_in_start,
    ):
        print(f"-- {part.__name__.replace('_', ' ')}", flush=True)
        part(world)
    world.check("every drainer was this build", set(world.drainer_builds()), {build})


def hidden_failure(error: BaseException) -> Exception | None:
    found = error.__context__
    while found is not None and not isinstance(found, Exception):
        found = found.__context__
    return found


def failed(error: Exception) -> int:
    if not isinstance(error, Failed):
        traceback.print_exception(error)
    print(f"FAILED {error}", file=sys.stderr, flush=True)
    return 1


def executable(text: str) -> Path:
    path = Path(text)
    if not (path.is_absolute() and path.is_file() and os.access(path, os.X_OK)):
        raise argparse.ArgumentTypeError(f"{text} is not the absolute path of a program")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Exercise `bellhop start` in a private world.")
    parser.add_argument(
        "--bellhop", type=executable, metavar="PATH", help="an installed bellhop to exercise"
    )
    installed = parser.parse_args(argv).bellhop
    world = World(Path(tempfile.mkdtemp(prefix="bh-probe-", dir="/tmp")), installed)
    code = 0
    try:
        on_signals(stop)
        try:
            exercise(world)
            on_signals(signal.SIG_IGN)
        except Exception as error:  # noqa: BLE001
            on_signals(signal.SIG_IGN)
            code = failed(error)
    except Interrupted as interrupted:
        hidden = hidden_failure(interrupted)
        code = failed(hidden) if hidden is not None else 128 + int(interrupted.args[0])
    try:
        world.close(keep=code == 1)
    except Exception as error:  # noqa: BLE001
        code = failed(error)
    if code == 1:
        note = "; failed.sqlite is the store before the cleanup" if world.copy.exists() else ""
        print(f"kept {world.path}{note}", file=sys.stderr)
    elif code == 0:
        print("all external start checks passed")
    return code


if __name__ == "__main__":
    sys.exit(main())
