import argparse
from collections.abc import Callable, Mapping

from bellhop.cli.codex_start import codex_start
from bellhop.cli.context import Context
from bellhop.cli.doctor import doctor
from bellhop.cli.info import agents, bind, sessions, whoami
from bellhop.cli.integration import export, show
from bellhop.cli.launching import launch
from bellhop.cli.log import log
from bellhop.cli.messages import inbox, send, settle, status
from bellhop.cli.parsing import MISSING_COMMAND
from bellhop.cli.starting import announce, complete, fail, start_status
from bellhop.codes import USAGE
from bellhop.errors import BellhopError
from bellhop.trace import Emit, quiet

COMMANDS: Mapping[str, Callable[[argparse.Namespace, Context], int]] = {
    "send": send,
    "status": status,
    "settle": settle,
    "inbox": inbox,
    "sessions": sessions,
    "whoami": whoami,
    "agents": agents,
    "bind": bind,
    "launch": launch,
    "codex-start": codex_start,
    "start announce": announce,
    "start status": start_status,
    "start complete": complete,
    "start fail": fail,
    "doctor": doctor,
    "log": log,
    "integration show": show,
    "integration export": export,
}


NO_DRAINER_KICK = frozenset({"doctor", "settle", "codex-start"})


def run(
    args: argparse.Namespace, env: Mapping[str, str], caller_umask: int, trace: Emit = quiet
) -> int:
    name = f"{args.command} {args.action}" if getattr(args, "action", None) else args.command
    command = COMMANDS.get(name or "")
    if command is None:
        raise BellhopError(MISSING_COMMAND, code=USAGE)
    read_only = bool(getattr(args, "read_only", False))
    ctx = Context(env, caller_umask=caller_umask, trace=trace, read_only=read_only)
    try:
        if not read_only and args.command not in NO_DRAINER_KICK:
            ctx.kick()
        return command(args, ctx)
    finally:
        ctx.close()
