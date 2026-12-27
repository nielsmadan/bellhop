import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from bellhop.codex_rpc import STARTING, SYSTEM_ERROR, Client, RpcError, Turn, Unwritten, connect
from bellhop.errors import is_own_socket_refusal, is_refusal_errno
from bellhop.models import PushResult, Session
from bellhop.text import reason

NAME = "codex-app-server"
PROBE_SECONDS = 0.5
PUSH_SECONDS = 2.0
CONTROL_SOCKET = Path("app-server-control") / "app-server-control.sock"
FAILURES = (OSError, RpcError, ValueError)
MEMO_SECONDS = 1.0
SESSION_SOCKETS = "codex-*.sock"
START_WITH_BELLHOP = "start the session with `bellhop codex`"


def daemon_socket(codex_home: Path | None) -> Path | None:
    return codex_home / CONTROL_SOCKET if codex_home is not None else None


def socket_present(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError as error:
        return is_refusal_errno(error)
    return True


@dataclass
class Probe:
    at: float
    names: frozenset[str] | None
    turns: dict[str, Turn | None] = field(default_factory=dict)


def read_activity(client: Client, thread: str) -> Turn | None:
    try:
        return client.status(thread) or STARTING
    except FAILURES:
        return None


@dataclass
class Probes:
    clock: Callable[[], float] = time.monotonic
    sockets: dict[Path, Probe] = field(default_factory=dict)
    on_refusal: Callable[[str], None] | None = field(default=None, compare=False)

    def fresh(self, socket: Path) -> Probe | None:
        now = self.clock()
        self.sockets = {
            path: probe for path, probe in self.sockets.items() if now - probe.at < MEMO_SECONDS
        }
        return self.sockets.get(socket)

    def probe(
        self, socket: Path, thread: str, known: Probe | None, deadline: float | None
    ) -> Probe:
        seconds = PROBE_SECONDS if deadline is None else min(PROBE_SECONDS, deadline - self.clock())
        if seconds <= 0:
            return Probe(self.clock(), None)
        try:
            with connect(socket, seconds) as client:
                names = known.names if known is not None else frozenset(client.loaded())
                turn = read_activity(client, thread) if names and thread in names else None
        except FAILURES as error:
            if self.on_refusal is not None and is_own_socket_refusal(socket, error):
                self.on_refusal(f"{NAME}: {socket}: {reason(error)}")
            failed = Probe(self.clock(), None)
            self.sockets[socket] = failed
            return failed
        found = known or Probe(self.clock(), names)
        found.turns[thread] = turn
        self.sockets[socket] = found
        return found

    def names(self, socket: Path, thread: str, deadline: float | None) -> frozenset[str] | None:
        known = self.fresh(socket)
        return (known or self.probe(socket, thread, None, deadline)).names

    def turn(self, socket: Path, thread: str, deadline: float | None = None) -> Turn | None:
        known = self.fresh(socket)
        if known is not None and (known.names is None or thread not in known.names):
            return None
        if known is not None and thread in known.turns:
            return known.turns[thread]
        return self.probe(socket, thread, known, deadline).turns.get(thread)


@dataclass(frozen=True)
class CodexRoute:
    socket: Path | None
    probes: Probes = field(default_factory=Probes, compare=False)
    sessions: Callable[[], Sequence[Path]] = field(default=tuple, compare=False)
    name: str = field(default=NAME, init=False)
    can_interrupt: bool = field(default=True, init=False)
    queues_until_idle: bool = field(default=False, init=False)

    def listening(self) -> list[Path]:
        own = tuple(self.sessions())
        given = [self.socket] if self.socket is not None else []
        first = [path for path in given if path in own]
        return [path for path in dict.fromkeys((*first, *own, *given)) if socket_present(path)]

    def home(self, session: Session, deadline: float | None = None) -> Path | None:
        thread = session.session_id
        return next(
            (
                path
                for path in self.listening()
                if thread in (self.probes.names(path, thread, deadline) or ())
            ),
            None,
        )

    def target(self, session: Session) -> Path | None:
        others = [path for path in self.sessions() if path != self.socket]
        return self.home(session) if others else self.socket

    def reachable(self, session: Session) -> bool:
        return self.home(session) is not None

    def observation(self, session: Session, deadline: float) -> tuple[bool, str | None]:
        target = self.home(session, deadline)
        if target is None:
            return False, None
        turn = self.probes.turn(target, session.session_id, deadline)
        return True, SYSTEM_ERROR if turn is not None and turn.state == "failed" else None

    def obstacle(self, session: Session) -> str:
        servers = len(self.listening())
        if not servers:
            return f"no codex app server bellhop can reach is running; {START_WITH_BELLHOP}"
        return (
            f"none of the {servers} codex app servers bellhop can reach has this thread loaded "
            "(a codex started with -c overrides, --profile or --no-daemon runs a private one); "
            f"{START_WITH_BELLHOP}"
        )

    def replaced(self, session: Session) -> bool:
        return False

    def busy(self, session: Session) -> bool | None:
        target = self.target(session)
        if target is None:
            return None
        turn = self.probes.turn(target, session.session_id)
        return turn.state not in ("idle", "failed") if turn is not None else None

    def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
        target = self.target(session)
        if target is None:
            known = self.socket is not None or bool(self.sessions())
            missing = "has this thread loaded" if known else "is known for this codex session"
            return PushResult("busy", f"no app server {missing}")
        try:
            client = connect(target, PUSH_SECONDS)
        except FAILURES as error:
            if self.probes.on_refusal is not None and is_own_socket_refusal(target, error):
                self.probes.on_refusal(f"{NAME}: {target}: {reason(error)}")
            return PushResult("busy", f"app server not reachable: {reason(error)}")
        with client:
            return start(client, session.session_id, text, interrupt=interrupt)


def running_turn(client: Client, thread_id: str) -> Turn | PushResult:
    try:
        return client.turn(thread_id)
    except RpcError as error:
        return PushResult("busy", f"thread not ready: {error}")
    except (OSError, ValueError) as error:
        return PushResult("busy", f"app server stopped answering: {reason(error)}")


def start(client: Client, thread_id: str, text: str, *, interrupt: bool) -> PushResult:
    turn = running_turn(client, thread_id)
    if isinstance(turn, PushResult):
        return turn
    if turn.state == "starting":
        return PushResult("busy", "a turn is starting")
    if turn.state == "waiting":
        return PushResult("busy", "a dialog is open in the session")
    if turn.state == "unavailable":
        return PushResult("busy", f"the thread's status is {turn.status or 'unknown'}")
    if turn.state == "running" and not interrupt:
        return PushResult("busy", f"turn {turn.id} is running")
    if turn.id is not None:
        return steer(client, thread_id, turn.id, text)
    return send_turn(client, thread_id, text)


def steer(client: Client, thread_id: str, turn_id: str, text: str) -> PushResult:
    try:
        return PushResult("accepted", f"turn/steer {client.steer(thread_id, turn_id, text)}")
    except RpcError as error:
        return PushResult("busy", f"turn/steer refused: {error}")
    except Unwritten as error:
        return PushResult("busy", f"the write did not finish: {error}")
    except TimeoutError:
        return PushResult("unknown", f"no reply within {PUSH_SECONDS:g}s")
    except (OSError, ValueError) as error:
        return PushResult("unknown", f"connection dropped after the write: {reason(error)}")


def send_turn(client: Client, thread_id: str, text: str) -> PushResult:
    try:
        return PushResult("accepted", f"turn/start {client.start_turn(thread_id, text)}".strip())
    except RpcError as error:
        return PushResult("rejected", str(error))
    except Unwritten as error:
        return PushResult("busy", f"the write did not finish: {error}")
    except TimeoutError:
        return PushResult("unknown", f"no reply within {PUSH_SECONDS:g}s")
    except (OSError, ValueError) as error:
        return PushResult("unknown", f"connection dropped after the write: {reason(error)}")
