# AGENTS.md

This file is the canonical coding-agent guidance for bellhop.

## Project

bellhop is a Python 3.13 CLI that delivers a short text into a running Claude Code, Codex, Pi or
Antigravity session through that harness's own in-process route. hooklinesinker (hls) is its only source of
live sessions and their state. `README.md` gives the CLI synopsis and `docs/user/` the public
contract (`docs/user/json.md` for every `--json` object); the accepted foundations are in
[ADR 0001](docs/decisions/0001-foundations.md). `skills/bellhop/SKILL.md` is the agent-facing
skill, shipped in the wheel. [docs/overview.md](docs/overview.md) maps every doc.

## Commands

Use `just` for repository tasks:

```sh
just check
just coverage
just build
just test
```

`just check` runs Ruff lint and formatting checks, Pylint cycle detection, strict mypy over `src`,
`tests` and `scripts`, and the test suite, including the layering contract in `tests/test_layering.py`. That
test machine-enforces the module dependency contract: layer order, per-module import allowances,
absolute internal imports, and a stdlib-only runtime. `just coverage` is the 80% branch-coverage
gate. `just check-static` is the lint, cycle and type pass without the suite. `just smoke` runs the
live tests (`-m smoke`), which are deselected everywhere else; it resolves `hooklinesinker` from
`BELLHOP_HOOKLINESINKER`, `$XDG_DATA_HOME/hooklinesinker/bin/hooklinesinker`, or `PATH`, and
`sops-exec` from `BELLHOP_SOPS_EXEC` or `PATH` (required for Claude and Pi in isolated homes; Codex
runs without it). `just setup` installs project
dependencies and repository hooks; it does not install `bellhop` globally. The pre-push hook runs
`just check-static` and `just coverage` through `curtains run`, so pushing needs `curtains` on
`PATH` and lets `just release` skip checks the push already passed. `just typescript`
(run by `test`, `check` and `coverage`) installs TypeScript, Pi's types and `@types/node` into
`.cache/typescript` for the Pi extension type-check; it needs npm and the network until that cache
is filled, and the type-check test skips only where node is missing.
`just package-check` builds the wheel (uv cache in `.cache/uv`) and checks it carries the Pi
extension and Claude's MCP config. Release tooling (`just release`, `check-dist`, `render-formula`,
`check-formula`, the standard-library `scripts/release.py` tested by `tests/test_release.py`) is in
[docs/release.md](docs/release.md).

## Architecture

- `codes`, `errors`: error codes and their exit codes; `BellhopError` carries both, plus the
  `candidates`, the `stored` message and any extra JSON `fields` its error envelope prints.
- `text` (layer 0): `first_line` (an error body's first line, cut at 200 characters) and `reason`
  (an `OSError`'s `strerror`), shared by `hls`, `codex_rpc` and `antigravity_rpc`.
- `models`: the shared types (`Session`, `Message`, `Binding`, `PushResult` and their literals;
  `Harness` covers every harness hls lists, `AgentHarness` the ones bellhop can configure and start)
  and `BELLHOP_FAKE_ROUTES`, which swaps every route for the JSON-configured fake route and every
  transcript reader for the plain-file reader. It is a test seam: `wiring.fake_routes` honours it
  only when the state dir is not the default `~/.local/state/bellhop`, and `doctor` reports it
  ignored otherwise.
- `paths`: XDG locations; a relative XDG value is refused. `default_state` compares resolved
  paths against both `$HOME` and the account's home.
- `jsonout`: the versioned JSON envelopes.
- `hls`: runs `hooklinesinker sessions --json` and maps protocol 1 records to `Session`. It never
  reads hls state files. An hls that cannot answer is `HlsUnavailable` (exit 5), never an empty
  list. `codex_names` titles a Codex session hls lists untitled from `session_index.jsonl`.
- `config`, `runtime`: `config.toml` (agents) and the 0700 runtime directory for endpoint sockets.
- `store`: the SQLite message and binding store (WAL, `BEGIN IMMEDIATE` writes, numbered
  migrations; schema 3 records the transcript file a message's offset was taken in). Only SQL runs
  inside a write transaction. It removes a planted `-wal` or `-shm` link before SQLite opens the
  store.
- `files` (layer 0): `open_private` (no symlink, no blocking, then refused unless a regular file of
  the user's with one link), `read_private`, `write_private` (a fresh exclusive temporary file,
  then `os.replace`) and `drop_planted`. bellhop writes `bellhop.sqlite`, `drain.lock`,
  `drain.log`, `drain.status.json`, `trace.jsonl` and `codex-<agent>.log` through them; the launch
  and relay locks are only locked. The drainer contacts only the tmux server `config.toml` names
  (`tmux.configured_server`) and runs tmux from its own `PATH` or `tmux.SYSTEM_TMUX`. These are
  its guarantees to a sandboxed agent ([docs/user/sandboxing.md](docs/user/sandboxing.md)).
- `trace`: the append-only `trace.jsonl` in the state dir (`tracer(env, source)` gives an `Emit`;
  4 MiB, then one `.1` file; `BELLHOP_TRACE=off` gives `quiet`). An emit never raises. `bellhop log`
  reads it. `wiring.TracedRoute` and `TracedReader` record every probe whose answer changed, every
  push and every transcript confirmation for the CLI and the drainer; `cli/command` records each
  command (not `log`), `sessions` one summary through the untraced finder (`Wiring.untraced`), and
  the drainer, the relay and `bellhop codex` their own starts, stops and errors.
  [ADR 0007](docs/decisions/0007-codex-session-servers.md).
- `identity`, `targets`: the calling session (`whoami`) and target resolution; bindings follow
  their process.
- `envelope`, `routes`, `transcripts`, `delivery`: the text a session receives, the `Route` and
  `TranscriptReader` protocols (with a fake route for tests), and the delivery rules: claim, push
  outside any transaction, record the outcome, confirm from the receiver's transcript.
  `routes/unix` is the endpoint-socket client (wire 2, in `docs/reference/routes.md`); `routes/endpoint`
  (`EndpointRoute`) reaches an inside piece at `<runtime_dir>/<harness>-<pid>.sock` for every
  harness in `routes.ENDPOINTS` (Claude's relay, Pi's extension), sharing one pong per socket per
  second (`Pongs`) between `reachable`, `replaced` and the reader's transcript lookup.
  `routes/claude` holds what both Claude routes share (`frame`, `send_frame`, the registry reader
  `registered`, `session_of`, `own_socket`), `ClaudeSocketRoute` (`claude-socket`) and
  `ClaudeRoute`, which `route_finder` gives every Claude session: the relay when it answers, else
  the socket route, chosen once per route object when it is first asked and never by the finder
  (its `name` and its `push` share that choice), with `replaced` and `obstacle` drawing on
  both. The socket route serves only a session whose Claude user settings say
  `"crossSessionInbound": "accept"`, through private directories and `codex_rpc.owned_socket`
  ([ADR 0008](docs/decisions/0008-claude-socket.md)). `Route.replaced` is true when
  the session's process now serves another session; the drainer then fails that session's
  messages. A Claude or Pi `idle` message is pushed only between turns or past
  `delivery.HOLD_LIMITS`, though both routes can queue
  ([ADR 0010](docs/decisions/0010-holding-idle-texts.md)). A route may raise `BellhopError` for an unusable runtime dir: `send` lets it fail the
  command unless `--or-hold` (a warning and a hold; a `hold` never probes), `sessions` reports it
  as a warning, the drainer per target.
  `transcripts/pi` reads Pi session files incrementally and counts the envelope prefix only at the
  start of an entry the session received as input. `routes/codex` talks JSON-RPC over a
  WebSocket on the app server's unix socket (`codex_rpc`, layer 1): the binding's
  `app_server_socket` (recorded by `bind` from the binding session's `CODEX_HOME`, or by `launch`
  for the agent's own server), else `$CODEX_HOME/app-server-control/app-server-control.sock` (the
  shared daemon; `CODEX_HOME` from a configured agent's `env`, else from the session's transcript path, via `wiring.homes_env`), followed only to a
  socket the user owns in a private directory. It also asks every `codex-*.sock` in the runtime
  directory that links into `codex-daemon-<uid>` (the servers `bellhop codex` and `launch` start),
  listed only when a route is used; the server that has the thread loaded is the session's
  (`CodexRoute.home`: a launched agent's own first, then the runtime directory's, then the daemon). Every route has
  `obstacle(session)`, the reason a session is unreachable, shown as `reason` in `sessions --json`
  and at the end of a `no_route` error. `now` steers a running turn (`turn/steer`, ADR
  0004); a thread waiting on an approval or a question is busy for every push. `transcripts/codex` finds the rollout by `rollout-*-<thread-id>.jsonl` under
  `$CODEX_HOME/sessions`, only in the thread's UUIDv7 creation day and the days either side. A Codex binding is keyed by its
  thread: it fails while hls does not list the thread (or the app-server pid hls reports is gone)
  and comes back to `live` when hls lists the thread again.
  `routes/antigravity` (`antigravity-language-server`) reaches an interactive agy through
  `antigravity_rpc` (layer 1): ConnectRPC JSON over loopback HTTP to the language server whose
  `cli_<port>.json` in the daemon directory names the pid hls reports
  (`wiring.antigravity_daemon_dir`: `daemon` next to `brain` in the transcript path, else
  `$HOME/.gemini/antigravity-cli/daemon`). `Lookups`, shared through `RouteSetup`, remembers each
  server-and-`GetConversation` lookup for a second, so reachability, obstacle and push probe once.
  It queues until idle (`WHEN_IDLE`), interrupts with `NEXT_INVOCATION` and never
  reports `replaced`. `transcripts/antigravity` confirms a message from the session's root
  transcript when the process generation matches and a pushed text follows its checkpoint;
  otherwise it stays `sent` ([ADR 0009](docs/decisions/0009-antigravity-route.md)).
  `doctor` fails for an Antigravity session whose directory cannot be listed or whose server
  does not answer, and counts those that publish no server.
- `wiring`: the one place that turns env and config into the route and reader setups
  (`wire(env, config) -> Wiring`), used by `cli/context` and the drainer. Both finders take the
  session and its live binding (`targets.binding_for`; the agent's binding for an agent target);
  the Codex route keys on it. `homes_env` gives a configured agent's homes from its `env` and any
  other session's from its transcript path (`session_homes`); the Codex home and Claude's config
  directory (`claude_dir`) both come from it.
- `allowlist`: the environment variables a launched agent and the tmux client may inherit.
- `launch`, `readiness`, `tmux`, `codex_session`: starting agents (`bellhop launch`, `send
  --wake`). `launch` builds the child's argv and its allowlisted environment (`/usr/bin/env -i`,
  never a shell), decides per agent under a `flock` whether to start, queue or send, and checks a
  `starting` binding for the drainer (`start_checker`: the pane through `tmux`, startup screens
  through `readiness`, hls listing and the route; a Codex thread through its own app server's
  `thread/read` preview). `tmux` talks only to the configured server and never reuses a session
  name. `codex_session` is `bellhop _codex_session`, which runs a Codex app server and TUI and
  stops the server when the TUI exits; `cli/codex` is the public `bellhop codex`, which does the
  same for a hand-started session (socket `codex-<pid>.sock`; argument split in `for_remote` and
  ADR 0007) and falls back to plain `codex` when it
  cannot (`cli/__init__` hands it the arguments before any parsing). Both pass SIGTERM and SIGHUP
  on to the TUI and wait for it. `readiness` mirrors `testing/screens` and is pinned to it
  by a parity test. `cli/waking` holds the CLI side; `store.begin_start`, `finish_start` and
  `fail_start` change the binding and the first message (route `launch`) together.
- `_integrations/pi/bellhop.ts`: the Pi extension, shipped in the wheel. `bellhop integration
  show pi` prints where it is and where Pi loads extensions; `export pi --to DIR` copies it.
  Its runtime-dir choice mirrors `runtime.runtime_dir` and is pinned by a parity test.
- `relay`: the Claude inside piece, `bellhop _relay`, an MCP stdio server with no tools. It
  names its socket after its parent Claude (an ancestor only when that ancestor's registry entry
  names the session the relay started in), reads its session and transcript from
  `$CLAUDE_CONFIG_DIR/sessions/<pid>.json` on every request, refuses another session's `deliver`,
  and forwards a frame (`priority: "later"` for a boundary, `"next"` for an interrupt;
  `routes.claude.send_frame`) to the messaging socket and child token in its own environment. One relay per Claude holds
  `claude-<pid>.lock` (a second one waits and takes over); it removes only its own socket, on
  stdin EOF, SIGTERM, SIGHUP, SIGINT or when its parent goes. ADR 0005 records the Claude
  internals it relies on. `_integrations/claude/bellhop-mcp.json`
  is the MCP config `integration export claude` writes. `transcripts/claude` counts a received
  peer, channel or plugin entry (a `user` record or a `queued_command` attachment) whose text,
  after Claude's peer wrapper line, starts with the envelope prefix.
- `drain`: the user-wide background drainer (`bellhop _drain`, one `flock`), which pushes waiting
  messages, confirms sent ones and completes starts (`Deps.starts`, `launch.start_checker`; a
  start whose check keeps raising fails at its 90 s deadline; `store.abandon_starts` each tick).
  Its loop takes its clock, hls, routes, readers, process table and start check as arguments, and
  one failing target never stops the others. It keeps `drain.status.json` next to its lock (pid,
  start, the hooklinesinker it resolved, whether its last call worked, its last error), which
  `doctor` reads. Between passes `give_way` replaces the process with a newly installed build
  (`os.execve`, the locked descriptor passed on as `--lock`, so the lock never lapses and the pid,
  environment and sandbox stay); `taking_over` makes the new one do a full pass before it may exit.
  It is spawned with `python -I` from
  `/`, without the caller's session-identity variables, and logs to `drain.log` (rotated at 1 MiB).
  `follow_bindings` updates bindings in one write transaction for the drainer and the CLI.
- `build`: which build this is (`build_of`: the resolved package folder and a digest of its Python
  files, never the version), which `bellhop` a drainer follows (`followed`: the path it was started
  through, passed as `--from`; `PATH` only after a start by a build's own full path, on the default
  store, and never a virtual environment or a checkout), and `Watch`, which looks with `stat` every
  5 s and asks a changed `bellhop` for its build (`bellhop _drain --build`) only after the change has
  stood for one more look. Later builds must keep answering `_drain --build` and accepting `--from`,
  `--lock` and `--expect`. No command makes a drainer leave
  ([ADR 0011](docs/decisions/0011-drainer-handover.md)).
- `cli`: `parsing`, `presentation`, `context` (lazy config, store, sessions, process table,
  bindings; reading them starts nothing) and one module per command family (`messages`,
  `launching`, `info`, `integration`, `doctor`, `log`), wired in `dispatch`; `command` parses and reports
  errors. `cli/__init__.py` holds only `main`, which imports lazily so `_relay`, `_drain` and
  `_codex_session` start without loading the command modules. `dispatch` starts the
  drainer (at most once per command) when the store has deliverable work (`store.DELIVERABLE`,
  which requires a live or starting binding for pending agent messages), except before `doctor`,
  which checks for it itself, `settle`, and `agents` or `sessions` with `--read-only`.
  `send` and `bind` check again after they add work; `settle` checks only after its write, so
  that check cannot push a text being settled. `store.settle_pending` leaves a route `launch`
  message `pending`: its text is already in the agent's argv, and `launch_message` needs it
  pending, in older drainers too. A settled message reuses the state
  `read`, and a settle on a `sending` message is not remembered: older bellhops share the store,
  so it takes no new state or column. A failed drainer start is a warning. Read-only
  listings suppress traces, refresh bindings in memory from a private store snapshot, and never
  create the runtime directory. Text output passes untrusted text through `escape_controls`.
- `testing`: the live-smoke isolation helper (also used by callboard's smoke tests); the package
  exports `drainer_running`, a lock probe that imports nothing from the core. `SmokeRun`
  builds isolated homes under `.cache/smoke/<run>/`, installs an isolated hls consumer and hooks,
  launches Claude, Codex and Pi in prompting mode on `tmux -L bellhop-smoke` with a scrubbed
  environment, waits for readiness, and tears everything down.

Internal modules import concrete seams, never the package root. Keep the runtime standard-library
only (`dependencies = []`).

## Conventions

- Target Python 3.13, Ruff at 100 columns, strict mypy, at least 80% branch coverage.
- New behavior gets observable tests in the matching `tests/test_<module>.py` file. The autouse
  fixture in `tests/conftest.py` isolates XDG dirs, HOME and PATH under `tmp_path`, gives each test
  its own runtime dir (one reaching `/tmp/bellhop-<uid>` fails), and clears the
  harness session-id variables and `BELLHOP_FAKE_ROUTES`; the autouse `drainer_starts` fixture
  replaces the drainer start with a recorder. Shared helpers (`bell`, `make_message`,
  `make_session`, `check_golden`, the session ids and `NOW`) live in `conftest.py`, never in a test
  module.
- Unit tests use fakes (`tests/fakes/hooklinesinker`, the Codex app server in
  `tests/fake_app_server.py`, agy's language server in `tests/fake_antigravity_server.py`, installed
  copies of bellhop in `tests/builds.py`) and never spend inference credits. Live tests
  are marked `smoke` and run only through `just smoke`.
- New code normally needs no comments or docstrings. Use names and small typed functions. No
  `logging` module.
- `--json` prints exactly one object on stdout with `schema_version`. Diagnostics go to stderr with
  a `bellhop: ` prefix.
- Error messages in git style: lowercase, no trailing period, clauses joined with `;`.
- Commits: `feat:` / `fix:` / `chore:`, no scope, no body.

Never run a release, publish, push, or install a global command unless the user explicitly asks.
