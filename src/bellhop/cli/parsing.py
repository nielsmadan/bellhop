import argparse
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from importlib.metadata import version
from typing import NoReturn

from bellhop.codes import USAGE
from bellhop.errors import BellhopError
from bellhop.models import HARNESSES, URGENCIES
from bellhop.wake import ATTEMPT_ID

MISSING_COMMAND = "missing command; see 'bellhop --help'"
HARNESS_NAMES = tuple(HARNESSES)
INTEGRATIONS = (*HARNESS_NAMES, "skill")
EXPORTS = ("claude", "opencode", "pi", "skill")
READ_ONLY = "--read-only"


DASHED = re.compile(r"unrecognized arguments: -[^-]")


def _key(value: str) -> str:
    if not value:
        raise argparse.ArgumentTypeError("must not be empty")
    return value


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        hint = "; put -- before a message that starts with '-'" if DASHED.search(message) else ""
        raise BellhopError(f"{message}{hint}", code=USAGE)


def bellhop_version() -> str:
    return version("bellhop")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="bellhop",
        description="Deliver messages into coding-agent sessions.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", parser_class=_Parser)
    send = _command(commands, "send", "deliver a message to an agent or a session")
    send.add_argument("target", help="agent name, session id, id prefix (4+) or title")
    send.add_argument("text", nargs="?", help="the message; read from stdin when omitted")
    send.add_argument(
        "--session-only", action="store_true", help="match only a full, exact live session id"
    )
    send.add_argument(
        "--urgency",
        choices=tuple(URGENCIES),
        default="idle",
        help="now: interrupt; idle: wait until the session is idle (default); hold: keep for inbox",
    )
    send.add_argument(
        "--wake", action="store_true", help="start the agent when no session of it is running"
    )
    send.add_argument(
        "--or-hold", action="store_true", help="store as hold when the target has no route"
    )
    send.add_argument("--from", dest="sender", metavar="NAME", help="the sender's name")
    send.add_argument("--key", type=_key, help="idempotency key; a repeated key pushes nothing")
    send.add_argument(
        "--confirm", type=_seconds, metavar="SECONDS", help="wait for the receiver's transcript"
    )
    status = _command(commands, "status", "show stored messages")
    settle = _command(commands, "settle", "never push waiting messages the receiver already has")
    for command in (status, settle):
        command.add_argument("ids", nargs="+", metavar="MESSAGE_ID", help="ids that send printed")
    inbox = _command(commands, "inbox", "read hold messages for this session and its agent")
    inbox.add_argument("--target", help="read another target's hold messages")
    inbox.add_argument("--peek", action="store_true", help="leave the messages unread")
    sessions = _command(
        commands, "sessions", "list live Claude, Codex, Pi, Antigravity and OpenCode sessions"
    )
    sessions.add_argument("--session", metavar="ID", help="match an exact session id")
    sessions.add_argument("--title", help="match an exact session title")
    sessions.add_argument("--cwd", metavar="PATH", help="match an exact working directory")
    sessions.add_argument(
        "--no-probe", action="store_true", help="skip route and Codex thread status checks"
    )
    _command(commands, "whoami", "show the session this command runs in")
    agents = _command(commands, "agents", "list configured and bound agents and waiting counts")
    for listing in (agents, sessions):
        listing.add_argument(
            READ_ONLY,
            action="store_true",
            help="list without writing bellhop state or starting the drainer",
        )
    bind = _command(commands, "bind", "bind this session to an agent name")
    bind.add_argument("agent", help="lowercase letters, digits, '_' and '-'")
    launch = _command(
        commands,
        "launch",
        "start a configured agent unless it is running or configured with wake_command",
    )
    launch.add_argument("agent", help="a configured agent name")
    prompts = launch.add_mutually_exclusive_group()
    prompts.add_argument(
        "--prompt",
        metavar="TEXT",
        help="the first message for the agent; sent or queued if already starting or live",
    )
    prompts.add_argument(
        "--start-prompt",
        metavar="TEXT",
        help="the first message only when starting the agent; skipped when already starting or live",
    )
    launch.add_argument("--cause", metavar="TEXT", help="why it was started; kept on the binding")
    launch.add_argument("--from", dest="sender", metavar="NAME", help="the prompt's sender")
    launch.add_argument("--key", type=_key, help="idempotency key for the prompt")
    launch.add_argument(
        "--no-wait", action="store_true", help="return once it is started, before it is ready"
    )
    _start_commands(commands)
    codex_start = commands.add_parser(
        "codex-start",
        help="start a configured codex agent on its announced attempt's app server",
        description=(
            "Start a configured Codex terminal and its reserved app server for an announced "
            "attempt. Never falls back to plain codex or retries. --prompt-file must hold only "
            "a short public bootstrap text starting with the attempt's marker — never a queued "
            "message, private content, or secret — because it is passed as Codex's positional "
            "argument and is visible in the process list. Stdout belongs to the foreground TUI; "
            "use `bellhop start status --json` for machine-readable attempt state."
        ),
        allow_abbrev=False,
    )
    codex_start.add_argument("agent", help="a configured codex agent name")
    codex_start.add_argument(
        "--attempt",
        type=_attempt_id,
        required=True,
        metavar="ID",
        help="the starter's unique id for this announced codex start",
    )
    codex_start.add_argument(
        "--prompt-file",
        required=True,
        metavar="PATH",
        help="file holding a short public bootstrap phrase starting with the attempt's marker",
    )
    integration = commands.add_parser(
        "integration",
        help="show or export a harness integration",
        description="show or export a harness integration",
        allow_abbrev=False,
    )
    actions = integration.add_subparsers(
        dest="action", metavar="ACTION", parser_class=_Parser, required=True
    )
    show = _command(actions, "show", "print what to install and where")
    show.add_argument("harness", choices=INTEGRATIONS, help="what to show: %(choices)s")
    export = _command(actions, "export", "copy the integration to a directory you control")
    export.add_argument("harness", choices=EXPORTS, help="what to copy: %(choices)s")
    export.add_argument("--to", required=True, metavar="DIR", help="the directory to copy into")
    commands.add_parser(
        "codex",
        help="start codex with an app server bellhop can reach; arguments go to codex",
        add_help=False,
    )
    doctor = _command(commands, "doctor", "check hls, directories, store and sockets")
    doctor.add_argument("--prune", action="store_true", help="delete old messages and dead sockets")
    log = _command(commands, "log", "show what bellhop did lately, from its trace file")
    log.add_argument(
        "words",
        nargs="*",
        metavar="TEXT",
        help="show only events that contain every TEXT, such as a message id or a session id",
    )
    log.add_argument(
        "-n", "--lines", type=_count, default=40, metavar="N", help="how many events (default 40)"
    )
    log.add_argument("--errors", action="store_true", help="show only what failed or was refused")
    return parser


def _start_commands(commands: "argparse._SubParsersAction[_Parser]") -> None:
    summary = "report a start of a configured agent that another program makes"
    start = commands.add_parser("start", help=summary, description=summary, allow_abbrev=False)
    actions = start.add_subparsers(
        dest="action", metavar="ACTION", parser_class=_Parser, required=True
    )
    announce = _command(actions, "announce", "reserve a start before opening the agent")
    status = _command(actions, "status", "show a start and the session it has reached")
    complete = _command(actions, "complete", "bind the agent to the session of this start")
    fail = _command(actions, "fail", "end a start that did not work")
    for command in (announce, status, complete, fail):
        command.add_argument("agent", help="a configured agent name")
        command.add_argument(
            "--attempt",
            type=_attempt_id,
            required=True,
            metavar="ID",
            help="the starter's unique id for this start",
        )
    announce.add_argument(
        "--deadline",
        type=_moment,
        required=True,
        metavar="TIME",
        help="when the start counts as failed, RFC 3339 with a zone",
    )
    announce.add_argument(
        "--session", type=_key, metavar="ID", help="the new session's id (Claude and Pi)"
    )
    complete.add_argument(
        "--session", type=_key, required=True, metavar="ID", help="the session you verified"
    )
    fail.add_argument("--reason", type=_key, required=True, metavar="TEXT", help="what went wrong")


def _command(
    commands: "argparse._SubParsersAction[_Parser]", name: str, summary: str
) -> argparse.ArgumentParser:
    command = commands.add_parser(name, help=summary, description=summary, allow_abbrev=False)
    command.add_argument("--json", action="store_true", help="print one JSON object")
    return command


def _seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not a number of seconds") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"'{text}' is negative")
    return value


def _attempt_id(text: str) -> str:
    if not ATTEMPT_ID.fullmatch(text):
        raise argparse.ArgumentTypeError(
            "must be 1 to 128 letters, digits, '.', '_', ':' or '-', starting with a letter or digit"
        )
    return text


def _moment(text: str) -> datetime:
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            raise ValueError
        return moment.astimezone(UTC).replace(microsecond=0)
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError(
            f"'{text}' is not an RFC 3339 time with a zone, such as 2026-11-14T09:12:03Z"
        ) from None


def _count(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"'{text}' is not a positive number")
    return int(text)


def parse(argv: Sequence[str]) -> argparse.Namespace:
    if argv[:1] == ["codex"]:
        return argparse.Namespace(command="codex", arguments=list(argv[1:]), version=False)
    args = build_parser().parse_args(argv)
    if (
        args.command == "send"
        and args.session_only
        and (args.wake or args.or_hold or args.urgency == "hold")
    ):
        raise BellhopError(
            "--session-only cannot be combined with --wake, --or-hold or --urgency hold",
            code=USAGE,
        )
    return args


def _options(argv: Sequence[str]) -> Sequence[str]:
    return argv[: argv.index("--")] if "--" in argv else argv


def _first_command(options: Sequence[str]) -> str | None:
    return next((arg for arg in options if not arg.startswith("-")), None)


def json_requested(argv: Sequence[str]) -> bool:
    options = _options(argv)
    return _first_command(options) != "codex-start" and "--json" in options


def read_only_requested(argv: Sequence[str]) -> bool:
    options = _options(argv)
    return _first_command(options) in {"agents", "sessions"} and any(
        arg.partition("=")[0] == READ_ONLY for arg in options
    )
