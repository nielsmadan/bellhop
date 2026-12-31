# Starting an agent with your own program

If a program of yours opens an agent's terminal, `bellhop start` tells bellhop about that start. The
new session knows its agent name from its first command on, and bellhop delivers to it only after
your program has confirmed the session and its route answers. You need bellhop, hooklinesinker and
the agent's entry in [`config.toml`](agents.md#config); bellhop runs nothing for you here.

Without `bellhop start` nothing changes: `bellhop launch`, `send --wake` and `bind` work as described
in [Agents](agents.md).

## The four commands

```sh
bellhop start announce demo --attempt 7f3c --session 0b6e3a52-6f0e-4a55-9b0e-0d7c1f3c2a11 --deadline 2026-11-14T09:13:30Z --json
bellhop start status demo --attempt 7f3c --json
bellhop start complete demo --attempt 7f3c --session 0b6e3a52-6f0e-4a55-9b0e-0d7c1f3c2a11 --json
bellhop start fail demo --attempt 7f3c --reason "the terminal closed" --json
```

1. **Announce before you open anything.** Choose an attempt ID that you never use again for this agent:
   an ASCII letter or digit, then up to 127 more letters, digits, `.`, `_`, `:` or `-`; a UUID fits.
   Choose a deadline, an RFC 3339 time with a zone. bellhop keeps it in UTC and in whole seconds,
   dropping any fraction, so `09:13:30.9Z` ends the attempt at `09:13:30Z`.
   **Open the agent only when the reply says `"replayed": false`.** Repeating the same announcement is
   safe, but answers `"replayed": true` with what has become of the attempt.
2. **Open the agent** in your terminal, with your own environment, permissions and policy.
3. **Check that the session is yours**, for example by the process or pane that hooklinesinker lists
   for it, and then `complete` with its exact ID. While the session is not listed or its route does
   not answer, the reply is `start_not_ready`: try again until the deadline
   ([refused reports](#when-a-report-is-refused)).
4. **If you give up, `fail` the attempt.** Do so when the agent cannot be opened, when it exits before
   `complete` succeeded, or when its session is not the one you want. After a crash of your program,
   ask `status` for the old attempt ID, and `fail` that attempt if it is still `starting` and you no
   longer pursue it. Otherwise the agent cannot be started again before the deadline.

[`external_start.py`](../examples/external_start.py) is a complete starter for Claude and Pi. It runs
the agent in the terminal it was called from:

```sh
python3 external_start.py demo /usr/local/bin/start-claude --mcp-config bellhop-mcp.json
```

For Codex, announce first (without `--session`), write **only a short public bootstrap phrase**
starting with the returned `marker` (for example `<marker> read your instructions; a message
follows`) to a regular file of at most 8,000 UTF-8 bytes, and run `bellhop codex-start` in your
terminal. **Never put a queued message, private content or a secret in that file**: bellhop passes
it to the configured Codex terminal as the final positional argument (`--remote unix://… -- <text>`),
which is visible in the process list just as in `bellhop launch`. Bellhop keeps the text out of its
own command line, errors, diagnostics and traces.

```sh
bellhop codex-start coder --attempt 7f3c --prompt-file ./bootstrap.txt
```

`bellhop codex-start`:

- Requires an announced, unexpired, `starting` Codex attempt with a marker and an unused reserved
  socket in the current runtime directory. It never creates an attempt, reuses a socket, falls back
  to plain `codex`, or retries.
- Uses the configured `command` and `server_command` (default `codex app-server`) unchanged and
  refuses conflicting route overrides (`--remote`, `--no-daemon`, `--oss`, `--profile`, `-p`,
  `--cloud` on `command`; `--listen`, `--stdio` on `server_command`) as well as a standalone `--`.
- Passes **only the starter's environment** to both the app server and the terminal (it does not
  merge `env` from `config.toml`).
- Starts the dedicated app server first, verifies socket ownership, listener process group, and
  WebSocket `initialize` / `thread/loaded/list` readiness within the shorter of 15 s and the
  attempt's remaining deadline, re-checks the attempt's deadline and `starting` state, then opens
  the foreground terminal under a per-reservation lock.
- Leaves stdout to the foreground terminal (no `--json` flag); setup failures print a fixed
  `bellhop: …` diagnostic on stderr and exit nonzero (`2` usage or `invalid_config`, `3`
  `target_not_found` or `attempt_unknown`, `1` `attempt_expired`, `attempt_settled`,
  `attempt_mismatch`, `start_in_progress`, `runtime_dir_unsafe` or `launch_failed`, `130`
  interrupted). Use `bellhop start status --json` for machine-readable attempt state.
- Watches the attempt until it reaches `live` (bound). If the server exits, the terminal exits
  before binding, the attempt fails, or the deadline passes while the attempt is still `starting`
  (including when it is only identified), `codex-start` stops only its own terminal and server
  handles, removes only the exact socket entries it still owns, and exits nonzero. Once `live`, it
  keeps delivery pinned to the attempt's reserved app server (never discovering another server),
  forwards `SIGTERM` and `SIGHUP` to the terminal (stopping it if it does not leave), stops the
  terminal if the owned server exits, stops the owned server when the terminal exits, and returns
  the terminal's exit status.

[`codex_external_start.py`](../examples/codex_external_start.py) is a standalone example that
announces a Codex attempt, writes the public bootstrap file, runs `bellhop codex-start`, polls
`start status`, confirms the session in hooklinesinker, and calls `start complete` (or `start fail`
on early exit or timeout).

`fail` and the deadline end only the attempt. They never stop a process, and `start` itself never
does either (only `codex-start` stops the child handles it started).

## When a report is refused

A refused report changes nothing: an attempt that was open stays open. It ends only when `complete` or
`fail` succeeds, or at its deadline.

| Code | What to do |
|---|---|
| `start_not_ready`, `hls_unavailable`, `already_running` | try the same `complete` again until the deadline |
| `attempt_mismatch`, `start_ambiguous` | this is not the session of the attempt, or bellhop cannot tell. Check which session is yours and `complete` with its ID, or `fail` the attempt |
| `attempt_expired`, `attempt_settled` | the attempt had already ended; there is nothing left to `fail` |
| `attempt_unknown` | the agent has no attempt with this ID |

After any other error, or when no reply arrived, ask `bellhop start status`: `starting` means that the
attempt is still open, so report again or `fail` it; `live` means that your `complete` did succeed;
`failed` comes with the `reason`.

## Which session is it?

| Harness | How bellhop knows the session |
|---|---|
| Claude, Pi | You choose the session ID, give it to `announce --session`, and start the harness with it (`--session-id`). An ID that already runs is refused |
| Antigravity | `announce` returns a `marker`. The first text of the new conversation must begin with it. bellhop looks for it only in Antigravity sessions whose process started after the announcement, that run in the agent's configured `cwd` (when it has one) and that no other agent holds |
| Codex | `announce` returns a `marker` in the same way, and bellhop looks for it only on the app server reserved for this one attempt. Run [`bellhop codex-start`](#the-four-commands) after announcing to start the dedicated app server and configured terminal together (no plain fallback). `start complete` also verifies reachability on that reserved server only |

The marker is evidence, not permission: `complete` also needs the ID of the session you checked, and
refuses when the marker is in another session (`attempt_mismatch`) or in more than one
(`start_ambiguous`). Put the marker into the text itself. An environment variable would be inherited
by every program the agent starts.

## Identified is not ready

| `state` | `session_id` | Meaning |
|---|---|---|
| `starting` | null | announced; the session is not known yet |
| `starting` | set | identified: `bellhop whoami` in that session already names the agent. Nothing is delivered to it yet, and an earlier binding of the agent stays as it is |
| `live` | set | completed: the agent was bound to this session while its route answered |
| `failed` | set or null | `fail` was called, or the deadline passed; `reason` says which |

`live` and `failed` are history. `live` does not say that the session still runs; `bellhop agents` and
`bellhop sessions` do.

## While an attempt is open

- Another `announce` for the agent is refused with `start_in_progress` and names the open attempt. If a
  reachable session already holds the name, the answer is `already_running` with its ID. There is no
  way to replace either by force.
- `bellhop launch` is refused with `start_in_progress`, and `bellhop bind` with `binding_conflict`.
- `bellhop send --wake` starts nothing. Its message waits for this attempt, even if the agent's earlier
  session answers again meanwhile: it is delivered when the
  attempt completes, and becomes `failed` (`start failed: attempt <id>: <reason>`) when the attempt
  fails or passes its deadline. It never goes to a later start, nor to another session that takes the
  name afterwards: once the attempt completes, the message is for that session, and fails as one sent to
  a session would, when the session ends or 24 hours after it was sent.
- A `send` without `--wake` waits for the agent, as always, whatever becomes of the attempt.

## Late and repeated reports

Every report names its attempt, so a late one cannot touch a newer start. Repeating a `complete` or
`fail` that succeeded answers `ok` and changes nothing. A `complete` or `fail` after the deadline is
`attempt_expired`; one that contradicts how the attempt ended is `attempt_settled`. All of this is
kept in bellhop's store and holds across restarts of your program, of bellhop's drainer and of the
machine. [JSON output](json.md#start-attempts) has the reply and every refusal code.

## Waking through your own command

To let `bellhop send <agent> TEXT --wake` start an agent through your own wrapper instead of the
built-in tmux launcher, configure `wake_command` as a non-empty argv array in `config.toml`:

```toml
[agents.demo]
harness = "claude"
cwd = "~/code/demo"
wake_command = ["python3", "/path/to/wake_command.py", "/path/to/start-claude"]
```

Without `wake_command`, `send --wake` and `bellhop launch` keep their built-in behavior. With
`wake_command`:

- `bellhop launch <agent>` refuses immediately with `wake_command_configured` (exit 1) and names
  only the configured program (`wake_command[0]`), never its arguments. It never invokes the wrapper
  recursively or falls back to the built-in launcher.
- `bellhop send <agent> TEXT --wake` stores the message once (`pending`) and kicks the background
  drainer (leaving existing live-session, open-attempt, legacy `starting`, `--urgency hold` and
  `--key` replay behavior intact). Simultaneous wakes share one active request instead of invoking
  the wrapper twice.
- The drainer runs `wake_command` directly (no shell) on a background thread in its own process
  group (`start_new_session=True`), so unrelated deliveries are never blocked, outside Bellhop locks
  and SQLite write transactions, so the wrapper can call `bellhop start` without deadlocking. It
  invokes the wrapper with the same allowlisted caller environment variables as
  [Agents](agents.md#what-bellhop-runs) (`HOME`, `USER`, `LOGNAME`, `PATH`, `SHELL`, `LANG`, `LC_*`,
  `TMPDIR`, `SOPS_SECRETS`, `SOPS_AGE_KEY_FILE`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`,
  `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `BELLHOP_RUNTIME_DIR`, `BELLHOP_HOOKLINESINKER`), without
  `TERM`, `TMUX`, `TMUX_PANE`, `agent.env`, or other caller variables or secrets. Long-lived agents
  started by a wrapper must detach with `start_new_session=True` and `DEVNULL` stdio, because bellhop
  kills the wrapper's process group on timeout or output overflow.
- The wrapper has a 30-second invocation deadline and receives exactly one JSON line on stdin,
  never queued message text or sender information:

```json
{"schema_version":1,"agent":"demo","request_id":"wk_0123456789abcdef01234567","deadline":"2026-12-31T18:00:30Z"}
```

- Exit status 0 is required for valid replies. Stdout must be exactly one JSON object line (at most
  64 KiB) echoing `schema_version` (`1`) and `request_id`:

| Outcome | Required fields | Behavior |
|---|---|---|
| `started` | `attempt_id`, `deadline` (future UTC RFC 3339) | An attempt is under way, even if `start announce` has not run yet. Waiting `--wake` messages park on `<agent>/<attempt_id>` until that attempt completes or the earlier of `started.deadline` and the attempt deadline passes (atomically inside `start complete` too, without cancelling a valid external attempt for other callers); the wrapper is never invoked again for it |
| `already_running` | `session_id` | Binds nothing. Bellhop checks that the exact session is listed by hooklinesinker, matches the agent's harness, and has a reachable route, then readdresses waiting `--wake` messages to that session (or fails visibly if not, including `hls_unavailable`). If a sandboxed drainer's reachability probe is refused, the reported `session_id` is saved for the next drainer to probe without re-invoking `wake_command` |
| `deferred` | `retry_at` (future UTC RFC 3339) | Persists across drainer restarts without retrying early. Delivers immediately if the agent becomes live before `retry_at`; does nothing at `retry_at` if no `--wake` message is still pending |
| `failed` | `reason`, `message` | Fails waiting `--wake` messages visibly with `wake failed: <reason>: <message>`, or parks them onto an open attempt if one was announced while the wrapper ran (the same applies if an `invoking` timeout expires after an attempt was announced). Never falls back to the built-in launcher |

Examples of valid replies:

```json
{"schema_version":1,"request_id":"wk_0123456789abcdef01234567","outcome":"started","attempt_id":"a1","deadline":"2026-12-31T18:01:30Z"}
{"schema_version":1,"request_id":"wk_0123456789abcdef01234567","outcome":"already_running","session_id":"0b6e3a52-6f0e-4a55-9b0e-0d7c1f3c2a11"}
{"schema_version":1,"request_id":"wk_0123456789abcdef01234567","outcome":"deferred","retry_at":"2026-12-31T18:00:45Z"}
{"schema_version":1,"request_id":"wk_0123456789abcdef01234567","outcome":"failed","reason":"quota_exhausted","message":"no slots left"}
```

Sub-second fractions on `deferred.retry_at` round up to the next whole second so retries never run
early. Non-UTC timestamps (including `-00:00`), past deadlines/retry times, malformed RFC 3339
timestamps, timeouts, nonzero exits, oversized or multi-line stdout, malformed JSON, wrong
`schema_version` or `request_id`, a missing or non-directory `cwd`, and removing the agent or
`wake_command` while a request waits all fail waiting `--wake` messages visibly with no built-in
fallback. Removing `wake_command` while a request is active also keeps `bellhop launch` from
opening a duplicate session (`start_in_progress` when `invoking`, `started`, or not already live).
Errors and traces never print `wake_command` arguments (only `wake_command[0]`) or raw wrapper
stderr on nonzero exit.

[`wake_command.py`](../examples/wake_command.py) is a minimal standalone wrapper for Claude and Pi
that serializes per agent with a lock file (deferring concurrent callers), announces a fresh attempt,
spawns the agent detached, and reports `started`, `already_running`, `deferred` or `failed`.
