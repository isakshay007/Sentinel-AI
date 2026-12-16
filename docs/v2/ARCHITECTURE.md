# Sentinel AI v2 — architecture

Sentinel v2 runs on GCP. An **Incident Commander** runs one incident state machine and routes work to
8 specialist agents. Every write to the cluster passes the **Policy Guard** first. Every incident ends
resolved, dismissed, or handed to a human — never stuck.

## Layers

| Layer | Components |
| --- | --- |
| Interfaces | Next.js console (Cloud Run + IAP), Slack and PagerDuty, GitHub pull requests |
| Control plane | Incident Commander (LangGraph supervisor), Postgres checkpointer, per-service locks |
| Agents | Watcher, Triage, Diagnostician, Strategist, Policy Guard, Executor, Verifier, Scribe (A2A between them) |
| Tools (MCP) | Telemetry (metrics, logs, traces), Kubernetes (scoped RBAC), GitOps (Argo CD pull requests), Agent Sandbox (gVisor) |
| Target system | OpenTelemetry Demo on GKE, faults injected by Chaos Mesh |
| Data and training | OTel Collector → Pub/Sub → BigQuery; PySpark on Dataproc Serverless; dbt; Agent Platform (Vertex AI) Pipelines; SFT + GRPO |
| Models and serving | ML detectors (Isolation Forest, LSTM autoencoder, LightGBM, log clustering); LiteLLM gateway → fine-tuned model on vLLM, Gemini and Claude as fallback |
| Observability and evals | OTel GenAI traces → Cloud Trace + Langfuse; Managed Prometheus; SLOs and burn-rate alerts; Evidently drift; eval suite in CI; red-team suite; Model Armor |

## Agents

| Agent | Job | How it works | LLM? |
| --- | --- | --- | --- |
| Incident Commander | Runs the state machine, routes work, enforces retry limits and timeouts | LangGraph supervisor graph, Postgres checkpointer | Only to summarize |
| Watcher | Detects anomalies, groups related alerts | ML detectors on streaming telemetry; no LLM on the hot path | No |
| Triage | Severity, blast radius, real or noise | Dependency graph from OTel traces, LightGBM incident-type prior, maintenance calendar | Small model |
| Diagnostician | Root cause | Hypothesis-driven ReAct; parallel sub-investigations (metrics, logs, traces, recent changes); scripts in Agent Sandbox; RAG over past postmortems | Yes |
| Strategist | Fix options | 2–3 plans, each with risk tier, blast radius, rollback step, verification check | Yes |
| Policy Guard | What may run | Deterministic policy as code: freeze windows, risk tiers, rate limits, one action per service; injection check on evidence | No |
| Executor | Applies the fix | Kubernetes API or GitOps pull request; dry-run first; idempotency keys | No |
| Verifier | Proves it worked | Before/after SLO comparison over a fixed window; undo if worse | No |
| Scribe | Informs and learns | Slack updates, timeline, postmortem draft; writes outcome to memory, eval set and training set | Yes |

## Incident state machine

```mermaid
stateDiagram-v2
    [*] --> Detected
    Detected --> Triaged
    Triaged --> Dismissed: false positive / maintenance
    Triaged --> Investigating
    Investigating --> Diagnosed
    Diagnosed --> Escalated: low confidence / missing data
    Diagnosed --> Planned
    Planned --> PolicyCheck
    PolicyCheck --> Escalated: blocked (freeze, injection flag)
    PolicyCheck --> Executing: safe action
    PolicyCheck --> AwaitingApproval: risky or dangerous
    AwaitingApproval --> Executing: approved
    AwaitingApproval --> Escalated: rejected / timeout
    Executing --> Verifying
    Verifying --> Resolved: SLO recovered
    Verifying --> Investigating: not recovered (undo, next hypothesis, max 3)
    Verifying --> Escalated: 3 failed tries
    Resolved --> Triaged: recurs within 30 min (reopen)
    Resolved --> Postmortem
    Escalated --> Executing: human picks a plan
    Escalated --> Postmortem: human fixed it
    Dismissed --> [*]
    Postmortem --> [*]
```

Each state is a node in the Commander's graph; each transition is persisted before it happens, so a crash
resumes from the last state without repeating an action.

## Every situation and its flow

Each row must have an end-to-end automated test (phase 3 exit check).

| # | Situation | What Sentinel does | Ends in |
| --- | --- | --- | --- |
| 1 | Known fault, safe fix (pod crash loop) | Detect, triage, diagnose, restart, verify | Resolved |
| 2 | Risky fix (scale-down, config change) | Same path, waits for approval in console or Slack | Resolved or escalated |
| 3 | Bad deploy | Triage links the anomaly to a recent rollout; Executor opens a rollback pull request | Resolved after approval |
| 4 | False positive or noise | Triage dismisses with a reason; label goes back to the detector | Dismissed |
| 5 | Planned maintenance or change freeze | Policy Guard blocks actions; Scribe notifies only | Escalated |
| 6 | Low-confidence or novel incident | No action; hands over evidence and ranked hypotheses | Escalated |
| 7 | Fix didn't work | Verifier undoes it; Diagnostician tries the next hypothesis, max 3 | Resolved or escalated |
| 8 | Cascading failure across services | Alerts grouped on the dependency graph into one parent incident; upstream cause fixed first | Resolved |
| 9 | Two incidents on the same service | Service lock queues the second action until the first is verified | Resolved |
| 10 | Approval rejected or timed out | Next plan, or page the next on-call person | Escalated |
| 11 | Symptom returns after resolution | Reopen; mark the earlier fix ineffective | Back to triage |
| 12 | Missing telemetry | Open an "observability degraded" incident instead of guessing | Escalated |
| 13 | Prompt injection in logs or tool output | Quarantine the evidence; block write actions | Escalated |
| 14 | LLM provider outage | Gateway falls back to another model; if all fail, rules-only mode | Continues, degraded |
| 15 | Sentinel crashes mid-incident | Resume from last checkpoint; no action runs twice | Continues |
| 16 | Tool timeout or API error | Retry with backoff, then circuit breaker; report tool degraded | Continues or escalated |

## Risk tiers

| Tier | Examples | Rule |
| --- | --- | --- |
| Safe | Read-only queries, restart one pod of a replicated service | Auto-execute after Policy Guard |
| Risky | Scale up/down, restart a whole deployment, feature-flag change | Human approval |
| Dangerous | Rollback a release, config change, anything touching data | Human approval + GitOps pull request |

## Today → v2 mapping

| Today (`agents/`) | v2 |
| --- | --- |
| `watcher.py` + `watcher_loop.py` (thresholds + LLM) | Watcher on ML detectors; LLM removed from the hot path |
| `diagnostician.py` (ReAct + ChromaDB) | Diagnostician v2 + Triage split out |
| `strategist.py` (plans + approval gate) | Strategist v2; gating moves to Policy Guard |
| `executor_crew.py` (MCP dispatch) | Executor v2 (Kubernetes / GitOps, dry-run, idempotent) |
| — | Incident Commander, Policy Guard, Verifier, Scribe (new) |
