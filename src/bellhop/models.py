from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

type AgentHarness = Literal["claude", "codex", "pi", "antigravity"]
type Harness = AgentHarness | Literal["opencode"]
type Phase = Literal["idle", "working", "permission", "compacting", "unknown"]

AGENT_HARNESSES: Mapping[str, AgentHarness] = {
    "claude": "claude",
    "codex": "codex",
    "pi": "pi",
    "antigravity": "antigravity",
}
HARNESSES: Mapping[str, Harness] = {
    **AGENT_HARNESSES,
    "opencode": "opencode",
}
PHASES: Mapping[str, Phase] = {
    "idle": "idle",
    "working": "working",
    "permission": "permission",
    "compacting": "compacting",
    "unknown": "unknown",
}


@dataclass(frozen=True)
class ProcessGeneration:
    pid: int
    started_at: str


@dataclass(frozen=True)
class Session:
    session_id: str
    binding_id: str
    harness: Harness
    title: str | None
    cwd: Path | None
    transcript_path: Path | None
    phase: Phase
    observed_at: datetime
    pid: int | None
    process_started_at: datetime | None
    tmux_pane: str | None
    tmux_socket: str | None
    tmux_session: str | None = None
    generation: ProcessGeneration | None = None
    background_tasks: int = 0


type Urgency = Literal["now", "idle", "hold"]
type MessageState = Literal["pending", "sending", "sent", "confirmed", "read", "failed"]
type PushOutcome = Literal["accepted", "busy", "rejected", "unknown"]
type TargetKind = Literal["session", "agent"]
type BindingState = Literal["starting", "live", "failed"]
type WakeState = Literal["queued", "invoking", "deferred", "started", "done", "failed"]

URGENCIES: Mapping[str, Urgency] = {"now": "now", "idle": "idle", "hold": "hold"}
FAKE_ROUTES_ENV = "BELLHOP_FAKE_ROUTES"


@dataclass(frozen=True)
class PushResult:
    outcome: PushOutcome
    detail: str
    native_id: str | None = None


@dataclass(frozen=True)
class Message:
    seq: int
    id: str
    key: str | None
    target_kind: TargetKind
    target: str
    harness: Harness | None
    title: str | None
    sender: str
    body: str
    urgency: Urgency
    degraded_from: Urgency | None
    wake: bool
    state: MessageState
    route: str | None
    detail: str | None
    session_id: str | None
    transcript_offset: int | None
    transcript: Path | None
    created_at: datetime
    sent_at: datetime | None
    confirmed_at: datetime | None
    generation: ProcessGeneration | None = None
    transcript_prefix: str | None = None
    envelope_waiting: int | None = None
    handed_from: str | None = None

    @property
    def addressee(self) -> tuple[TargetKind, str]:
        if self.handed_from is not None:
            return "agent", self.handed_from
        return self.target_kind, self.target


@dataclass(frozen=True)
class Binding:
    agent: str
    harness: Harness
    state: BindingState
    session_id: str | None
    pid: int | None
    process_started_at: datetime | None
    app_server_socket: str | None
    app_server_pid: int | None
    tmux_target: str | None
    cause: str | None
    detail: str | None
    updated_at: datetime
    pinned_socket: bool = False


@dataclass(frozen=True)
class Attempt:
    agent: str
    attempt_id: str
    harness: Harness
    state: BindingState
    session_id: str | None
    marker: str | None
    app_server_socket: str | None
    deadline: datetime
    announced_at: datetime
    reason: str | None = None


@dataclass(frozen=True)
class WakeRequest:
    agent: str
    request_id: str
    state: WakeState
    updated_at: datetime
    attempt_id: str | None = None
    deadline: datetime | None = None
    retry_at: datetime | None = None
    reason: str | None = None
    detail: str | None = None
