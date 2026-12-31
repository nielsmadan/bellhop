# Documentation

The [README](../README.md) is the entry page and the CLI synopsis; the user manual is under
`user/`.

| I need to… | Start here |
| --- | --- |
| Install bellhop and send a first message | [Getting started](user/getting-started.md) |
| Send, read the inbox, understand receipts and exit codes | [Sending and reading](user/sending.md) |
| Configure agents and let bellhop start them | [Agents](user/agents.md), [ADR 0006](decisions/0006-launching-agents.md) |
| Start agents with my own program | [External starts](user/external-starts.md), [ADR 0014](decisions/0014-external-starts.md) |
| Parse bellhop's `--json` output | [JSON output](user/json.md) |
| Run bellhop from a sandboxed agent | [Sandboxing](user/sandboxing.md) |
| Know what bellhop does not do | [Known limits](reference/limits.md) |
| See how each harness's delivery route was measured and chosen | [Delivery routes](reference/routes.md), [ADR 0002](decisions/0002-delivery-routes.md) |
| Teach an agent to use bellhop | [The skill](../skills/bellhop/SKILL.md) |
| Work on the code | [AGENTS.md](../AGENTS.md) |
| Cut a release | [Releasing](release.md) |

## Decisions

| ADR | Subject |
| --- | --- |
| [0001](decisions/0001-foundations.md) | Foundations |
| [0002](decisions/0002-delivery-routes.md) | Delivery routes |
| [0003](decisions/0003-hls-deadline.md) | One hooklinesinker budget |
| [0004](decisions/0004-codex-now.md) | Codex `now` through `turn/steer` |
| [0005](decisions/0005-claude-relay.md) | What the Claude relay relies on |
| [0006](decisions/0006-launching-agents.md) | How bellhop starts an agent |
| [0007](decisions/0007-codex-session-servers.md) | An app server per Codex session, and a trace file |
| [0008](decisions/0008-claude-socket.md) | Claude without a relay, when it accepts peer messages |
| [0009](decisions/0009-antigravity-route.md) | Antigravity through the TUI's own language server |
| [0010](decisions/0010-holding-idle-texts.md) | Holding an `idle` text until the receiver is between turns |
| [0011](decisions/0011-drainer-handover.md) | The drainer changes to a newly installed build by itself |
| [0012](decisions/0012-antigravity-agents.md) | Configuring and launching Antigravity agents |
| [0013](decisions/0013-opencode-route.md) | OpenCode through an opt-in v2 plugin socket |
| [0014](decisions/0014-external-starts.md) | Starts that another program makes and reports |

## Maintenance

- Guides describe current behavior and follow code changes.
- `decisions/` records accepted choices. Supersede an ADR with a new record rather than rewriting it.
- Open work is tracked as tasks in the `bellhop` cadet project, not in these docs.
- Harvest useful knowledge from completed plans, specs, reviews and QA output, then remove them.
