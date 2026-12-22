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
- [ ] Each of the 16 situations in ARCHITECTURE.md has an automated end-to-end test

## Result
Written at /finish-phase.
