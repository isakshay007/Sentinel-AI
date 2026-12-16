---
description: Do the next task in the Sentinel v2 plan end to end (spec, build, verify, document, commit)
disable-model-invocation: true
---

Follow `docs/v2/WORKFLOW.md` exactly for one task.

1. Read `CLAUDE.md`, the top 3 entries of `docs/progress/LOG.md`, and `docs/v2/PLAN.md`.
2. Run `git status` and `git branch --show-current`. If there are uncommitted changes you didn't make, stop and ask.
   If the branch isn't the current phase branch, say so and ask before switching.
3. Task = $ARGUMENTS if given, else the first `[~]`, else the first `[ ]` in PLAN.md.
4. Write `docs/v2/tasks/<task-id>.md` from `docs/v2/tasks/TEMPLATE.md`; mark the task `[~]`.
   If an open question needs the user, ask it and stop.
5. Build in small steps with tests alongside.
6. Verify: tests, lint, types, every acceptance check (and eval scenarios for agent changes).
7. Update affected docs; write an ADR for any real decision; add a LOG.md entry at the top.
8. Mark the task `[x]`, fill the spec's Result section.
9. Stage only the files this task changed, by name, and commit with a conventional message and
   `Task: <id>` in the body. No Co-Authored-By, no mention of Claude or AI tools. Do not push.
10. Report: what changed, how it was verified, what's next.
