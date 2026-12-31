# Known limits

What bellhop does not do, or does only partly, and what you see when you hit it.

## Messages

- **Messages are unauthenticated.** Everything runs as one user and sender names are
  self-asserted: any local process of yours can send as anyone.
- **A Claude receiver sees every message under Claude's own framing.** Claude shows a relayed
  message as "Another Claude session sent a message" with sender `unknown`. The real sender is in
  bellhop's envelope, `[bellhop <id> from <sender>]`, at the start of the text.
- **Agents need `bellhop inbox` in their allowed commands.** A pushed message that has hold
  messages behind it ends with "run `bellhop inbox`"; an agent whose allow-list lacks it asks for
  permission or cannot read them.
- **A wake's own message arrives first.** With `send --wake`, the message is the started agent's
  first prompt; messages to that agent that were already pending follow once the session is
  live, in their own order.
- **Held messages wait in `bellhop inbox` until the agent runs it.** This includes callboard's
  mail doorbells: `callboard read` does not clear them, so an agent that reads its mail through
  callboard still sees them in `bellhop inbox`, and every pushed message counts them in its
  "N more waiting" line.
- **A name stays bound until its session ends or another session binds it.** There is no unbind.
  One session can hold several names; `whoami` then reports one of them, and `bellhop inbox` takes
  the held messages for all of them.
- **Messages queued behind a failed start wait.** They stay `pending` until the agent is launched
  again or a session binds the name; messages to an agent do not expire, except
  a `--wake` message whose [start attempt](../user/external-starts.md#while-an-attempt-is-open) has
  completed.
- **`settle` cannot stop a push already claimed.** A `sending` message that the route answers
  `busy` goes back to `pending` and is pushed later, although it was settled while it was
  `sending`. Settle it again; `settle`'s answer shows `sending` when this can happen.
- **`settle` does not reach the first message of a start.** It is the agent's prompt argument, so
  it stays `pending` until the start ends.
- **A session-target message can wait 24 hours, then fails as `expired`.** This hits a Codex
  thread that hooklinesinker stops listing (for example after a daemon restart, until its next
  turn): a message to its session id stays `pending` until then.

## Waiting for a turn to end

- **A mid-turn Claude or Pi session holds `idle` messages for at most 30 or 60 minutes.** Past that
  the harness queues them, where `settle` cannot reach them
  ([ADR 0010](../decisions/0010-holding-idle-texts.md)).
- **Pi takes one waiting message each time it is idle**, so several arrive as one turn each.
- **Claude can take two turns for several waiting messages.** It starts on the first before the
  next is queued, and what was handed over with it can no longer be settled.
- **A Pi whose sub-agents run in the background reports `working`** after its own turn has ended,
  so its `idle` messages can wait up to the limit.
- **The limit needs hooklinesinker's listing.** A session that it stops listing, or a
  hooklinesinker that stops answering, leaves the messages `pending`.

## Starts by another program

- **A `codex-start` bootstrap phrase is visible in Codex's own process arguments.** Put only a
  short public marker phrase (at most 8,000 UTF-8 bytes) in `--prompt-file`, never a queued message,
  private content or a secret. `codex-start` passes only the starter's environment to both processes
  (it does not merge `env` from `config.toml`), rejects conflicting route overrides, and never falls
  back to plain `codex` ([external starts](../user/external-starts.md#which-session-is-it)).
- **An older bellhop on the same store does not know start attempts.** Where its
  `launch` and `send --wake` would open a session, they stop with `internal_error` while one is open.
  Its `bind` is not refused; `start complete` then answers `already_running` ([ADR 0014](../decisions/0014-external-starts.md#older-builds-on-the-same-store)).
- **The failure of a waiting `--wake` message shows a little late when no drainer runs**: at the next
  bellhop command after the deadline.
- **The drainer runs until the deadline while a `--wake` message waits for an attempt.** Deadlines have
  no upper limit, so choose one that fits the start.
- **Configured `wake_command` agents refuse `bellhop launch` and never fall back.** If a drainer stops
  during a `wake_command` invocation or before a `deferred` `retry_at`, the next drainer does not
  repeat the invocation early (an interrupted invocation fails visibly once its deadline passes).
  If `config.toml` removes the agent or `wake_command` while a request waits, waiting `--wake`
  messages fail visibly with `config_changed`.

## The drainer

- **After an install, the running drainer changes to the new build by itself**, about 10 seconds
  later and also while messages wait ([ADR 0011](../decisions/0011-drainer-handover.md)). It follows
  the path it was started through, such as `/opt/bin/bellhop` or Homebrew's link. A drainer started
  by a build's own full path follows the first `bellhop` on its `PATH` that is not in a virtual
  environment and is not a checkout; with a state directory other than the default it follows
  only its own path. `bellhop doctor` names the build that drains, whether it is the one that asks,
  and what the drainer follows.
- **A drainer from before handovers does not change by itself.** `doctor` shows it as a build that
  does not say which it is. It exits when no message waits and none is being confirmed, and the next
  ordinary bellhop command that finds work starts the installed build. To retire it sooner, whoever
  runs the machine can stop the pid `doctor` names. A push cut off by that ends as `sent` with
  the detail `outcome unknown`: the receiver may or may not have the text. Waiting messages stay
  `pending`.
- **A drainer keeps running when it cannot change.** That is so when the new build does not start or
  answer (it is asked again each minute, and `doctor` fails the `drainer` check with the reason),
  when the path the drainer follows is gone, and when a checkout's drainer finds no installed
  bellhop on its `PATH`.
- **A new build that answers but then fails to start leaves no drainer.** An example is one that
  cannot open the store. Nothing restarts it by itself: messages stay `pending`, and each ordinary
  bellhop command that finds work starts it once more. `drain.log` has the reason.
- **A drainer that is stopped or replaced forgets what it saw.** After a change of build the new
  one looks at every session once before it may exit, so it goes on watching `sent` messages to a
  session that is still working. Lost are: `sent` messages older than 10 minutes to a session that has
  just stopped working, which stay `sent` until `bellhop status <id>` checks the transcript;
  a session that ended just before the change, whose waiting messages fail as `expired` after 24
  hours; and the rest of a group of texts for Claude that a busy answer cut short, which waits for
  the next time Claude is idle. A drainer started afresh also stops watching `sent` messages older
  than 10 minutes to a session that is still working.

- **The drainer keeps the environment and the sandbox of whichever session first needed it, until
  it exits.** A change of build keeps them too. Ordinary bellhop commands that find work can start it, including `send`, `status`
  and `doctor`. Listings with `--read-only` never start it. The drainer then delivers and confirms
  for every harness with that session's `PATH`, variables and sandbox. It finds `tmux` on its own
  `PATH`, else at
  `/opt/homebrew/bin/tmux`, `/usr/local/bin/tmux` or `/usr/bin/tmux`; it never runs a program named
  by the store or by a file in the state or runtime directory, and it finishes a start only on
  the tmux server `config.toml` names. A drainer that cannot run
  hooklinesinker shows as a failed `drainer` check in `bellhop doctor`, with its pid, while it
  retries; after 10 consecutive failures (about 74 s of backoff, up to about two minutes when
  hooklinesinker hangs) it records why in the trace and `bellhop doctor` (failing only while
  messages wait), releases its lock, and exits so the next ordinary bellhop command starts a fresh
  one in that command's environment. After such a gap, a message sent more than ten minutes earlier
  to a session still working can stay `sent`, and one that waited for a session which ended during
  the gap fails as `expired` after 24 hours instead of `session gone` at once. The same holds
  after a drainer was refused or killed. A drainer
  whose sandbox refuses a route or `tmux` finishes its current pass (delivering through any
  allowed routes, keeping refused messages `pending` and refused starts `starting`), records the
  refusal in the trace and `bellhop doctor`, releases its lock, and exits instead of handing over,
  so the next ordinary bellhop command from an allowed session starts a drainer that can deliver.
  When it starts, it also checks that it can connect to a unix socket in the runtime directory, and
  leaves after one pass if that is refused; this holds even where only unix sockets are denied and
  Antigravity (reached over TCP) could still be delivered to, leaving waiting messages `pending`
  until a `bellhop` command outside such a sandbox starts another drainer. Conversely, a sandbox
  that allows unix sockets but refuses Antigravity's `daemon` directory lets a drainer become
  `ready`, although it is refused at its first push to Antigravity; that message waits for the
  next `bellhop` command outside the sandbox. Similarly, when the
  caller's sandbox refuses the route probe during `send` (or `launch --prompt` to a live agent),
  the message is stored `pending` with its requested urgency and a warning, and waits until a
  `bellhop` command outside the sandbox runs.
  [Running bellhop inside a sandbox](../user/sandboxing.md) covers what that means for grants.

- **A hard link planted beside the store in the moment before SQLite opens it is not caught.**
  bellhop removes a planted `-wal` or `-shm` and creates each as a private file before SQLite opens
  the store, and SQLite refuses a symlinked one; a hard link made in between is written by SQLite.

## Claude Code

- **`/resume` inside a running Claude is not measured.** The binding of an agent may keep the old
  session id; `bellhop bind` from the resumed session fixes it.
- **An `idle` message is not held while a question dialog is open.** hooklinesinker reports `idle`
  while Claude shows a question dialog, so bellhop hands the message over. Claude queues it,
  `settle` can no longer take it back, and it arrives after the dialog is answered or dismissed.
- **After Escape an `idle` message can wait 30 minutes.** Claude fires no `Stop` hook for it, so
  hooklinesinker keeps reporting `working` after an interrupted turn, or `permission` after a
  dismissed permission prompt, until the next turn. The message goes when that turn ends, or at the
  limit. A `now` goes at once.
- **A Claude mid-turn with sub-agents running is not held for.** hooklinesinker reports `working`
  with a sub-agent count both there and when only the background agents run, so bellhop hands the
  message over and Claude queues it.
- **A compaction in the middle of a turn can release waiting messages.** hooklinesinker reports
  `idle` after it; Claude queues what it is handed, as it does for any busy session.
- **A Claude session without the relay has no route unless Claude accepts peer messages.**
  Without the relay and without `"crossSessionInbound": "accept"` in Claude's user settings,
  `send` answers `no_route`, or stores a `hold` with `--or-hold`. A running Claude keeps the relay
  it started with until it is restarted.
- **bellhop reads `accept` only from Claude's user settings file** (`settings.json` in the
  session's Claude config directory). A session given `accept` by `--settings` or a managed policy
  is not reached over `claude-socket`. A session whose effective setting is stricter than that
  file (a policy, a repository's settings) is pushed to; Claude holds or refuses the message, and
  it stays `sent`.
- **`claude-socket` uses only private directories.** The Claude config directory, its `sessions`
  directory and the directory of the messaging socket must belong to you and not be group- or
  world-writable; otherwise the session is unreachable and `sessions --json` names the directory
  in `reason`.
- **Over `claude-socket` a message is confirmed only from the transcript path hooklinesinker
  reports.** The relay can name the transcript itself; without it, a session hooklinesinker lists
  with no transcript path keeps its messages at `sent`.
- **The relay can take up to 10 s to start listening** when it is started through a wrapper that
  does not `exec` Claude.

## Codex

- **Only a Codex whose app server bellhop can find has a route.** That is a session started with
  `bellhop codex` or `bellhop launch`, or a plain `codex` attached to the shared daemon. A plain
  `codex` started with `--no-daemon`, `--profile`, `--oss`, `--search` or a `-c` override other
  than a feature switch runs a private app server (Codex 0.167.1 warns "Running without the shared
  background server") and has no route. `bellhop sessions --json` gives the `reason`.
- **`bellhop codex` gives the app server only the `-c`, `--enable` and `--disable` arguments.**
  Everything else reaches the session through the terminal UI. Measured on Codex 0.167.1: `-c
  sandbox_mode`, `-c model_reasoning_effort` and `-s read-only` took effect in the session.
- **An app server outlives a `bellhop codex` that is killed with SIGKILL.** A normal quit, SIGTERM
  and a closed terminal stop it (SIGTERM and SIGHUP are passed on to Codex, which then quits);
  after SIGKILL the session keeps working and stays reachable until you quit Codex, and then the
  `codex app-server` process is yours to stop. `bellhop doctor --prune` removes the link a dead one
  left.
- **A thread loaded in two app servers is reached on the session's own.** After `bellhop codex
  resume` of a thread the shared daemon still has loaded, the message goes to the server the
  terminal UI is attached to.
- **A Codex thread whose TUI has quit stays loaded in the app server.** A message to it starts a
  turn that nobody is watching.
- **hooklinesinker lists a Codex thread only after its first turn**, so a Codex agent can be
  launched only with a first message (`launch --prompt` or `launch --start-prompt`).
- **Each launched Codex agent keeps a small `bellhop _codex_session` process** (about 27 MB)
  that stops its app server when the TUI exits.

## Pi

- **hooklinesinker before 1.5.3 lists a Pi session only when Pi runs as an executable named
  `pi`.** hooklinesinker 1.5.3 or newer recognizes Pi when it retitles its `node` process.
- **A Pi killed in the middle of a turn can leave its socket** in the runtime dir.
  `bellhop doctor` names it and `bellhop doctor --prune` removes it.

## Antigravity

- **Only an interactive agy is reachable.** `--print`, `stream-json` and `--no-server` sessions
  publish no server file.
- **After `/clear`, an agent stays on the old conversation until the next text is typed in the
  TUI**; then Bellhop follows to the new one by itself. A message sent to the agent in between
  goes into the old conversation, which the TUI no longer shows, and is reported `sent`.
- **An Antigravity permission prompt has not been measured**; no readiness pattern is defined for it.
- **hooklinesinker's Antigravity support is new** (1.7.1) and may change what it reports.

## OpenCode

- **Reachability requires bellhop's opt-in OpenCode v2 plugin.** Export it with
  `bellhop integration export opencode --to "${XDG_CONFIG_HOME:-$HOME/.config}/opencode/plugins"`
  and keep `BELLHOP_RUNTIME_DIR` (if non-default) and `XDG_CONFIG_HOME` aligned between OpenCode
  and bellhop. Without the plugin, live roots are listed as unreachable (`no_route`, exit 4).
- **The plugin loads only after an OpenCode directory location boots.** An OpenCode server that has
  not booted a location has not run `setup(ctx)` and has no socket yet.
- **hooklinesinker lists a new OpenCode root only after its first native prompt.** A dispatcher
  launching a root should retain both `session_id` (`ses_...`) and `process_generation` (`pid` and
  `started_at`) once Hooklinesinker lists it, and address it with `bellhop send --session-only`.
- **No configured or launched OpenCode agents yet.** `bellhop launch` and `config.toml`
  `[agents.<name>]` do not accept `harness = "opencode"`; OpenCode delivery targets existing live
  roots (or sessions bound with `bellhop bind`).
- **Compaction after a lost `deliver` reply (`outcome unknown`) can prevent confirmation.** When a
  `deliver` succeeded with a returned `msg_...` ID, confirmation matches that exact message ID even
  if `after_id` was compacted out; when the reply was lost and `after_id` was also compacted out,
  confirmation fails closed and the message stays `sent`.
- **An OpenCode server killed with `SIGKILL` leaves its socket** in the runtime dir.
  `bellhop doctor` names it and `bellhop doctor --prune` removes it.

## Launching agents

- **The first message and the agent's `env` values are process arguments.** The prompt is
  visible in the process list for the life of the agent; `env` values are kept as tmux's pane
  start command. Keep secrets in the agent's `command` wrapper.
- **`SOPS_SECRETS` and `SOPS_AGE_KEY_FILE` reach every launched agent** (they are on the
  environment allowlist).
- **A tmux server inherits the sandbox of whatever starts it.** bellhop runs its tmux client with
  the umask of the command that called bellhop, so a server it starts gets your umask. If bellhop's
  `new-session` is the first call on a tmux socket and runs inside a sandboxed session, that
  server and every agent on it run inside that sandbox, and an agent `command` wrapper that
  applies its own sandbox may fail to start nested inside it. Start the fleet's tmux server
  yourself, outside any sandbox.
- **bellhop never answers a startup screen.** A trust, login, hook-review or similar screen fails
  the start with the command to attach; answer it once in the agent's home and launch again.
- **Restart a Codex or Pi agent after changing its homes.** bellhop reads an agent's `CODEX_HOME`
  and `PI_CODING_AGENT_DIR` from `config.toml` each time; a running agent keeps writing to its old
  home, so after an edit its messages stop being confirmed until it restarts. (Claude
  transcripts are found through hooklinesinker and the relay, not `CLAUDE_CONFIG_DIR`; the
  `claude-socket` route reads the agent's `CLAUDE_CONFIG_DIR` on every probe.)
- **A failed start is recognised by its `detail`**, which starts with `start failed:`; `send
  --wake` refuses such an agent until `bellhop launch` retries it.
