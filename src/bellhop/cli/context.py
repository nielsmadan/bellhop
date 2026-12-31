import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from bellhop.attempts import Surroundings, external_agent
from bellhop.config import Config, load_config
from bellhop.drain import drain_work, follow_bindings, start_drainer
from bellhop.errors import BellhopError
from bellhop.hls import SessionList, find_binary, list_sessions
from bellhop.identity import ProcessTable, process_table
from bellhop.launch import starting_agent
from bellhop.models import Attempt, Binding, Session, TargetKind
from bellhop.paths import state_dir
from bellhop.routes import Route, RouteFinder
from bellhop.routes.codex import CodexRoute, Probes
from bellhop.runtime import runtime_dir
from bellhop.store import (
    FILE_NAME,
    ListingView,
    expire_waits,
    open_attempt,
    open_attempts,
    open_store,
    pending_count,
    read_listing,
    waiting_count,
)
from bellhop.store import bindings as stored_bindings
from bellhop.targets import Target, agent_of, refresh_bindings, resolve
from bellhop.trace import Emit, quiet
from bellhop.transcripts import ReaderFinder
from bellhop.wiring import Wiring, why_not, wire

type Starter = Callable[[Mapping[str, str]], int | None]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class Context:
    env: Mapping[str, str] = field(repr=False)
    now: Callable[[], datetime] = utc_now
    caller_umask: int = 0o022
    starter: Starter = field(default_factory=lambda: start_drainer)
    trace: Emit = quiet
    read_only: bool = False
    _config: Config | None = None
    _conn: sqlite3.Connection | None = None
    _sessions: SessionList | None = None
    _bindings: list[Binding] | None = None
    _listing: ListingView | None = None
    _table: ProcessTable | None = None
    _table_read: bool = False
    _wiring: Wiring | None = None
    _kicked: bool = False
    _refusal_sink: list[str] | None = None
    _refusals: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def config(self) -> Config:
        if self._config is None:
            self._config = load_config(self.env)
        return self._config

    @property
    def conn(self) -> sqlite3.Connection:
        if self.read_only:
            raise RuntimeError("read-only listings cannot open the writable store")
        if self._conn is None:
            self._conn = open_store(state_dir(self.env))
        return self._conn

    def _scratch_settings(self) -> tuple[str | None, tuple[Path, ...]]:
        try:
            config = self.config
            runtime = runtime_dir(self.env, config, os.getuid())
        except BellhopError:
            return None, ()
        return self.env.get("TMPDIR"), (config.path.parent, runtime)

    def prepare_listing(self, listed: Sequence[Session] = ()) -> None:
        if self.read_only:
            sessions, table = self.sessions.sessions, self.table
            preferred, protected = self._scratch_settings()
            self._listing = read_listing(
                state_dir(self.env),
                temp_dir=preferred,
                protected=protected,
                session_ids=tuple(session.session_id for session in listed),
            )
            self._bindings = refresh_bindings(self._listing.bindings, sessions, table, self.now())

    def pending_count(self, kind: TargetKind, target: str) -> int:
        if self._listing is not None:
            return self._listing.pending.get((kind, target), 0)
        return pending_count(self.conn, kind, target)

    def waiting_count(self, agent: str, session_id: str | None) -> int:
        if self._listing is not None:
            total = self._listing.waiting.get(("agent", agent), 0)
            if session_id is not None:
                total += self._listing.waiting.get(("session", session_id), 0)
            return total
        return waiting_count(self.conn, agent, session_id)

    def fresh_session(self, session_id: str, budget: float) -> Session | None:
        binary = find_binary(self.env, configured_path=lambda: self.config.hooklinesinker_path)
        observed = list_sessions(self.env, binary=binary, budget=budget)
        matches = [session for session in observed.sessions if session.session_id == session_id]
        return matches[0] if not observed.warnings and len(matches) == 1 else None

    @property
    def sessions(self) -> SessionList:
        if self._sessions is None:
            binary = find_binary(self.env, configured_path=lambda: self.config.hooklinesinker_path)
            self._sessions = list_sessions(self.env, binary=binary)
            self.warnings += self._sessions.warnings
        return self._sessions

    @property
    def bindings(self) -> list[Binding]:
        if self._bindings is None:
            observed = stored_bindings(self.conn)
            self._bindings = follow_bindings(
                self.conn, observed, self.sessions.sessions, self.table, self.now()
            )
        return self._bindings

    def expire_waits(self) -> None:
        expire_waits(self.conn, self.now())

    @property
    def surroundings(self) -> Surroundings:
        return Surroundings(self.sessions.sessions, self.bindings, self.config)

    def open_attempt(self, agent: str) -> Attempt | None:
        return open_attempt(self.conn, agent, self.now())

    def resolve_target(self, name: str, *, session_only: bool = False) -> Target:
        current = self.bindings
        return resolve(
            name, self.sessions.sessions, self.config, current, session_only=session_only
        )

    def caller_agent(self, session: Session) -> str | None:
        if (live := agent_of(session, self.bindings)) is not None:
            return live
        if (
            starting := starting_agent(
                session, self.bindings, self.sessions.sessions, self.conn, self.now()
            )
        ) is not None:
            return starting
        attempts = open_attempts(self.conn, self.now())
        if attempts and (external := external_agent(session, attempts, self.surroundings)):
            return external
        return agent_of(session, stored_bindings(self.conn))

    @property
    def table(self) -> ProcessTable | None:
        if not self._table_read:
            self._table = process_table()
            self._table_read = True
        return self._table

    def _record_refusal(self, detail: str) -> None:
        if self._refusal_sink is not None:
            self._refusal_sink.append(detail)

    def reachable(self, route: Route, session: Session, *, strict: bool = False) -> bool:
        refusals: list[str] = []
        self._refusal_sink = refusals
        try:
            found = route.reachable(session)
        except BellhopError as error:
            if strict:
                raise
            warning = f"cannot reach {session.harness} sessions: {error}"
            self.warnings += [] if warning in self.warnings else [warning]
            return False
        finally:
            self._refusal_sink = None
        if found:
            self._refusals.pop(session.session_id, None)
        elif refusals:
            self._refusals[session.session_id] = refusals[0]
        return found

    def probe(
        self, route: Route, session: Session, *, strict: bool = False
    ) -> tuple[bool, str | None]:
        found = self.reachable(route, session, strict=strict)
        return found, (None if found else self._refusals.get(session.session_id))

    def probe_socket(self, socket: Path, session: Session) -> tuple[bool, str | None]:
        return self.probe(CodexRoute(socket, Probes(on_refusal=self._record_refusal)), session)

    def obstacle(self, route: Route | None, session: Session) -> str:
        if route is None:
            return f"bellhop has no route for {session.harness} sessions"
        return why_not(route, session)

    def forget_bindings(self) -> None:
        self._bindings = None

    @property
    def wiring(self) -> Wiring:
        if self._wiring is None:
            self._wiring = wire(
                self.env,
                lambda: self.config,
                self.trace,
                read_only=self.read_only,
                on_refusal=self._record_refusal,
            )
        return self._wiring

    @property
    def routes(self) -> RouteFinder:
        return self.wiring.routes

    @property
    def readers(self) -> ReaderFinder:
        return self.wiring.readers

    def kick(self, *, again: bool = False) -> None:
        if self.read_only or (self._kicked and not again):
            return
        try:
            if not (state_dir(self.env) / FILE_NAME).exists():
                return
            self.expire_waits()
            if drain_work(self.conn, self.now()):
                self._kicked = self.starter(self.env) is not None
        except Exception as error:  # noqa: BLE001
            self._kicked = True
            self.warnings.append(f"cannot start the drainer: {error}")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
