# Getting started

bellhop delivers a short message into a running Claude Code, Codex or Pi session, and keeps
messages a session reads later. It learns which sessions are live from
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
`--no-server` publishes none and cannot be reached. Bellhop cannot launch agy. For an interactive
conversation, Bellhop can confirm an exact native input record on the pinned original root and
process. Without that evidence the message stays `sent`. See [ADR 0009](../decisions/0009-antigravity-route.md).

## 4. Check

```sh
bellhop doctor
bellhop sessions
```

**Upgrading a schema-3 store to schema 4.** Stop new Bellhop invocations and finish or stop old clients and drainers before switching executables. An old connection can still write after migration without enforcing receipt pins. The first writable open adds four nullable message columns without backfilling old rows. A fresh 0.5.0 process refuses schema 4. There is no down-migration.

For rollback, take a SQLite backup after quiescing and before the first new open. Set `db` to the verified existing store and `backup_dir` to a new private directory with an absolute path without whitespace or SQLite command metacharacters. With restrictive permissions (`umask 077`), run `sqlite3 -init /dev/null "$db" ".backup main $backup_dir/bellhop.sqlite"`. Open the backup and verify `PRAGMA quick_check` returns `ok` and `SELECT value FROM meta WHERE key='schema_version'` returns `3`. If either check fails, stop. A copy of just the main file is not a WAL-safe backup.

To restore, stop all access again. Keep the migrated database and its WAL/SHM files separate; restore the backup into an empty private store location with the old executable. Restoring drops later writes and can replay pending work. Reconcile before resuming; once traffic has resumed, prefer a forward fix.

`doctor` checks hooklinesinker, the state and runtime directories, the store, each answering
relay and extension, each Claude session that accepts peer messages, and each Antigravity
session. `sessions` lists the live sessions bellhop can see, for example:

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
