# Running bellhop inside a sandbox

`bellhop` runs as a command inside the agent session that calls it, so it gets that session's
sandbox. This page lists what bellhop touches, what each kind of access lets a sandboxed agent do,
and what stops working without it. Grant what you decide on in your sandbox's own syntax.

Paths are the defaults with no `XDG_*`, `BELLHOP_RUNTIME_DIR`, `CODEX_HOME`, `CLAUDE_CONFIG_DIR`
or `PI_CODING_AGENT_DIR` set; substitute yours if they are. On macOS `/tmp` is `/private/tmp`:
grant the resolved path.

## The drainer

The background drainer that delivers waiting messages inherits the environment and sandbox of
whichever bellhop command started it ([Known limits](../reference/limits.md#the-drainer)), and
then delivers and confirms for every harness until it exits, also across a change of build after an
install. What a profile grants therefore
decides what every waiting message can do while a drainer started from that profile runs.

To keep the sandboxed profiles at messaging access only, run the drainer, and any `send --wake`
or `bellhop launch`, outside the sandbox: `bellhop doctor` in a plain terminal starts a drainer
when messages wait and none runs. Any bellhop command that finds work can start one, so with
sandboxed senders active this is not always under your control.

If a drainer started from a sandbox is refused by that sandbox (`EPERM` or `EACCES` connecting to
your own socket or Antigravity's server, or `tmux` refused during a start check), it delivers
what it can in that one pass, leaves refused messages `pending` and refused starts `starting`,
records the refusal in `trace.jsonl` and `bellhop doctor`, releases its lock, and exits without
handing over. When it starts, the drainer also checks that it can connect to a unix socket in the
runtime directory, and leaves after one pass if that is refused; this holds even where only unix
sockets are denied and Antigravity (which is reached over TCP) could still be delivered to, so a
refused message stays `pending` until a `bellhop` command outside such a sandbox starts another
drainer. The next ordinary bellhop command from an allowed session then starts a drainer that
delivers them.

The store and the state and runtime directories may be writable by a sandboxed agent while an
unsandboxed drainer reads them. Nothing written there makes the drainer do more than deliver its
text under the sender name the row carries:

- It never runs a program the store or those directories name. It runs `tmux` from its own `PATH`,
  else `/opt/homebrew/bin/tmux`, `/usr/local/bin/tmux` or `/usr/bin/tmux`, and finds
  hooklinesinker as every bellhop command does. After an install it runs the new `bellhop`, which it
  finds through the path it was started through or on its own `PATH`, never through a file in the
  state directory. No command can make a running drainer leave: not one in a narrower sandbox, and
  not a `--read-only` listing.
- It never writes through a planted link. `bellhop.sqlite`, `drain.lock`, `drain.log`,
  `drain.status.json`, `trace.jsonl` and `codex-<agent>.log` are opened without following a
  symlink and refused unless each is a regular file of yours with one link; the status file and
  the Codex log are created fresh each time. A planted `-wal` or `-shm` is removed before
  SQLite opens the store (a hard link made in the gap after that check is not caught). The launch
  and relay lock files are opened without following a symlink and only locked.
- It checks a start only on the tmux server selected by `config.toml` and its own
  `TMUX_TMPDIR`. A different server fails the check immediately. When only the directory
  differs for a default or named server, the drainer waits for an exact match until the
  [start deadline](agents.md#launching-and-waking). Both cases leave tmux untouched.
- It speaks to a Codex app server only at a socket you own in a private directory: the one a
  binding names, the shared daemon's, and each `codex-*.sock` in the runtime directory that links
  into `/tmp/codex-daemon-<uid>`. An agent that can write that directory can plant a server there
  and receive messages meant for a Codex session.

## Messaging: send, receive, inbox

| Path | Access | Why |
|---|---|---|
| `/tmp/bellhop-<uid>` | read-write | the runtime dir (created 0700): the Claude relay's, OpenCode plugin's and Pi extension's sockets, links to `bellhop codex` sockets |
| `~/.local/state/bellhop` | read-write | the store (`bellhop.sqlite`, `-wal`, `-shm`), the drainer's lock, log and status, `trace.jsonl` (and `.1`), `launch/<agent>.lock`, `codex-<agent>.log`, `codex-session-<pid>.log` |
| `~/.config/bellhop/config.toml` | read | agents, `runtime_dir`, `tmux_socket`; the Pi extension and OpenCode plugin read it too |
| `~/.local/share/hooklinesinker` | read | the `hooklinesinker` bellhop runs |
| `~/.local/state/hooklinesinker` | read-write | `hooklinesinker sessions --json` takes a lock in its state directory |

**What it allows:** a sandboxed agent can put any text, under any sender name, into any session
bellhop can reach, including unsandboxed agents that may act on it. Messages are unauthenticated
by design. With `bellhop settle` it can mark any waiting message `read`, so that it is never
pushed. It can also read every message in the store, and `trace.jsonl`, which records the
bellhop command lines every session ran, message texts given as arguments included.

hooklinesinker also asks tmux for each session's pane; without access to the tmux socket
directory it still lists sessions, without pane and terminal.

## The tmux socket directory: `launch` and `send --wake`

| Path | Access | Why |
|---|---|---|
| `/tmp/tmux-<uid>` | read-write | `launch` and `send --wake` open the agent's tmux session; the drainer checks its pane |

**What it allows:** it is a sandbox escape. Your tmux servers run outside the sandbox, and
`tmux new-window '<command>'` or `send-keys` into one of your panes runs any command without the
profile's limits.

**Without it:** a `send --wake` cannot start the agent; the message is stored `pending` with the
warning `cannot launch '<agent>': …; the message waits`. Run `bellhop launch <agent>` outside the
sandbox and it is delivered. Messages to running agents are unaffected.

Start the agents' tmux server yourself, outside any sandbox
([Known limits](../reference/limits.md#launching-agents)).

## The Codex socket directory: reaching Codex sessions

| Path | Access | Why |
|---|---|---|
| `~/.codex/app-server-control` | read | the shared daemon's control socket link |
| `/tmp/codex-daemon-<uid>` | read-write | where Codex puts the real socket of every app server, the shared daemon's and those `bellhop codex` and `launch` start (connecting needs write) |

**What it allows:** JSON-RPC to every Codex app server of yours: starting or steering turns in any
loaded thread, whose tools then run with the app server's permissions, and answering its approval
requests. bellhop never answers one; any other client can.

**Without it:** a `send` from inside the sandbox whose probe is refused (`EPERM` or `EACCES`)
stores the message `pending` with the requested urgency and no `degraded_from` (with or without
`--or-hold`), exits 0 with a warning naming the refused socket, and waits until a `bellhop` command
outside the sandbox runs. Because bellhop checks every Codex app-server socket, a refusal on
another session's socket is ignored when the recipient answers, and leaves the message `pending`
when no server answers for it. A sandboxed `bellhop codex` cannot open its socket either: it says
so and starts plain `codex`, which nothing can reach. `~/.codex/app-server-control` matters only
for plain `codex` sessions on the shared daemon.

## The Antigravity daemon directory: reaching agy sessions

| Path | Access | Why |
|---|---|---|
| `~/.gemini/antigravity-cli/daemon` | read | the `cli_<port>.json` file each interactive agy publishes: its pid, port and CSRF token |
| 127.0.0.1, the ports those files name | connect | agy's language server |

**What it allows:** ConnectRPC calls to every interactive agy session of yours: reading its
conversation and adding messages to it, which agy then acts on with its own permissions.

**Without it:** `sessions` still lists the Antigravity session as unreachable with `reason` naming
the directory or server bellhop could not reach; a `send` from inside the sandbox whose probe is
refused (`EPERM` or `EACCES` on the daemon directory or loopback connection) stores the message
`pending` with the requested urgency and no `degraded_from` (with or without `--or-hold`), exits 0
with a warning naming the refused path or address, and waits until a `bellhop` command outside the
sandbox runs.

## Transcripts: confirming delivery

| Path | Access | Why |
|---|---|---|
| `~/.claude/projects` | read | Claude transcripts |
| `~/.claude/sessions` | read | Claude's session registry (the `claude-socket` route; the relay reads it inside Claude's own sandbox) |
| `~/.codex/sessions`, `~/.codex/session_index.jsonl` | read | Codex rollouts, and thread names used as titles |
| `~/.pi/agent/sessions` | read | Pi session files |
| each configured agent's homes from its `env` | read | the same, under `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_CODING_AGENT_DIR` |

**What it exposes:** every conversation of every harness and configured agent.

**Without it:** messages are delivered but stay `sent` instead of `confirmed`, so `send --confirm`
and anything else waiting for `confirmed` does not see them.

## Checking

Run `bellhop doctor` inside a sandboxed session: it reports the state and runtime directories,
hooklinesinker, the store, each reachable relay, extension and plugin, and each Antigravity and OpenCode session. A failure that names a path
points at the missing grant.
