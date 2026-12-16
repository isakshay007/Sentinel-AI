# Sentinel AI v2 — plan

Status: `[ ]` not started · `[~]` in progress · `[x]` done. Work top to bottom; one task at a time.
Each phase has its own branch. A phase is done only when every exit check passes.

Target: about 31 weeks at ~15 hours/week, starting 2027-01-04.
Architecture and agent flows: `docs/v2/ARCHITECTURE.md`.

---

## Phase 0 — Foundation (branch `v2/foundation`)

- [x] P0-T1 Add CLAUDE.md, v2 plan, architecture, workflow, ADR and task templates, progress log
- [x] P0-T2 Add `.githooks/commit-msg` that rejects AI attribution; project Claude settings and commands

Exit: a new Claude session can read CLAUDE.md and start P1-T1 without asking what to do.

---

## Phase 1 — Credibility (branch `v2/phase-1-credibility`, 2027-01-04 → 01-24)

- [ ] P1-T1 Move to `pyproject.toml` + uv; remove unused packages from requirements; pin versions
- [ ] P1-T2 Ruff + mypy + pre-commit config; fix or baseline existing violations
- [ ] P1-T3 pytest for every MCP tool (mock Prometheus/Loki/Docker), approval locking, agent state transitions
- [ ] P1-T4 Testcontainers Postgres for DB and approval tests
- [ ] P1-T5 GitHub Actions: lint, types, tests, Docker build on every pull request
- [ ] P1-T6 Wire the official A2A SDK between agents over HTTP **or** remove A2A/CrewAI claims (ADR decides)
- [ ] P1-T7 Lock CORS to the frontend origin; one-page threat model in `docs/security/THREAT_MODEL.md`
- [ ] P1-T8 README pass: every claim matches the code; "planned" for everything else

Exit: CI green on every PR; ≥ 70% line coverage on `agents/`, `mcp_servers/`, `backend/`; README audited.

---

## Phase 2 — GCP and Kubernetes (branch `v2/phase-2-gcp`, 01-25 → 02-21)

- [ ] P2-T1 Terraform: project, IAM, budget alerts, GKE Autopilot, Cloud SQL, Artifact Registry, Secret Manager
- [ ] P2-T2 Deploy the OpenTelemetry Demo to GKE; SLOs defined for its key services
- [ ] P2-T3 Chaos Mesh experiments replacing the custom chaos endpoints (same 5 fault types + bad deploy)
- [ ] P2-T4 Rewrite InfraMCP on the Kubernetes API with a scoped service account; remove `docker.sock`
- [ ] P2-T5 Helm chart for Sentinel; GitHub Actions deploys via Workload Identity Federation
- [ ] P2-T6 Frontend on Cloud Run behind Identity-Aware Proxy
- [ ] P2-T7 Runbook: rebuild the whole environment from scratch

Exit: `terraform destroy && terraform apply` + one deploy workflow rebuilds everything; no keys in CI.

---

## Phase 3 — Agent architecture v2 (branch `v2/phase-3-agents`, 02-22 → 03-21)

Implements the 8-agent state machine in `docs/v2/ARCHITECTURE.md`.

- [ ] P3-T1 Incident state machine + Incident Commander (LangGraph supervisor) with Postgres checkpointer
- [ ] P3-T2 Triage agent: alert grouping, service dependency graph from traces, severity, maintenance calendar
- [ ] P3-T3 Diagnostician v2: ranked hypotheses with evidence, parallel sub-investigations, alternatives ruled out
- [ ] P3-T4 Strategist v2: 2–3 plans each with risk tier, blast radius, rollback step, verification check
- [ ] P3-T5 Policy Guard: policy as code (freeze windows, risk tiers, rate limits, per-service lock), injection check
- [ ] P3-T6 Executor v2: dry-run, idempotency keys, Kubernetes actions, GitOps rollback pull requests
- [ ] P3-T7 Verifier: before/after SLO comparison, undo on regression, max-3 retry loop
- [ ] P3-T8 Scribe: Slack updates, incident timeline, postmortem draft written to memory
- [ ] P3-T9 Escalation: on-call handover package, approval timeout, paging chain; reopen-on-recurrence
- [ ] P3-T10 Self-failure handling: LLM fallback + rules-only mode, tool retries + circuit breaker, crash resume

Exit: each of the 16 situations in ARCHITECTURE.md has an automated test that drives it end to end.

---

## Phase 4 — Data platform and classical ML (branch `v2/phase-4-ml`, 03-22 → 05-02)

- [ ] P4-T1 OTel Collector → Pub/Sub → BigQuery telemetry stream
- [ ] P4-T2 PySpark on Dataproc Serverless over LogHub + own logs; dbt feature tables with tests
- [ ] P4-T3 Anomaly detection: Isolation Forest baseline → PyTorch LSTM autoencoder; replaces threshold `detect_anomaly`
- [ ] P4-T4 LightGBM incident-type classifier (Triage prior) + time-to-recover regression
- [ ] P4-T5 Drain3 + k-means log template clustering, surfaced in the console
- [ ] P4-T6 Agent Platform (Vertex AI) Pipeline: validate → train → evaluate → register → gated deploy
- [ ] P4-T7 Evidently drift job + model cards for every model

Exit: the Watcher runs on ML detectors only; retraining is one pipeline run; lineage visible in ML Metadata.

**Checkpoint: classical ML + MLOps story complete.**

---

## Phase 5 — Real evals (branch `v2/phase-5-evals`, 05-03 → 06-06)

- [ ] P5-T1 Scenario generator: fault type × service × intensity, 100+ scenarios, ground truth from the injection
- [ ] P5-T2 Metrics: detection rate, time to detect, root-cause accuracy, time to recover, unsafe-action rate, cost per incident
- [ ] P5-T3 Baselines: thresholds-only and single-agent; 3 runs per scenario for variance
- [ ] P5-T4 Stronger judge model; 50 hand-labeled scenarios; report judge agreement
- [ ] P5-T5 Record/replay subset in CI; fail the build if scores drop
- [ ] P5-T6 Eval report page in the console

Exit: `docs/v2/reports/eval-<date>.md` with numbers vs baselines; CI gate active.

---

## Phase 6 — Observability and SLOs for Sentinel (branch `v2/phase-6-ops`, 06-07 → 07-04)

- [ ] P6-T1 OpenTelemetry GenAI spans for every agent step and tool call → Cloud Trace + Langfuse
- [ ] P6-T2 SLOs: p95 time to detect, p95 time to diagnosis, API availability; burn-rate alerts
- [ ] P6-T3 LiteLLM gateway: Gemini + Claude fallbacks, per-environment budgets, cost per incident
- [ ] P6-T4 Game day 1: LLM provider outage + backend crash mid-incident; postmortem in `docs/postmortems/`

Exit: every FedEx JD line is covered (see the coverage table in the v2 doc).

**Checkpoint: apply for AI Engineer roles.**

---

## Phase 7 — Post-training and inference (branch `v2/phase-7-posttrain`, 07-05 → 08-15)

- [ ] P7-T1 Trajectory collection and SFT dataset from successful incidents
- [ ] P7-T2 SFT with LoRA on a small open model
- [ ] P7-T3 GRPO with verifiable rewards: service restored, correct root cause, no unsafe action
- [ ] P7-T4 vLLM on GKE behind GKE Inference Gateway; TTFT and cost per incident
- [ ] P7-T5 Report: base vs SFT vs GRPO vs frontier on quality, latency, cost

---

## Phase 8 — Hardening and launch (branch `v2/phase-8-launch`, 08-16 → 09-05)

- [ ] P8-T1 GKE Agent Sandbox for agent-written diagnostic scripts
- [ ] P8-T2 Model Armor + Sensitive Data Protection on every LLM input; injection tests via logs, tool outputs, runbooks
- [ ] P8-T3 Argo Rollouts canary for Sentinel's own releases; game day 2 with a bad release
- [ ] P8-T4 Final README with real metrics, architecture diagram, 3-minute demo video, long-form write-up
