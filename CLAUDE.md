# Sentinel AI — guide for Claude

Sentinel AI is an autonomous incident-response (AI SRE) platform: agents detect, diagnose and fix
production incidents, with human approval for risky actions. We are building **v2**, which moves it
to GCP and Kubernetes, adds classical ML, real evals, a fine-tuned model, and full SLOs.

Read these before any work:

| File | What it holds |
| --- | --- |
| `docs/v2/PLAN.md` | The v2 plan: phases, task IDs, status. **The single source of truth for what to do next.** |
| `docs/v2/ARCHITECTURE.md` | Target architecture, the 8 agents, the incident state machine, every situation's flow |
| `docs/v2/STACK.md` | The only tools allowed, what was removed and why, keep/rebuild/remove per component |
| `docs/v2/WORKFLOW.md` | How a task is done here, step by step (the loop below in full) |
| `docs/progress/LOG.md` | What happened in earlier sessions, newest first |
| `docs/security/THREAT_MODEL.md` | Assets, trust boundaries, threats and which task closes each; update it when a boundary changes |
| `docs/adr/` | Decisions already made. Don't reopen one without writing a new ADR that supersedes it |

## The working loop (summary of `docs/v2/WORKFLOW.md`)

1. **Pick** the first task in `docs/v2/PLAN.md` marked `[ ]` in the current phase. One task at a time.
2. **Plan** it: write a short spec in `docs/v2/tasks/<task-id>.md` from `docs/v2/tasks/TEMPLATE.md`
   (goal, files to touch, acceptance checks, risks). Ask the user if the spec needs a decision only they can make.
3. **Build** in small steps. Write or update tests with the code, not after.
4. **Verify**: run the checks in "Commands" below; every acceptance check in the spec must pass.
5. **Document**: update the docs the task touched (README sections, ARCHITECTURE, runbooks), add an ADR for
   any real decision, and add an entry at the top of `docs/progress/LOG.md`.
6. **Mark** the task `[x]` in `docs/v2/PLAN.md`.
7. **Commit** (see "Git rules"), then stop and report: what changed, what was verified, what is next.

Slash commands wrap this loop: `/next-task`, `/start-phase`, `/finish-phase`, `/adr`.

## Git rules (strict)

- Commits are the user's own: author **Akshay Keerthi** <akshaykeerthi007@gmail.com>.
- **Never** add `Co-Authored-By: Claude`, "Generated with Claude Code", or any other mention of Claude or AI
  tools to commit messages, PR titles or PR descriptions. The `commit-msg` hook in `.githooks/` rejects them
  (enable per clone: `git config core.hooksPath .githooks`), and `.claude/settings.json` turns off attribution.
- The same hooks path runs `.githooks/pre-commit`: Ruff and mypy on staged files. Fix failures; never `--no-verify`.
- **Never push.** The user pushes. Never force-push, rebase shared branches, or rewrite history.
- Work on the phase branch (`v2/phase-<n>-<name>`), branched from `v2/foundation` or `main` as the plan says.
- Conventional commits: `feat:`, `fix:`, `test:`, `docs:`, `refactor:`, `chore:`, `ci:`, `infra:`.
  Subject under 72 characters; put the task ID in the body, e.g. `Task: P1-T3`.
- Stage files by name. Never `git add -A` (the user may have unrelated uncommitted work).

## Engineering rules

- The README must never claim something the code doesn't do. If a feature is planned, say "planned".
- No secrets in code or git. Local: `.env` (gitignored). Cloud: Secret Manager.
- Agents never act on the cluster directly: every write goes through Policy Guard, then Executor.
- New tools go behind an MCP server with input validation and a risk tier.
- Python 3.11, typed. Ruff for lint and format, mypy for types, pytest for tests.
- Any LLM call goes through `backend/llm.py` (fallback, cost and budgets; ADR-0007), never a provider SDK directly in an agent.
- Every agent step and tool call must be traceable (OpenTelemetry span from phase 5 on).
- Prefer deleting dead code over keeping it "just in case".
- **Lean stack:** use only tools listed in `docs/v2/STACK.md`. A new dependency needs an ADR that updates STACK.md.
  One tool per job: never add a second library for something the stack already does.

## Commands

```bash
uv sync --all-groups                        # install deps from uv.lock (Python 3.11)
uv add <pkg> / uv add --group eval <pkg>    # add a dependency (needs an ADR per the lean-stack rule)
docker compose up --build                   # local dev stack (GKE: Argo CD deploys main once CI has its images; console behind IAP)
uv run uvicorn backend.main:app --reload --env-file .env   # backend only
uv run pytest --cov                         # tests (starts Postgres with Testcontainers; needs Docker)
uv run ruff check . && uv run ruff format --check .  # lint and format
uv run mypy                                 # types (config in pyproject.toml)
uv run pre-commit run --all-files           # everything the commit hook runs
uv run python -m evaluation.live_eval       # live scenario evals (needs the stack running)
uv run python -m evaluation.red_team.run     # red team on recordings (needs data/recordings and Postgres)
```

## Layout

```
agents/          LangGraph agents (v2: commander, watcher, triage, diagnostician, strategist,
                 policy_guard, executor, verifier, scribe)
mcp_servers/     MCP tool servers
backend/         FastAPI app, DB models, approvals, Alembic migrations
policy/          policy as code (policy.toml)
evaluation/      evals and red-team suites
services/        demo microservices (removed in P2-T3; OpenTelemetry Demo replaces them)
monitoring/      Prometheus, Loki, Grafana config (removed in P2-T4; Google Cloud Observability)
frontend/        Next.js console
docs/            v2 plan, architecture, ADRs, task specs, progress log
```
