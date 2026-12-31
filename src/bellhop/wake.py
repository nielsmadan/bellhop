import contextlib
import json
import math
import os
import re
import secrets
import selectors
import signal
import subprocess
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from bellhop.allowlist import passed
from bellhop.config import AgentConfig
from bellhop.text import first_line, reason

SCHEMA_VERSION = 1
ATTEMPT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
RFC3339_OFFSET = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(\d+))?(?:Z|[+-]\d{2}:\d{2})")
WAKE_FAILED = "wake failed"
WAKE_TIMEOUT_SECONDS = 30.0
REPLY_LIMIT = 64 * 1024
STOP_WAIT_SECONDS = 1.0
EXIT_POLL_SECONDS = 0.05


@dataclass(frozen=True)
class WakeStarted:
    attempt_id: str
    deadline: datetime


@dataclass(frozen=True)
class WakeAlreadyRunning:
    session_id: str


@dataclass(frozen=True)
class WakeDeferred:
    retry_at: datetime


@dataclass(frozen=True)
class WakeFailed:
    reason: str
    message: str


type WakeReply = WakeStarted | WakeAlreadyRunning | WakeDeferred | WakeFailed


def new_request_id() -> str:
    return f"wk_{secrets.token_hex(12)}"


def wake_detail(reason_code: str, message: str) -> str:
    return f"{WAKE_FAILED}: {reason_code}: {message}"


def wake_deadline(now: datetime, timeout: float = WAKE_TIMEOUT_SECONDS) -> datetime:
    return (
        (now + timedelta(seconds=max(1, math.ceil(timeout)))).astimezone(UTC).replace(microsecond=0)
    )


def _utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean(text: str) -> str:
    return "".join(
        f"\\u{ord(c):04x}" if c in "\r\n\u2028\u2029" or unicodedata.category(c) == "Cc" else c
        for c in text
    )


def request_line(agent: str, request_id: str, deadline: datetime) -> str:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "agent": agent,
        "request_id": request_id,
        "deadline": _utc_iso(deadline),
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"


def _has_control(text: str) -> bool:
    return any(c in "\r\n\u2028\u2029" or unicodedata.category(c) == "Cc" for c in text)


def _parse_utc(value: object, name: str, *, round_up: bool = False) -> datetime | str:
    if not isinstance(value, str):
        return f"{name} must be a UTC RFC 3339 timestamp"
    match = RFC3339_OFFSET.fullmatch(value)
    if match is None:
        return f"{name} must be a UTC RFC 3339 timestamp"
    try:
        moment = datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return f"{name} must be a UTC RFC 3339 timestamp"
    if value.endswith("-00:00") or moment.tzinfo is None or moment.utcoffset() != timedelta(0):
        return f"{name} must be in UTC"
    utc = moment.astimezone(UTC)
    fraction = match.group(1) or ""
    if round_up and any(digit != "0" for digit in fraction):
        try:
            return utc.replace(microsecond=0) + timedelta(seconds=1)
        except OverflowError:
            return f"{name} must be a UTC RFC 3339 timestamp"
    return utc.replace(microsecond=0)


def _utf8_ok(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _non_empty_token(value: object, name: str) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or _has_control(value)
        or not _utf8_ok(value)
    ):
        return None
    return value


def _invalid(message: str) -> WakeFailed:
    return WakeFailed("invalid_reply", message)


def _parse_outcome(data: Mapping[str, object], invoked_at: datetime) -> WakeReply:
    outcome = data.get("outcome")
    if outcome == "started":
        return _parse_started(data, invoked_at)
    if outcome == "already_running":
        return _parse_already_running(data)
    if outcome == "deferred":
        return _parse_deferred(data, invoked_at)
    if outcome == "failed":
        return _parse_failed(data)
    return _invalid("unknown wake outcome")


def _decode_envelope(raw: bytes, request_id: str) -> dict[str, object] | WakeFailed:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _invalid("reply is not valid UTF-8")
    body = text.removesuffix("\r\n") if text.endswith("\r\n") else text.removesuffix("\n")
    if not body.strip() or "\n" in body or "\r" in body:
        return _invalid("expected one JSON line on stdout")
    try:
        data = json.loads(body)
    except ValueError:
        return _invalid("reply is not valid JSON")
    if not isinstance(data, dict):
        return _invalid("reply must be a JSON object")
    version = data.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        return _invalid(f"schema_version must be {SCHEMA_VERSION}")
    if data.get("request_id") != request_id:
        return _invalid("request_id does not match request")
    return data


def parse_reply(raw: bytes, *, request_id: str, invoked_at: datetime) -> WakeReply:
    envelope = _decode_envelope(raw, request_id)
    if isinstance(envelope, WakeFailed):
        return envelope
    return _parse_outcome(envelope, invoked_at)


def _parse_started(data: Mapping[str, object], invoked_at: datetime) -> WakeReply:
    attempt_id = data.get("attempt_id")
    if not isinstance(attempt_id, str) or ATTEMPT_ID.fullmatch(attempt_id) is None:
        return _invalid("started attempt_id is malformed")
    deadline = _parse_utc(data.get("deadline"), "deadline")
    if isinstance(deadline, str):
        return _invalid(deadline)
    if deadline <= invoked_at.astimezone(UTC).replace(microsecond=0):
        return _invalid("started deadline must be in the future")
    return WakeStarted(attempt_id, deadline)


def _parse_already_running(data: Mapping[str, object]) -> WakeReply:
    session_id = _non_empty_token(data.get("session_id"), "session_id")
    if session_id is None:
        return _invalid("already_running session_id is malformed")
    return WakeAlreadyRunning(session_id)


def _parse_deferred(data: Mapping[str, object], invoked_at: datetime) -> WakeReply:
    retry_at = _parse_utc(data.get("retry_at"), "retry_at", round_up=True)
    if isinstance(retry_at, str):
        return _invalid(retry_at)
    if retry_at <= invoked_at.astimezone(UTC).replace(microsecond=0):
        return _invalid("deferred retry_at must be in the future")
    return WakeDeferred(retry_at)


def _parse_failed(data: Mapping[str, object]) -> WakeReply:
    code = _non_empty_token(data.get("reason"), "reason")
    if code is None:
        return _invalid("failed reason is malformed")
    message = data.get("message")
    if not isinstance(message, str) or not message.strip():
        return _invalid("failed message must be a non-empty string")
    if not _utf8_ok(message):
        return _invalid("failed message is not valid UTF-8")
    return WakeFailed(code, _clean(first_line(message)))


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        with contextlib.suppress(OSError):
            proc.kill()
    try:
        proc.wait(timeout=STOP_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        return


def _drain_event(
    tag: str,
    selector: selectors.DefaultSelector,
    streams: tuple[object, object, object],
    pending: memoryview,
    out: bytearray,
) -> tuple[memoryview, str | None]:
    os_stdin, os_stdout, os_stderr = streams
    if tag == "in":
        in_fd = os_stdin.fileno()  # type: ignore[attr-defined]
        try:
            written = os.write(in_fd, pending)
        except BlockingIOError:
            return pending, None
        except BrokenPipeError:
            selector.unregister(in_fd)
            os_stdin.close()  # type: ignore[attr-defined]
            return pending, None
        pending = pending[written:]
        if not pending:
            selector.unregister(in_fd)
            os_stdin.close()  # type: ignore[attr-defined]
        return pending, None
    if tag == "out":
        out_fd = os_stdout.fileno()  # type: ignore[attr-defined]
        try:
            chunk = os.read(out_fd, 4096)
        except BlockingIOError:
            return pending, None
        if not chunk:
            selector.unregister(out_fd)
            return pending, None
        out.extend(chunk)
        return pending, "overflow" if len(out) > REPLY_LIMIT else None
    err_fd = os_stderr.fileno()  # type: ignore[attr-defined]
    try:
        chunk = os.read(err_fd, 4096)
    except BlockingIOError:
        return pending, None
    if not chunk:
        selector.unregister(err_fd)
    return pending, None


def _next_events(
    proc: subprocess.Popen[bytes],
    selector: selectors.DefaultSelector,
    os_stdin: object,
    deadline: float,
    clock: Callable[[], float],
) -> tuple[list[tuple[selectors.SelectorKey, int]] | None, str | None]:
    remaining = deadline - clock()
    if remaining <= 0:
        return None, "timeout"
    if proc.poll() is not None:
        for key in list(selector.get_map().values()):
            if key.data == "in":
                selector.unregister(key.fd)
                os_stdin.close()  # type: ignore[attr-defined]
        if not selector.get_map():
            return None, None
        events = selector.select(timeout=0.0)
        return (events, None) if events else (None, None)
    return selector.select(timeout=min(remaining, EXIT_POLL_SECONDS)), None


def _collect(
    proc: subprocess.Popen[bytes],
    payload: bytes,
    deadline: float,
    clock: Callable[[], float],
) -> tuple[bytes, str | None]:
    if proc.stdin is None or proc.stdout is None or proc.stderr is None:
        return b"", "missing_pipes"
    out = bytearray()
    pending = memoryview(payload)
    selector = selectors.DefaultSelector()
    os_stdin = proc.stdin
    streams = (os_stdin, proc.stdout, proc.stderr)
    try:
        in_fd, out_fd, err_fd = proc.stdin.fileno(), proc.stdout.fileno(), proc.stderr.fileno()
        for fd in (in_fd, out_fd, err_fd):
            os.set_blocking(fd, False)
        selector.register(in_fd, selectors.EVENT_WRITE, "in")
        selector.register(out_fd, selectors.EVENT_READ, "out")
        selector.register(err_fd, selectors.EVENT_READ, "err")
        while selector.get_map():
            events, failure = _next_events(proc, selector, os_stdin, deadline, clock)
            if failure is not None:
                return bytes(out), failure
            if events is None:
                break
            for key, _ in events:
                pending, problem = _drain_event(key.data, selector, streams, pending, out)
                if problem is not None:
                    return bytes(out), problem
        try:
            proc.wait(timeout=max(0.0, deadline - clock()))
        except subprocess.TimeoutExpired:
            return bytes(out), "timeout"
        return bytes(out), None
    finally:
        selector.close()
        for stream in streams:
            if not stream.closed:
                stream.close()


@dataclass(frozen=True)
class _WakeTiming:
    now: datetime
    deadline: datetime
    timeout: float
    remaining: float
    clock: Callable[[], float]


def _invoke_wake(
    agent: AgentConfig, request_id: str, env: Mapping[str, str], timing: _WakeTiming
) -> WakeReply:
    program = _clean(agent.wake_command[0])
    if timing.remaining <= 0:
        return WakeFailed("timeout", f"wake command {program} timed out after {timing.timeout:g}s")
    payload = request_line(agent.name, request_id, timing.deadline).encode("utf-8")
    if agent.cwd is not None and not agent.cwd.is_dir():
        return WakeFailed(
            "invalid_config",
            f"configured cwd does not exist or is not a directory: {_clean(str(agent.cwd))}",
        )
    cwd = str(agent.cwd) if agent.cwd is not None else None
    try:
        proc = subprocess.Popen(
            list(agent.wake_command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=passed(env),
            cwd=cwd,
            shell=False,
            start_new_session=True,
        )
    except OSError as error:
        return WakeFailed("exec_error", f"wake command {program} failed to run: {reason(error)}")
    out, problem = _collect(proc, payload, timing.clock() + timing.remaining, timing.clock)
    if problem == "timeout":
        _stop_process(proc)
        return WakeFailed("timeout", f"wake command {program} timed out after {timing.timeout:g}s")
    if problem == "overflow":
        _stop_process(proc)
        return _invalid(f"wake command {program} output exceeded {REPLY_LIMIT} bytes")
    if proc.returncode != 0:
        return WakeFailed(
            "exit_nonzero",
            f"wake command {program} exited with status {proc.returncode}",
        )
    return parse_reply(out, request_id=request_id, invoked_at=timing.now)


def run_wake(
    agent: AgentConfig,
    request_id: str,
    *,
    env: Mapping[str, str],
    now: datetime,
    timeout: float = WAKE_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> WakeReply:
    timing = _WakeTiming(now, wake_deadline(now, timeout), timeout, timeout, clock)
    return _invoke_wake(agent, request_id, env, timing)


def run_wake_until(
    agent: AgentConfig,
    request_id: str,
    *,
    env: Mapping[str, str],
    now: datetime,
    deadline: datetime,
    wall_clock: Callable[[], datetime],
) -> WakeReply:
    remaining = (deadline - wall_clock()).total_seconds()
    timing = _WakeTiming(now, deadline, WAKE_TIMEOUT_SECONDS, remaining, time.monotonic)
    return _invoke_wake(agent, request_id, env, timing)
