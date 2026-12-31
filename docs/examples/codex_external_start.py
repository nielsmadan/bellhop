#!/usr/bin/env python3
"""Start a configured Codex agent through `bellhop codex-start` and bind its exact thread.

WARNING: The bootstrap file holds only the attempt marker followed by a fixed public phrase
("read your instructions; a message follows"). Never put a queued message, private content,
or a secret in it: Codex receives that text as its positional command-line argument, which is
visible in the process list.

usage: codex_external_start.py AGENT

AGENT must be a configured Codex agent in bellhop's config.toml. Needs `bellhop` and
`hooklinesinker` on PATH. Uses the current environment and working directory unchanged.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

STARTUP = timedelta(seconds=90)
BOOTSTRAP = "read your instructions; a message follows"
POLL_SECONDS = 0.5
CALL_SECONDS = 30
TRY_AGAIN = 75
NEEDED = ("bellhop", "hooklinesinker")
ENDED = {"attempt_expired", "attempt_settled", "attempt_unknown"}


def ask(*command: str) -> dict:
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=CALL_SECONDS
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return {"status": "error", "error": {"code": None, "message": f"{command[0]}: {error}"}}


def bellhop(*arguments: str) -> dict:
    return ask("bellhop", "start", *arguments, "--json")


def confirmed_here(session_id: str, cwd: str) -> bool:
    expected = os.path.realpath(cwd)
    return any(
        record.get("agent") == "codex"
        and (record.get("session") or {}).get("id") == session_id
        and (record.get("session") or {}).get("cwd") is not None
        and os.path.realpath((record.get("session") or {})["cwd"]) == expected
        for record in ask("hooklinesinker", "sessions", "--json").get("sessions", [])
    )


def write_bootstrap(directory: Path, marker: str) -> Path:
    prompt_file = directory / "bootstrap.txt"
    descriptor = os.open(prompt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(f"{marker} {BOOTSTRAP}\n")
    return prompt_file


def settle(agent: str, attempt: str, child: subprocess.Popen, ends: datetime, cwd: str) -> None:
    complaint = "the codex thread never became ready"
    while child.poll() is None and datetime.now(UTC) < ends:
        status = bellhop("status", agent, "--attempt", attempt)
        info = status.get("attempt") or {}
        if info.get("state") == "live":
            return
        if info.get("state") == "failed":
            complaint = info.get("reason") or complaint
            break
        # Identified (starting + session_id) is distinct from bound (live after complete).
        session_id = info.get("session_id")
        if session_id and confirmed_here(session_id, cwd):
            reply = bellhop("complete", agent, "--attempt", attempt, "--session", session_id)
            if reply["status"] == "ok":
                return
            complaint = reply["error"]["message"]
            if reply["error"]["code"] in ENDED:
                break
        time.sleep(POLL_SECONDS)
    if child.poll() is not None:
        complaint = f"codex-start exited with status {child.returncode}"
    state = (bellhop("status", agent, "--attempt", attempt).get("attempt") or {}).get("state")
    if state == "live":
        return
    if state != "failed":
        bellhop("fail", agent, "--attempt", attempt, "--reason", complaint)
    print(f"{agent} was not bound to its bellhop name: {complaint}", file=sys.stderr)


def main(agent: str) -> int:
    missing = [tool for tool in NEEDED if shutil.which(tool) is None]
    if missing:
        print(f"not on PATH: {', '.join(missing)}", file=sys.stderr)
        return 1
    attempt = str(uuid.uuid4())
    ends = datetime.now(UTC) + STARTUP
    reply = bellhop("announce", agent, "--attempt", attempt, "--deadline", ends.isoformat())
    if reply["status"] != "ok":
        print(reply["error"]["message"], file=sys.stderr)
        if reply["error"]["code"] in ("already_running", "start_in_progress"):
            return TRY_AGAIN
        if reply["error"]["code"] != "attempt_mismatch":
            bellhop("fail", agent, "--attempt", attempt, "--reason", "the announcement went wrong")
        return 1
    if reply.get("replayed") is not False or reply["attempt"]["state"] != "starting":
        print(f"attempt {attempt} is not a new start; nothing was opened", file=sys.stderr)
        return 1
    marker = reply["attempt"].get("marker")
    if reply["attempt"].get("harness") != "codex" or not marker:
        bellhop(
            "fail",
            agent,
            "--attempt",
            attempt,
            "--reason",
            "announcement is not a codex marker start",
        )
        print(f"{agent} is not a marker-based codex agent", file=sys.stderr)
        return 1
    temp_dir = Path(tempfile.mkdtemp(prefix="bellhop-codex-start-"))
    try:
        prompt_file = write_bootstrap(temp_dir, marker)
        try:
            child = subprocess.Popen(
                [
                    "bellhop",
                    "codex-start",
                    agent,
                    "--attempt",
                    attempt,
                    "--prompt-file",
                    str(prompt_file),
                ]
            )
        except OSError as error:
            complaint = f"cannot run bellhop codex-start: {error}"
            bellhop("fail", agent, "--attempt", attempt, "--reason", complaint)
            print(complaint, file=sys.stderr)
            return 1
        # Ctrl-C reaches the whole terminal; only the agent decides what it means.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        settle(agent, attempt, child, ends, os.getcwd())
        return child.wait()
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    if not sys.argv[1:] or sys.argv[2:]:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1]))
