# Agents: configuring, launching and waking

An agent is a name for one long-lived coding-agent session. A session gets the name with
`bellhop bind <agent>`, or bellhop starts one with `bellhop launch <agent>` or
`bellhop send <agent> TEXT --wake`. A program of yours can also start it and
[report the start](external-starts.md). Agents live in `$XDG_CONFIG_HOME/bellhop/config.toml`. A name
uses lowercase letters, digits, `_` and `-`, starts with a letter or digit, and is at most 64
characters.

## Config

```toml
tmux_socket = "agents"           # optional; "" (the default) is the default tmux server,
                                 # a name is `tmux -L <name>`, an absolute path `tmux -S <path>`;
                                 # bellhop never follows the caller's $TMUX
runtime_dir = "/tmp/bellhop-501" # optional; where endpoint sockets live
hooklinesinker_path = "/usr/local/bin/hooklinesinker" # optional absolute executable path

[agents.builder]
harness = "claude"
cwd = "~/code/website"
command = ["/usr/local/bin/start-claude"]
env = { CLAUDE_CONFIG_DIR = "~/.claude-agents" }

[agents.reviewer]
harness = "codex"
cwd = "~/code/api"
command = ["/usr/local/bin/start-codex"]
server_command = ["/usr/local/bin/start-codex", "app-server"]
env = { CODEX_HOME = "~/.codex-agents" }

[agents.writer]
harness = "pi"
cwd = "~/code/docs"
command = ["/usr/local/bin/start-pi"]
env = { PI_CODING_AGENT_DIR = "~/.pi-agents" }
```

Set `hooklinesinker_path` at the top level when a background service needs a specific executable.
`BELLHOP_HOOKLINESINKER` takes precedence. If the selected executable cannot run, `bellhop doctor`
reports the failure.

| Key | Meaning |
|---|---|
| `harness` | `claude`, `codex`, `pi` or `antigravity`; required (`antigravity` requires bellhop 0.6.0 or newer; older versions refuse a config with an unknown harness, and then the whole config) |
| `cwd` | the directory the agent starts in; `~` is expanded; default `$HOME` |
| `command` | the argv that starts the agent, never a shell string; usually a wrapper script. Its first element is a program, not `NAME=value`. An agent without `command` can be bound or woken with `wake_command`, not started by built-in `launch` |
| `wake_command` | optional non-empty argv that replaces built-in start for `send --wake`, never a shell string; its first element is a non-empty program, not `NAME=value`. It receives a bounded JSON request on stdin (never queued message text) and answers with one JSON line on stdout ([details](external-starts.md#waking-through-your-own-command)). When set, explicit `bellhop launch <agent>` refuses with `wake_command_configured` and names only the program, never its arguments |
| `unavailable` | optional single-line text shown when `command` is absent (and `wake_command` is absent) and a sender tries to wake or launch the agent (bellhop 0.6.0 or newer; older versions refuse the unknown key). Must be non-empty and free of line breaks and control characters. Ignored when `command` or `wake_command` is set (`bellhop doctor` reports the contradiction) |
| `env` | variables added to the agent's environment; `~` is expanded. The agent's homes (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_CODING_AGENT_DIR`) belong here: bellhop finds the agent's sockets, rollouts and session files from them, whatever the sender's own environment says |
| `server_command` | Codex only: the argv that starts its app server; default `codex app-server`. Like `command`, a wrapper here should `exec` the server; bellhop runs it in a process group of its own and stops that whole group when the TUI exits, so a wrapper that does not `exec` is stopped with its server |

## What bellhop runs

bellhop starts the agent in a new detached tmux session on the configured server, named after
the agent (`builder`, or `builder-2` … `builder-9` when that name is taken), in `cwd`. It uses
`/usr/bin/env -i` to pass the agent's environment and arguments literally, without evaluating
them. The agent's
environment is exactly:

- `HOME`, `USER`, `LOGNAME`, `PATH`, `SHELL`, `LANG`, `LC_*`, `TMPDIR`, `SOPS_SECRETS` and
  `SOPS_AGE_KEY_FILE` from the caller;
- bellhop's own locations from the caller (`XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_DATA_HOME`,
  `XDG_CACHE_HOME`, `BELLHOP_RUNTIME_DIR`, `BELLHOP_HOOKLINESINKER`), so the agent's bellhop and
  hooks use the same store;
- `TERM=tmux-256color`;
- the agent's `env`, except `TMUX` and `TMUX_PANE`;
- the new pane's `TMUX` and `TMUX_PANE`; either is an empty string when missing in the pane.

When `/usr/bin/env` lacks the necessary `-S` substitution, bellhop keeps the clean launch but
omits both pane identity variables. It checks substitution with a synthetic environment before
launch. Configured values for these names are ignored in both cases.

Nothing else reaches it: not the rest of the tmux server's environment, not the caller's `CLAUDE*`, `CODEX*`
or `PI_*` variables, messaging sockets or tokens, and no API key. Credentials come from the
wrapper (for example through `sops exec-env`), never from `env`: the `NAME=value` pairs are
arguments of `/usr/bin/env`, and tmux keeps them as the pane's start command for as long as the
pane exists.

The first message (the `--prompt` or `--start-prompt` of `launch`, or the message `send --wake`
was given) is passed
as the harness's prompt argument: its envelope, `[bellhop <id> from <sender>] <text>`, and the
`run bellhop inbox` line when hold messages are waiting. Like any argument it is visible in the
process list for the life of the agent, so it is not the place for secrets.

## What the `command` wrapper must do

For every harness, the wrapper adds its own flags first, then passes bellhop's arguments on
unchanged as the last ones (`exec real-binary --own-flags "$@"`), and `exec`s the harness so the
harness is the process hooklinesinker sees. It sets the model, permission mode and credentials;
bellhop adds none of those. The agent's home must be past its first-start screens (see Failures).

The permission mode is the wrapper's choice: bellhop neither sets it nor checks it. A session
started without permission checks acts on every delivered message without review, so who can
reach its socket matters more there. Delivery into such a session has not been smoke-tested.

| Harness | bellhop appends | The wrapper also |
|---|---|---|
| Claude | `--session-id <uuid> --mcp-config <bellhop-mcp.json> -- <prompt>` (no `--` and prompt without one) | keeps its own flags before `"$@"`, since `--` ends Claude's options; `bellhop` must be on `PATH`, because the MCP config starts `bellhop _relay` |
| Codex | bellhop runs `python -I -m bellhop _codex_session`, which starts `server_command --listen unix://<socket>` and then `command --remote unix://<socket> <prompt>`, both with the agent's environment | `server_command` must start `codex app-server` with the arguments it is given; `CODEX_HOME` belongs in `env`, since both processes need it |
| Pi | `--session-id <uuid> <prompt>` | hooklinesinker 1.5.3 or newer lists Pi automatically once its Pi hooks are installed (versions before 1.5.3 need `exec` of an executable named `pi`); bellhop's Pi extension is installed in the agent's `PI_CODING_AGENT_DIR` |
| Antigravity | `--prompt-interactive <prompt>` | needs a first message (`launch --prompt` or `launch --start-prompt`): hooklinesinker lists an `agy` session only after its first text |

`_codex_session` stops the app server when the Codex TUI exits (or when its tmux pane is closed)
and removes the socket; the app server's output goes to `$XDG_STATE_HOME/bellhop/codex-<agent>.log`,
started afresh with each launch. A Codex agent needs a first message (`launch --prompt` or
`launch --start-prompt`): hooklinesinker
lists a Codex thread only after its first turn, and bellhop identifies the new thread on its app
server by that message.

## Launching and waking

`bellhop launch <agent> [--prompt TEXT | --start-prompt TEXT] [--from NAME] [--key KEY] [--cause TEXT] [--no-wait]`
and `bellhop send <agent> TEXT --wake`, under one lock per agent (`--prompt` and `--start-prompt`
are mutually exclusive). For an agent configured with `wake_command`, `launch` refuses with
`wake_command_configured` (naming only `wake_command[0]`), and `send --wake` stores the message once
and delegates starting to the wrapper via the drainer without falling back to the built-in launch
([external starts](external-starts.md#waking-through-your-own-command)). Otherwise:

- The agent's binding is `live`: nothing is started. `launch --prompt` sends the prompt as an
  `idle` message; `launch --start-prompt` skips the prompt without storing, holding or sending
  anything (`message: null` in `--json`); `send --wake` is a plain send. The same holds for a
  Codex agent whose app server is still running while hooklinesinker does not list its thread.
- The binding is `starting`: with `launch --prompt` or `send --wake`, the message is stored
  `pending` behind the start and delivered, in order, once the agent is live. With
  `launch --start-prompt`, no message is stored, held or queued (`message: null` in `--json`), and
  `launch` still waits for the in-flight start to finish unless `--no-wait` is given. Concurrent
  requests share one start: each checks the binding and live sessions after taking the lock, so a
  concurrent `launch --start-prompt` that loses the race skips its prompt. `launch` starts the
  agent again when a binding has been `starting` for more than two minutes; the old start's first
  message then ends like an abandoned one (below) and the new start uses the new prompt.
- No binding, a binding whose process is gone, or a failed start that `launch` retries: bellhop
  writes a `starting` binding (with `cause`: `--cause`, `launch`, or `send --wake from <sender>`)
  and the first message (route `launch`, state `pending`, from `--prompt`, `--start-prompt` or
  `send --wake`) in one step, then opens the tmux session.
- `--key` on `launch`: if the key is already stored, bellhop returns the stored message and current
  binding without starting or sending (warning if the target or prompt text differs). When
  `--start-prompt` is skipped because the agent is already `starting`, `live`, or a Codex agent
  whose app server is still running, no message is stored and the key is not recorded.
- A failed start: `send --wake` answers `launch_failed` at once with the failure's detail and
  stores its message `failed`; `launch` clears it and starts again.
- A `--wake` that cannot start the agent stores the message `pending` with a warning naming the
  cause, and leaves the binding alone, so a later wake tries again: no `command` (showing the
  entry's `unavailable` text when set, else `it has no command to start it with`), a `cwd` that is
  not a directory, no tmux (on `PATH`, else at `/opt/homebrew/bin/tmux`, `/usr/local/bin/tmux` or
  `/usr/bin/tmux`), an unusable runtime dir (Codex), an environment variable
  name the child cannot be given, or tmux failing before it opened a session (no answer, no free
  session name). `launch` of such an agent fails with that cause's error code (`invalid_config`
  for the configuration causes and no tmux, `launch_failed` when tmux fails before it
  opens a session, `runtime_dir_unsafe` for the runtime
  dir) and stores nothing. A `start failed:` binding, and a stored `failed` or `outcome unknown`
  first message, happen only once tmux was asked to open the session.
- A `hold` message never starts an agent, and `--wake` does nothing for a session target.
  `--confirm` does not wait for a message that starts its agent (a warning says so).

`bellhop settle` leaves the first message of a start `pending`, since the agent was started with
it; messages queued behind the start can be [settled](sending.md#settling).

The wake's own message is the start prompt, so it arrives first; messages to the agent that were
already pending follow, in their own order, once the session is live. Messages queued behind a
start that then fails stay `pending` until the agent is launched again or a session binds the
name; messages to an agent do not expire, except a
`--wake` message whose [start attempt](external-starts.md#while-an-attempt-is-open) has completed.

`bellhop bind <agent>` takes the same lock and refuses (`binding_conflict`) while the agent is
`starting`: wait for it to go live, or `launch` it again. While a program of yours has an
[open start attempt](external-starts.md#while-an-attempt-is-open) for the agent, `bind` and `launch`
refuse, and a `--wake` message waits for that attempt.

After a failed Codex start, `bind` can recover the launch socket even if the failure came
before bellhop learned the thread ID. The launch wrapper tries to record its app server's PID
and start time before opening the TUI. To reuse the socket, bellhop checks that process against
hooklinesinker and the process table, checks any recorded thread ID, and verifies the socket
listener's PID. If any check fails or the launch lacks the process record, `bind` uses the
usual Codex control socket for the caller's `CODEX_HOME`.

For a default or named server, tmux uses `TMUX_TMPDIR` from the command that opens the session,
or `/tmp` when unset. The shared drainer keeps the environment of the command that started it,
also across a change of build. If those commands can use different directories, set
`tmux_socket` to the absolute path of your server in `config.toml`.

Bellhop records the absolute socket path and pane reported by tmux in `tmux_target`, for example
`-S /private/tmp/tmux-501/agents builder:%0`. The drainer checks that pane only when the path
resolves to the server selected by the current config and the drainer's `TMUX_TMPDIR`. On every
start check it looks for a change in the size or modification time of `config.toml` and reloads
the file when either changes. An agent's homes come from the current config, so restart a
running agent after changing its `env` homes.

If the user ID and server name match under different directories, the binding stays `starting`
and the first message stays `pending`. An absolute `tmux_socket` that identifies the recorded
server before the deadline lets the next check continue the same start. If the directories
still differ after 90 s, the start fails with `cannot verify its tmux server`. A different
user ID, server name or explicit socket path fails immediately.

The tmux client itself gets only `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, `LC_*`,
`TMPDIR`, `TERM` and `TMUX_TMPDIR`, so a server it starts holds none of the caller's session,
key or bellhop variables. With an empty `tmux_socket` and no tmux server running, bellhop's
`new-session` starts your default server with that small environment.

`send --wake` and `launch --no-wait` return as soon as the tmux session is open. `launch` waits up
to 95 s for the drainer to finish the start. The drainer checks each `starting` binding every
second; it is ready when hooklinesinker lists its session (Claude and Pi: the pre-assigned session
id; Codex: the thread on its own app server whose first message is the prompt) and its route
answers (the relay, the extension or the app server). While the binding is still `starting` (and
neither expired nor failed), `bellhop whoami` and `bellhop send`'s default sender already name the
agent once that start evidence identifies the calling session, without changing the binding or
routing. For Codex, before the launch prompt appears in the thread preview (such as during a
`SessionStart` hook), naming also matches the calling session when the agent's own app server has
no preview match and exactly one loaded non-ephemeral thread, with no parent and an empty preview;
the start check itself still waits for the launch prompt before marking the binding `live`. The binding then goes `live` with the
session's process, the first message becomes `sent` (detail `started with this prompt`), and the
queue drains. The drainer then confirms the first message like any other, from the new
session's transcript, so it reaches `confirmed`.

## Failures

A start fails when:

- the pane shows a login screen, or a first-start screen bellhop never answers: Claude's folder
  trust, theme or development-channels screen; Codex's hook review, directory trust, model
  notice or resume-directory choice; Antigravity's folder trust screen. Antigravity can briefly
  show sign-in while loading a saved login, so bellhop ignores that screen for the first 20 seconds
  after launch. If it still appears before the session is listed, the start fails.
  The binding's `detail` says which and how to attach, for
  example `start failed: stopped at the trust-folder screen; attach with: tmux -S
  /private/tmp/tmux-501/agents attach -t =builder`;
- it is not ready after 90 s (a permission prompt left open counts as not ready; an Antigravity
  permission prompt has not been measured, so no pattern is defined for it);
- its tmux pane closes first, or tmux refuses the session (or does not answer for 90 s);
- hooklinesinker stays unavailable past the 90 s.

A `new-session` that gives no answer within 5 s may still have started: bellhop looks the session
up by name on that server and carries on with its pane if it is there; if not, the start fails
with the attach hint and its first message is `sent` with `outcome unknown`.

A screen only fails a start while hooklinesinker does not yet list the session: once it does, the
text in the pane is the agent's own conversation, which can quote any of these phrases.

Its first message is `failed` when tmux refused the session. Once the prompt was passed to tmux,
the agent may already hold it and act on it after the screen is answered, so the message is `sent`
with detail `outcome unknown; start failed: …` rather than `failed`. The same rule applies to the
first message of a start that was abandoned (its binding replaced, or a stale start launched
again): `sent` with `outcome unknown; start abandoned: …` once it reached tmux, else `failed`.

The tmux session is left as it is for inspection; bellhop never stops or restarts a session it
started. Answer the screen once in the agent's home (or prepare the home so it does not appear),
then `bellhop launch <agent>` again.

Known limits: `/resume` inside a running Claude is not followed by its binding, and a message to a
session target (rather than an agent) that waits more than 24 hours fails as `expired`.
