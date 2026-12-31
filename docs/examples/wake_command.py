#!/usr/bin/env python3
"""Minimal standalone wake_command wrapper for Claude or Pi agents.

usage: wake_command.py [--state-dir DIR] COMMAND [ARG...]

Configure in bellhop's config.toml:
    [agents.demo]
    harness = "claude"
    cwd = "/path/to/work"
    wake_command = ["python3", "/path/to/wake_command.py", "/path/to/start-claude"]

Reads one JSON request line on stdin, announces a new attempt with `bellhop start announce`,
spawns the agent detached, and writes one JSON reply line on stdout. COMMAND must exec the
harness, which receives --session-id <id>. Needs bellhop and hooklinesinker on PATH.
"""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA_VERSION = 1
STARTUP = timedelta(seconds=90)
DEFER = timedelta(seconds=5)
POLL_SECONDS = 0.5
CALL_SECONDS = 20.0
MIN_RUN_ARGS = 7
AGENT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
ENDED = {"attempt_expired", "attempt_settled", "attempt_unknown"}


def utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def emit(request_id: str, outcome: str, **fields: object) -> int:
    payload = {"schema_version": SCHEMA_VERSION, "request_id": request_id, "outcome": outcome}
    print(json.dumps(payload | fields, separators=(",", ":")), flush=True)
    return 0


def ask(*command: str, timeout: float = CALL_SECONDS) -> dict:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=timeout
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return {
            "status": "error",
            "error": {"code": "call_failed", "message": f"{command[0]}: {error}"},
        }


def bellhop(*arguments: str, timeout: float = CALL_SECONDS) -> dict:
    return ask("bellhop", "start", *arguments, "--json", timeout=timeout)


def runs_here(session_id: str, pid: int) -> bool:
    return any(
        record.get("session", {}).get("id") == session_id
        and (record.get("process") or {}).get("pid") == pid
        for record in ask("hooklinesinker", "sessions", "--json").get("sessions", [])
    )


def lock_path(state_dir: Path, agent: str) -> Path:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return state_dir / f"{agent}.lock"


def default_state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "bellhop" / "wake-example"


def run_detached(agent: str, attempt: str, session: str, deadline: str, command: list[str]) -> int:
    ends = datetime.fromisoformat(deadline)
    try:
        child = subprocess.Popen(
            [*command, "--session-id", session],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        bellhop(
            "fail", agent, "--attempt", attempt, "--reason", f"cannot run {command[0]}: {error}"
        )
        return 1
    complaint = "the session never appeared in time"
    while child.poll() is None and datetime.now(UTC) < ends:
        if runs_here(session, child.pid):
            reply = bellhop("complete", agent, "--attempt", attempt, "--session", session)
            if reply.get("status") == "ok":
                return 0
            error = reply.get("error") or {}
            complaint = str(error.get("message") or "start complete failed")
            if error.get("code") in ENDED:
                break
        time.sleep(POLL_SECONDS)
    if child.poll() is not None:
        complaint = f"the agent exited with status {child.returncode}"
    state = (bellhop("status", agent, "--attempt", attempt).get("attempt") or {}).get("state")
    if state not in ("live", "failed"):
        bellhop("fail", agent, "--attempt", attempt, "--reason", complaint)
    return 0


def parse_args(argv: list[str]) -> tuple[Path, list[str]]:
    state_dir = default_state_dir()
    if argv and argv[0] == "--state-dir":
        if not argv[1:2] or not argv[1]:
            raise ValueError("--state-dir requires a directory path")
        state_dir = Path(argv[1])
        argv = argv[2:]
    return state_dir, argv


def _announce_and_spawn(agent: str, request_id: str, budget: float, command: list[str]) -> int:
    attempt, session = str(uuid.uuid4()), str(uuid.uuid4())
    ends = utc_iso(datetime.now(UTC) + STARTUP)
    reply = bellhop(
        "announce",
        agent,
        "--attempt",
        attempt,
        "--session",
        session,
        "--deadline",
        ends,
        timeout=budget,
    )
    # A production wrapper should query `bellhop start status` after an announce timeout.
    if reply.get("status") != "ok":
        error = reply.get("error") or {}
        code = str(error.get("code") or "announce_failed")
        if code == "already_running" and reply.get("session_id"):
            return emit(request_id, "already_running", session_id=reply["session_id"])
        existing = reply.get("attempt") or {}
        if code == "start_in_progress" and existing.get("attempt_id") and existing.get("deadline"):
            return emit(
                request_id,
                "started",
                attempt_id=existing["attempt_id"],
                deadline=existing["deadline"],
            )
        return emit(request_id, "failed", reason=code, message=str(error.get("message") or code))
    if reply.get("replayed") is not False or reply["attempt"]["state"] != "starting":
        return emit(
            request_id, "failed", reason="not_fresh", message=f"attempt {attempt} is not fresh"
        )
    try:
        subprocess.Popen(
            [sys.executable, __file__, "--run", agent, attempt, session, ends, *command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        bellhop("fail", agent, "--attempt", attempt, "--reason", f"spawn failed: {error}")
        return emit(request_id, "failed", reason="spawn_failed", message=str(error))
    return emit(request_id, "started", attempt_id=attempt, deadline=ends)


def _read_request() -> tuple[str, str, float, str | None]:
    raw = sys.stdin.readline()
    try:
        request = json.loads(raw)
    except ValueError as error:
        return "", "", CALL_SECONDS, str(error)
    if not isinstance(request, dict):
        return "", "", CALL_SECONDS, "request must be a JSON object"
    request_id = str(request.get("request_id") or "")
    if request.get("schema_version") != SCHEMA_VERSION:
        return "", request_id, CALL_SECONDS, "unsupported schema_version"
    agent = request.get("agent")
    if not isinstance(agent, str) or AGENT_NAME.fullmatch(agent) is None:
        return "", request_id, CALL_SECONDS, "invalid agent name"
    try:
        call_deadline = datetime.fromisoformat(str(request["deadline"]))
        if call_deadline.tzinfo is None:
            budget = CALL_SECONDS
        else:
            budget = max(
                1.0, min(CALL_SECONDS, (call_deadline - datetime.now(UTC)).total_seconds())
            )
    except (KeyError, ValueError):
        budget = CALL_SECONDS
    return agent, request_id, budget, None


def handle_request(state_dir: Path, command: list[str]) -> int:
    agent, request_id, budget, error = _read_request()
    if error is not None:
        return emit(request_id, "failed", reason="invalid_request", message=error)
    missing = [tool for tool in ("bellhop", "hooklinesinker") if shutil.which(tool) is None]
    if missing:
        return emit(
            request_id,
            "failed",
            reason="missing_tool",
            message=f"not on PATH: {', '.join(missing)}",
        )
    if not command:
        return emit(request_id, "failed", reason="invalid_config", message="no agent command given")
    fd = os.open(lock_path(state_dir, agent), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return emit(request_id, "deferred", retry_at=utc_iso(datetime.now(UTC) + DEFER))
        return _announce_and_spawn(agent, request_id, budget, command)
    finally:
        os.close(fd)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--run"] and len(sys.argv) >= MIN_RUN_ARGS:
        sys.exit(run_detached(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6:]))
    try:
        dir_path, rest = parse_args(sys.argv[1:])
    except ValueError as error:
        print(f"wake_command.py: {error}", file=sys.stderr)
        sys.exit(2)
    sys.exit(handle_request(dir_path, rest))
