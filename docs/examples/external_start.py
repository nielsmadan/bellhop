#!/usr/bin/env python3
"""Start a Claude or Pi agent in this terminal and bind it to its bellhop name.

usage: external_start.py AGENT COMMAND [ARG...]

AGENT is configured in bellhop's config.toml. COMMAND must exec the harness, which gets
--session-id <id> appended. Needs bellhop and hooklinesinker on PATH.
"""

import json
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta

STARTUP = timedelta(seconds=90)
POLL_SECONDS = 1.0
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


def runs_here(session_id: str, pid: int) -> bool:
    return any(
        record.get("session", {}).get("id") == session_id
        and (record.get("process") or {}).get("pid") == pid
        for record in ask("hooklinesinker", "sessions", "--json").get("sessions", [])
    )


def settle(agent: str, attempt: str, session: str, child: subprocess.Popen, ends: datetime) -> None:
    complaint = "the session never appeared in this terminal"
    while child.poll() is None and datetime.now(UTC) < ends:
        if runs_here(session, child.pid):
            reply = bellhop("complete", agent, "--attempt", attempt, "--session", session)
            if reply["status"] == "ok":
                return
            complaint = reply["error"]["message"]
            if reply["error"]["code"] in ENDED:
                break
        time.sleep(POLL_SECONDS)
    if child.poll() is not None:
        complaint = f"the agent exited with status {child.returncode}"
    state = bellhop("status", agent, "--attempt", attempt).get("attempt", {}).get("state")
    if state == "live":
        return
    if state != "failed":
        bellhop("fail", agent, "--attempt", attempt, "--reason", complaint)
    print(f"{agent} was not bound to its bellhop name: {complaint}", file=sys.stderr)


def main(agent: str, command: list[str]) -> int:
    missing = [tool for tool in NEEDED if shutil.which(tool) is None]
    if missing:
        print(f"not on PATH: {', '.join(missing)}", file=sys.stderr)
        return 1
    attempt, session = str(uuid.uuid4()), str(uuid.uuid4())
    ends = datetime.now(UTC) + STARTUP
    reply = bellhop(
        "announce",
        agent,
        "--attempt",
        attempt,
        "--session",
        session,
        "--deadline",
        ends.isoformat(),
    )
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
    try:
        child = subprocess.Popen([*command, "--session-id", session])
    except OSError as error:
        complaint = f"cannot run {command[0]}: {error}"
        bellhop("fail", agent, "--attempt", attempt, "--reason", complaint)
        print(complaint, file=sys.stderr)
        return 1
    # Ctrl-C reaches the whole terminal; only the agent decides what it means.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    settle(agent, attempt, session, child, ends)
    return child.wait()


if __name__ == "__main__":
    if not sys.argv[2:]:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2:]))
