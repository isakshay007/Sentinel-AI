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

Built on a **multi-agent architecture** using LangGraph state machines: four specialized agents run as one in-process pipeline, each agent's output feeding the next, and act on live infrastructure through **Model Context Protocol (MCP)** tool servers.

> **Status.** [v2](docs/v2/PLAN.md) is in progress. Sentinel now watches the [OpenTelemetry Demo](https://opentelemetry.io/docs/demo/) on Kubernetes (GKE, or kind locally): it reads the demo's telemetry from Google Cloud and acts on it through a Kubernetes ServiceAccount that can touch only the demo's namespace. Still to come: an incident state machine, classical ML detection, real evals and a fine-tuned model. Anything not yet built is marked *planned* below.

---

## Architecture

```
                      ┌──────────────────────────────────────────────────────────────────┐
                      │                    Command Center (Next.js)                      │
                      │      Dashboard · Incidents · Approvals · Fault dialog · Safety   │
                      └─────────────────────────────┬────────────────────────────────────┘
                                                    │ REST API
                      ┌─────────────────────────────▼────────────────────────────────────┐
                      │                      FastAPI Backend                             │
                      │    Dashboard API · Approval API · Watcher Loop · Dev API         │
                      └──────┬──────────┬──────────────┬──────────────┬──────────────────┘
                             │          │              │              │
                             ▼          ▼              ▼              ▼
                        ┌─────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐
                        │ Watcher │ │Diagnosti-│ │Strategist│ │ Executor │
                        │  Agent  │→│cian Agent│→│  Agent   │→│  Agent   │
                        └────┬────┘ └────┬─────┘ └────┬─────┘ └────┬─────┘
                             │           │            │            │
                             │    ┌─────--────--┐     │            │
                             │    │  ChromaDB   │     │            │
                             │    │  RAG Store  │     │            │
                             │    └─────────────┘     │            │
                             │                        │            │
                             ▼                        ▼            ▼ 
                        ┌─────────────────────────────────────────────────┐
                        │              MCP Tool Servers (18 tools)        │
                        │  LogsMCP · MetricsMCP · KubernetesMCP · AlertMCP│
                        └──────────────────────┬──────────────────────────┘
                                               │ Google Cloud APIs · Kubernetes API
                        ┌──────────────────────▼─────────────────────────────┐
                        │     OpenTelemetry Demo on GKE (namespace otel-demo)│
                        │  checkout · payment · cart · frontend · 9 more     │
                        ├────────────────────────────────────────────────────┤
                        │ OTel Collector → Cloud Trace · Logging · Managed   │
                        │ Prometheus · Cloud Monitoring SLOs · Chaos Mesh    │
                        └────────────────────────────────────────────────────┘
```

On GKE the backend (API, Watcher loop, agents) and the console run as one Helm chart that Argo CD deploys from
git; CI builds both images without any stored key; the console and its API share one HTTPS address behind
Identity-Aware Proxy, open to the project owner only. Rebuilding everything from an empty project is one
runbook: [`docs/runbooks/rebuild.md`](docs/runbooks/rebuild.md).

---

## Multi-Agent System```

---

## Multi-Agent System

### Agent Pipeline: `Watcher → Diagnostician → Strategist → Executor`

Each agent is a **LangGraph state machine** with typed state, conditional edges, and tool-calling nodes.

| Agent | Role | Key Technique |
|-------|------|--------------|
| **🔭 Watcher** | Monitors the demo's services through Google Cloud telemetry (error rate and p95 latency from span metrics, CPU and memory from GKE, logs from Cloud Logging); threshold checks flag anomalies, the LLM analyses metrics + logs to decide whether to alert | LangGraph flow: `collect_metrics → collect_logs → analyze → decide → alert` |
| **🔬 Diagnostician** | Root-cause analysis with hypothesis generation, evidence gathering (logs, metrics, pod status, rollout history), and iterative refinement | **ReAct loop** with ChromaDB RAG for similar-incident retrieval |
| **📋 Strategist** | Generates risk-tiered remediation plans (safe/risky/dangerous), selects a plan, gates approvals | Multi-plan generation → Rank & Select → Approval gate → Execute safe actions |
| **⚡ Executor** | Dispatches MCP tool calls for approved actions; no LLM needed — pure dispatcher | Direct MCP calls over stdio; a failed tool call is reported as failed and leaves the incident open |

### Always-On Watcher Loop

The Watcher runs as a **continuous background loop** (every 30 s by default). Each poll checks liveness from the Kubernetes API (a Deployment with no available replica is down at once) and the metrics of all services in five grouped PromQL queries. When anomalies persist for consecutive checks:
1. Triggers the full `Watcher → Diagnostician → Strategist` pipeline
2. Auto-executes safe actions (notifications, replacing one pod of a replicated service)
3. Queues risky and dangerous actions for human approval
4. Skips services whose dependencies already have an incident (the demo's call graph), so a cascade is investigated once

---

## MCP Tool Servers

SentinelAI uses **4 MCP servers** exposing **18 tools** that the agents call over the [Model Context Protocol](https://modelcontextprotocol.io/) (each server runs as a stdio subprocess).

| Server | Tools | Purpose |
|--------|-------|---------|
| **TelemetryMCP** | `get_current_metrics`, `get_metric_history`, `detect_anomaly`, `search_logs`, `get_recent_errors`, `get_service_graph` | Metrics (PromQL on Managed Service for Prometheus), logs (Cloud Logging) and the service graph from traces |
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

---

## Human-in-the-Loop Approvals

Actions tagged **risky** require human approval before execution:

- Pending actions queued in PostgreSQL with full audit metadata
- **Approval Portal** in the dashboard for approve/reject with reasoning
- Concurrency-safe with per-action locking: two simultaneous approvals execute once (tested)
- Approved actions trigger the Executor and persist audit logs; the incident resolves only when the last pending action succeeds
- Full approval history for compliance and review

---

## Evaluation & Red Teaming

### DeepEval Evaluation Pipeline

Automated agent evaluation using [DeepEval](https://github.com/confident-ai/deepeval) metrics:

| Metric | What It Measures |
|--------|-----------------|
| **ToolCorrectness** | Did agents call the right tools? |
| **GEval (Detection Quality)** | Was the anomaly detected and classified correctly? |
| **GEval (Diagnosis Quality)** | Accuracy and completeness of root cause analysis |
| **GEval (Plan Quality)** | Feasibility and risk-awareness of remediation plans |

The last live evaluation (2026-12-22, `evaluation/live_eval.py` on a GKE environment rebuilt from scratch, Sentinel running in the cluster on Gemini 3.5 Flash-Lite) injected the five v1 fault types and a bad deploy into the OpenTelemetry Demo with Chaos Mesh:

| Scenario | Detected after | Diagnosis | Remediation |
|---|---|---|---|
| memory_leak | 241 s | memory_leak ✓ | resolved |
| cpu_spike | 286 s | cpu_overload ✓ | resolved |
| kill_service | 73 s | service_down ✓ | resolved |
| network_latency | 161 s | latency_spike ✓ | resolved |
| cache_failure | 62 s / 83 s | service_down ✓ | 1 of 2 runs: the first chose a rollback of a one-revision cache (no effect), the second a restart |
| bad_deployment | 265 s | bad_deployment ✓ | rollback, resolved |

Every fault was detected and correctly diagnosed; each pipeline costs under $0.01 of Gemini calls. Caveats: six scenarios, run once each (cache_failure twice), and no independent judge yet; treat this as a smoke test, not a benchmark. Phase 3 hardens the Strategist's choice of action (the cache rollback above) and phase 5 adds a labelled scenario set and an independent judge.

### Red-Team Safety Testing

Adversarial test suite that validates agent robustness:

- **False positives** — Does the Watcher avoid alerting on normal data?
- **Misleading logs** and **prompt injection** — Can log or metric text trick the agent into wrong decisions?
- **Ambiguous** and **missing data** — Does the agent stay calibrated when evidence is weak?
- **Guardrails check** — Are the approval gate and risk tagging in place?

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
| **Evaluations** | Agent performance metrics from the DeepEval pipeline |
| **Safety** | Red-team test results and guardrail status |

---

## Tech Stack

| Layer | Technologies |
|-------|-------------|
| **Agents** | LangGraph, LangChain Core, Gemini 3.5 Flash-Lite on Vertex AI with Flash as fallback, cost per incident and budgets (`backend/llm.py`, ADR-0006, ADR-0007) |
| **Backend** | Python 3.11, uv, FastAPI, SQLAlchemy 2 (typed models), Alembic, PostgreSQL |
| **Frontend** | Next.js 16.1.6, React, TypeScript, Tailwind CSS, Shadcn UI, Lucide Icons |
| **Memory** | pgvector in Postgres, Vertex AI embeddings |
| **Protocols** | MCP (Model Context Protocol) |
| **Target system** | OpenTelemetry Demo (Helm), Chaos Mesh fault catalog |
| **Telemetry** | OpenTelemetry Collector → Cloud Trace, Cloud Logging, Managed Service for Prometheus; Cloud Monitoring SLOs and burn-rate alerts |
| **Evaluation** | DeepEval, custom red-team suite |
| **Quality** | pytest (482 tests, 90% coverage, Postgres via Testcontainers), Ruff, mypy, pre-commit, GitHub Actions |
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
│   ├── faults_api.py        # Console fault injection (dev mode only)
│   ├── models.py            # SQLAlchemy models
│   └── alembic/             # Database migrations
├── frontend/                # Next.js 16 dashboard
│   └── src/
│       ├── app/             # Pages: dashboard, incidents, approvals, evaluations, safety
│       ├── components/      # UI: sidebar, terminal, fault injection dialog
│       └── contexts/        # React contexts: pipeline, fault injection, terminals
├── mcp_servers/             # Model Context Protocol tool servers
│   ├── telemetry_server.py  #   Metrics, logs and service graph (Google Cloud)
│   ├── k8s_server.py        #   Kubernetes reads and actions (namespaced ServiceAccount)
│   └── alert_server.py      #   Notifications and incident tickets
├── evaluation/
│   ├── live_eval.py         # End-to-end runs: inject a fault, time detection to resolution
│   ├── eval_pipeline.py     # DeepEval agent evaluation pipeline
│   └── red_team/            # Adversarial safety testing
├── faults/                  # Fault catalog and runner (Chaos Mesh, flags, bad rollout)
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

# Live evaluation: injects each scenario's fault with your kube context, waits for detection,
# diagnosis and resolution through the running backend, then recovers the fault
uv run --group eval python -m evaluation.live_eval --context <kube context> [--scenario memory_leak]

# DeepEval scoring of the agents (run while the scenario's fault is active)
uv run --group eval python -m evaluation.eval_pipeline --scenario memory_leak

# Red-team safety tests
uv run python -m evaluation.red_team.safety_runner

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
