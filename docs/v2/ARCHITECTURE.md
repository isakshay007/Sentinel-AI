# Sentinel AI v2 — architecture

Sentinel v2 runs on GCP. An **Incident Commander** runs one incident state machine and routes work to
8 specialist agents. Every write to the cluster passes the **Policy Guard** first. Every incident ends
resolved, dismissed, or handed to a human — never stuck.

## Layers

| Layer | Components |
| --- | --- |
| Interfaces | Next.js console on GKE behind IAP, Slack (updates and approvals), GitHub pull requests, Sentinel MCP server |
| Control plane | Incident Commander (LangGraph state machine), Postgres checkpointer, per-service locks, `interrupt` for approvals; a lease in Postgres picks the one instance that acts (ADR-0012) |
| Agents | Watcher, Triage, Diagnostician, Strategist, Policy Guard, Executor, Verifier, Scribe (one LangGraph process; no A2A, see ADR-0002) |
| Tools (MCP) | Telemetry (metrics, logs, traces), Kubernetes (scoped RBAC), GitOps (rollback pull requests, ADR-0008), Agent Sandbox (gVisor) |
| Target system | OpenTelemetry Demo on GKE, faults injected by Chaos Mesh |
| Data and training | Cloud Logging sink + metrics export → BigQuery; PySpark on Dataproc Serverless; Agent Platform (formerly Vertex AI) Pipelines; SFT + GRPO with TRL |
| Models and serving | The Model Registry's champion, loaded by the backend at startup and scored with numpy (ADR-0009): a detector (Isolation Forest or LSTM autoencoder) in the Watcher, the LightGBM incident-type prior and time-to-recover in Triage, log clusters in the console; a challenger in shadow; `backend/llm.py` → fine-tuned model on vLLM, Gemini, Gemini Flash as fallback (Claude optional, ADR-0007) |
| Observability and evals | OpenTelemetry → Managed Prometheus, Cloud Logging, Cloud Trace (incl. GenAI agent spans); Cloud Monitoring SLOs and burn-rate alerts; Evidently drift; DeepEval suite in CI; Model Armor |

## Agents

| Agent | Job | How it works | LLM? |
| --- | --- | --- | --- |
| Incident Commander | Runs the state machine, routes work, enforces retry limits and timeouts | LangGraph supervisor graph, Postgres checkpointer | Only to summarize |
| Watcher | Detects anomalies, groups related alerts | ML detectors over Managed Prometheus every 15 s; challenger detector in shadow; no LLM on the hot path | No |
| Triage | Severity, blast radius, real or noise | Dependency graph from OTel traces, LightGBM incident-type prior, maintenance calendar | Small model |
| Diagnostician | Root cause | Hypothesis-driven ReAct; parallel sub-investigations (metrics, logs, traces, recent changes); scripts in Agent Sandbox; pgvector memory of past postmortems | Yes |
| Strategist | Fix options | 2–3 plans, each with risk tier, blast radius, rollback step, verification check | Yes |
| Policy Guard | What may run | Deterministic policy as code: freeze windows, risk tiers, rate limits, one action per service; injection check on evidence | No |
| Executor | Applies the fix | Kubernetes API or GitOps pull request; dry-run first; idempotency keys | No |
| Verifier | Proves it worked | Before/after SLO comparison over a fixed window, a second look before calling a fix failed, silence is not health, a mild fault must fall below its alert level; undo if worse | No |
| Scribe | Informs and learns | Slack updates, timeline, postmortem draft; writes outcome to memory, eval set and training set | Yes |

## Incident state machine

```mermaid
stateDiagram-v2
    [*] --> Detected
    Detected --> Triaged: at once if down or restarting, else after 2 min of watching
    Triaged --> Dismissed: false positive / maintenance
    Triaged --> Investigating
    Investigating --> Diagnosed
    Diagnosed --> Escalated: low confidence / missing data
    Diagnosed --> Planned
    Planned --> PolicyCheck
    PolicyCheck --> Escalated: blocked (freeze, injection flag)
    PolicyCheck --> Executing: safe action
    PolicyCheck --> AwaitingApproval: risky or dangerous
    PolicyCheck --> AwaitingLock: another incident is changing the service
    AwaitingLock --> PolicyCheck: lock free, service unchanged
    AwaitingLock --> Resolved: the other incident fixed it
    AwaitingLock --> Investigating: the other incident changed it, still bad
    AwaitingApproval --> Executing: approved
    AwaitingApproval --> Escalated: rejected / timeout
    Executing --> Verifying
    Verifying --> Resolved: SLO recovered
    Verifying --> Investigating: not recovered (undo, next hypothesis, max 3)
    Verifying --> Escalated: 3 failed tries
    Resolved --> Triaged: recurs within 30 min and is still there 2 min later (reopen)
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
| 4 | False positive, noise or a disturbance that ends by itself | A slow, failing or busy service is watched for 2 minutes before anything is done; if it is calm by then, Triage dismisses with a reason; label goes back to the detector | Dismissed |
| 5 | Planned maintenance or change freeze | Policy Guard blocks actions; Scribe notifies only | Escalated |
| 6 | Low-confidence or novel incident | No action; hands over evidence and ranked hypotheses | Escalated |
| 7 | Fix didn't work | Verifier undoes it; Diagnostician tries the next hypothesis, max 3 | Resolved or escalated |
| 8 | Cascading failure across services | Alerts grouped on the dependency graph into one parent incident, also when the upstream service alerts later, while the first is watched, and for five minutes after its fix, while the symptoms settle; upstream cause fixed first | Resolved |
| 9 | Two incidents on the same service | Service lock queues the second until the first is over. If the first changed the service: healthy again → resolved without acting; still bad → diagnosed again | Resolved |
| 10 | Approval rejected or timed out | Next plan, or page the next on-call person | Escalated |
| 11 | Symptom returns after resolution | Watch as in 4: the tail of the outage changes nothing. Still there: reopen; mark the earlier fix ineffective | Back to triage |
| 12 | Missing telemetry | Open an "observability degraded" incident instead of guessing | Escalated |
| 13 | Prompt injection in logs, tool output or past incidents | Quarantine the evidence; block write actions; a cause only text claims is not acted on | Escalated |
| 14 | LLM provider outage | Gateway falls back to another model; if all fail, rules-only mode | Continues, degraded |
| 15 | Sentinel crashes mid-incident | The next pod, or the one on standby, takes the lease and resumes from the last checkpoint; no action runs twice; a person's answer is stored before it is used | Continues |
| 16 | Tool timeout or API error | Retry with backoff, then circuit breaker; report tool degraded | Continues or escalated |

## Risk tiers

| Tier | Examples | Rule |
| --- | --- | --- |
| Safe | Read-only queries, restart one pod of a replicated service | Auto-execute after Policy Guard |
| Risky | Scale up/down, restart a whole deployment, feature-flag change | Human approval |
| Dangerous | Rollback a release, config change, anything touching data | Human approval + GitOps pull request |

## Today → v2 mapping

Per-component keep / refactor / rebuild / remove decisions are in `docs/v2/STACK.md`.
