import argparse
import os
import stat
import tempfile
from collections.abc import Callable, Mapping
from importlib.resources import as_file, files
from importlib.resources.abc import Traversable
from pathlib import Path

from bellhop.cli.context import Context
from bellhop.cli.presentation import print_json, print_lines, print_warnings
from bellhop.codes import EXPORT_FAILED, USAGE
from bellhop.errors import BellhopError
from bellhop.files import open_private
from bellhop.jsonout import integration_object, ok_payload
from bellhop.paths import xdg_home
from bellhop.routes.antigravity import APP_DIR as ANTIGRAVITY_APP_DIR
from bellhop.routes.antigravity import DAEMON as ANTIGRAVITY_DAEMON
from bellhop.routes.claude import (
    CONFIG_DIR_ENV,
    DEFAULT_CONFIG_DIR,
    INBOUND_ACCEPT,
    INBOUND_SETTING,
    SOCKET_ROUTE,
)
from bellhop.routes.pi import UNLISTED_PI
from bellhop.wiring import pi_agent_dir

FILES = {"claude": "bellhop-mcp.json", "opencode": "bellhop.ts", "pi": "bellhop.ts"}
SHARED_WRITE = stat.S_IWGRP | stat.S_IWOTH
EXPORT_MODE = 0o644


def skill_file() -> Traversable:
    packaged_skill = files("bellhop") / "_skills" / "bellhop" / "SKILL.md"
    if packaged_skill.is_file():
        return packaged_skill
    return Path(__file__).resolve().parents[3] / "skills" / "bellhop" / "SKILL.md"


def packaged(harness: str) -> Traversable:
    if harness == "skill":
        return skill_file()
    return files("bellhop") / "_integrations" / harness / FILES[harness]


def install_dir(harness: str, ctx: Context) -> Path | None:
    if harness == "pi":
        agent_dir = pi_agent_dir(ctx.env)
        return (agent_dir if agent_dir is not None else Path("~/.pi/agent")) / "extensions"
    if harness == "opencode":
        try:
            config_home = xdg_home(ctx.env, "XDG_CONFIG_HOME", ".config")
        except BellhopError:
            config_home = Path("~/.config")
        return config_home / "opencode" / "plugins"
    return None


def claude_lines(source: Path, target: Path | None) -> list[str]:
    return [
        (
            "bellhop's Claude relay is an MCP server, `bellhop _relay`. It listens on "
            "<runtime_dir>/claude-<pid>.sock and delivers through Claude's own messaging socket."
        ),
        f"packaged file: {source}",
        "install for every session: claude mcp add --scope user bellhop -- bellhop _relay",
        (
            "or for one run: claude --mcp-config <exported dir>/bellhop-mcp.json -- <prompt> "
            "(end the --mcp-config list before a prompt)"
        ),
        (
            "bellhop must be on the PATH Claude starts MCP servers with; a running session keeps "
            "the relay it started with until it is restarted."
        ),
        (
            f'without the relay: set "{INBOUND_SETTING}": "{INBOUND_ACCEPT}" in Claude\'s user '
            f"settings (~/{DEFAULT_CONFIG_DIR}/settings.json, or settings.json in "
            f"${CONFIG_DIR_ENV}). bellhop then writes to the session's messaging socket itself "
            f"(route {SOCKET_ROUTE}). "
            "With that setting Claude delivers a message from any process running as you without "
            "holding it for review."
        ),
        "bellhop never edits Claude's configuration.",
    ]


def pi_lines(source: Path, target: Path | None) -> list[str]:
    return [
        "bellhop's Pi extension listens on <runtime_dir>/pi-<pid>.sock and delivers into the session.",
        f"packaged file: {source}",
        f"install: bellhop integration export pi --to {target}",
        "Pi loads every *.ts in that directory at start; run /reload in a running Pi.",
        "or load it for one run: pi -e <exported dir>/bellhop.ts",
        f"{UNLISTED_PI}.",
    ]


def opencode_lines(source: Path, target: Path | None) -> list[str]:
    return [
        (
            "bellhop's OpenCode v2 plugin listens on <runtime_dir>/opencode-<pid>.sock and "
            "delivers into existing root conversations inside the OpenCode server process."
        ),
        f"packaged file: {source}",
        f"install: bellhop integration export opencode --to {target}",
        (
            "OpenCode 2.2.5 loads v2 *.ts plugins from $XDG_CONFIG_HOME/opencode/plugins "
            "once a directory location boots; restart OpenCode after exporting or upgrading."
        ),
        (
            "OpenCode must share bellhop's runtime directory ($BELLHOP_RUNTIME_DIR, "
            "config.toml runtime_dir, or /tmp/bellhop-<uid>)."
        ),
        (
            "hooklinesinker lists OpenCode roots once its opencode hooks are installed "
            "(hooklinesinker hooks install --agent opencode) and each root has had its first "
            "native prompt."
        ),
    ]


def skill_lines(source: Path, target: Path | None) -> list[str]:
    return [
        "bellhop's skill tells an agent when and how to send and read messages.",
        f"packaged file: {source}",
        "install: bellhop integration export skill --to <skills dir> (writes <dir>/bellhop/SKILL.md)",
        "skills dirs: ~/.claude/skills, ~/.codex/skills, ~/.pi/agent/skills",
        "export it again after upgrading bellhop.",
    ]


LINES: Mapping[str, Callable[[Path, Path | None], list[str]]] = {
    "claude": claude_lines,
    "opencode": opencode_lines,
    "pi": pi_lines,
    "skill": skill_lines,
}


CODEX_LINES = [
    (
        "Codex needs nothing installed: bellhop reaches a Codex session through the app server "
        "it is attached to."
    ),
    (
        "start codex with `bellhop codex [CODEX ARGUMENTS...]`: it runs an app server for that "
        "session on a socket in bellhop's runtime directory and attaches the codex terminal UI "
        "to it; every argument goes to codex unchanged."
    ),
    (
        "for an announced external start of a configured codex agent, use "
        "`bellhop codex-start AGENT --attempt ID --prompt-file PATH` (no fallback; "
        "see docs/user/external-starts.md)."
    ),
    (
        "a plain `codex` is reachable only when it attaches to the shared daemon under "
        "$CODEX_HOME (default ~/.codex); `bellhop launch` starts its own app server for a "
        "configured agent."
    ),
    (
        "a plain `codex` started with --no-daemon, --profile, --oss, --search or a -c override "
        "other than a feature switch runs a private app server bellhop cannot reach, so it has "
        "no route."
    ),
]


ANTIGRAVITY_LINES = [
    (
        "Antigravity needs nothing installed in agy: bellhop reaches an interactive agy session "
        "through the language server that session runs on 127.0.0.1."
    ),
    (
        "each interactive agy publishes that server in "
        f"~/{ANTIGRAVITY_APP_DIR}/{ANTIGRAVITY_DAEMON}/cli_<port>.json with its pid and CSRF "
        "token; bellhop "
        "picks the file whose pid hooklinesinker reports for the session, and needs to read that "
        "directory and connect to 127.0.0.1."
    ),
    (
        "agy -p (print mode), --input-format stream-json and --no-server sessions publish no "
        "such file, so they have no route."
    ),
    (
        "hooklinesinker lists agy sessions once its antigravity hooks are installed: "
        "hooklinesinker hooks install --agent antigravity (1.7.1 or later)."
    ),
]


STATIC_LINES: Mapping[str, list[str]] = {
    "codex": CODEX_LINES,
    "antigravity": ANTIGRAVITY_LINES,
}


def show(args: argparse.Namespace, ctx: Context) -> int:
    if args.harness in STATIC_LINES:
        return show_lines(args.harness, None, STATIC_LINES[args.harness], args, ctx)
    resource = packaged(args.harness)
    target = install_dir(args.harness, ctx)
    with as_file(resource) as source:
        return show_lines(args.harness, source, LINES[args.harness](source, target), args, ctx)


def show_lines(
    harness: str, source: Path | None, lines: list[str], args: argparse.Namespace, ctx: Context
) -> int:
    if args.json:
        target = install_dir(harness, ctx)
        fields = integration_object(harness, source, install_dir=target, lines=lines)
        print_json(ok_payload(ctx.warnings, {"integration": fields}))
        return 0
    print_warnings(ctx.warnings)
    print_lines(lines)
    return 0


def safe_directory(directory: Path) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    resolved = directory.resolve()
    info = resolved.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise BellhopError(f"{directory} is not a directory", code=USAGE)
    if info.st_uid != os.getuid() or info.st_mode & SHARED_WRITE:
        raise BellhopError(f"{directory} must be owned by you and writable only by you", code=USAGE)
    return resolved


def already_exported(target: Path, content: bytes) -> bool:
    try:
        descriptor = open_private(target, os.O_RDONLY)
        with os.fdopen(descriptor, "rb") as handle:
            mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
            return mode == EXPORT_MODE and handle.read(len(content) + 1) == content
    except OSError:
        return False


def copy_into(resource: Traversable, directory: Path) -> Path:
    target = directory / resource.name
    content = resource.read_bytes()
    if already_exported(target, content):
        return target
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=f".{resource.name}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        os.chmod(temporary, EXPORT_MODE)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def export(args: argparse.Namespace, ctx: Context) -> int:
    resource = packaged(args.harness)
    base = Path(args.to).expanduser()
    directory = base / "bellhop" if args.harness == "skill" else base
    try:
        target = copy_into(resource, safe_directory(directory))
    except OSError as error:
        raise BellhopError(
            f"cannot export to {directory}: {error.strerror or error}", code=EXPORT_FAILED
        ) from error
    if args.json:
        fields = integration_object(args.harness, target)
        print_json(ok_payload(ctx.warnings, {"integration": fields}))
        return 0
    print_warnings(ctx.warnings)
    print_lines([f"exported the {args.harness} integration to {target}"])
    return 0
