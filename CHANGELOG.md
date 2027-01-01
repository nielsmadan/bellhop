# Changelog

User-facing changes to bellhop. While it is on `0.x`, a minor release may break things.

## 0.8.0 - 2027-01-01

### Features

- Let another program start an agent and report it with bellhop start (#42)
- Add strict codex-start command for announced codex starts (#44)
- Add per-agent wake_command option (#45)

### Fixes

- Allow Antigravity time to load a saved login (#41)

## 0.7.0 - 2026-12-29

### Features

- Deliver messages to OpenCode roots via v2 plugin (#39)
- Add --start-prompt option to bellhop launch (#40)

## 0.6.1 - 2026-12-28

### Fixes

- Resolve smoke test helpers from environment or PATH and parse Pi wrappers (#31)
- Recover message delivery to failed Codex threads (#33)
- Wait for an exact tmux server match across different roots (#35)
- Recover the verified launch socket when rebinding a failed Codex start (#36)

## 0.6.0 - 2026-12-26

### Features

- Add settle to keep a waiting message the receiver already has from being pushed (#14)
- Change a running drainer to a newly installed build by itself (#16)
- Show waiting counts in agents and add unavailable config text (#20)
- Start and wake Antigravity agents
- Confirm messages to Antigravity agents

### Fixes

- Hold idle messages while a Claude or Pi session is mid-turn (#15)
- Keep the drainer delivering when a look for a new build or a handover fails (#17)
- Leave and free the lock when the drainer is refused (#18)
- Detect refused drainer on held idle messages and test refusal wiring (#19)
- Store full tmux target when binding an agent (#22)
- Drainer build look, hooklinesinker exit, refusal tests, and detached signal skip (#21)
- Retry opening a store file that vanished meanwhile
- Name an agent in whoami while it is still starting
- Keep a message waiting when the sender's sandbox refuses the route
- Deliver waiting messages when a refused drainer holds the lock
- Confirm messages in Antigravity transcripts up to 64 MiB
- Name a starting Codex agent before its launch prompt appears

## 0.5.0 - 2026-12-22

### Features

- Reach antigravity sessions

### Fixes

- Update bellhop codex for newer codex cli options
- Preserve new tmux pane identity (#11)

## 0.4.0 - 2026-12-19

### Features

- Send to an exact session id (#9)

## 0.3.0 - 2026-12-15

### Features

- Add read-only listings

### Fixes

- Prevent duplicate concurrent agent launches

## 0.2.0 - 2026-12-09

### Features

- Filter live session discovery
- Configure the hooklinesinker executable

## 0.1.2 - 2026-11-28

### Fixes

- Let bellhop codex resume and fork with permission options

## 0.1.1 - 2026-11-21

### Fixes

- Start the drainer on Pythons without spawn sessions

## 0.1.0 - 2026-11-21

### Features

- List live sessions from hooklinesinker
- Add the message store, the drainer and the messaging commands
- Reach pi sessions through the bellhop pi extension
- Reach codex sessions through their app server
- Reach claude sessions through the bellhop relay
- Launch and wake stopped agents in their own tmux sessions
- Add the bellhop skill, user guides, known limits and hand-off notes
- Add codex session servers and a trace log
- Add claude socket route

### Fixes

- Close the gaps the final reviews found in delivery, launch and doctor

