import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Literal

from bellhop.antigravity_rpc import (
    NEXT_INVOCATION,
    WHEN_IDLE,
    Server,
    StatusError,
    Unwritten,
    check_conversation,
    send,
    servers,
)
from bellhop.errors import is_refusal_errno
from bellhop.models import PushOutcome, PushResult, Session
from bellhop.text import reason

NAME = "antigravity-language-server"
APP_DIR = Path(".gemini") / "antigravity-cli"
BRAIN = "brain"
DAEMON = "daemon"
PROBE_SECONDS = 0.5
PUSH_SECONDS = 2.0
MEMO_SECONDS = 1.0
FAILURES = (OSError, StatusError, ValueError)
UNREACHABLE_KINDS = "print, stream-json and --no-server sessions publish none"
NO_PID = "hooklinesinker reports no pid for this antigravity session"
NO_DIRECTORY = "cannot locate agy's daemon directory; HOME is not an absolute path"

type LookupState = Literal["answers", "unpublished", "broken"]


@dataclass(frozen=True)
class Lookup:
    state: LookupState
    detail: str
    server: Server | None = None


def no_server(daemon_dir: Path, pid: int) -> str:
    return (
        f"no agy server file in {daemon_dir} names pid {pid}; only an interactive agy session "
        f"publishes one ({UNREACHABLE_KINDS})"
    )


def push_failure(error: OSError | StatusError | ValueError) -> PushResult:
    match error:
        case Unwritten():
            return PushResult("busy", f"agy's language server is not reachable: {error}")
        case StatusError(status=status):
            refused = HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR
            outcome: PushOutcome = "rejected" if refused else "busy"
            return PushResult(outcome, str(error))
        case TimeoutError():
            return PushResult("unknown", f"no reply within {PUSH_SECONDS:g}s")
        case OSError():
            return PushResult("unknown", f"connection dropped after the write: {reason(error)}")
        case ValueError():
            return PushResult("unknown", f"the reply could not be read: {error}")


def refusal_error(error: BaseException) -> bool:
    cause = error.__cause__
    return is_refusal_errno(error) or (cause is not None and is_refusal_errno(cause))


def probe(
    daemon_dir: Path,
    pid: int,
    conversation: str,
    *,
    on_refusal: Callable[[str], None] | None = None,
) -> Lookup:
    try:
        listed = servers(daemon_dir)
    except FileNotFoundError:
        listed = []
    except OSError as error:
        if on_refusal is not None and is_refusal_errno(error):
            on_refusal(f"{NAME}: {daemon_dir}: {reason(error)}")
        return Lookup(
            "broken", f"cannot list {daemon_dir}: {reason(error)}; bellhop needs to read it"
        )
    server = next((found for found in listed if found.pid == pid), None)
    if server is None:
        return Lookup("unpublished", no_server(daemon_dir, pid))
    at = f"agy's language server at {server.address}"
    try:
        check_conversation(server, conversation, timeout=PROBE_SECONDS)
    except StatusError as error:
        return Lookup("broken", f"{at} refused: {error}", server)
    except FAILURES as error:
        if on_refusal is not None and refusal_error(error):
            on_refusal(f"{NAME}: {server.address}: {reason(error)}")
        return Lookup("broken", f"{at} did not answer: {reason(error)}", server)
    return Lookup("answers", f"{at} answers for this session", server)


@dataclass
class Lookups:
    clock: Callable[[], float] = time.monotonic
    found: dict[tuple[Path, int, str], tuple[float, Lookup]] = field(default_factory=dict)
    on_refusal: Callable[[str], None] | None = field(default=None, compare=False)

    def look(self, daemon_dir: Path, pid: int, conversation: str) -> Lookup:
        now = self.clock()
        self.found = {key: hit for key, hit in self.found.items() if now - hit[0] < MEMO_SECONDS}
        key = (daemon_dir, pid, conversation)
        if key not in self.found:
            found = probe(daemon_dir, pid, conversation, on_refusal=self.on_refusal)
            self.found[key] = (self.clock(), found)
        return self.found[key][1]


@dataclass(frozen=True)
class AntigravityRoute:
    daemon_dir: Path | None
    lookups: Lookups = field(default_factory=Lookups, compare=False)
    name: str = field(default=NAME, init=False)
    can_interrupt: bool = field(default=True, init=False)
    queues_until_idle: bool = field(default=True, init=False)

    def lookup(self, session: Session) -> Lookup:
        if session.pid is None:
            return Lookup("broken", NO_PID)
        if self.daemon_dir is None:
            return Lookup("broken", NO_DIRECTORY)
        return self.lookups.look(self.daemon_dir, session.pid, session.session_id)

    def reachable(self, session: Session) -> bool:
        return self.lookup(session).state == "answers"

    def obstacle(self, session: Session) -> str:
        return self.lookup(session).detail

    def replaced(self, session: Session) -> bool:
        return False

    def busy(self, session: Session) -> bool | None:
        return None

    def push(self, session: Session, text: str, *, interrupt: bool) -> PushResult:
        found = self.lookup(session)
        if found.server is None:
            return PushResult("busy", found.detail)
        strategy = NEXT_INVOCATION if interrupt else WHEN_IDLE
        try:
            send(found.server, session.session_id, text, strategy=strategy, timeout=PUSH_SECONDS)
        except FAILURES as error:
            if self.lookups.on_refusal is not None and refusal_error(error):
                self.lookups.on_refusal(f"{NAME}: {found.server.address}: {reason(error)}")
            return push_failure(error)
        return PushResult("accepted", f"SendUserCascadeMessage {strategy}")
