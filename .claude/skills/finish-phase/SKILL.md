---
description: Close a Sentinel v2 phase - verify exit checks, write the result, update the README
disable-model-invocation: true
---

Finish phase $ARGUMENTS.

1. Every task of the phase in PLAN.md must be `[x]`; otherwise list what's open and stop.
2. Check each exit criterion with real evidence (commands run, numbers, links). If one fails, stop and report.
3. Fill the "Result" section of `docs/v2/phases/phase-<n>.md`: what shipped, metrics, changes from plan, lessons.
4. Update README.md so it describes exactly what the code now does.
5. Add a LOG.md entry; commit (`docs: finish phase <n>`), no AI attribution, no push.
6. Tell the user the branch is ready for them to push and open a pull request, with a suggested PR title
   and description (no AI attribution in either).
