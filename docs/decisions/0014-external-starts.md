# 0014 — Starts that another program makes and reports

**Status:** accepted; adds to [ADR 0006](0006-launching-agents.md)

**Recorded:** 2026-12-31

## Context

A program that opens an agent's terminal itself could only have the new session run `bellhop bind`.
Until then `whoami` named no agent, a `send --wake` in between opened a second session, and a late
report from an earlier start could not be told from a current one.

## Decision

1. **The starter opens, bellhop binds.** `bellhop start announce|status|complete|fail` reports one
   attempt with a unique ID and a deadline. The starter owns the terminal, its policy and who may
   start; bellhop owns the name, the evidence and whether a route answers. No command takes a pane or
   a socket, and none replaces another start or a reachable session.
2. **An attempt is not a `starting` binding.** It has its own table. A drainer fails a `starting`
   binding that has no tmux pane, and such a row would replace the earlier binding. An attempt changes
   the binding once, when it completes.
3. **Identification is separate from readiness.** `whoami` names the agent as soon as the evidence
   fits. Delivery needs `complete`: the exact session, listed, with a route that answers. The
   transaction that writes the binding gives up if the attempt or the earlier binding changed since.
4. **A marker is evidence for one attempt.** Harnesses that choose their own session ID get a random
   marker for their first text. It counts only where this attempt can have put it: on the app server
   reserved for the attempt (Codex), or in the first text of a session started after the announcement
   in the agent's folder (Antigravity). It never binds by itself; the starter names the session too.
5. **A wake belongs to its attempt.** The message is stored for the target `<agent>/<attempt>`, a name
   no binding can have, so no build of bellhop can deliver it. Completing readdresses it, in the
   same transaction as the binding, to the exact session that completed, so it does not follow the
   name to a session bound later. `start_handoffs` keeps the agent's name for the public `target` and
   for repeats of the message's key. Otherwise it ends as `failed`. When the drainer gets to that decides
   only how soon the failure shows, not where the message goes.
   While an attempt is open, every `--wake` message waits for it, also when the agent's earlier session
   is still listed.
6. **Expiry is computed from the stored deadline**, so nothing has to run at that moment. `complete`
   and `fail` compare it again after they hold the store's write lock, so an attempt that anybody has
   seen fail cannot become `live`.

## Older builds on the same store

The schema version stays 3. A higher one would make every older build refuse the whole store,
including a drainer that has not changed to the new build yet, for a feature it need not know.

The tables an older build reads are unchanged, but an older `launch` does not know attempts and would
open a second session. A trigger on `bindings` prevents that. It is created with the first
announcement, and acts only on a new `starting` row for an agent with an open attempt. Where an older
`launch` or `send --wake` would open a session, it writes that row before it asks tmux for anything,
so it stops with `internal_error`, and nothing is stored or opened. While the agent still has a `live`
binding, an older build opens nothing and treats the message as one for that agent, not for the
attempt. Older drainers write no such row for these agents. `tests/test_store_compat.py` runs 0.4.0,
0.5.0 and 0.7.0 against this, also with a drainer that is open while an attempt expires and is
replaced.

An older `bind` is not stopped. It names a session that somebody chose, and `complete` then refuses.

## Consequences

- An attempt with a distant deadline blocks `launch` and `bind` until it ends; whoever finds it in the
  way can `fail` it by the ID that the refusal names.
- `doctor --prune` removes attempts whose deadline is more than 30 days past, except `live`
  attempts whose `(agent, session_id, app_server_socket)` still matches the current binding so
  strict socket pinning retains its provenance.
- `bellhop codex-start AGENT --attempt ID --prompt-file PATH` starts the dedicated app server and
  configured Codex terminal on the attempt's reserved socket without fallback, using the starter's
  environment only and monitoring the attempt until `live` so a missing, wrong or unreachable thread
  never leaves a disconnected terminal running. Because interactive Codex accepts an initial prompt
  only as a positional argument, `--prompt-file` carries only a short public bootstrap phrase
  beginning with the marker (at most 8,000 UTF-8 bytes), passed via `--remote unix://… -- <text>`.
  `start complete` checks reachability strictly against the attempt's reserved socket.

## Configured `wake_command`

Agents may opt in with a per-agent `wake_command` argv in `config.toml` (no shell). Without it,
`send --wake` and `bellhop launch` keep their built-in behavior. With it:

- `bellhop launch <agent>` refuses with `wake_command_configured` and names only `wake_command[0]`,
  never its arguments, so an opted-in agent never runs through a second launch path or recurses.
- `send --wake` stores the message once and records a row in a lazy `wake_requests` table (schema
  version stays 3) with a partial unique index limiting each agent to one active request.
- The drainer invokes `wake_command` on a background thread with `allowlist.passed(env)`, outside
  SQLite write transactions and `agent_lock`, with a 30-second deadline and a single JSON line on
  stdin containing no queued message text. It never falls back to the built-in launcher.
- `started` parks waiting `--wake` messages on `<agent>/<attempt_id>` even before `start announce`
  runs and enforces the earlier of `started.deadline` and the attempt deadline (including atomically
  inside `complete_attempt`, without cancelling a valid external attempt for other callers);
  `already_running` verifies the exact listed reachable session without binding and readdresses
  via `start_handoffs` (persisting `session_id` if a sandboxed drainer's probe is refused);
  `deferred` persists UTC `retry_at` rounded up across drainer restarts; `failed`, timeout,
  nonzero exit (without copying raw wrapper stderr), malformed or non-UTF-8-encodable replies, and
  removed config fail visibly (parking onto an open attempt if one was announced while the wrapper
  ran).
- `doctor --prune` removes `done` and `failed` wake requests older than 30 days.
