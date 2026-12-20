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

- [ ] CI green on every PR (lint, types, tests, Docker build)
- [ ] ≥ 70% line coverage on `agents/`, `mcp_servers/`, `backend/`
- [ ] No unused dependencies (every package in `pyproject.toml` is imported or is a named runtime driver)
- [ ] README claims all match the code

## Result

Written at /finish-phase.
