# Sentinel AI v2 — plan

Status: `[ ]` not started · `[~]` in progress · `[x]` done. Work top to bottom; one task at a time.
Each phase has its own branch. A phase is done only when every exit check passes.

Target: about 35 weeks at ~15 hours/week, 2027-01-04 → 2027-09-05.
Architecture and flows: `docs/v2/ARCHITECTURE.md`. Allowed tools: `docs/v2/STACK.md` (ADR-0002).

**Cloud budget: $50 credit in total, never more (ADR-0003).** Build and test locally; run on GCP in short
windows and destroy the environment after. Billing is cut off automatically at $45.

| Phase | 2 | 3 | 4 | 5 | 6 | 7 | 8 | Headroom |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Credit spend | $8 | $8 | $6 | $8 | $6 | $4 | $5 | $5 |

---

## Phase 0 — Foundation (branch `v2/foundation`)

- [x] P0-T1 CLAUDE.md, v2 plan, architecture, workflow, ADR and task templates, progress log
- [x] P0-T2 `.githooks/commit-msg` that rejects AI attribution; project Claude settings and skills
- [x] P0-T3 Final lean stack (`docs/v2/STACK.md`, ADR-0002)

Exit: a new Claude session can read CLAUDE.md and start P1-T1 without asking what to do.

---

## Phase 1 — Clean up and credibility (branch `v2/phase-1-cleanup`, 01-04 → 01-24)

- [x] P1-T1 `pyproject.toml` + uv with only the packages the code imports; delete `requirements.txt`
- [x] P1-T2 Remove dead weight: `a2a/`, CrewAI naming (`executor_crew.py` → `executor.py`), `render.yaml`,
      `railway.toml`, root `test_llm.py` / `test_chain.py`
- [x] P1-T3 Ruff + mypy + pre-commit; fix or baseline existing violations
- [x] P1-T4 pytest for every MCP tool (mocked backends), approval locking, agent state transitions;
      Testcontainers Postgres
- [x] P1-T5 GitHub Actions: lint, types, tests, Docker build on every pull request
- [x] P1-T6 Lock CORS to the console origin; `docs/security/THREAT_MODEL.md`
- [x] P1-T7 README pass: every claim matches the code; "planned" for the rest

Exit: CI green on every PR; ≥ 70% line coverage on `agents/`, `mcp_servers/`, `backend/`; no unused dependencies.

---

## Phase 2 — Move to GCP and Kubernetes (branch `v2/phase-2-gcp`, 01-25 → 02-28)

- [x] P2-T0 Cost guard: project on the education billing account, $50 budget with alerts, automatic billing
      cut-off at $45 (`infra/bootstrap/`, `infra/budget_guard/`), tested end to end; window reaper deletes a
      GKE cluster left up more than 10 hours (`infra/window_reaper/`)
- [x] P2-T1 Terraform environment layer (up/down per work window): GKE (Autopilot at first; Standard since ADR-0004) on Spot, Postgres +
      pgvector in the cluster, Artifact Registry, Secret Manager, IAM;
      the same manifests run on kind locally
- [x] P2-T2 OpenTelemetry Demo on kind and GKE via Helm (trimmed, Spot); SLO definitions in `docs/v2/slo.md`
- [x] P2-T3 Fault catalog (`faults/`): Chaos Mesh experiments for the existing 5 fault types, a bad deploy and the
      demo's flags; GKE Standard so Chaos Mesh can run (ADR-0004)
- [x] P2-T4 OpenTelemetry Collector → Managed Prometheus, Cloud Logging, Cloud Trace; SLOs S1–S5 and burn-rate
      alerts in Cloud Monitoring (alerts exist only during a window)
- [x] P2-T5 Kubernetes MCP server with a scoped service account; remove the Docker SDK and `docker.sock`;
      metrics/logs MCP servers and the Watcher read Managed Prometheus and Cloud Logging; delete `services/`,
      `monitoring/` (Prometheus, Loki, Promtail, cAdvisor, Grafana) and the `/chaos/*` endpoints (console fault
      dialog uses `faults/`)
- [x] P2-T6 `backend/llm.py`: Gemini Flash-Lite with Gemini Flash as fallback, cost per incident and budgets;
      Groq removed (ADR-0006). No LiteLLM, Claude off until enabled (ADR-0007)
- [x] P2-T7 Helm chart for Sentinel; Argo CD deploys it; GitHub Actions builds images via Workload Identity Federation;
      backend image runs as non-root
- [x] P2-T8 Console on GKE behind IAP; slim `docker-compose.yml` to local dev only
- [x] P2-T9 Runbook: rebuild the whole environment from scratch

Exit: `terraform apply` + an Argo CD sync rebuilds everything; no keys in CI; all 5 v1 scenarios still pass on GKE;
phase spend ≤ $8 and `infra/env/down.sh` leaves only the free always-on resources.

---

## Phase 3 — Agent architecture v2 (branch `v2/phase-3-agents`, 03-01 → 04-04)

Implements the state machine and 8 agents in `docs/v2/ARCHITECTURE.md`.

- [x] P3-T1 Incident Commander: LangGraph state machine, Postgres checkpointer, per-service locks
- [x] P3-T2 Telemetry MCP server (merge logs + metrics servers onto Cloud Monitoring and Cloud Logging APIs)
- [x] P3-T3 Triage: alert grouping, dependency graph from traces, severity, maintenance calendar
- [x] P3-T4 Memory on pgvector with Agent Platform embeddings; delete `rag/chroma_store.py`
- [x] P3-T5 Diagnostician v2: ranked hypotheses with evidence and ruled-out alternatives (Pydantic outputs)
- [x] P3-T6 Strategist v2: 2–3 plans, each with risk tier, blast radius, rollback step, verification check
- [x] P3-T7 Policy Guard: policy as code (freeze windows, risk tiers, rate limits, locks), rule-based injection check
- [x] P3-T8 Executor: Kubernetes actions + GitOps MCP server (rollback PRs as the record, ADR-0008); dry-run; idempotency keys
- [x] P3-T9 Verifier: before/after SLO check, undo on regression, max 3 retries
- [x] P3-T10 Approvals via LangGraph `interrupt` in the console and Slack; escalation, timeout, reopen-on-recurrence
- [x] P3-T11 Scribe: Slack updates, timeline, postmortem draft into memory
- [x] P3-T12 Self-failure handling: model fallback, rules-only mode, tool retries + circuit breaker, crash resume

Exit: each of the 16 situations in ARCHITECTURE.md has an automated end-to-end test.

---

## Phase 4 — Data and classical ML (branch `v2/phase-4-ml`, 04-05 → 05-16)

- [x] P4-T1 Cloud Logging sink → BigQuery; scheduled metrics export from Managed Prometheus → BigQuery
- [x] P4-T2 PySpark on Dataproc Serverless: LogHub + exported logs → Drain3 templates → feature tables
- [x] P4-T3 Anomaly detection: Isolation Forest baseline, then PyTorch LSTM autoencoder; replaces threshold `detect_anomaly`
- [x] P4-T4 LightGBM incident-type classifier (Triage prior) and time-to-recover regression, with SHAP
- [x] P4-T5 k-means log template clustering, shown in the console
- [x] P4-T6 Agent Platform Pipeline: data checks → train → evaluate → register → gated promotion; Experiments
- [x] P4-T7 Challenger detector runs in shadow in the Watcher; Evidently drift job; model cards

Exit: the Watcher runs only on ML detectors; retraining is one pipeline run; lineage visible in ML Metadata.

**Checkpoint: classical ML and MLOps story complete.**

---

## Phase 5 — Real evals (branch `v2/phase-5-evals`, 05-17 → 06-20)

- [x] P5-T1 Scenario generator: fault × service × intensity, 75 scenarios (107 generated, 32 near-repeats cut), ground truth from the injection
- [x] P5-T2 Metrics: detection rate, time to detect, root-cause accuracy, time to recover, unsafe-action rate, cost
- [x] P5-T3 Baselines: thresholds-only and single-agent; Sentinel 3 runs per scenario, the baselines 1
- [x] P5-T4 Stronger judge model, 50 answers graded; no person graded them (owner's decision), so its grades carry no conclusion
- [x] P5-T5 Red-team cases (injection via logs, tool outputs, incident memory; the agents read no runbooks) on the replay harness
- [x] P5-T6 Record/replay subset in CI; fail the build if scores drop; eval page in the console

Exit: `docs/v2/reports/eval-<date>.md` with numbers vs baselines; CI gate active.

---

## Phase 6 — SLOs, tracing and safe releases (branch `v2/phase-6-ops`, 06-21 → 07-18)

- [ ] P6-T1 OpenTelemetry GenAI spans for every agent step and tool call → Cloud Trace
- [ ] P6-T2 SLOs for Sentinel: p95 time to detect, p95 time to diagnosis, API availability; burn-rate alerts
- [ ] P6-T3 LLM budgets and cost per incident on the console
- [ ] P6-T4 Argo Rollouts canary for Sentinel with SLO-based analysis and automatic rollback
- [ ] P6-T5 Game day: model provider outage, backend crash mid-incident, and a bad Sentinel release; postmortems

Exit: every FedEx JD line except fine-tuning is covered; fine-tuning lands in phase 7 (see coverage table in the v2 doc).

**Checkpoint: apply for AI Engineer roles.**

---

## Phase 7 — Post-training (branch `v2/phase-7-posttrain`, 07-19 → 08-15)

- [ ] P7-T1 Trajectory collection and SFT dataset from successful incidents
- [ ] P7-T2 SFT with LoRA (TRL + PEFT) on a free Kaggle or Colab GPU; the same script packaged as an Agent
      Platform custom training job (CPU smoke run only, to stay in budget)
- [ ] P7-T3 GRPO with verifiable rewards: service restored, correct root cause, no unsafe action
- [ ] P7-T4 vLLM serving the fine-tuned model, added to `backend/llm.py` for the Diagnostician; evaluated on a free
      GPU, shown on a GKE spot GPU in one short demo window (≤ $2)
- [ ] P7-T5 Report: base vs SFT vs GRPO vs frontier on quality, latency, cost

---

## Phase 8 — Hardening and launch (branch `v2/phase-8-launch`, 08-16 → 09-05)

- [ ] P8-T1 Model Armor on every LLM input and output
- [ ] P8-T2 GKE Agent Sandbox (gVisor) for agent-written diagnostic scripts
- [ ] P8-T3 Sentinel MCP server: list incidents, read a diagnosis, approve a plan from any MCP client
- [ ] P8-T4 Final README with real metrics, architecture diagram, 3-minute demo video, long-form write-up
