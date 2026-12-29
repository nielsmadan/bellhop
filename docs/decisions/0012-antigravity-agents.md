# 0012 — Configuring and launching Antigravity agents

**Status:** accepted; amends [ADR 0009](0009-antigravity-route.md) and extends [ADR 0006](0006-launching-agents.md)

**Recorded:** 2026-12-25

## Context

[ADR 0009](0009-antigravity-route.md) added `antigravity` as a fourth harness for delivering
into already-running interactive `agy` sessions, while leaving configured and launched
`antigravity` agents out. Measured with `agy` 1.6.2 in tmux:

- `agy --prompt-interactive "<text>"` opens the TUI and runs the text at once.
- Without a prompt, the TUI opens but hooklinesinker does not list it until its first text; with
  a prompt, hooklinesinker lists it within about 2 s.
- `agy` chooses its own conversation id; no flag sets it at launch. hooklinesinker reports
  `tmux: {socket, sessionName, pane}` (with `socket` as a real path) and
  `process: {pid, startedAt}`. When `command` is a wrapper, the tmux pane's pid is not `agy`'s
  pid.
- Running `/clear` in the TUI opens a new conversation on the next text with the same pid and
  pane while the old conversation stays listed.
- Each interactive `agy` TUI writes `cli_<port>.json` in the daemon directory derived from the
  transcript path even when `HOME` is changed.
- Startup screens observed: folder trust (`Do you trust the contents of this project?`) and
  sign-in (`You are currently not signed in` / `Select login method`). A permission prompt could
  not be brought up.

## Decision

1. **Allow `harness = "antigravity"` in `config.toml`.** Unify `AGENT_HARNESSES` and `HARNESSES`
   in `models.py`. Older bellhops refuse a config with a harness they do not know, and then the
   whole config.
2. **Require `--prompt` on `bellhop launch`, passing `--prompt-interactive <text>`.** Launching an
   `antigravity` agent without `--prompt` fails with `usage`, matching Codex.
3. **Discover the new conversation by tmux pane and start time.** During start checking, when
   `binding.session_id` is unset for an `antigravity` binding, look for a listed `antigravity`
   session whose `tmux_pane` matches the opened pane, whose `tmux_socket` resolves (`realpath`) to
   the opened tmux server's socket, and whose `process_started_at` is no earlier than
   `launch_message.created_at - 1s` (falling back to `binding.updated_at` if no launch message is
   found, or `observed_at` when `process_started_at` is absent). Never take a session from another
   pane or an earlier start. When multiple conversations match the same pane (e.g. after `/clear`),
   take the one whose root transcript records the start prompt's message prefix; if none can be
   read yet, wait for the next look instead of picking the newest at once. If none is ready before
   the 90 s deadline, fail the start.
4. **Startup screens.** `readiness` and `testing/screens` classify `antigravity` sign-in as
   `auth`, folder trust as `dialog` (`trust-folder`), and the idle TUI (`Antigravity CLI`,
   horizontal rule, `>`) as `ready`. No `permission` pattern is added because none was measured.
   Antigravity can show sign-in while loading a saved login. Before the session is listed,
   bellhop waits on `auth` during the first 20 seconds from launch. A later check that still
   sees `auth` fails the start with the login message. Folder trust fails immediately.
5. **Receipts for `antigravity` agents.** Messages addressed to an `antigravity` agent
   (including the first message of a start) reach `confirmed` via `antigravity_receipts` when the
   process generation and root transcript match. On a retry after `busy`, an agent-targeted
   message re-pins the new process generation and checkpoint (unlike a session target, where a
   different generation fails the retry), and `finish_start` writes the receipt row at offset 0 for
   the start prompt (verified by message-ID prefix). If the transcript or generation is
   unavailable, the message stays `sent`.

## Consequences

- `bellhop launch`, `bellhop send --wake`, `bellhop bind`, and `bellhop whoami` work for
  `antigravity` agents just as for `claude`, `codex`, and `pi`.
- Process-following in `targets.py` follows `agy`'s pid (reported by hooklinesinker, not the
  wrapper's pid), tracks `/clear` to the newest conversation on the same process once the next
  text is typed in the TUI (a message sent to the agent between `/clear` and the next text goes
  into the old conversation and is reported `sent`), and marks the binding `failed` (`process
  exited`) when `agy` exits so `send --wake` starts a replacement.
- No SQLite schema change is required; schema-3 and schema-4 store compatibility is unchanged.

## Measured after the change (2026-12-25)

Measured with plain `agy` 1.6.2 (no wrapper) outside the sandbox:

- A real start became `live` after 3.5 s, two messages were delivered, `whoami` and `bind` worked
  from inside the session, and `send --wake` started a replacement after `/exit`.
- The folder-trust screen failed the start with `trust-folder` after 1.5 s.
- 1,433 unit tests passed.
