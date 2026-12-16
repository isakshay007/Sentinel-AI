---
description: Start a Sentinel v2 phase - branch, phase design doc, log entry
disable-model-invocation: true
---

Start phase $ARGUMENTS of `docs/v2/PLAN.md`.

1. Confirm the previous phase's exit checks are all met; if not, list what's missing and stop.
2. Check `git status` is clean for files you would touch; never stash or discard the user's work.
3. Create the branch named in PLAN.md for this phase (`git switch -c v2/phase-<n>-<name>`).
4. Write `docs/v2/phases/phase-<n>.md` from `docs/v2/phases/TEMPLATE.md`: goal, approach, risks, exit checks.
   Read `docs/v2/ARCHITECTURE.md` and relevant ADRs first.
5. Add a LOG.md entry. Commit the phase doc (`docs: phase <n> design`, `Task: P<n>`), no AI attribution, no push.
6. Tell the user the first task of the phase and ask whether to begin it with /next-task.
