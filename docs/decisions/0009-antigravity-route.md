# 0009 — Antigravity through the TUI's own language server

**Status:** accepted; adds a fourth harness to [ADR 0002](0002-delivery-routes.md)

**Recorded:** 2026-12-19

## Context

hooklinesinker 1.7.1 lists Antigravity CLI (`agy`) sessions again, with the conversation id as
the session id and the pid of the `agy` process. agy 1.6.1 has no inbox, extension point or MCP
route into a running conversation. Each interactive `agy` runs a language server on 127.0.0.1 and,
while it runs, publishes `~/.gemini/antigravity-cli/daemon/cli_<port>.json` with its `pid`,
`httpPort` and `csrfToken`; the file is removed when the TUI exits. The server answers ConnectRPC
JSON calls. `SendUserCascadeMessage` takes a `deliveryStrategy`: `WHEN_IDLE` holds the message until
the running task ends, `NEXT_INVOCATION` adds it to the running turn. Both were measured against a
live TUI and the message showed in it.

The shared `cli-server.json` in the same directory belongs to another server: a send to it never
reaches the TUI. Print, `stream-json` and `--no-server` sessions publish no
file. agy sets `ANTIGRAVITY_CONVERSATION_ID` in the processes it starts.

## Decision

bellhop reaches an `antigravity` session through the route `antigravity-language-server`:

1. Find the daemon directory: `daemon` next to the `brain` directory in the transcript path hls
   reports (`…/antigravity-cli/brain/<id>/.system_generated/logs/…`), else
   `$HOME/.gemini/antigravity-cli/daemon`.
2. Read every `cli_*.json` there that is a regular file of the user's with one link, and take the
   one whose `pid` is the pid hls reports. `cli-server.json` never matches the pattern.
3. Call `GetConversation` for the session id. The session is reachable only when that server
   knows the conversation. The lookup is remembered for one second, so a listing, its obstacle
   and a push share one probe.
4. Push with `SendUserCascadeMessage`, non-blocking: `idle` sends `WHEN_IDLE` and the route
   queues until idle, so bellhop never asks whether the session is busy; `now` sends
   `NEXT_INVOCATION`.

A push that could not be written waits (`busy`); an HTTP 4xx answer fails the message
(`rejected`); a 5xx answer waits; a timeout or a connection lost after the write leaves it `sent`
(`unknown`), because the server may have taken it.

In 0.5.0 a successful push stayed `sent`. Bellhop can now mark a session-targeted message
`confirmed` when the original process generation matches and its root transcript records the
exact envelope as explicit user input after the pre-push checkpoint. This does not establish
foreground selection or task completion. See [Receipts](../user/sending.md#receipts).

An `antigravity` agent cannot be configured or launched *(amended by [ADR 0012](0012-antigravity-agents.md): `antigravity` agents can now be configured, launched, woken, and bound)*; `whoami` names the session from
`ANTIGRAVITY_CONVERSATION_ID`.

## Consequences

- Only an interactive agy TUI is reachable. The `reason` in `sessions --json` says which file is
  missing.
- `replaced` is always false: a TUI that switches to another conversation in-process keeps its
  pid and server. For a session target, a push for the old conversation goes to a conversation the
  TUI no longer shows; for a bound agent *(amended by [ADR 0012](0012-antigravity-agents.md))*,
  after `/clear` the agent stays on the old conversation until the next text is typed in the TUI,
  then Bellhop follows to the new one by itself (a message sent in between goes into the old
  conversation and is reported `sent`).
- The CSRF token is read from the file on every lookup and never printed; it is the only thing
  that keeps another local user's process out, and a process running as the same user can read
  it too.
- hls's Antigravity support is new and may change the transcript path or the pid it reports.

### Store compatibility checks

The native cursor stays out of the schema-3 `messages` row. A private same-database table
holds the pin and checkpoint. A trigger deletes that row on every claim, including a 0.5.0
claim. Only a receipt-aware winner may reinstall it in the claim transaction, and only on a
first attempt or a retry with a matching pin. An old writer is not prevented from delivering.

`tests/test_store.py` always exercises the released claim SQL against a previously pinned row,
including a busy retry and crash recovery. The independent historical integration suite runs
unmodified 0.4.0 and 0.5.0 listings, a 0.5.0 drainer and rollback send/launch, and opens an
actual schema-4 store. Run it from a full checkout:

```sh
uv run --locked pytest -q -rs tests/test_store_compat.py
```

A shallow checkout without the three historical git objects skips **only** that integration
suite; it does not fetch them. Its green checks therefore do not prove historical executables
interoperate. For release review, require the integration cases to pass, not skip.
