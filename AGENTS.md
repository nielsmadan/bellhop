# AGENTS.md

This file is the canonical coding-agent guidance for bellhop.

## Project

bellhop is a Python 3.13 CLI that delivers a short text into a running Claude Code, Codex, Pi,
Antigravity or OpenCode session through that harness's own in-process route. hooklinesinker (hls) is its only source of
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
`.cache/typescript` for the Pi and OpenCode TypeScript type-checks; it needs npm and the network until that cache
is filled, and the type-check tests skip only where node is missing.
`just package-check` builds the wheel (uv cache in `.cache/uv`) and checks it carries the Pi
extension, OpenCode plugin and Claude's MCP config. Release tooling (`just release`, `check-dist`, formula checks) is
in [docs/release.md](docs/release.md).

## Architecture

- `codes`, `errors`, `text` (layer 0), `jsonout`: error/exit codes (`BellhopError` carries
  `candidates`, `stored` and extra JSON `fields`), shared error-text helpers (`first_line`,
  `reason`), and versioned JSON envelopes.
- `models`: shared types (`Session`, `Message`, `Binding`, `PushResult`, `Harness`, `AgentHarness`)
  and `BELLHOP_FAKE_ROUTES` (test seam; `wiring.fake_routes` honours it only when the state dir is
  not `~/.local/state/bellhop`, and `doctor` reports it ignored otherwise).
- `paths`, `config`, `runtime`: XDG locations (relative XDG values are refused; `default_state`
  checks both `$HOME` and the account's home), `config.toml` agents, and the 0700 runtime dir.
- `hls`, `codex_names`: runs `hooklinesinker sessions --json` (protocol 1), never reads hls state
  files; an unreachable hls is `HlsUnavailable` (exit 5), never an empty list. `codex_names` fills
  missing Codex titles from `session_index.jsonl`.
- `store`: SQLite message/binding store (WAL, `BEGIN IMMEDIATE`, numbered migrations; schema 3
  records the transcript file for each offset). Only SQL runs inside a write transaction. Removes
  planted `-wal`/`-shm` links before opening.
- `files` (layer 0): `open_private`, `read_private`, `write_private` (exclusive temp file +
  `os.replace`) and `drop_planted` for state/log/lock files. Together with the drainer's tmux
  restriction (`tmux.configured_server`, `PATH` or `tmux.SYSTEM_TMUX`), these are bellhop's
  sandboxing guarantees ([docs/user/sandboxing.md](docs/user/sandboxing.md)).
- `trace`: append-only `trace.jsonl` (4 MiB rotation, `BELLHOP_TRACE=off` disables; emits never
  raise), read by `bellhop log`. `wiring.TracedRoute`/`TracedReader` trace state changes, pushes
  and confirmations; `cli/command` traces commands (not `log`); `sessions` uses `Wiring.untraced`.
- `identity`, `targets`: calling session (`whoami`) and target resolution; bindings follow their
  process.
- `envelope`, `routes`, `transcripts`, `delivery`: message framing, `Route` and `TranscriptReader`
  protocols, and delivery (claim, push outside any transaction, record outcome, confirm from the
  receiver's transcript). Every route implements `obstacle(session)` and `replaced` (when a process
  now serves another session, the drainer fails its messages). Unusable runtime dirs raise
  `BellhopError` (`send --or-hold` warns and holds; `hold` never probes). Per-harness route,
  endpoint-socket wire 2, and transcript specs live in [docs/reference/routes.md](docs/reference/routes.md)
  and ADRs [0004](docs/decisions/0004-codex-now.md) (Codex `now`),
  [0007](docs/decisions/0007-codex-session-servers.md) (Codex session servers),
  [0008](docs/decisions/0008-claude-socket.md) (Claude socket fallback),
  [0009](docs/decisions/0009-antigravity-route.md) (Antigravity language server),
  [0010](docs/decisions/0010-holding-idle-texts.md) (holding `idle` texts) and
  [0013](docs/decisions/0013-opencode-route.md) (OpenCode v2 plugin).
- `wiring`: turns env and config into route/reader setups (`wire(env, config) -> Wiring`) for
  `cli/context` and `drain`. `homes_env` resolves Codex/Claude homes from a configured agent's
  `env`, else from the session's transcript path (`session_homes`).
- `allowlist`, `launch`, `readiness`, `tmux`, `codex_session`: agent launching (`bellhop launch`,
  `send --wake`, [ADR 0006](docs/decisions/0006-launching-agents.md)). `launch` builds argv and an
  allowlisted env (`/usr/bin/env -i`, never a shell) under a `flock`, and provides `start_checker`
  for the drainer. `tmux` talks only to the configured server and never reuses a session name.
  `codex_session` (`_codex_session`) and `cli/codex` (`bellhop codex`) run a per-session Codex app
  server and TUI, forwarding SIGTERM/SIGHUP (`cli/__init__` passes `codex` args before parsing;
  [ADR 0007](docs/decisions/0007-codex-session-servers.md)). `readiness` mirrors `testing/screens`
  and is pinned by a parity test. `store.begin_start`/`finish_start`/`fail_start` update the
  binding and initial `launch` message together.
- `attempts`, `wake`, `cli/starting` and `cli/codex_start`: starts that another program makes
  (`bellhop start`, `bellhop codex-start`, [ADR 0014](docs/decisions/0014-external-starts.md)) and
  per-agent `wake_command` overrides. `store.start_attempts` and `store.wake_requests` are created
  on first use without a schema change; a wake for an attempt is parked under the target
  `<agent>/<attempt>` until `complete_attempt` readdresses it to the completed session.
  `wake.run_wake` / `run_wake_until` invokes `wake_command` (no shell, `allowlist.passed(env)`,
  bounded JSON stdin/stdout, never printing `wake_command[1:]`) on a drainer thread outside locks
  and transactions, with no built-in fallback. `codex_start` validates the announced Codex attempt,
  unused reserved socket, route-override-free config and public bootstrap file (8,000-byte cap,
  marker first), then delegates to `codex_session.run_strict` (starter env only, server readiness
  check, deadline monitor, owned-only cleanup, no fallback or `--json`). `just probe-starts` runs
  the real CLI and
  drainer against fakes; `just probe-starts --bellhop /absolute/path/to/bellhop` does so with an installed
  build and refuses a checkout or an editable install. The probe signals only processes it started.
- `_integrations/pi/bellhop.ts` and `_integrations/opencode/bellhop.ts`: Pi extension and OpenCode
  v2 plugin shipped in the wheel (`bellhop integration show/export pi|opencode`). Both mirror
  `runtime.runtime_dir` (pinned by parity tests); OpenCode's plugin runs multi-root over
  `opencode-<pid>.sock` without signal handlers (`routes/opencode.py`, `transcripts/opencode.py`).
- `relay`: Claude stdio MCP server (`bellhop _relay`, no tools; [ADR 0005](docs/decisions/0005-claude-relay.md),
  [docs/reference/routes.md](docs/reference/routes.md)). Holds `claude-<pid>.lock`, reads
  `$CLAUDE_CONFIG_DIR/sessions/<pid>.json` per request, refuses mismatched sessions, and cleans up
  only its own socket. `_integrations/claude/bellhop-mcp.json` is exported by `integration export claude`.
- `drain`, `build`: user-wide background drainer (`bellhop _drain`, one `flock`, spawned with
  `python -I` from `/` without session-identity vars, logs to `drain.log` rotated at 1 MiB, writes
  `drain.status.json` for `doctor`). One failing target never stops others; stalled starts fail at
  90 s (`store.abandon_starts`). `follow_bindings` updates bindings in one write transaction.
  Between passes `give_way` execs into a newly installed build while keeping the lock (`--lock`);
  later builds must keep answering `_drain --build` and accepting `--from`, `--lock` and `--expect`.
  No command makes a drainer leave ([ADR 0011](docs/decisions/0011-drainer-handover.md)).
- `cli`: lazy `context` (reading starts nothing), per-family command modules wired in `dispatch`,
  and `command` for parsing/errors. `cli/__init__.py` holds only `main` with lazy imports so
  `_relay`, `_drain` and `_codex_session` start fast. `dispatch` runs `ctx.kick()` before commands
  when `store.DELIVERABLE` has work, except `doctor`, `settle`, and `--read-only` `agents`/`sessions`
  (a failed start warns); `send`, `bind` and `launch` kick after adding work (`again=True` on
  starts), and `settle` kicks only after `settle_pending` so it cannot push a text being settled.
  `store.settle_pending` leaves `launch` messages `pending` and reuses state `read` without new
  schema columns so older drainers sharing the store stay compatible. Read-only listings suppress
  traces, refresh bindings in memory from a private snapshot, and never create the runtime dir.
  Untrusted text passes through `escape_controls`.
- `testing`: live-smoke isolation helper (`SmokeRun` under `.cache/smoke/<run>/` on `tmux -L
  bellhop-smoke`); exports `drainer_running`, a lock probe that imports nothing from the core.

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

Release only when asked to, or when releasing is your role. Never publish, push, or install a global command unless the user explicitly asks.
