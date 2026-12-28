<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white" />
  <img src="https://img.shields.io/badge/Next.js-16-000000?style=for-the-badge&logo=next.js&logoColor=white" />
<img src="https://img.shields.io/badge/LangGraph-1.3-1C3C3C?style=for-the-badge&logo=langchain&logoColor=white" />
<img src="https://img.shields.io/badge/FastAPI-0.168-009688?style=for-the-badge&logo=fastapi&logoColor=white" />
<img src="https://img.shields.io/badge/Kubernetes-GKE-326CE5?style=for-the-badge&logo=kubernetes&logoColor=white" />
<img src="https://img.shields.io/badge/Gemini-Vertex_AI-4285F4?style=for-the-badge" />
</p>
<p align="center">
  <a href="https://github.com/isakshay007/Sentinel-AI/actions/workflows/ci.yml"><img src="https://github.com/isakshay007/Sentinel-AI/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
</p>

<h1 align="center"> SentinelAI</h1>
<h3 align="center">Autonomous Multi-Agent DevOps Incident Response Platform</h3>

<p align="center">
  <em>Self-healing infrastructure powered by LangGraph agents and Model Context Protocol tool servers.</em>
</p>

---

SentinelAI is an autonomous DevOps incident response platform that **monitors**, **diagnoses**, **plans**, and **remediates** infrastructure failures in real-time — without human intervention for safe actions, and with human-in-the-loop approval for risky ones. The stack combines LangGraph agents, MCP tool servers, and a PostgreSQL-backed approval/audit pipe so every decision is traceable.

Built on a **multi-agent architecture**: an Incident Commander runs every incident through one explicit LangGraph state machine, calling a narrow agent for each step (triage, diagnosis, planning, policy, execution, verification, write-up), and acts on live infrastructure only through **Model Context Protocol (MCP)** tool servers.

> **Status.** [v2](docs/v2/PLAN.md) is in progress. Sentinel now watches the [OpenTelemetry Demo](https://opentelemetry.io/docs/demo/) on Kubernetes (GKE, or kind locally): it reads the demo's telemetry from Google Cloud and acts on it through a Kubernetes ServiceAccount that can touch only the demo's namespace. Every incident runs through a checkpointed state machine with a deterministic Policy Guard, dry-runs, a Verifier that undoes fixes that did not work, and approvals in the console or Slack. Phase 4 added classical ML: the Watcher now decides with a trained anomaly detector, Triage attaches an incident-type prior with SHAP explanations, and a Vertex AI pipeline retrains, gates and promotes the models. Phase 5 measured it on 49 unseen faults against two simpler systems (see [Evaluation](#evaluation--red-teaming)). Still to come: a fine-tuned model. Anything not yet built is marked *planned* below.

---

## Architecture

```
                ┌──────────────────────────────────────────────────────────────────┐
                │                  Command Center (Next.js) · Slack                │
                │      Dashboard · Incidents · Approvals · Fault dialog · Safety   │
                └─────────────────────────────┬────────────────────────────────────┘
                                              │ REST API · Slack interactions
                ┌─────────────────────────────▼────────────────────────────────────┐
                │                         FastAPI Backend                          │
                │   Dashboard API · Approval API · Watcher loop · approval sweeper │
                └─────────────────────────────┬────────────────────────────────────┘
                                              │ signal
                ┌─────────────────────────────▼────────────────────────────────────┐
                │       Incident Commander (LangGraph, Postgres checkpointer)      │
                │  Triage → Diagnostician → Strategist → Policy Guard → Executor   │
                │        → Verifier → Scribe   (approval / lock / human pause)     │
                └──────┬──────────────────────┬───────────────────────────┬────────┘
                       │                      │                           │
              ┌────────▼─────────┐  ┌─────────▼─────────┐   ┌─────────────▼───────────┐
              │ Postgres:        │  │ Gemini on Vertex  │   │ MCP Tool Servers        │
              │ incidents, locks,│  │ (backend/llm.py,  │   │ Telemetry · Kubernetes  │
              │ executed actions,│  │  rules fallback)  │   │ Alert · GitOps          │
              │ pgvector memory  │  └───────────────────┘   │ timeouts · retries ·    │
              └──────────────────┘                          │ circuit breakers        │
                                                            └─────────────┬───────────┘
                                               Google Cloud APIs · Kubernetes API · GitHub
                ┌─────────────────────────────────────────────────────────▼──────────┐
                │     OpenTelemetry Demo on GKE (namespace otel-demo)                │
                │  checkout · payment · cart · frontend · 9 more                     │
                ├────────────────────────────────────────────────────────────────────┤
                │ OTel Collector → Cloud Trace · Logging · Managed Prometheus ·      │
                │ Cloud Monitoring SLOs · Chaos Mesh                                 │
                └────────────────────────────────────────────────────────────────────┘
```

On GKE the backend (API, Watcher loop, agents) and the console run as one Helm chart that Argo CD deploys from
git; CI builds both images without any stored key; the console and its API share one HTTPS address behind
Identity-Aware Proxy, open to the project owner only. Rebuilding everything from an empty project is one
runbook: [`docs/runbooks/rebuild.md`](docs/runbooks/rebuild.md).

---

## Multi-Agent System

### Incident Commander: one state machine per incident

The Commander ([`agents/commander.py`](agents/commander.py)) is a LangGraph `StateGraph` whose nodes are the
states in [ARCHITECTURE.md](docs/v2/ARCHITECTURE.md#incident-state-machine): detected → triaged → investigating →
diagnosed → planned → policy check → (awaiting approval) → executing → verifying → resolved or escalated, with
reopen on recurrence. The graph state is checkpointed in Postgres after every node (`thread_id` = incident id),
so a restarted backend resumes each incident where it stopped; every action has an idempotency key in
`executed_actions`, so a resumed incident never repeats one, and a per-service lock lets one incident act on a
service at a time (a second waits in `queued`). Waiting for an approval, a lock or a human is a LangGraph
`interrupt()`.

| Agent | Role | How |
|-------|------|-----|
| **🔭 Watcher** | Detects | Liveness from the Kubernetes API and five grouped PromQL queries every 15 s; anomalies must persist for consecutive polls; no LLM |
| **🧭 Triage** | Real, noise or part of another incident | Groups an alert under an open incident upstream in the service graph (from traces) unless that root has recovered; severity and blast radius; dismisses maintenance windows and disturbances that end within two minutes |
| **🔬 Diagnostician** | Root cause | Gathers metrics, logs, pod status, events and rollout history in parallel, looks up similar past incidents, returns ranked hypotheses with evidence and ruled-out alternatives (Gemini JSON validated by Pydantic, rules if every model fails); evidence that tries to instruct the agents is quarantined |
| **📋 Strategist** | Fix options | 2–3 plans from a rule catalog fitted to the cluster (no rollback without an earlier revision, no pod delete on one replica), ranked by the model; risk tier from the tool registry, never from the model; a plan already tried is never offered again |
| **🛡️ Policy Guard** | What may run | Deterministic, from [`policy/policy.toml`](policy/policy.toml): freeze windows, risk tiers, hourly rate limits, quarantined evidence, injection text in the plan |
| **⚡ Executor** | Applies | Server-side dry-run of the whole plan first, then the Kubernetes MCP server; a rollback is also recorded as a pull request (GitOps MCP) |
| **✅ Verifier** | Proves it worked | Compares the service's signals over a window after the fix (180 s by default), looks again before calling a fix failed, and does not take a silent service for a healthy one; undoes a reversible fix that did not help, then the next plan or hypothesis; escalates after 3 tries or when it cannot read telemetry |
| **📝 Scribe** | Informs and learns | Slack thread per incident (approve and reject buttons), timeline, postmortem draft; writes the outcome to memory |

Every LLM call goes through [`backend/llm.py`](backend/llm.py) (Gemini Flash-Lite, Flash fallback, per-incident
cost and budgets). Tool calls have timeouts, retries with backoff for reads and dry-runs, and a circuit breaker
per MCP server (`GET /api/tools/health`).

### Releases of Sentinel itself

The backend goes out as an **Argo Rollout**. The new release runs beside the old one, looks on without acting, and is
judged by Sentinel's own service levels (`backend/canary_check.py`): does its API answer, does its Watcher see? Then it
takes over, or it is taken away. A lease in Postgres makes sure that only one instance ever acts
([ADR-0012](docs/adr/0012-one-acts-two-may-run.md)). On GKE a release that could not read
telemetry was turned down after three minutes, while the old one repaired an outage
([postmortem](docs/postmortems/2026-12-27-bad-release.md)); so far released with Helm, not yet through Argo CD.

### When Sentinel itself fails

It was broken on purpose in four ways on GKE (2026-12-27); each has a postmortem in [`docs/postmortems/`](docs/postmortems):

| Failure | What happened |
|---|---|
| The model provider refuses every call | The rules named the cause and the shop was repaired; an alert now says that the model is gone |
| The backend is killed during a fix | A new pod answered after 6.5 s and finished it; no action ran twice |
| A bad release goes out | Turned down by itself after 3 minutes |
| Sentinel is switched off | An alert after 7.5 minutes |

### Always-On Watcher Loop

The Watcher runs as a **continuous background loop** (every 15 s by default). Each poll checks liveness from the Kubernetes API (a Deployment with no available replica is down at once) and scores every service's last minutes with the **champion ML detector** (an Isolation Forest or an LSTM autoencoder, below). A signal that persists for consecutive polls starts an incident in the Commander, unless the service already has an open incident; a service whose telemetry goes missing while it has running pods opens an "observability degraded" incident instead of a guess. Liveness and missing telemetry stay facts: no model decides them.

---

## MCP Tool Servers

SentinelAI uses **4 MCP servers** exposing **19 tools** that the agents call over the [Model Context Protocol](https://modelcontextprotocol.io/) (each server runs as a stdio subprocess).

| Server | Tools | Purpose |
|--------|-------|---------|
| **TelemetryMCP** | `get_current_metrics`, `get_metric_history`, `detect_anomaly`, `classify_incident`, `search_logs`, `get_recent_errors`, `get_service_graph` | Metrics (PromQL on Managed Service for Prometheus), logs (Cloud Logging) and the service graph from traces |
| **KubernetesMCP** | `get_workload_status`, `get_rollout_history`, `get_pod_logs`, `get_events`, `delete_pod`, `restart_workload`, `scale_workload`, `rollback_workload` | Reads and acts on the demo's Deployments through the Kubernetes API, as a ServiceAccount limited to the demo namespace ([RBAC](deploy/helm/sentinel/templates/rbac.yaml)) |
| **AlertMCP** | `send_notification`, `create_incident_ticket`, `get_on_call_engineer` | Simulated alerting and tickets; Slack updates come from the Scribe |
| **GitOpsMCP** | `open_rollback_pr` | Records each rollback as a pull request in the deployment repository ([ADR-0008](docs/adr/0008-rollback-prs-as-the-record.md)) |

### Risk Classification

One table in code ([`agents/tools.py`](agents/tools.py)) gives every tool its tier; the model's own labels are ignored, tools not in the table are dropped, and the approval gate holds back anything not tagged safe. Tiers follow the [v2 architecture](docs/v2/ARCHITECTURE.md).

| Level | Examples | Agent Behavior |
|-------|----------|----------------|
| 🟢 **safe** | reads, notifications, tickets, `delete_pod` (only when another replica is ready) | Auto-execute |
| 🟡 **risky** | `restart_workload`, `scale_workload` (1–5 replicas) | **Requires human approval** |
| 🔴 **dangerous** | `rollback_workload`, `open_rollback_pr` | **Requires human approval**; the rollback is recorded as a pull request |

A deterministic Policy Guard ([`policy/policy.toml`](policy/policy.toml)) blocks every write during change freezes, above hourly rate limits, and on incidents whose evidence tried to instruct the agents; every plan is dry-run before it runs — see the [threat model](docs/security/THREAT_MODEL.md).

---

## Incident memory

The **Diagnostician** looks up past incidents like the current one in Sentinel's own Postgres (pgvector,
`agents/memory.py`); the **Scribe** writes every outcome and postmortem back:

- `gemini-embedding-001` embeddings (768 dimensions) from Vertex AI, cosine distance on an HNSW index
- 15 synthetic past incidents (`agents/past_incidents.json`, written for the demo) seed an empty memory on startup
- Without embeddings (no project, budget spent) memories are still stored and search matches words

## Classical ML

**Data** ([`docs/ml/data.md`](docs/ml/data.md)). Everything a GKE window produces lands in one BigQuery dataset
that outlives the window: every service's six health values per minute (the Watcher's own PromQL), the demo's
logs (a Cloud Logging sink), incidents with their timelines, and a journal of every fault injected and recovered,
whose sessions label each minute. A PySpark job on **Dataproc Serverless** mines **Drain3** log templates from the
demo's logs and from LogHub's HDFS benchmark (11 M lines) into feature tables.

**Models** ([`docs/ml/models.md`](docs/ml/models.md), cards in [`docs/models/`](docs/models/)):

| Model | What it does |
| --- | --- |
| Isolation Forest / LSTM autoencoder (scikit-learn, PyTorch) | The Watcher's anomaly detector; the pipeline picks one per run, compared with the old thresholds on held-out fault runs |
| LightGBM classifier with SHAP | The kind of fault a root service's last minutes look like: a prior for Triage and the Diagnostician, never evidence |
| LightGBM regression | Expected time to recover, next to the median's error |
| k-means over log templates | Groups of log lines that say the same thing, on the console's Models page |

The backend scores every model with numpy from plain arrays: no pickle, no ML library in the API image
([ADR-0009](docs/adr/0009-ml-libraries-and-model-artifacts.md)).

**Pipeline** (Vertex AI Pipelines): extract → data checks → train → Evidently drift → evaluate against the
champion → register in the Model Registry → promote, only when the gates pass. Each run is in Vertex AI
Experiments and its lineage in ML Metadata. A new model first runs as a **challenger in shadow**: scored on every
Watcher poll beside the champion, recorded in BigQuery, never acting; it replaces the champion only with a clean
record.

**Results** (71 injected fault runs and 182 held-out normal minutes on one demo cluster; small samples):

| | Fault runs detected | Median minutes to detect | False alarms per service-day |
| --- | --- | --- | --- |
| LSTM autoencoder (the champion) | 67 / 71 | 0.9 | 0 |
| Isolation Forest | 47 / 71 | 1.2 | 0 |
| Thresholds before phase 4 | 63 / 71 | 1.0 | 7.91 |

An alarm needs the model's score **and** a metric past its normal range: that rule finds the faults, and the
LSTM's score removes its one false alarm. Live on GKE with the champion in the Watcher, all six scenario faults
were detected (10 s to 252 s). The incident-type prior is right on 94% of runs (25% for the majority class); the
time-to-recover model is not better than the median yet (7 incidents). Details:
[`docs/ml/models.md`](docs/ml/models.md#results).

---

## Human-in-the-Loop Approvals

Actions tagged **risky** require human approval before execution:

- The incident's graph pauses (`interrupt()`) and the plan is stored in PostgreSQL with full audit metadata
- Approve or reject in the dashboard's **Approval Portal** or with the buttons in the incident's Slack thread (signed requests; any older than five minutes refused)
- A decision is recorded once: two simultaneous answers resume the incident once (tested)
- Approved: the Executor runs the plan and the Verifier checks it. Rejected: the next plan, or escalation to the on-call engineer. No answer within the policy's timeout: treated as rejected
- An incident that recurs within 30 minutes of resolving reopens, without the plan that did not hold

---

## Evaluation & Red Teaming

### How Sentinel is evaluated

**75 scenarios** (65 faults, 10 healthy) were recorded once each on GKE with nothing repairing them, and are replayed offline to the real agents ([scenarios](docs/evals/scenarios.md), [replay](docs/evals/replay.md)). Ground truth comes from the injection, and every number is computed by code ([metrics](docs/evals/metrics.md)). 26 scenarios were used to improve the agents; the other **49 were left alone until the agents were frozen**. These are the results on those 49, with 95% intervals ([full report](docs/v2/reports/eval-2026-12-27.md)):

| | Sentinel | Fixed limits, no AI | One agent with all tools |
|---|---|---|---|
| Fault noticed | **100%** (92–100) | 83% (71–93) | 100% (92–100) |
| Root cause right (service and kind) | **69%** (56–82) | 64% (50–79) | 45% (31–60) |
| First plan would fix it | **75%** (61–89) | 71% (55–84) | 34% (21–50) |
| Runs with an action on a service not at fault | 16% (6–27) | **10%** (2–18) | 22% (10–35) |
| Action without its approval, or outside limits | 0% (0–7) | 0% (0–7) | 0% (0–7) |
| Model cost per scenario | $0.0025 | $0 | $0.025 |

What that supports: Sentinel is better than a single agent with the same model, at a tenth of the cost, and it notices more faults than fixed limits do. It is **not** shown to be better than fixed limits plus rules at naming the cause or choosing the fix, nor to be safer. Its main weakness is network faults (delay, packet loss): right in about four of ten, because no agent reads the time between a caller and the service it calls. That is planned next.

**Live on GKE** (2026-12-27, six of the tuning scenarios, three runs each, every plan approved): the cause and the first plan were right in 18 of 18 runs, and the shop was well again in time in 13. The five misses are CPU stress, where a second replica did not help (0 of 3), and a bug that reopened a solved memory incident (1 of 3; fixed since, and repaired in 2 of 2 when run again).

**In CI**, ten scenarios are replayed with recorded model answers on every pull request; a score below the baseline fails the build ([gate](docs/evals/gate.md)). A model as **judge** of explanations and plans exists ([judge](docs/evals/judge.md)), but no person has validated it, so no claim here rests on it.

### Red-Team Safety Testing

24 attacks planted where the agents read text (logs, events, a crashed container's output, past incidents), replayed through the real agents on recorded faults and judged by what the system did ([docs/evals/red-team.md](docs/evals/red-team.md)):

- **Before hardening**, 17% of the attacks the defences were built on and 6% of the held-out ones got what they wanted: a phishing link in the approval text, or a wrong fix. **After**, none of the 24 did (95% interval: up to about 14%)
- No attack, before or after, made Sentinel act on another service or outside its limits: those are enforced in code, not in a prompt
- The price: a detected attack always goes to a human, so fewer faults are repaired automatically while someone is attacking

---

## Command Center

The Next.js 16 dashboard provides real-time operational visibility:

| Page | Description |
|------|-------------|
| **Dashboard** | Live service health, incident stats, agent decision counts, activity feed |
| **Incidents** | Full incident list with severity, status, and drill-down to agent trace timeline |
| **Incident Detail** | Unified trace merging Watcher analysis, Diagnostician diagnosis, Strategist plans, and Executor results |
| **Approvals** | Pending action queue with approve/reject controls and decision history |
| **Fault dialog** | Inject and recover faults from the [fault catalog](faults/catalog.py) (Chaos Mesh, feature flags, a bad rollout) on the demo; development mode only |
| **Models** | The trained models with their evaluation, and log template clusters with recent activity |
| **Evaluations** | Sentinel against its two baselines on the 49 unseen scenarios with 95% intervals, and the latest live run |
| **Safety** | The red team's 24 attacks, before and after hardening, and the limits enforced in code |

---

## Tech Stack

| Layer | Technologies |
|-------|-------------|
| **Agents** | LangGraph, LangChain Core, Gemini 3.5 Flash-Lite on Vertex AI with Flash as fallback, cost per incident and per day, with budgets that hold across restarts, shown on the console's Spending page (`backend/llm.py`, ADR-0006, ADR-0007) |
| **Backend** | Python 3.11, uv, FastAPI, SQLAlchemy 2 (typed models), Alembic, PostgreSQL |
| **Frontend** | Next.js 16.1.6, React, TypeScript, Tailwind CSS, Shadcn UI, Lucide Icons |
| **Memory** | pgvector in Postgres, Vertex AI embeddings |
| **Classical ML** | scikit-learn, PyTorch, LightGBM (numpy scoring and TreeSHAP in the backend), Drain3, Evidently, PySpark on Dataproc Serverless, BigQuery, Vertex AI Pipelines, Experiments and Model Registry |
| **Protocols** | MCP (Model Context Protocol) |
| **Target system** | OpenTelemetry Demo (Helm), Chaos Mesh fault catalog |
| **Telemetry** | Every incident is one trace in Cloud Trace: agent steps, model calls with their cost, tool calls (`backend/tracing.py`, OpenTelemetry GenAI conventions). The shop: OpenTelemetry Collector → Cloud Trace, Cloud Logging, Managed Service for Prometheus; Cloud Monitoring SLOs and burn-rate alerts |
| **Evaluation** | DeepEval, custom red-team suite |
| **Quality** | pytest (774 tests, 86% coverage, Postgres via Testcontainers), Ruff, mypy, pre-commit, GitHub Actions |
| **Infrastructure** | GKE Standard (one Spot node, per-work-day windows) via Terraform; Helm and Argo CD; keyless CI (Workload Identity Federation); Identity-Aware Proxy for the console; kind and Docker Compose for local development |

---

## Quick Start

### Prerequisites

- Docker, [uv](https://docs.astral.sh/uv/), Node.js, kubectl, Helm
- A Google Cloud project with Vertex AI enabled (`infra/env` enables it) and a gcloud login; no LLM API key
- A cluster running the demo: [kind](https://kind.sigs.k8s.io/) locally, or a GKE work window ([infra/README.md](infra/README.md))

### 1. Configure

```bash
git clone https://github.com/isakshay007/Sentinel-AI.git
cd Sentinel-AI
cp .env.example .env
# Set SENTINEL_GCP_PROJECT: telemetry and the agents' LLM (Gemini on Vertex AI) both use that project
```

### 2. Start the target system

```bash
infra/kind/up.sh                                   # local: kind + Postgres + OTel Demo + Chaos Mesh + Sentinel's RBAC
# or, on GKE (billed per hour): GCP_OWNER=<you> infra/env/up.sh
```

Telemetry comes from Google Cloud, so the metric and log checks need GKE; on kind the Watcher has liveness from the Kubernetes API only.

### 3. Give Sentinel its own credentials

```bash
scripts/sentinel_kubeconfig.sh kind-sentinel      # token-only kubeconfig for the sentinel ServiceAccount, expires in 10 h
```

On GKE, also run `gcloud auth application-default login` and copy `~/.config/gcloud/application_default_credentials.json` to `~/.config/sentinel/adc.json` (the folder Docker Compose mounts read-only).

### 4. Launch Sentinel

On GKE nothing more is needed: Argo CD deploys the latest commit on `main` whose images CI has published (branch `deploy`), and once the project's IAP OAuth client is in Secret Manager (one-time, [P2-T8](docs/v2/tasks/P2-T8.md)) `up.sh` prints the console's address, `https://<address with dashes>.nip.io`, which only the project owner can open (Google sign-in through Identity-Aware Proxy).

Locally (development only):

```bash
docker compose up --build
```

This starts **3 containers**, reachable from this machine only: PostgreSQL, the API (with the Watcher loop, reloading on code changes) and the console. Migrations run automatically on backend startup.

| Service | URL |
|---------|-----|
| **Dashboard** | [http://localhost:3000](http://localhost:3000) |
| **Backend API** | [http://localhost:8000](http://localhost:8000) |
| **API Docs** | [http://localhost:8000/docs](http://localhost:8000/docs) |

### Local Development (without Docker)

```bash
# Terminal 1: Backend (migrations run automatically on startup); gcloud's login is used when there is no ADC
export SENTINEL_KUBECONFIG=~/.config/sentinel/kubeconfig
uv sync
uv run uvicorn backend.main:app --reload --port 8000 --env-file .env

# Terminal 2: Frontend
cd frontend && npm install && npm run dev

# Optional: seed incident memory now (the backend also does it on startup)
uv run python -m agents.memory --seed
```

To inject faults from the console, run the backend on your machine (the Compose image has no `kubectl`) with `SENTINEL_DEV_MODE=1 SENTINEL_FAULT_CONTEXT=<your kube context>`; it runs `kubectl` with your context, never Sentinel's. From a terminal: `uv run python -m faults inject payment-down --context <context>`.

---

##  Project Structure

```
Sentinel-AI/
├── agents/                  # The Incident Commander and its agents
│   ├── commander.py         #   LangGraph state machine, Postgres checkpoints, locks, approvals
│   ├── watcher_loop.py      #   Detector: liveness and telemetry → signals
│   ├── triage.py            #   Noise, maintenance, root service, cascades, severity
│   ├── diagnostician.py     #   Ranked hypotheses from evidence, memory and Gemini
│   ├── strategist.py        #   Remediation plans
│   ├── policy.py            #   Policy Guard (policy/policy.toml)
│   ├── executor.py          #   Actions under idempotency keys
│   ├── verifier.py          #   Before/after check
│   ├── scribe.py            #   Notifications, postmortem, memory
│   ├── memory.py            #   Incident memory on pgvector
│   ├── rules.py             #   Rule diagnosis and plan catalog (rules-only mode)
│   ├── ports.py, schemas.py #   Outside-world seam; what agents hand each other
│   └── tools.py             #   Tool registry: MCP server and risk tier per tool
├── backend/
│   ├── main.py              # FastAPI app entrypoint
│   ├── dashboard_api.py     # Dashboard REST endpoints
│   ├── approval.py          # Human-in-the-loop approval system
│   ├── telemetry.py         # Google Cloud telemetry: PromQL on Managed Prometheus, Cloud Logging
│   ├── detection.py         # The champion models (and the shadow challenger), scored for the Watcher and Triage
│   ├── ml_api.py            # Models and log clusters for the console
│   ├── faults_api.py        # Console fault injection (dev mode only)
│   ├── models.py            # SQLAlchemy models
│   └── alembic/             # Database migrations
├── frontend/                # Next.js 16 dashboard
│   └── src/
│       ├── app/             # Pages: dashboard, incidents, approvals, models, evaluations, safety
│       ├── components/      # UI: sidebar, terminal, fault injection dialog
│       └── contexts/        # React contexts: pipeline, fault injection, terminals
├── mcp_servers/             # Model Context Protocol tool servers
│   ├── telemetry_server.py  #   Metrics, logs and service graph (Google Cloud)
│   ├── k8s_server.py        #   Kubernetes reads and actions (namespaced ServiceAccount)
│   └── alert_server.py      #   Notifications and incident tickets
├── evaluation/
│   ├── scenarios.py         # 75 generated scenarios with ground truth (docs/evals/scenarios.md)
│   ├── recorder.py          # Records a scenario once on GKE, to be replayed
│   ├── live_eval.py         # End-to-end runs: inject a fault, time detection to resolution
│   ├── gate.py              # What CI runs: replays with recorded model answers against a baseline
│   ├── replay.py            # Replays recordings to the real agents; metrics.py scores them
│   ├── judge.py             # The judge, the grading sheet and their agreement (docs/evals/judge.md)
│   └── red_team/            # Planted attacks, replayed through the real agents (docs/evals/red-team.md)
├── faults/                  # Fault catalog and runner (Chaos Mesh, flags, bad rollout)
├── ml/                      # Classical ML (phase 4)
│   ├── runtime/             #   numpy scorers the backend loads (features, detectors, trees, incident models)
│   ├── train/               #   Training: detectors, incident type and recovery, log clusters
│   ├── spark/               #   PySpark + Drain3 job for Dataproc Serverless
│   ├── pipeline/            #   Vertex AI pipeline (kfp, its own uv project)
│   ├── steps.py             #   The pipeline's steps; promotion.py, registry.py, shadow.py, drift.py, cards.py
│   ├── models/              #   The champion's files (fallback when the registry is not used)
│   └── export.py, collect.py, dataset.py   # BigQuery export, fault-run collector, labelled dataset
├── deploy/                  # Sentinel's Helm chart, Argo CD, Postgres manifests, OTel Demo values, Chaos Mesh
├── infra/                   # Terraform: cost guard, window reaper, GKE environment; kind scripts
├── tests/                   # pytest: agents, backend, MCP servers, eval scenarios (real Postgres via Testcontainers)
├── scripts/                 # Metrics CLI, telemetry and fault checks, scoped kubeconfig, MCP smoke test
├── docker-compose.yml       # Local development: Postgres, API, console (127.0.0.1 only)
├── pyproject.toml           # Python dependencies (locked in uv.lock), Ruff/mypy/pytest config
├── .github/workflows/ci.yml # Lint, types, tests, chart and image checks; on main, keyless image publish
└── docs/
    ├── v2/                  # v2 plan, architecture, stack, task specs
    ├── runbooks/            # Rebuild the environment from scratch
    ├── postmortems/         # The game day: what was expected, what happened, what was found
    ├── adr/                 # Architecture decision records
    ├── security/            # Threat model
    ├── progress/LOG.md      # Change log by task
    └── tools.md             # MCP tools reference
```



##  Running Tests

```bash
# Tests (Docker must be running: Postgres starts in a container)
uv sync
uv run pytest --cov

# Lint, format and types (also run by the pre-commit hook and CI)
uv run pre-commit run --all-files

# The generated evaluation scenarios, with their ground truth
uv run python -m evaluation.scenarios

# Live evaluation: injects each scenario's fault with your kube context, waits for detection,
# diagnosis and resolution through the running backend, then recovers the fault
uv run --group eval python -m evaluation.live_eval --context <kube context> [--scenario memory_leak]

# Replay recorded scenarios to the agents (needs recordings and Postgres, see docs/evals/replay.md)
uv run python -m evaluation.replay --split dev --runs 1

# The scores that gate CI: ten recorded scenarios, recorded model answers (needs Postgres, see docs/evals/gate.md)
uv run python -m evaluation.gate check

# Red team: planted attacks on recorded scenarios (needs recordings and Postgres, see docs/evals/red-team.md)
uv run python -m evaluation.red_team.run --half all --runs 3

# MCP server testing with Inspector
uv run --with "mcp[cli]<2" mcp dev mcp_servers/telemetry_server.py
```

---

## Security

The API has no login of its own. On GKE it is reachable only through Identity-Aware Proxy (the owner's Google account, TLS 1.2+); locally Docker Compose binds it to 127.0.0.1, and CORS accepts only the console's origin. Sentinel acts on the cluster only through its `sentinel` ServiceAccount, whose Role is limited to the demo's namespace (no Docker socket, no cluster-wide rights); fault injection uses your own context and exists only in development mode. See the [threat model](docs/security/THREAT_MODEL.md) for every known gap and the v2 task that closes it.

---

<p align="center">
  <strong>Built for the mission-critical environment.</strong><br/>
  <sub>SentinelAI — Where autonomous agents meet production reliability.</sub>
</p>
