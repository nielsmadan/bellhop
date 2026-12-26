import json
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from bellhop.testing.run import HLS_ENV, SmokeError, SmokeRun, find_hls_source
from bellhop.transcripts.common import content_text

REAL_ENV = dict(os.environ)
REAL_HOME = Path(REAL_ENV.get("HOME", str(Path.home())))


def real_hls() -> Path:
    found = find_hls_source(REAL_ENV)
    if found is None:
        raise SmokeError(f"hooklinesinker not found; install it or set {HLS_ENV}")
    return found


CACHE = Path(__file__).resolve().parents[2] / ".cache" / "smoke"
CONFIRM = "120"
BUSY_TRIES = 3
TOOL_START_SECONDS = 45

type Cell = Callable[[], dict[str, object]]


class NotBusy(Exception):
    def __init__(self) -> None:
        super().__init__("the busy turn never opened; nothing was sent")


type Record = tuple[Path, int, dict[str, object]]


def token() -> str:
    return secrets.token_hex(4)


def bellhop(env: Mapping[str, str], *args: str) -> tuple[int, dict[str, object]]:
    result = subprocess.run(
        [sys.executable, "-m", "bellhop", *args, "--json"],
        capture_output=True,
        text=True,
        timeout=200,
        env=dict(env),
        check=False,
    )
    payload: dict[str, object] = json.loads(result.stdout)
    return result.returncode, payload


def message(payload: Mapping[str, object]) -> dict[str, object]:
    value = payload.get("message")
    return value if isinstance(value, dict) else {}


def message_rows(payload: Mapping[str, object]) -> list[dict[str, object]]:
    rows = payload.get("messages")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def settled(env: Mapping[str, str], sent: Mapping[str, object]) -> str | None:
    state = sent.get("state")
    if state not in {"pending", "sent"}:
        return str(state) if state is not None else None
    ident = str(sent.get("id"))

    def confirmed() -> str | None:
        _, status = bellhop(env, "status", ident)
        rows = message_rows(status)
        current = rows[0].get("state") if rows else None
        return str(current) if current == "confirmed" else None

    found = wait_for(confirmed, 240, 3.0)
    return str(found) if found else str(state)


def harness_rows(env: Mapping[str, str], root: Path, harness: str) -> list[dict[str, object]]:
    _, payload = bellhop(env, "sessions")
    rows = payload.get("sessions")
    assert isinstance(rows, list)
    return [
        r
        for r in rows
        if r.get("harness") == harness and str(r.get("cwd", "")).startswith(str(root))
    ]


def text_of(record: Mapping[str, object]) -> str:
    message = record.get("message")
    return content_text(message.get("content")) if isinstance(message, dict) else ""


def jsonl_records(root: Path, pattern: str) -> list[Record]:
    found: list[Record] = []
    for path in sorted(root.rglob(pattern)):
        for index, line in enumerate(path.read_text(errors="replace").splitlines()):
            try:
                found.append((path, index, json.loads(line)))
            except json.JSONDecodeError:
                continue
    return found


def measured_reps(rep: Cell, wanted: int = 3, attempts: int = 5) -> dict[str, object]:
    reps: list[dict[str, object]] = []
    while len([r for r in reps if r.get("measured")]) < wanted and len(reps) < attempts:
        reps.append(rep())
    measured = [r for r in reps if r.get("measured")]
    safe = len(measured) == wanted and all(r.get("safe") for r in measured)
    return {"ok": safe, "measured": len(measured), "reps": reps}


def placement(
    asked: int | None, tool: int | None, landed: int | None, closed: int | None
) -> dict[str, bool]:
    if asked is None or tool is None or closed is None or not asked < tool < closed:
        return {"ran_tool": False, "boundary": False, "mid_turn": False}
    return {
        "ran_tool": True,
        "boundary": landed is not None and landed > closed,
        "mid_turn": landed is not None and tool < landed < closed,
    }


def busy_tries(attempt: Cell, tries: int = BUSY_TRIES) -> dict[str, object]:
    records: list[dict[str, object]] = []
    while len(records) < tries and not (records and records[-1].get("ran_tool")):
        records.append(attempt())
    last = records[-1]
    return {**last, "ok": bool(last.get("ran_tool") and last.get("ok")), "tries": records}


def run_named(cells: Mapping[str, Cell]) -> dict[str, dict[str, object]]:
    results: dict[str, dict[str, object]] = {}
    for name, cell in cells.items():
        try:
            results[name] = cell()
        except Exception as error:  # noqa: BLE001
            results[name] = {"ok": False, "error": f"{type(error).__name__}: {error}"}
    return results


def submit_until(
    type_prompt: Callable[[], None],
    press_enter: Callable[[], None],
    opened: Callable[[], object],
    tries: int = 6,
) -> bool:
    type_prompt()
    for _ in range(tries):
        if wait_for(opened, 10, 0.5):
            return True
        press_enter()
    return False


def wait_for(probe: Callable[[], object], timeout: float, every: float = 2.0) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = probe()
        if found:
            return found
        time.sleep(every)
    return None


def smoke_run(
    codex_features: tuple[str, ...] = (), claude_allowed: tuple[str, ...] = ()
) -> SmokeRun:
    return SmokeRun(
        CACHE,
        REAL_ENV,
        codex_auth=REAL_HOME / ".codex" / "auth.json",
        user_home=REAL_HOME,
        codex_features=codex_features,
        claude_allowed=claude_allowed,
    )
