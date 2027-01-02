import ctypes
import errno
import os
import struct
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from bellhop.codes import CALLER_UNKNOWN
from bellhop.errors import BellhopError
from bellhop.models import Session

SESSION_VARS: Mapping[str, str] = {
    "CLAUDE_CODE_SESSION_ID": "claude",
    "CODEX_THREAD_ID": "codex",
    "PI_SESSION_ID": "pi",
    "ANTIGRAVITY_CONVERSATION_ID": "antigravity",
    "OPENCODE_SESSION_ID": "opencode",
}
START_TOLERANCE = timedelta(seconds=1)
LSTART = "%a %b %d %H:%M:%S %Y"
PS_SECONDS = 1.5
CTL_KERN = 1
KERN_PROC = 14
KERN_PROC_ALL = 0
KINFO_PROC_SIZE = 648
STARTTIME_OFFSET = 0
PID_OFFSET = 40
PPID_OFFSET = 560
SYSCTL_ATTEMPTS = 5
SYSCTL_MIN_HEADROOM_RECORDS = 16
MAX_TABLE_BYTES = 100_000 * KINFO_PROC_SIZE
LP64_WORD_BYTES = 8
LP64_INT_BYTES = 4
MICROS_PER_SECOND = 1_000_000


class _Sysctl(Protocol):
    def __call__(
        self,
        name: object,
        namelen: int,
        oldp: object,
        oldlenp: object,
        newp: object,
        newlen: int,
    ) -> int: ...


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    started: datetime | None


type ProcessTable = Mapping[int, Proc]


def parse_lstart(text: str) -> datetime | None:
    try:
        return datetime.strptime(" ".join(text.split()), LSTART).replace(tzinfo=UTC)
    except ValueError:
        return None


def _proc(line: str) -> Proc | None:
    pid, _, rest = line.strip().partition(" ")
    ppid, _, started = rest.strip().partition(" ")
    if not (pid.isdigit() and ppid.isdigit()):
        return None
    return Proc(int(pid), int(ppid), parse_lstart(started))


def parse_table(text: str) -> dict[int, Proc]:
    procs = [_proc(line) for line in text.splitlines()]
    return {proc.pid: proc for proc in procs if proc is not None}


def complete(table: ProcessTable, own_pid: int) -> ProcessTable | None:
    return table if own_pid in table else None


def _darwin_abi_supported() -> bool:
    return (
        sys.byteorder == "little"
        and ctypes.sizeof(ctypes.c_void_p) == LP64_WORD_BYTES
        and ctypes.sizeof(ctypes.c_long) == LP64_WORD_BYTES
        and ctypes.sizeof(ctypes.c_int) == LP64_INT_BYTES
    )


def _load_darwin_sysctl() -> _Sysctl | None:
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        func = libc.sysctl
        func.argtypes = (
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        )
        func.restype = ctypes.c_int
    except (OSError, AttributeError, ValueError):
        return None
    result: _Sysctl = func
    return result


def _valid_table_size(size: int) -> bool:
    return 0 < size <= MAX_TABLE_BYTES and size % KINFO_PROC_SIZE == 0


def _next_capacity(needed: int, previous: int) -> int | None:
    base = max(needed, previous)
    headroom = max((base // 8) // KINFO_PROC_SIZE, SYSCTL_MIN_HEADROOM_RECORDS) * KINFO_PROC_SIZE
    capacity = min(base + headroom, MAX_TABLE_BYTES)
    return capacity if capacity > previous else None


def _parse_starttime(tv_sec: int, tv_usec: int) -> datetime | None:
    if tv_sec <= 0 or not (0 <= tv_usec < MICROS_PER_SECOND):
        return None
    try:
        return datetime.fromtimestamp(tv_sec, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def parse_kinfo_procs(data: bytes) -> dict[int, Proc] | None:
    if not _valid_table_size(len(data)):
        return None
    procs: dict[int, Proc] = {}
    for offset in range(0, len(data), KINFO_PROC_SIZE):
        tv_sec, tv_usec = struct.unpack_from("<qi", data, offset + STARTTIME_OFFSET)
        (pid,) = struct.unpack_from("<i", data, offset + PID_OFFSET)
        (ppid,) = struct.unpack_from("<i", data, offset + PPID_OFFSET)
        if pid <= 0 or ppid < 0:
            continue
        procs[pid] = Proc(pid, ppid, _parse_starttime(tv_sec, tv_usec))
    return procs


def _probe_sysctl_size(sysctl: _Sysctl, mib: object) -> int | None:
    size = ctypes.c_size_t(0)
    ctypes.set_errno(0)
    if sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0:
        return None
    return size.value if _valid_table_size(size.value) else None


def _read_darwin_bytes(sysctl: _Sysctl) -> bytes | None:
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROC, KERN_PROC_ALL)
    capacity = 0
    for _ in range(SYSCTL_ATTEMPTS):
        probed = _probe_sysctl_size(sysctl, mib)
        if probed is None:
            return None
        next_size = _next_capacity(probed, capacity)
        if next_size is None:
            return None
        capacity = next_size
        buf = ctypes.create_string_buffer(capacity)
        needed = ctypes.c_size_t(capacity)
        ctypes.set_errno(0)
        if sysctl(mib, 3, buf, ctypes.byref(needed), None, 0) == 0:
            if not _valid_table_size(needed.value) or needed.value > capacity:
                return None
            return ctypes.string_at(buf, needed.value)
        if ctypes.get_errno() != errno.ENOMEM:
            return None
    return None


def _darwin_process_table() -> ProcessTable | None:
    if not _darwin_abi_supported():
        return None
    sysctl = _load_darwin_sysctl()
    if sysctl is None:
        return None
    try:
        raw = _read_darwin_bytes(sysctl)
    except (OSError, ValueError):
        return None
    if raw is None:
        return None
    parsed = parse_kinfo_procs(raw)
    return complete(parsed, os.getpid()) if parsed is not None else None


def _ps_process_table() -> ProcessTable | None:
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,lstart="],
            capture_output=True,
            text=True,
            timeout=PS_SECONDS,
            check=False,
            env={"PATH": "/bin:/usr/bin", "LC_ALL": "C", "TZ": "UTC0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return complete(parse_table(result.stdout), os.getpid())


def process_table() -> ProcessTable | None:
    if sys.platform == "darwin":
        return _darwin_process_table()
    return _ps_process_table()


def ancestors(pid: int, table: ProcessTable) -> list[Proc]:
    chain: list[Proc] = []
    current = table.get(pid)
    while current is not None and current.pid not in {proc.pid for proc in chain}:
        chain.append(current)
        current = table.get(current.ppid) if current.ppid > 0 else None
    return chain


def same_start(first: datetime | None, second: datetime | None) -> bool:
    return first is not None and second is not None and abs(first - second) <= START_TOLERANCE


def alive(pid: int | None, started: datetime | None, table: ProcessTable) -> bool:
    proc = table.get(pid) if pid is not None else None
    return proc is not None and (started is None or same_start(proc.started, started))


def _owner(session: Session, chain: Sequence[Proc]) -> int | None:
    return next(
        (
            depth
            for depth, proc in enumerate(chain)
            if proc.pid == session.pid and same_start(proc.started, session.process_started_at)
        ),
        None,
    )


def _unknown(message: str, candidates: Sequence[Session] = ()) -> BellhopError:
    return BellhopError(
        message, code=CALLER_UNKNOWN, candidates=[describe(session) for session in candidates]
    )


def describe(session: Session) -> str:
    return f"{session.session_id} ({session.harness}, {session.title or '-'})"


def _nearest(sessions: Sequence[Session], chain: Sequence[Proc]) -> list[Session]:
    depths = [(_owner(session, chain), session) for session in sessions]
    found = [(depth, session) for depth, session in depths if depth is not None]
    if not found:
        return []
    best = min(depth for depth, _ in found)
    return [session for depth, session in found if depth == best]


def identify(
    env: Mapping[str, str], sessions: Sequence[Session], table: ProcessTable | None, pid: int
) -> Session:
    chain = ancestors(pid, table or {})
    claimed = [(var, env[var], harness) for var, harness in SESSION_VARS.items() if env.get(var)]
    if claimed:
        found = {
            var: [s for s in sessions if s.session_id == value and s.harness == harness]
            for var, value, harness in claimed
        }
        unlisted = [f"{var}={env[var]}" for var, matches in found.items() if not matches]
        if unlisted:
            named = ", ".join(unlisted)
            raise _unknown(f"{named} is not a live session hooklinesinker lists")
        listed = [session for matches in found.values() for session in matches]
        if len(listed) == 1:
            return listed[0]
        nearest = _nearest(listed, chain)
        if len(nearest) == 1:
            return nearest[0]
        raise _unknown("the caller's environment names more than one live session", listed)
    nearest = _nearest(sessions, chain)
    if len(nearest) == 1:
        return nearest[0]
    if nearest:
        raise _unknown("the caller runs inside more than one live session", nearest)
    raise _unknown("the caller is not inside a session hooklinesinker knows")


def whoami(
    env: Mapping[str, str], sessions: Sequence[Session], table: ProcessTable | None
) -> Session:
    return identify(env, sessions, table, os.getpid())
