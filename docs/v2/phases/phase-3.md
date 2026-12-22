# Phase 3 — Agent architecture v2

Branch: `v2/phase-3-agents` · Dates: 2027-03-01 → 2027-04-04 (started early, 2026-12-22)

## Goal
Every incident runs through one explicit state machine (ARCHITECTURE.md) driven by an Incident Commander,
with narrow agents for each step, deterministic safety (Policy Guard, Executor, Verifier), crash recovery
without repeated actions, human approval as a pause in the graph, and an automated end-to-end test for each
of the 16 situations. Today the Watcher loop calls a fixed chain (Watcher → Diagnostician → Strategist, with
approval and execution mixed into the Strategist) that cannot loop back, escalate, queue, reopen or resume.

## Starting point (2026-12-22)
- `agents/watcher_loop.py` polls telemetry and liveness and calls `strategist.full_pipeline`, which runs three
  separate LangGraph graphs in sequence; safe actions run inside the Strategist, risky ones become rows in
  `approvals` and `backend/approval.py` executes them when approved.
- Telemetry tools live in two MCP servers (`metrics_server`, `logs_server`); memory is ChromaDB (`rag/`).
- Incident status is `open → investigating → resolved`; no locks, no idempotency, no checkpoints.
- Phase 2 live run: every fault detected and diagnosed; the Strategist once rolled back a one-revision cache.

## Approach

**One graph, ports for the outside world.** `agents/commander.py` builds a LangGraph `StateGraph` whose nodes are
the states of ARCHITECTURE.md. Each node calls one agent module with the incident state and a `Ports` object
(`agents/ports.py`): telemetry, cluster (Kubernetes MCP), memory, notifier, clock, LLM factory. Production ports
call the MCP servers and `backend/llm.py`; tests pass fakes, so every situation runs end to end, deterministic
and free, against a real Postgres. Agent outputs are Pydantic models (`agents/schemas.py`).

**Persistence.** The LangGraph Postgres checkpointer (`langgraph-checkpoint-postgres`, the LangGraph product
family in STACK.md) stores the graph state per incident (`thread_id` = incident id) after every node: a crash
resumes from the last node. Actions get idempotency keys in an `executed_actions` table, so a resumed graph
never repeats one. Per-service locks (`service_locks`) let one incident act on a service at a time; a second
incident waits in `queued` until the first is verified. Status changes keep going to `incidents` and
`incident_events`, which the console already reads.

**Agents.** Watcher stays the detector (ML detectors are phase 4). Triage groups alerts on a dependency graph,
sets severity and blast radius, dismisses noise and maintenance. Diagnostician gathers evidence in parallel
and returns ranked hypotheses with evidence and ruled-out alternatives. Strategist returns 2–3 plans; their risk
tier is computed from the tool registry, never taken from the model, and plans are validated against the
cluster (for example no rollback without an earlier revision). Policy Guard applies `policy/policy.toml`
(freeze and maintenance windows, tiers, rate limits, locks) and a rule-based injection check. Executor dry-runs
then applies through the Kubernetes MCP server or the GitOps MCP server. Verifier compares the service's
signals before and after over a fixed window and undoes a fix that made things worse. Scribe posts updates,
keeps the timeline, drafts the postmortem and writes the outcome to memory.

**Approvals** are `interrupt()` in the graph: the console and Slack resume it with the decision; a sweeper
resumes overdue ones as timed out.

**Degraded operation.** If every model fails, the Diagnostician and Strategist fall back to rules; MCP calls
retry with backoff behind a per-server circuit breaker; missing telemetry opens an "observability degraded"
incident instead of a guess.

**Order:** T1 (graph, checkpointer, locks, idempotency, with the current agents wrapped) → T2 (one telemetry
server) → T4 (pgvector memory, so the Diagnostician can use it) → T3 → T5 → T6 → T7 → T8 → T9 → T10 → T11 →
T12. Each task adds the situation tests it makes possible; the last adds the rest. A GKE window at the end
runs the live scenarios through the new Commander.

## Risks
- **Size.** Twelve tasks rewrite the agent layer. Mitigation: the Commander lands first with the current agents
  behind it, so the system works after every task; each task replaces one node.
- **LLM structure.** Gemini can return malformed structured output. Mitigation: Pydantic validation, one
  repair retry, then the rules fallback; the deterministic parts never depend on it.
- **GitOps for the target.** The OTel Demo is installed by Helm, not by Argo CD, so a merged pull request does
  not apply itself yet. Decided in P3-T8 with an ADR; the README says exactly what happens.
- **Slack and GitHub tokens** are the owner's to create. Without them, notifications and pull requests are
  recorded on the incident instead of sent; nothing else changes.
- **Cost.** Tests use fakes; only the final GKE window spends credit (~$0.50).

## Exit checks
- [x] Each of the 16 situations in ARCHITECTURE.md has an automated end-to-end test (`tests/situations/`)

## Result

Closed 2026-12-22 (planned 2027-04-04), twelve tasks and a GKE live check; about $0.50 of credit (one window of
~2.5 hours; billing lags, estimate).

**What shipped**
- Incident Commander: one LangGraph state machine per incident, checkpointed in Postgres; idempotency keys on
  every action, per-service locks with a queue, `interrupt()` for approvals, locks and humans; crash resume.
- Agents behind a `Ports` seam (telemetry, cluster, memory, notifier, clock, LLM, policy), so every situation runs
  end to end against fakes and a real Postgres: Triage (grouping on the trace service graph, severity, blast
  radius, maintenance), Diagnostician v2 (ranked hypotheses, quarantine of injected evidence, rules fallback),
  Strategist v2 (rule catalog fitted to the cluster, model ranking, tier from the registry), Policy Guard
  (`policy/policy.toml`), Executor (dry-run first, rollback PRs as the record, ADR-0008), Verifier (post-fix
  window, undo, max 3), Scribe (Slack threads with buttons, postmortem into memory).
- One telemetry MCP server on Managed Prometheus and Cloud Logging; memory on pgvector; ChromaDB, `rag/` and
  the v1 pipeline deleted.
- Slack interactions endpoint (signed), approval sweeper, reopen within 30 minutes without the failed plan.
- Tool layer: timeouts, retries for reads and dry-runs, a circuit breaker per MCP server, `/api/tools/health`.

**Metrics**
- 16 of 16 situations covered by end-to-end tests; 410 tests, 94 % coverage.
- Live check on GKE, Commander approving every plan (backend on a laptop against the cluster):

| Scenario | Detected | Top hypothesis | Outcome |
|---|---|---|---|
| memory_leak | 66 s | crash_loop ✗ | restart, resolved after 136 s |
| cpu_spike | 183 s | cpu_overload ✓ | scale-out, resolved after 137 s |
| kill_service | 40 s | service_down ✓ | restart, resolved after 197 s |
| network_latency | 106 s | latency_spike ✓ | scale-out did not help: undone, escalated (no in-cluster fix) |
| cache_failure | 5 s | service_down ✓ | restart, resolved after 132 s |
| bad_deployment | 172 s | dependency ✗ | restart did not help, then rollback, resolved after 410 s |

**Bugs the live check found (fixed, with tests)**
- The restart counter lags a fix: the Verifier judged a recovered service broken. It now reads a short window
  that starts after the fix (`window_minutes`), waits 180 s, and checks pods when restarts are the only breach.
- Triage grouped a new incident under a parent whose root had already recovered; the Watcher then opened a
  grouped incident every poll. Grouping now needs an unhealthy root, and a grouped service counts as covered.
- A rollback was never offered when the only earlier revision was the initial install; a failed restart ruled
  out the whole hypothesis instead of moving to its next plan (the rollback).
- The trace service graph named Valkey `redis` and contained services the Watcher does not watch.
- The eval read v1 fields, never approved follow-up plans and read tool calls before any had run; dev reset left
  locks and action keys behind.

**Changes from the plan**
- Argo CD did not install in the live-check window (TLS error, then a Helm lock), so the backend ran locally
  against GKE with Sentinel's ServiceAccount; `down.sh` now tolerates a cluster without Argo CD.
- Verify window 180 s instead of a fixed SLO window: Managed Prometheus lags about a minute.
- GitOps rollback PRs are the record and the Kubernetes API applies the change (ADR-0008), because the demo is
  installed by Helm, not Argo CD.

**Lessons**
- Unit tests with fakes proved the state machine; only real telemetry showed the timing problems (lagging
  counters, windows that include the fault). Verification has to look only at time after the fix.
- Undo-then-escalate is the right ending when no in-cluster action can help (network delay).
- The fix can be right while the diagnosis label is wrong (memory_leak → crash_loop, bad deploy → dependency):
  phase 5's labelled evals should score both.
