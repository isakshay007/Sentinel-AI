# Phase 1 — Clean up and credibility

Branch: `v2/phase-1-cleanup` · Dates: 2027-01-04 → 2027-01-24 (started early, 2026-12-20)

## Goal

At the end of this phase a reviewer can clone the repo and find that every claim in the README
holds, the dependency list is just what the code imports, CI runs lint, types and tests on every pull
request, and the code that matters (agents, MCP servers, backend) has real tests. Nothing about how
Sentinel behaves changes in this phase; it makes the current system honest and safe to change before
phases 2–3 rebuild it.

## Starting point (measured 2026-12-20)

- `requirements.txt` is a 198-line `pip freeze`, including CrewAI, crewai-tools, langchain-ollama and
  others nothing imports. The code imports about 15 third-party packages.
- `a2a/protocol.py` is never imported. `agents/executor_crew.py` carries the CrewAI name but no CrewAI code;
  `backend/approval.py` imports it.
- Tracked by mistake: `data/chromadb/*.bin` (a local vector index), `.deepeval/` telemetry,
  `render.yaml`, `railway.toml`, `DEPLOY.md` (Render/Railway), root `test_llm.py` / `test_chain.py`
  (manual scripts, not tests).
- Tests: `tests/fixtures/test_mcp_servers.py` is a manual script that needs the full stack; no pytest suite,
  no CI, no lint or type config.
- Backend CORS allows `*`.

## Approach

Order matters: each task makes the next one cheaper.

1. **P1-T1 pyproject + uv.** Build `pyproject.toml` from what the code actually imports
   (fastapi, uvicorn, sqlalchemy, alembic, psycopg2-binary, pydantic, httpx, slowapi, python-dotenv,
   langgraph, langchain-core, langchain-groq, mcp, docker, redis, chromadb), with `dev` and `eval` groups
   (pytest, deepeval). Generate `uv.lock`; delete `requirements.txt`; Dockerfile installs with `uv sync --frozen`.
   Packages that phase 2 removes (docker, redis, chromadb, langchain-groq) stay until their replacement lands:
   the app must keep running at every commit.
2. **P1-T2 remove dead weight.** Delete `a2a/`, `render.yaml`, `railway.toml`, `DEPLOY.md`, root `test_*.py`,
   `data/chromadb/` and `.deepeval/` from git (gitignore them). Rename `executor_crew.py` → `executor.py` and
   update imports.
3. **P1-T3 Ruff + mypy + pre-commit.** Ruff (lint + format) on everything; mypy on `agents`, `backend`,
   `mcp_servers` starting from a non-strict baseline with `strict` per-module as code is rebuilt.
   Fix what is cheap; record the rest in config, not with blanket ignores.
4. **P1-T4 tests.** pytest suite under `tests/`: every MCP tool with mocked backends (Prometheus, Loki, Docker),
   approval locking and state transitions against a real Postgres via Testcontainers, and agent node logic with
   a fake LLM. Move the manual MCP script out of `tests/fixtures/`.
5. **P1-T5 CI.** GitHub Actions on pull requests: `uv sync`, Ruff, mypy, pytest with coverage, Docker build.
   No secrets needed: tests never call a real LLM.
6. **P1-T6 security.** CORS locked to the console origin (configurable); `docs/security/THREAT_MODEL.md`
   covering the approval path, tool execution, prompt injection and the docker.sock mount (removed in P2-T5).
7. **P1-T7 README pass.** Every claim matches the code; A2A and CrewAI claims removed; v2 items marked planned.

## Risks

- **Hidden runtime imports** (lazy imports inside functions, drivers loaded by URL such as psycopg2) get dropped
  from pyproject. Fallback: grep for lazy imports, boot the backend and import every module in CI.
- **Docker image breaks** after the switch to uv. Fallback: build the image in the task and in CI.
- **Coverage target (70%)** may be out of reach for large LLM-driven agent modules. Fallback: test node logic
  with a fake LLM; if still short, record the real number and the gap in the phase result, don't game it.
- **Lint/type noise** on code that phases 2–3 rewrite. Fallback: per-file ignores for files scheduled for
  removal, listed in the config with the task that removes them.

## Exit checks

- [ ] CI green on every PR — workflow committed (P1-T5) and every step passes in a fresh clone; the first GitHub run
      happens when the branch is pushed
- [x] ≥ 70% line coverage on `agents/`, `mcp_servers/`, `backend/` — 90.8% total (agents 85%, backend 96%,
      mcp_servers 97%); every module ≥ 71%; enforced by `fail_under = 70`
- [x] No unused dependencies — all 16 runtime packages imported, except `uvicorn` (server) and `psycopg2-binary`
      (SQLAlchemy driver); dev and eval groups all used
- [x] README claims all match the code (P1-T7)

## Result

Shipped on `v2/phase-1-cleanup`, 2026-12-20 (planned 2027-01-04 → 01-24):

| Task | Commit | Outcome |
| --- | --- | --- |
| P1-T1 | `afcc0f0` | 198-line pip freeze → 16 packages in `pyproject.toml` + `uv.lock`; image builds with uv |
| P1-T2 | `a65068d` | A2A module, Render/Railway configs, manual scripts, committed vector index removed |
| P1-T3 | `8891c58` | Ruff 478 → 0, mypy 82 → 0, pre-commit hook; typed `Mapped[]` models, schema unchanged |
| P1-T4 | `537a1b0`, `fdf3a26` | 388 tests on real Postgres 16, 90.8% coverage; missing indexes migrated; 3 agent bugs fixed |
| P1-T5 | `6ca4396` | GitHub Actions: lint, types, tests with coverage floor, image build |
| P1-T6 | `91d7f74` | CORS locked to the console origin; threat model with 11 threats and owner tasks |
| P1-T7 | `00e64a8` | README and tools reference match the code |

Bugs found and fixed (not in the plan): background asyncio tasks that could be garbage-collected mid-run; a blocking
subprocess in the event loop; failed tool calls reported as completed (an approval could resolve an incident whose
restart never ran); a strategist crash on non-numeric replicas; clamped replicas dropped; `.env` loaded as an import
side effect; four `incident_id` indexes declared but never migrated; CORS open to any site with credentials.

Changes from the plan:
- Typed the SQLAlchemy models in P1-T3 (schema-neutral, verified with `alembic check`) instead of baselining 20 errors.
- Replaced the deprecated FastAPI startup hook with a lifespan handler that also stops the watcher on shutdown.
- Agent tests were written in parallel under `tests/agents/` and reviewed before commit.

Known gaps carried forward (all in the threat model with owner tasks): no API auth (P2-T8), Docker socket (P2-T5),
fail-open risk tags for unknown tools and the executor CLI bypass (P3), unreachable service-down branch in the
diagnostician (P3 rebuild).

Lessons: running every module's import and booting the image caught breaking upgrades (SQLAlchemy 2.1, MCP 2,
sentry-sdk 3) that a dependency diff would have hidden; a schema-drift test found a real production gap on day one.
