# How work gets done on Sentinel v2

This is the loop Claude (and any contributor) follows for every task in `docs/v2/PLAN.md`.
The goal: each task leaves working code, tests, updated docs and one clean commit — so the repo
documents its own history and anyone can pick up where the last session stopped.

## Starting a session

1. Read `CLAUDE.md`, then the top 3 entries of `docs/progress/LOG.md`.
2. Check `git status` and the current branch. If there is uncommitted work you didn't make, **don't touch it** — ask.
3. Find the current task: the first `[~]` in `docs/v2/PLAN.md`, else the first `[ ]`.

## The task loop

### 1. Spec (before any code)

Copy `docs/v2/tasks/TEMPLATE.md` to `docs/v2/tasks/<task-id>.md` and fill it in:
goal, context, files to touch, approach, acceptance checks, risks, open questions.
Mark the task `[~]` in PLAN.md. If an open question needs the user, ask and stop.

### 2. Build

- Small steps; run the relevant tests after each.
- Tests are written with the code: unit tests for logic, integration tests for anything touching
  Postgres, Prometheus, Kubernetes or an LLM (mocked or recorded).
- Follow the engineering rules in `CLAUDE.md`.

### 3. Verify

- `pytest -q`, `ruff check .`, `mypy` (once added in P1) all pass.
- Every acceptance check in the spec is ticked, with how it was checked.
- For agent changes: run the affected eval scenarios and note the numbers in the spec.

### 4. Document

- Update any doc the change makes stale: README, `docs/v2/ARCHITECTURE.md`, runbooks.
- A real decision (a choice between options someone could question) gets an ADR: `/adr`.
- Add a LOG entry at the **top** of `docs/progress/LOG.md`:

  ```
  ## 2027-01-06 — P1-T3 MCP tool tests
  - Done: …
  - Verified: …
  - Decisions: ADR-0004 (if any)
  - Next: P1-T4
  ```

### 5. Mark and commit

- Mark the task `[x]` in PLAN.md and complete the spec's "Result" section.
- Stage only the files this task changed, by name.
- Commit as the user, with a conventional message and the task ID in the body. No AI attribution.

  ```
  test: add unit tests for MCP metrics and logs servers

  Task: P1-T3
  ```

- Never push. Report to the user: what changed, what was verified, what's next.

## Phases

- `/start-phase <n>`: create the phase branch, write `docs/v2/phases/phase-<n>.md` (design for the
  whole phase: goal, approach, risks, exit checks), and add a LOG entry.
- `/finish-phase <n>`: check every exit criterion, write the phase write-up
  (`docs/v2/phases/phase-<n>.md` → "Result" section), update the README, and tell the user the branch is
  ready to push and open a PR.

## Definition of done (every task)

- [ ] Spec exists and its acceptance checks pass
- [ ] Tests added or updated, and green
- [ ] Lint and types clean
- [ ] Docs updated; ADR if a decision was made
- [ ] PLAN.md and LOG.md updated
- [ ] One commit, user as author, no AI attribution, not pushed
