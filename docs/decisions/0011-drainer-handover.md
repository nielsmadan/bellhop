# 0011 — The drainer changes to a newly installed build by itself

**Status:** accepted; adds to [ADR 0001](0001-foundations.md)'s lazy drainer

**Recorded:** 2026-12-25

## Context

The drainer exits only when nothing waits and nothing is being confirmed. On a busy machine that can
take many hours. On 2026-12-25 a drainer from the evening before still did all delivery after two
installs, because 54 messages waited for one agent in a long turn. The new holding of `idle` texts
was installed and had no effect, and `doctor` named only a pid.

## Decision

**The drainer replaces itself.** Between two passes it looks at the `bellhop` it follows. When that
has changed, it runs the new build in its own place with `exec`.

- **Between passes** nothing is claimed, being pushed or being checked. The old drainer first waits
  out the 3 s pace of its last push. A start in progress is wholly in the store (the binding, its
  deadline and its first message), so the new drainer completes it.
- **The lock is passed on.** The locked descriptor stays open through the `exec`, so no other drainer
  can start in between and there are never two. The pid stays the same.
- **Commands never replace a drainer.** A command cannot tell whether its own sandbox is narrower
  than the drainer's, and a request left in the state directory could be written by any sandboxed
  agent. After an `exec` the environment and the sandbox are the ones that already worked. It also
  means that two builds used in turn cannot swap drainers: what they run does not matter, only what
  is installed.
- **A build is its resolved package folder and a digest of its Python files.** The version is the
  same for many builds. The folder covers one folder per build and Homebrew's versioned folders; the
  digest covers an upgrade in place and a checkout after a pull.
- **The installed build wins, and it is the one behind the path the drainer was started through.**
  `PATH` belongs to whichever session started the drainer, and may have a worktree's `.venv/bin` in
  front. So `PATH` counts only for a drainer started by a build's own full path, only on the default
  state directory, and never for a virtual environment or a checkout. With another state directory a
  build's own full path is followed as it is, so an installed build does not take over a test's store.
- **Looking is cheap, asking is rare.** Every 5 s the drainer runs `stat` on the followed path and on
  its own files, about 1.5 ms. Only a change that stands for a second look makes it run
  `bellhop _drain --build`, which loads the new drainer's code and prints its build and how to start
  it. A build that does not answer is asked again each minute, and the old drainer goes on.
- **Builds from before this change** refuse `_drain --build` with one known message. When such a
  build is installed again, the drainer runs its plain `_drain`. That opens the lock anew, so there
  is a moment without a drainer. It does not change to later builds by itself.
- **No schema change.** `drain.status.json` has three more fields. A `doctor` from before this change
  cannot read them and leaves its `drainer` check out.

## Consequences

- What the old drainer remembered is gone, as after any restart
  ([known limits](../reference/limits.md#the-drainer)).
- A new build that answers and then fails to start leaves no drainer until the next command that
  finds work, which tries once more. Keeping the old process as a guard was not worth a second
  process per drainer.
- The drainer's environment is still that of the command that first started it, however many builds
  follow.
- Later builds must keep answering `_drain --build` and accepting `--from`, `--lock` and `--expect`.
