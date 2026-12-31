# bellhop

Deliver a short message into a running coding-agent session (Claude Code, Codex, Pi,
Antigravity, OpenCode) through that harness's own in-process route, at one of three urgency levels, and start a stopped agent when
asked.

- **Claude Code** through bellhop's relay, an MCP server you add once, or with no relay when
  Claude's `crossSessionInbound` setting is `accept`.
- **Codex** through an app server bellhop can find: start the session with `bellhop codex`, which
  runs one for it. A plain `codex` is reachable only while it is attached to Codex's shared
  daemon, which it is not when started with `-c` overrides or `--no-daemon`.
- **Pi** through bellhop's Pi extension.
- **Antigravity** (`agy`) through the language server an interactive agy session runs; nothing
  to install. bellhop cannot confirm these messages, so they stay `sent`.
- **OpenCode** through bellhop's opt-in OpenCode v2 plugin (`bellhop integration show opencode`).

bellhop learns which sessions are live from
[hooklinesinker](https://github.com/nielsmadan/hooklinesinker), confirms delivery from the
receiver's own transcript, and never types into a terminal. Messages are unauthenticated:
everything runs as one user, and sender names are self-asserted.

## Install

```sh
brew install nielsmadan/tap/bellhop
```

[Getting started](docs/user/getting-started.md) has the other ways to install it and what each
harness needs. Changes are listed in the [changelog](CHANGELOG.md).

## Usage

```sh
bellhop send [--session-only] <target> [TEXT] [--urgency now|idle|hold] [--wake] [--or-hold]
                                             [--from NAME] [--key KEY] [--confirm SECONDS] [--json]
bellhop status <message-id>... [--json]
bellhop settle <message-id>... [--json]             # never push what the receiver already has
bellhop inbox [--target TARGET] [--peek] [--json]   # hold items for the calling session
bellhop sessions [--session ID] [--title TITLE] [--cwd PATH] [--no-probe] [--read-only] [--json]
bellhop whoami [--json]
bellhop agents [--read-only] [--json]
bellhop bind <agent> [--json]                       # bind the calling session to a name
bellhop launch <agent> [--prompt TEXT | --start-prompt TEXT] [--from NAME] [--key KEY] [--cause TEXT] [--no-wait] [--json]
bellhop start announce <agent> --attempt ID --deadline TIME [--session ID] [--json]   # your program starts it
bellhop start status|complete|fail <agent> --attempt ID [--session ID] [--reason TEXT] [--json]
bellhop codex-start <agent> --attempt ID --prompt-file PATH   # dedicated server + terminal, no fallback
bellhop integration show <claude|codex|opencode|pi|antigravity|skill> [--json]   # what to install, and where
bellhop integration export <claude|opencode|pi|skill> --to DIR   # copy the Pi extension, OpenCode plugin, Claude's MCP config or the skill to DIR
bellhop codex [CODEX ARGUMENTS...]                  # start codex so that bellhop can reach the session
bellhop doctor [--prune] [--json]
bellhop log [TEXT...] [-n N] [--errors] [--json]    # what bellhop did lately, from its trace file
bellhop --version
```

`<target>` is an agent name (configured or bound), an exact session id, a session-id prefix of 4+
characters that matches one live session, or a title that one live session has. Urgency: `now`
pushes at once, mid-turn included; `idle` (the default) delivers when the current turn ends;
`hold` is never pushed and is read with `bellhop inbox`. TEXT is read from stdin when omitted.
Use [`--session-only`](docs/user/sending.md#targets) to require an exact live session id.

For polling, add `--read-only` to `agents` or `sessions`, typically with `--json`. The listings
show refreshed bindings without saving them, writing Bellhop state or trace files, or starting the
drainer. `sessions --no-probe` skips Codex thread status checks and JSON route checks.

A launched agent inherits only an allowlist of the caller's environment (home, user, `PATH`,
shell, locale, `TMPDIR`, the SOPS and bellhop location variables), plus `TERM`, the agent's
configured `env`, and, where supported, the new tmux pane's `TMUX` and `TMUX_PANE`; tokens and harness variables
are dropped ([details](docs/user/agents.md#what-bellhop-runs)).

## Documentation

| | |
|---|---|
| [Getting started](docs/user/getting-started.md) | install, connect each harness, first message |
| [Sending and reading](docs/user/sending.md) | targets, urgency, the inbox, receipts, exit codes |
| [Agents](docs/user/agents.md) | naming sessions, configuring agents, `launch` and `--wake` |
| [Starting an agent with your own program](docs/user/external-starts.md) | report a start that bellhop does not make itself, or configure `wake_command` |
| [JSON output](docs/user/json.md) | every `--json` object and error code |
| [Known limits](docs/reference/limits.md) | what bellhop does not do, and what you see |
| [Sandboxing](docs/user/sandboxing.md) | what to grant a sandboxed agent, and what each grant allows |
| [The bellhop skill](skills/bellhop/SKILL.md) | how an agent should use bellhop |

## Development

See [AGENTS.md](AGENTS.md) and the [documentation map](docs/overview.md).

## License

MIT
