# Sending and reading messages

```text
bellhop send [--session-only] <target> [TEXT] [--urgency now|idle|hold] [--from NAME] [--key KEY]
                                             [--confirm SECONDS] [--or-hold] [--wake] [--json]
```

TEXT is read from stdin when it is left out (8,000 characters at most). Put `--` before a TEXT
that starts with `-`: `bellhop send builder -- "-x is ready"`. The text must be UTF-8 and may hold tab
and newline but no other control character (escape sequences, a carriage return on its own, NUL);
anything else is `usage` and names the character. A CRLF line ending is read as a newline.

## Targets

`<target>` resolves, in this order:

1. an agent name: configured in `config.toml` or bound with `bellhop bind` ([Agents](agents.md));
2. an exact session id;
3. a session-id prefix of 4 or more characters that matches one live session;
4. a title that exactly one live session has.

A Codex session's title is its thread name: the one Codex generated, or the one you gave it with
`/rename`.

No match, or more than one, is exit 3 with the candidates listed. `bellhop sessions` and
`bellhop agents` show what can be addressed.

For exact addressing, get the full `session_id` from
`bellhop sessions --read-only --no-probe --json` and use:

```sh
bellhop send --session-only "$session_id" "the check passed" --json
```

Bellhop matches the id in its own live listing. If the id is missing, a new send returns
`target_not_found` (exit 3) without storing the message. `--wake`, `--or-hold` and
`--urgency hold` are usage errors in this mode. If the message waits to be pushed, it stays
addressed to that id, even if a different session takes over its agent name. This controls
target resolution, not the harness's delivery behavior; Claude's messaging frame, for example,
[does not name a session](../decisions/0008-claude-socket.md#not-measured).

## Urgency

| `--urgency` | What happens |
|---|---|
| `idle` (default) | delivered when the receiver's current turn ends; at once when it is idle. Until then it is `pending`, and [`settle`](#settling) can withdraw it |
| `now` | pushed at once, into a running turn too (Codex and OpenCode steer the turn; Claude, Pi and Antigravity take it at their next step); a route that cannot interrupt delivers it as `idle` and the receipt says `degraded from now` |
| `hold` | never pushed; kept until the receiver runs `bellhop inbox` |

Messages of one urgency to one receiver are delivered in the order they were sent. A `now` does
not wait behind an older `idle` or `hold`: it is pushed at once, and waits only behind an older
`now` to the same session; when a `now` has to wait after all, `send` warns `the now message
waits: <why>`. A message that has to wait is
delivered by a background drainer that bellhop starts by itself, that changes to a newly installed
build by itself, and that exits when nothing is
left to deliver.

When Codex reports `systemError`, an ordinary or `now` message can start a fresh turn
even if `sessions` still shows phase `working`. If Codex rejects the start, the message
fails with the returned reason. Use `bellhop status <id>` to check a message that was
waiting. A turn can fail again after receiving the message, for example if the provider
is still down. A `confirmed` receipt means the message reached the transcript. Bellhop
sends it once, even if Codex produces no answer. Check the Codex session for the turn
error and resolve it before sending further work.

A Claude or Pi session that is mid-turn is handed nothing: bellhop keeps the `idle` message until
[hooklinesinker](https://github.com/nielsmadan/hooklinesinker) reports the turn ended. Claude is
then handed everything waiting for it at once, starts a turn on the first and takes the rest after
it; Pi gets one message each time it is idle. A message that has waited 30 minutes (Claude) or 60
minutes (Pi) is handed over whatever the session is doing, and the harness queues it until the turn
ends.

```sh
bellhop send alpha "stop: the migration is running on prod" --urgency now
bellhop send beta "the build is green; ship when ready" --urgency hold --from builder
```

## What the receiver sees

```
[bellhop bh_242e6d6e0aab from builder] the build is green; ship when ready
```

When `hold` messages are waiting for it, a pushed message ends with
`(bellhop: N more waiting; run `bellhop inbox`)`. The receiver reads them with:

```sh
bellhop inbox          # takes them (state read)
bellhop inbox --peek   # shows them and leaves them
```

`bellhop inbox` reads the messages for the session it runs in and for the agent name bound to it;
`--target` reads another target's.

## Receipts

`send` prints the message id and its state; `bellhop status <id>…` shows them later.

| State | Meaning |
|---|---|
| `pending` | stored, not pushed yet |
| `sending` | a push is in flight |
| `sent` | the route took it, or the outcome is unknown (`detail` says which); never pushed again. bellhop keeps checking for `confirmed` while the receiver works and for 10 minutes after; `bellhop status` checks again when asked |
| `confirmed` | it appeared in the receiver's own transcript; for Antigravity, the exact envelope was recorded as explicit user input on the addressed root and matched its pre-push process generation and transcript checkpoint; for OpenCode, the exact envelope appeared as a new committed user message on the addressed root after its pre-push checkpoint and on the same process generation |
| `read` | a `hold` taken by `bellhop inbox`, or a waiting message marked by `bellhop settle` |
| `failed` | not delivered; `detail` says why |

A message is pushed at most once: bellhop never repeats a push whose outcome it does not know.

An Antigravity or OpenCode confirmation is for one logical message, not each retry, the foreground conversation, an answer, or turn completion. For OpenCode, messages queued in `session_inbox` remain `sent` until they appear as a committed user message in `ctx.session.context({ sessionID })`, and prior identical text never confirms a later delivery. If the reported process generation, transcript path, or pre-push checkpoint cannot be verified, the message stays `sent`. For Antigravity, an unavailable checkpoint (including a partial last line or a transcript over 64 MiB), or a suffix larger than 64 MiB, cannot establish confirmation. Bellhop does not resubmit to obtain a receipt.

When sharing a schema-3 store, older Bellhop writers can deliver but cannot establish a native
Antigravity or OpenCode receipt. An older writer taking a retry clears any earlier evidence for that message.
See [sharing or rolling back the store](getting-started.md#4-check).

## Settling

When the receiver already has a text by another way, the sender can say so, and bellhop does
not push it if it is still waiting:

```sh
bellhop settle bh_242e6d6e0aab bh_9c6a3ce596eb
```

Each `pending` message, of any urgency, becomes `read` with detail `settled before delivery`, and
no longer holds back the messages behind it. A repeated `--key` of a settled message pushes
nothing. Messages in any other state are left as they are, which is not an error, so settling twice
is fine. An unknown id gets a warning, as with `status`. There are two exceptions:

- The first message of a start (route `launch`) stays `pending`: its text is already the agent's
  prompt argument.
- A `sending` message goes back to `pending`, and is pushed later, when the route answers `busy`.
  Settle it again if the answer says `sending`.

## Send options

- `--confirm SECONDS` waits for `confirmed`, and warns when it does not come in time. A message that
  is left `pending`, because the session is mid-turn for example, is returned at once.
- `--key KEY` makes a send idempotent: a second send with the same key returns the stored message
  and pushes nothing. When that second send names another target or text, it still returns the
  stored message and warns `key '<KEY>' is already stored for <id> with another target or text`.
  An empty key is `usage`. A replay does not check whether the session is still live. With
  `--session-only`, a row stored to a different session or to an agent counts as another target
  even if its title or name matches. Check `target.kind` and `target.session_id` in the receipt
  before counting a replay as a message to the requested session.
- `--or-hold` stores a `hold` when the receiver is live but has no usable route, instead of
  failing with `no_route` (exit 4). When the caller's own sandbox refuses the route probe (`EPERM`
  or `EACCES`), `send` keeps the requested urgency as `pending` with a warning whether or not
  `--or-hold` is passed, and the message waits until a `bellhop` command outside the sandbox runs.
- `--from NAME` sets the sender; by default it is the caller's bound agent name, else its session
  title or id, else `unknown`. Sender names are self-asserted. A `--from` with a control character
  other than tab and newline is `usage`; a default sender has its control characters replaced.
- `--wake` starts a configured agent that is not running ([Agents](agents.md)).

## Other commands

```sh
bellhop sessions              # live sessions and their phase (--json adds reachable and route)
bellhop whoami                # the session this command runs in
bellhop agents                # configured and bound agents
bellhop bind builder          # give this session the agent name builder
bellhop status bh_242e6d6e0aab
bellhop doctor                # checks; --prune deletes finished messages over 30 days old
```

`sessions` can match a full session ID with `--session`, an exact title with `--title`,
and a working directory with `--cwd`. Selectors combine, and relative paths resolve from
the current directory. Checks run only for matches. When Bellhop observes a Codex
`systemError`, the text listing shows it under `THREAD STATUS` and JSON adds
`thread_status`. The phase still comes from Hooklinesinker. Text checks share a short
deadline and every session stays listed. Use `--session` to check a single thread or
`--json` to also look up app servers recorded in agent bindings. Use `--no-probe` for
metadata alone.

Use the read-only listings for dashboards and other polling callers.

```sh
bellhop agents --read-only --json
bellhop sessions --read-only --json
```

These commands show the usual view without saving binding changes, writing traces, or waking the
drainer. Route checks still run unless you pass `--no-probe`. Live discovery still runs
hooklinesinker, which manages its own state lock. Bellhop reads existing bindings and pending
counts from a private copy that needs temporary space for the database and its journal files. If
concurrent writes keep invalidating that copy across retries, the listing returns `store_error` and
can be retried on the next poll.

Every command takes `--json` and then prints exactly one JSON object
([JSON output](json.md)). Diagnostics go to stderr, prefixed `bellhop:`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | failure (including a rejected push or a failed launch) |
| 2 | usage or invalid config |
| 3 | target not found or ambiguous; caller not in a known session |
| 4 | the target has no usable route |
| 5 | hooklinesinker unavailable |
| 130 | interrupted |
