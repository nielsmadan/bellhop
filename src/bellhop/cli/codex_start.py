import argparse
import fcntl
import hashlib
import os
import stat
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from difflib import get_close_matches
from pathlib import Path

from bellhop.cli.context import Context
from bellhop.cli.starting import known_attempt, refusal, require_starting
from bellhop.codes import (
    ATTEMPT_EXPIRED,
    ATTEMPT_MISMATCH,
    INVALID_CONFIG,
    LAUNCH_FAILED,
    START_IN_PROGRESS,
    TARGET_NOT_FOUND,
    USAGE,
)
from bellhop.codex_session import (
    SOCKET_WAIT_SECONDS,
    AttemptWatch,
    Plan,
    is_reserved_socket,
    log_path,
    run_strict,
)
from bellhop.config import AgentConfig
from bellhop.envelope import check_controls
from bellhop.errors import BellhopError
from bellhop.launch import DEFAULT_SERVER, no_command_reason
from bellhop.models import Attempt
from bellhop.paths import state_dir
from bellhop.runtime import resolve_runtime_dir
from bellhop.store import read_attempt
from bellhop.trace import tracer, working_directory

PROMPT_BYTE_LIMIT = 8000
FORBIDDEN_COMMAND_OPTIONS = frozenset(
    {"--remote", "--no-daemon", "--oss", "--profile", "-p", "--cloud"}
)
FORBIDDEN_SERVER_OPTIONS = frozenset({"--listen", "--stdio"})


def _option_name(argument: str) -> str:
    return argument.split("=", 1)[0] if argument.startswith("--") else argument[:2]


def check_argv(argv: Sequence[str], *, what: str, forbidden: frozenset[str]) -> list[str]:
    if not argv or not argv[0]:
        raise BellhopError(f"{what} must not be empty", code=INVALID_CONFIG)
    if "=" in argv[0]:
        raise BellhopError(
            f"{what} must start with a program, not an assignment", code=INVALID_CONFIG
        )
    for argument in argv:
        if argument == "--":
            raise BellhopError(
                f"{what} must not contain '--'; codex-start appends the app server route flags",
                code=INVALID_CONFIG,
            )
        if argument.startswith("-") and argument != "-":
            name = _option_name(argument)
            if name in forbidden:
                raise BellhopError(
                    f"{what} must not pass {name}; codex-start controls the app server route",
                    code=INVALID_CONFIG,
                )
    return list(argv)


def _agent(name: str, ctx: Context) -> tuple[AgentConfig, list[str], list[str]]:
    if name not in ctx.config.agents:
        raise BellhopError(
            f"no agent '{name}' in {ctx.config.path}",
            code=TARGET_NOT_FOUND,
            candidates=get_close_matches(name, sorted(ctx.config.agents), n=5, cutoff=0.6),
        )
    agent = ctx.config.agents[name]
    if agent.harness != "codex":
        raise BellhopError(
            f"'{agent.name}' is a {agent.harness} agent; codex-start is only for codex agents",
            code=INVALID_CONFIG,
        )
    if not agent.command:
        raise BellhopError(
            f"cannot start '{agent.name}': {no_command_reason(agent)} ({ctx.config.path})",
            code=INVALID_CONFIG,
        )
    command = check_argv(
        agent.command, what=f"agents.{agent.name}.command", forbidden=FORBIDDEN_COMMAND_OPTIONS
    )
    server = check_argv(
        agent.server_command or DEFAULT_SERVER,
        what=f"agents.{agent.name}.server_command",
        forbidden=FORBIDDEN_SERVER_OPTIONS,
    )
    return agent, server, command


@contextmanager
def reservation_lock(state: Path, socket: Path) -> Iterator[None]:
    try:
        locks = state / "locks"
        locks.mkdir(mode=0o700, parents=True, exist_ok=True)
        digest = hashlib.sha256(str(socket.parent.resolve() / socket.name).encode()).hexdigest()[
            :16
        ]
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        descriptor = os.open(locks / f"codex-start-{digest}.lock", flags, 0o600)
    except OSError as error:
        raise BellhopError(
            f"cannot lock reserved socket {socket}: {error.strerror or error}",
            code=LAUNCH_FAILED,
        ) from error
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BellhopError(
                f"reserved socket {socket} is already being started",
                code=START_IN_PROGRESS,
            ) from error
        yield
    finally:
        os.close(descriptor)


def _check_socket_unused(socket: Path) -> None:
    try:
        socket.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise BellhopError(
            f"cannot inspect reserved socket {socket}: {error.strerror or error}",
            code=LAUNCH_FAILED,
        ) from error
    raise BellhopError(
        f"reserved socket {socket} already exists; refusing to reuse or replace it",
        code=LAUNCH_FAILED,
    )


def _attempt(args: argparse.Namespace, ctx: Context) -> tuple[Attempt, Path, str]:
    attempt = known_attempt(args, ctx)
    require_starting(attempt, ctx)
    if attempt.harness != "codex" or attempt.marker is None or attempt.app_server_socket is None:
        raise refusal(
            f"attempt {attempt.attempt_id} is not an announced codex marker start",
            ATTEMPT_MISMATCH,
            attempt,
            ctx,
        )
    runtime = resolve_runtime_dir(ctx.env, ctx.config)
    socket = Path(attempt.app_server_socket)
    if not is_reserved_socket(runtime, attempt.agent, socket):
        raise refusal(
            f"attempt {attempt.attempt_id} has an unexpected reserved socket for this runtime directory",
            ATTEMPT_MISMATCH,
            attempt,
            ctx,
        )
    return attempt, socket, attempt.marker


def read_prompt_file(path_text: str, marker: str) -> str:
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        descriptor = os.open(path_text, flags)
    except OSError as error:
        raise BellhopError(
            f"cannot read prompt file {path_text}: {error.strerror or error}", code=USAGE
        ) from error
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise BellhopError(f"prompt file {path_text} is not a regular file", code=USAGE)
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            raw = handle.read(PROMPT_BYTE_LIMIT + 1)
    except OSError as error:
        raise BellhopError(
            f"cannot read prompt file {path_text}: {error.strerror or error}", code=USAGE
        ) from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > PROMPT_BYTE_LIMIT:
        raise BellhopError(f"prompt file exceeds {PROMPT_BYTE_LIMIT} UTF-8 bytes", code=USAGE)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise BellhopError("prompt file is not valid UTF-8 text", code=USAGE) from error
    if not text.strip():
        raise BellhopError("prompt file is empty", code=USAGE)
    check_controls(text, "prompt file")
    if not text.startswith(marker):
        raise BellhopError(
            "prompt file does not start with this attempt's marker", code=ATTEMPT_MISMATCH
        )
    return text


def codex_start(args: argparse.Namespace, ctx: Context) -> int:
    agent, server_base, command = _agent(args.agent, ctx)
    attempt, socket, marker = _attempt(args, ctx)
    prompt = read_prompt_file(args.prompt_file, marker)
    remaining = (attempt.deadline - ctx.now()).total_seconds()
    if remaining <= 0:
        raise refusal(
            f"attempt {attempt.attempt_id} passed its deadline", ATTEMPT_EXPIRED, attempt, ctx
        )
    env = dict(ctx.env)
    state = state_dir(env)
    protected = (ctx.config.path.parent, socket.parent)
    temp_dir = env.get("TMPDIR")
    attempt_id = attempt.attempt_id
    with reservation_lock(state, socket):
        _check_socket_unused(socket)
        listen = f"unix://{socket}"
        plan = Plan(
            socket=socket,
            server=[*server_base, "--listen", listen],
            tui=[*command, "--remote", listen, "--", prompt],
        )
        ctx.close()
        trace = tracer(env, "codex")
        trace(
            "start",
            agent=agent.name,
            attempt=attempt_id,
            socket=str(socket),
            server=plan.server,
            cwd=working_directory(),
        )

        def current_state() -> str | None:
            found = read_attempt(
                state, agent.name, attempt_id, temp_dir=temp_dir, protected=protected
            )
            return found.state if found is not None else None

        watch = AttemptWatch(
            deadline=time.monotonic() + remaining,
            state=current_state,
            wait_timeout=min(SOCKET_WAIT_SECONDS, remaining),
        )
        return run_strict(
            plan,
            log_path(env, socket),
            env,
            watch,
            trace=trace,
            caller_umask=ctx.caller_umask,
        )
