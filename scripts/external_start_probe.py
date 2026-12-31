"""Exercise `bellhop start` through the real CLI and drainer in a private, synthetic world.

Everything lives in a temporary folder: home, XDG folders, runtime folder, store and transcripts.
hooklinesinker, tmux, the agents and the routes are fakes from tests/.
"""

import contextlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from fake_app_server import app_server  # noqa: E402

FAKES = ROOT / "tests" / "fakes"
EXAMPLE = ROOT / "docs" / "examples" / "external_start.py"
CLAUDE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
CODEX = "33333333-3333-4333-8333-333333333333"
AGY = "44444444-4444-4444-8444-444444444444"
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
while not (world / "example-stop").exists():
    time.sleep(0.05)
"""


@dataclass
class World:
    path: Path
    log: list[str] = field(default_factory=list)

    @property
    def store(self) -> Path:
        return self.path / "state" / "bellhop" / "bellhop.sqlite"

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
            "PYTHONPATH": str(ROOT / "src"),
            **{
                f"XDG_{name}_HOME": str(self.path / name.lower())
                for name in ("CONFIG", "STATE", "DATA", "CACHE")
            },
        }

    def spawn(self, *argv: str, env: Mapping[str, str] | None = None) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [str(self.path / "bin" / "bellhop"), *argv, "--json"],
            env={**self.env, **(env or {})},
            stdout=subprocess.PIPE,
            text=True,
        )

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
            raise SystemExit(f"FAILED {what}\n  wanted {wanted!r}\n  got    {got!r}")
        print(f"ok  {what}", flush=True)

    def stop_drainer(self) -> None:
        lock = self.path / "state" / "bellhop" / "drain.lock"
        text = lock.read_text().strip() if lock.exists() else ""
        if text.isdigit():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(text), signal.SIGTERM)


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
    world.start("announce", "ends", "e1", "--session", CLAUDE, "--deadline", later(5))
    wake = world.run("send", "ends", "never", "--wake", "--from", "probe")["message"]["id"]
    world.stop_drainer()
    world.run("agents")

    def stored() -> object:
        with contextlib.closing(sqlite3.connect(world.store)) as conn:
            query = "SELECT state FROM messages WHERE id = ?"
            return conn.execute(query, (wake,)).fetchone()[0]

    world.check("the drainer fails a wake at the deadline", eventually(stored, "failed"), "failed")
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


def example_starter(world: World) -> None:
    script = world.path / "agent.py"
    script.write_text(FAKE_AGENT)
    world.show()
    starter = subprocess.Popen(
        [sys.executable, str(EXAMPLE), "sample", sys.executable, str(script)], env=world.env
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


def main() -> int:
    world = World(Path(tempfile.mkdtemp(prefix="bh-probe-", dir="/tmp")))
    try:
        prepare(world)
        world.route(reachable=True)
        for part in (
            known_session,
            ended_attempts,
            concurrent_announcements,
            codex_marker,
            antigravity_marker,
            example_starter,
            built_in_start,
        ):
            print(f"-- {part.__name__.replace('_', ' ')}", flush=True)
            part(world)
    finally:
        world.stop_drainer()
        shutil.rmtree(world.path, ignore_errors=True)
    print("all external start checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
