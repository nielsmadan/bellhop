# 0010 — Holding an `idle` text until the receiver is between turns

**Status:** accepted; changes when [ADR 0002](0002-delivery-routes.md)'s Claude and Pi routes are
handed an `idle` text (the routes and their frames are unchanged)

**Recorded:** 2026-12-25

## Context

A text handed to Claude's messaging socket or to Pi's follow-up queue cannot be taken back.
`bellhop settle` changes only a text still waiting in bellhop, so a sender whose receiver already
had the text by another way could not stop it, and after a long turn the receiver was given
several texts it had already read.

Measured on one machine running agents all day, the time from hand-over to arrival:

| Harness | Texts | Median | 90% under | 99% under |
|---|---|---|---|---|
| Claude | 3,686 | 1 s | 114 s | 1,310 s |
| Pi | 2,276 | 2 s | 884 s | 3,021 s |

Claude combines what it has queued: two or more texts arrived in the same second 186 times, up to
24 at once. Pi gives each follow-up a turn of its own: no two arrived in the same second, and Pi
1.5.2's `followUpMode` defaults to `one-at-a-time`.

## Decision

bellhop keeps an `idle` text to a Claude or Pi session `pending` while the session is mid-turn,
and the drainer hands it over once hooklinesinker says the turn has ended.

- **Between turns** is phase `idle`, or for Claude phase `working` with `activity.subagents` above
  0: a Claude whose turn ended with background agents still running keeps reporting `working`,
  and without this it would get nothing until the limit. A session that is itself mid-turn while
  its sub-agents run looks the same, so there bellhop at worst behaves as before.
- **Claude** is handed everything waiting for the session, under its id and every agent name bound
  to it, together and in the order sent. The combining is Claude's.
- **Pi** is handed one text each time it is idle. The rest stay `pending`, so the sender can still
  settle them while Pi handles the first. It costs no extra turns, since Pi would have given each
  its own.
- **The limit** is counted from the send: 30 minutes for Claude, 60 for Pi, each above the 99th
  percentile measured. Past it the text is handed over whatever the phase says, and the harness
  queues it as before, so a wrong or old phase delays a text and never strands it. Claude's limit
  is the shorter because its usual wrong phase, an interrupted turn that stays `working`, lasts
  until the next turn. For Pi only the texts past the limit go, one per push.
- `now` texts and Codex and Antigravity sessions are handled as before. A `send` to an idle session
  pushes at once.
- **Pi's extension is unchanged.** It could answer `busy` from `ctx.isIdle()`, but a Pi that is
  already running keeps the extension it loaded, and hooklinesinker already reports when a turn
  starts and when it settles.
- **No schema change.** A held text is an ordinary `pending` row.

## Consequences

- A text that waits keeps the drainer running, with one hooklinesinker listing each second for all
  waiting sessions together.
- A session that ends while texts wait for it: a text addressed to the session becomes `failed`
  with `session gone` or `session replaced in its process`, where before it stayed `sent` and was
  lost in the harness's queue; a text addressed to an agent stays `pending` for the agent's next
  session.
- A drainer started by an earlier version keeps handing `idle` texts over at once until it exits.
- What hooklinesinker reports now matters to `idle` delivery; the cases where it is wrong are in
  [known limits](../reference/limits.md).

## Not measured

- Whether Claude, handed several texts while idle, takes them all in one turn, or starts a turn on
  the first and takes the rest together after it.
