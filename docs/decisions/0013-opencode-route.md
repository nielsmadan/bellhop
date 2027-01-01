# 0013 — OpenCode through an opt-in v2 plugin socket

**Status:** accepted; adds a fifth harness to [ADR 0002](0002-delivery-routes.md)

**Recorded:** 2026-12-29

## Context

hooklinesinker 1.8.0 lists OpenCode root conversations (`agent: "opencode"`), with the native
OpenCode session ID (`ses_…`) as `session.id`, `transcriptPath: null`, and the OpenCode server
process's `pid` and `startedAt`. On OpenCode 2.2.5, multiple concurrent root conversations can
share one server process and PID, and a root appears in hooklinesinker only after its first native
prompt. OpenCode sets `OPENCODE_SESSION_ID` in tool shell subprocesses.

OpenCode 2.2.5's HTTP API requires Basic authentication (`OPENCODE_PASSWORD` or service state
files), which would require credential handling and service discovery. OpenCode 2.2.5 also
supports a documented, credential-free v2 plugin interface (`$XDG_CONFIG_HOME/opencode/plugins/*.ts`,
exporting `default { id, setup(ctx) }`) that runs inside the server process with direct in-process
access to `ctx.session.{get,prompt,context}` across every booted location.

## Decision

bellhop reaches an `opencode` root conversation through an opt-in packaged v2 plugin
(`_integrations/opencode/bellhop.ts`, exported with
`bellhop integration export opencode --to <plugins dir>`) over the route `opencode-plugin`:

1. **Private per-process socket, multi-root protocol.** The plugin keeps a process-wide singleton
   registry of every booted `ctx.location.directory` and listens on
   `<runtime_dir>/opencode-<pid>.sock` (mode 0600 inside bellhop's 0700 runtime directory). The
   listener is `unref()`ed and installs no signal handlers (`SIGTERM`, `SIGINT`, `SIGHUP`), leaving
   the host's signal behavior unchanged. The plugin's `setup` returns a cleanup function; cleanup
   runs for the last location and on synchronous process `exit`, unlinking only its own inode.
2. **Per-root probing and peer-PID verification.** bellhop verifies the socket owner and parent
   directory (`owned_socket`), checks the connected kernel peer PID (`LOCAL_PEERPID` /
   `SO_PEERCRED`) equals `session.pid` before writing any bytes, and caches `probe <session-id>`
   results strictly by `(path, session_id)` — never by socket path alone. Both bellhop and the
   plugin reject child sessions (`parentID` set), archived sessions, unknown sessions, and sessions
   whose directory is not booted in that process.
3. **Session-only delivery (`queue` and `steer`).** `idle` sends `delivery: "queue"` and `now`
   sends `delivery: "steer"` via `ctx.session.prompt({ sessionID, text, delivery })`. The route
   sets `can_interrupt = True` and `queues_until_idle = True`. Measured on OpenCode 2.2.5: queued
   and steered prompts stay in `session_inbox` while a turn or permission prompt is active without
   approving or dismissing open permission requests.
4. **Native committed-message confirmation.** Before claiming a push, bellhop captures a pre-push
   checkpoint (`checkpoint <session-id>` -> committed `user` message count and last `msg_…` ID) and
   pins the live hooklinesinker `process_generation` (`pid` and `started_at`) in the existing
   schema-3 private receipt table (`antigravity_receipts`, guarded by the same claim-fence trigger,
   with `messages.transcript_offset` and `messages.transcript` left `NULL`). When `deliver` returns
   OpenCode's native message ID (`msg_…`), bellhop records it on the pinned receipt. Confirmation
   (`confirm <session-id>`) requires live hooklinesinker identity and generation match plus a
   committed `type: "user"` entry in `ctx.session.context({ sessionID })` strictly after the
   pre-push checkpoint matching the exact rendered envelope (and the returned native ID when
   available). Prompts still sitting in `session_inbox` do not appear in `context` and stay `sent`
   until absorbed.
5. **Identity for `whoami` and dispatchers.** `OPENCODE_SESSION_ID` disambiguates `bellhop whoami`
   when multiple roots share one server PID. A dispatcher addressing an existing OpenCode root
   retains the native `session_id` (`ses_…`), waits until hooklinesinker lists the root after its
   first native prompt, and checks `target.process_generation` (`pid` and `started_at`).

Configured/launched `opencode` agents (`config.toml` and `bellhop launch`) are out of scope for
this ADR; `opencode` stays outside `AgentHarness`.

## Consequences

- Zero credentials, passwords, `service.json` reads, HTTP clients, or launcher wrappers are needed.
- The user opts in explicitly by exporting the plugin to `$XDG_CONFIG_HOME/opencode/plugins` and
  sharing bellhop's runtime directory (`$BELLHOP_RUNTIME_DIR`, `config.toml` `runtime_dir`, or
  `/tmp/bellhop-<uid>`).
- OpenCode 2.2.5 loads plugins only after a directory location boots in the server process; a root
  is listed by hooklinesinker only after its first native prompt.
- If a root is deleted or archived while another root keeps the shared server process alive,
  `OpenCodeRoute.replaced` recognizes the terminal plugin error and the drainer fails pending
  messages for that root without disturbing sibling roots.
- If compaction drops the pre-push checkpoint ID from `ctx.session.context`, confirmation still
  succeeds when the unique returned native message ID (`msg_…`) and exact envelope match; on an
  `unknown` delivery outcome without a native ID, missing the checkpoint fails closed (stays
  `sent`).
