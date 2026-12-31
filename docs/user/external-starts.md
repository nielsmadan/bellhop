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

`fail` and the deadline end only the attempt. They never stop a process, and neither does bellhop.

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
| Codex | `announce` returns a `marker` in the same way, and bellhop looks for it only on an app server that belongs to this one attempt. That server needs a dedicated Codex wrapper, **which bellhop does not have yet**. Until then a Codex attempt can be announced but not completed; use `bellhop launch` for Codex agents |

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
