# Getting started

bellhop delivers a short message into a running Claude Code, Codex, Pi, Antigravity or OpenCode
session, and keeps messages a session reads later. It learns which sessions are live from
[hooklinesinker](https://github.com/nielsmadan/hooklinesinker) (hls); it never reads a harness's
files to find sessions and never types into a terminal.

## 1. Requirements

- Python 3.13 or newer, and [uv](https://docs.astral.sh/uv/).
- hooklinesinker with its hooks installed for every harness you want to reach. bellhop runs the
  `hooklinesinker` named by `$BELLHOP_HOOKLINESINKER`, else the absolute `hooklinesinker_path`
  in [config.toml](agents.md#config), else
  `$XDG_DATA_HOME/hooklinesinker/bin/hooklinesinker`, else the one on `PATH`.
- tmux, only if bellhop should start agents (`bellhop launch`, `send --wake`).

## 2. Install

With Homebrew:

```sh
brew install nielsmadan/tap/bellhop
bellhop --version
```

Or with uv, from the wheel attached to a
[release](https://github.com/nielsmadan/bellhop/releases), or from a checkout of this repository:

```sh
uv tool install https://github.com/nielsmadan/bellhop/releases/download/v0.1.0/bellhop-0.1.0-py3-none-any.whl
uv tool install .        # from a checkout
```

## 3. Connect each harness

A session is reachable only through its harness's own input route.

**Claude Code.** bellhop's relay is an MCP stdio server that Claude starts with each session:

```sh
claude mcp add --scope user bellhop -- bellhop _relay
```

`bellhop` must be on the `PATH` Claude starts MCP servers with. A running Claude keeps the relay
it started with: restart it after installing or upgrading bellhop. `bellhop integration show
claude` prints the same instructions and the packaged config file, for `claude --mcp-config`.
A tool that installs MCP servers for every harness starts the relay in Codex and Pi sessions too;
there it finds no Claude messaging channel and only idles as an MCP server with no tools.

Without the relay, bellhop can write to a Claude session's own messaging socket instead, when
Claude's user settings (`~/.claude/settings.json`, or `$CLAUDE_CONFIG_DIR/settings.json`) say:

```json
{ "crossSessionInbound": "accept" }
```

bellhop reads that file to decide, so the setting has to be there and not only in a `--settings`
flag or a managed policy. It uses the socket only when the config directory, its `sessions`
directory and the socket's directory are yours and not writable by anyone else. Such a session shows the route `claude-socket` in `bellhop sessions --json`; a
session whose relay answers keeps `claude-relay`. `accept` is Claude's own switch and is wider than
bellhop: Claude then delivers a message from any process running as you, other Claude sessions
included, without holding it for your review.

**Pi.** Copy bellhop's extension to the directory Pi loads extensions from:

```sh
bellhop integration export pi --to ~/.pi/agent/extensions
```

Pi loads it at start (`/reload` in a running Pi). Export it again after upgrading bellhop.
hooklinesinker 1.5.3 or newer lists Pi automatically once its Pi hooks are installed (versions before 1.5.3 need an executable named `pi`).

**Codex.** Nothing to install, but start Codex through bellhop:

```sh
bellhop codex
bellhop codex resume --last
```

Every argument goes to `codex` unchanged, except that on `resume` and `fork` the sandbox and
approval options go to the app server only: Codex refuses them on a remote resume, and a resumed
thread keeps the sandbox and approval policy it was saved with. `--add-dir` has no app-server
form there; bellhop says so and leaves it off. `bellhop codex` starts an app
server for that session on a socket in bellhop's runtime directory, attaches the Codex terminal
UI to it, and stops it when you quit. A subcommand other than `resume` and `fork` (`exec`, `login`, …) and a Codex that cannot
use an app server of bellhop's (`--remote`, `--no-daemon`, `--oss`, `--profile`) run as plain
`codex`. If the app server cannot start, bellhop says so and starts plain `codex`: the session
works but cannot be reached.

A plain `codex` is reachable only while it is attached to Codex's shared daemon under
`$CODEX_HOME` (default `~/.codex`). Codex 0.167.1 does not attach when it is started with
`--no-daemon`, `--profile`, `--oss`, `--search` or a `-c` override other than a feature switch; it
then says "Running without the shared background server" and has no route. See
[ADR 0007](../decisions/0007-codex-session-servers.md).

**Antigravity.** Nothing to install. bellhop reaches an interactive `agy` through the language
server it runs on 127.0.0.1, found by the file agy publishes for it in
`~/.gemini/antigravity-cli/daemon`. A session started with `--print`, `stream-json` output or
`--no-server` publishes none and cannot be reached. Bellhop 0.6.0 or newer
can also [start and wake](agents.md) an Antigravity agent. For an interactive
conversation, Bellhop can confirm an exact native input record on the pinned original root and
process. Without that evidence the message stays `sent`. See [ADR 0009](../decisions/0009-antigravity-route.md).

**OpenCode.** Copy bellhop's opt-in v2 plugin to the directory OpenCode loads plugins from
(verified on OpenCode 2.2.5 and hooklinesinker 1.8.0):

```sh
bellhop integration export opencode --to "${XDG_CONFIG_HOME:-$HOME/.config}/opencode/plugins"
```

OpenCode loads `bellhop.ts` once a directory location boots in the server process and listens on
`<runtime_dir>/opencode-<pid>.sock` with no credentials or service files. Restart OpenCode after
exporting or upgrading, and give OpenCode the same runtime directory (`$BELLHOP_RUNTIME_DIR`,
`config.toml` `runtime_dir`, or `/tmp/bellhop-<uid>`) as bellhop. Install hooklinesinker's OpenCode
hooks (`hooklinesinker hooks install --agent opencode`); a root conversation appears in
hooklinesinker after its first native prompt. Multiple concurrent roots may share one OpenCode
server PID. A dispatcher addressing an existing OpenCode root should retain its native `session_id`
(`ses_…`), wait until hooklinesinker lists it after the first native prompt, and check
`target.process_generation` (`pid` and `started_at`) on delivery. Confirmation requires a new
committed user message in the intended root matching the exact envelope (and returned native
message ID when available), not inbox queueing. See [ADR 0013](../decisions/0013-opencode-route.md).

## 4. Check

```sh
bellhop doctor
bellhop sessions
```

**Sharing or rolling back a schema-3 store.** Both the schema marker and the `messages` and
`bindings` columns stay at version 3. There is no migration to undo when switching back to
0.5.0. Read-only listings can share the live store in either order. The first pinned Antigravity
or OpenCode claim adds a private receipt table and a trigger in the same transaction as the claim. Listings
do not create either. Other harnesses keep their ordinary schema-3 transcript cursors.

Old clients and drainers can still deliver and start agents. They do **not** check the process
pin: an old drainer can submit a busy retry to a changed process. Its claim atomically discards
any earlier receipt evidence, and later clients cannot attribute that attempt to the original
process. To require the pin on every retry, stop old writers and drainers; read-only observers
need not stop. With only 0.5.0 running, new native Antigravity or OpenCode confirmations are unavailable.

**Do not run the superseded schema-4 build alongside schema-3 clients:** it migrates the
store on writable open. If it already wrote schema 4, this build refuses the store. Do not edit the
schema marker or drop columns. Continue using the schema-4-capable binary, or stop all writers
and restore a verified pre-upgrade schema-3 SQLite backup into an empty private state location.
Keep the v4 database and its WAL files intact; copying only the main file is not a WAL-safe
backup. Restoring drops later writes and can replay pending work: reconcile before resuming.

`doctor` checks hooklinesinker, the state and runtime directories, the store, each answering
relay and extension, each Claude session that accepts peer messages, and each Antigravity and
OpenCode session. `sessions` lists the live sessions bellhop can see, for example:

```
ID        HARNESS  PHASE    TITLE
2e2042a9  claude   idle     alpha
7f00aa11  pi       working  beta
```

## 5. Send a message

```sh
bellhop send alpha "the build is green; ship when ready"
```

The receiver sees `[bellhop bh_… from <you>] the build is green; ship when ready`. By default
the message waits until the receiver's current turn ends; see [Sending](sending.md) for the
three urgency levels, receipts and the inbox.

Give agents the [bellhop skill](../../skills/bellhop/SKILL.md) so they know how to send and
read messages (`bellhop integration export skill --to <skills dir>` writes
`<skills dir>/bellhop/SKILL.md`), and add `bellhop inbox` to each agent's allowed commands.

## 6. See what happened

bellhop keeps a trace of what it did: every command with its result, every push with the
receiver's answer, why a session could not be reached, and what the drainer, the Claude relay and
`bellhop codex` did.

```sh
bellhop log
bellhop log bh_1f0c9a2b7e44
bellhop log no_route -n 10
bellhop log --errors
```

`bellhop log` prints the last 40 events; each TEXT keeps only the events that contain it (a
message id, a session id, an event name, an error code). `--errors` keeps only what went wrong: a
command that failed, a push the receiver refused or did not answer, a message that failed, and
what the drainer or `bellhop codex` could not do. The trace records command lines,
including a message given as an argument, cut at 300 characters. `BELLHOP_TRACE=off` in a
command's environment stops that command from writing to it.

## Where things live

| What | Where |
|---|---|
| Messages and bindings | `$XDG_STATE_HOME/bellhop/bellhop.sqlite` |
| Agents and settings | `$XDG_CONFIG_HOME/bellhop/config.toml` ([Agents](agents.md)) |
| Endpoint sockets | `$BELLHOP_RUNTIME_DIR`, else `runtime_dir` in the config, else `/tmp/bellhop-<uid>` (mode 0700) |
| Background drainer log | `$XDG_STATE_HOME/bellhop/drain.log` |
| Trace of what bellhop did | `$XDG_STATE_HOME/bellhop/trace.jsonl` (4 MiB, then one older file `trace.jsonl.1`) |

Messages are unauthenticated: everything runs as one user and sender names are self-asserted.
