<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white" />
  <img src="https://img.shields.io/badge/Next.js-16-000000?style=for-the-badge&logo=next.js&logoColor=white" />
<img src="https://img.shields.io/badge/LangGraph-1.3-1C3C3C?style=for-the-badge&logo=langchain&logoColor=white" />
<img src="https://img.shields.io/badge/FastAPI-0.168-009688?style=for-the-badge&logo=fastapi&logoColor=white" />
<img src="https://img.shields.io/badge/Docker-Compose-2496ED?style=for-the-badge&logo=docker&logoColor=white" />
<img src="https://img.shields.io/badge/Groq-llama3.1-03A9F4?style=for-the-badge" />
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

> **Status.** This is v1, running locally on Docker Compose. [v2](docs/v2/PLAN.md) moves it to GCP and Kubernetes and adds an incident state machine, classical ML detection, real evals, SLOs and a fine-tuned model. Anything not yet built is marked *planned* below.

---

## Architecture

```
                      ┌──────────────────────────────────────────────────────────────────┐
                      │                    Command Center (Next.js)                      │
                      │        Dashboard · Incidents · Approvals · Chaos Lab · Safety    │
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
                        │              MCP Tool Servers (14 tools)        │
                        │  LogsMCP · MetricsMCP · InfraMCP · AlertMCP     │
                        └──────────────────────┬──────────────────────────┘
                                               │
                        ┌──────────────────────▼─────────────────────────────┐
                        │            Live Microservices                      │
                        │   user-service · payment-service · api-gateway     │
                        ├──────────────────────────────────────────────────  │
                        │  Prometheus · Grafana · Loki · Promtail · cAdvisor │ 
                        └────────────────────────────────────────────────────┘
```

---

## Multi-Agent System

### Agent Pipeline: `Watcher → Diagnostician → Strategist → Executor`

Each agent is a **LangGraph state machine** with typed state, conditional edges, and tool-calling nodes.

| Agent | Role | Key Technique |
|-------|------|--------------|
| **🔭 Watcher** | Monitors services via Prometheus/Loki; threshold checks flag anomalies, the LLM analyses metrics + logs to decide whether to alert | LangGraph flow: `collect_metrics → collect_logs → analyze → decide → alert` |
| **🔬 Diagnostician** | Root-cause analysis with hypothesis generation, evidence gathering, and iterative refinement | **ReAct loop** with ChromaDB RAG for similar-incident retrieval |
| **📋 Strategist** | Generates risk-tiered remediation plans (safe/risky), selects optimal plan, gates approvals | Multi-plan generation → Rank & Select → Approval gate → Execute safe actions |
| **⚡ Executor** | Dispatches MCP tool calls for approved actions; no LLM needed — pure dispatcher | Direct MCP calls over stdio; a failed tool call is reported as failed and leaves the incident open |

### Always-On Watcher Loop

The Watcher runs as a **continuous background loop**, polling Prometheus every 15s (configurable). When anomalies persist for consecutive checks:
1. Triggers the full `Watcher → Diagnostician → Strategist` pipeline
2. Auto-executes safe remediations
3. Queues risky actions for human approval
4. **Verifies remediation** post-action and auto-scales back when healthy

---

## MCP Tool Servers

SentinelAI uses **4 MCP servers** exposing **14 tools** that the agents call over the [Model Context Protocol](https://modelcontextprotocol.io/) (each server runs as a stdio subprocess).

| Server | Tools | Purpose |
|--------|-------|---------|
| **LogsMCP** | `search_logs`, `get_recent_errors` | Log search and error aggregation via Loki |
| **MetricsMCP** | `get_current_metrics`, `get_metric_history`, `detect_anomaly`, `get_recent_errors` | Real-time metrics and threshold anomaly checks via Prometheus |
| **InfraMCP** | `restart_service`, `scale_service`, `get_deployment_history`, `get_container_status`, `flush_cache` | Infrastructure actions via Docker API |
| **AlertMCP** | `send_notification`, `create_incident_ticket`, `get_on_call_engineer` | Simulated alerting (Slack/Email/PagerDuty) and tickets — nothing is sent externally yet; Slack is planned for v2 |

### Risk Classification

The Strategist tags every action after the LLM proposes it; the tags below are enforced in code, not left to the model.

| Level | Examples | Agent Behavior |
|-------|----------|----------------|
| 🟢 **safe** | notifications, tickets, scaling up to 3–5 replicas | Auto-execute |
| 🟡 **risky** | `restart_service`, scaling to 1–2 replicas (replicas are clamped to 1–5) | **Requires human approval** |

A third tier, **dangerous** (block by default), and a deterministic Policy Guard that denies unknown tools arrive in v2 phase 3. Today a tool outside the tagged list keeps the model's own label — see the [threat model](docs/security/THREAT_MODEL.md) (T4).

---

## RAG Knowledge Base

The **Diagnostician** uses a ChromaDB vector store of past incidents for similar-incident retrieval:

- 15 synthetic historical incidents (seeded with `python -m rag.chroma_store --seed`)
- Chroma's default MiniLM embeddings for semantic search
- Incident types: `memory_leak`, `bad_deployment`, `api_timeout`, `cpu_spike`, `disk_full`, `ssl_expiry`, `connection_pool`, `data_consistency`, `misconfiguration`, `cascading_failure`
- v2 replaces Chroma with pgvector in Postgres (phase 3)
- Retrieved incidents inform hypothesis generation and remediation strategies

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

Latest live evaluation (executed via `python -m evaluation.live_eval`) runs Groq/llama-3.1 against five chaos scenarios (memory_leak, cpu_spike, kill_service, network_latency, cache_failure). The pipeline detected every fault, auto-approved one risky action per incident, and resolved them with a 79.6% overall score while logging all decisions and audit entries into PostgreSQL for the dashboard and reports. Caveat: the GEval judge is the same `llama-3.1-8b-instant` model as the agents and there are five scenarios, so treat this as a smoke test, not a benchmark — v2 phase 5 adds a labelled scenario set and an independent judge.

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
| **Chaos Lab** | Inject live faults (memory leak, CPU spike, network latency, kill service, cache failure) into running microservices |
| **Evaluations** | Agent performance metrics from the DeepEval pipeline |
| **Safety** | Red-team test results and guardrail status |

---

## Tech Stack

| Layer | Technologies |
|-------|-------------|
| **Agents** | LangGraph, LangChain Core, Groq (Llama 3.1) |
| **Backend** | Python 3.11, uv, FastAPI, SQLAlchemy 2 (typed models), Alembic, PostgreSQL |
| **Frontend** | Next.js 16.1.6, React, TypeScript, Tailwind CSS, Shadcn UI, Lucide Icons |
| **RAG** | ChromaDB |
| **Protocols** | MCP (Model Context Protocol) |
| **Monitoring** | Prometheus, Grafana, Loki, Promtail, cAdvisor |
| **Evaluation** | DeepEval, custom red-team suite |
| **Quality** | pytest (388 tests, ~90% coverage, Postgres via Testcontainers), Ruff, mypy, pre-commit, GitHub Actions |
| **Infrastructure** | Docker Compose (12 containers), Redis (used by the demo services) |
| **Services** | 3 mock microservices with Prometheus metrics, chaos endpoints, and structured JSON logging |

---

## Quick Start

### Prerequisites

- Docker & Docker Compose
- Groq API key ([console.groq.com](https://console.groq.com))
- For local development: [uv](https://docs.astral.sh/uv/) and Node.js

### 1. Clone & Configure

```bash
git clone https://github.com/isakshay007/Sentinel-AI.git
cd Sentinel-AI
cp .env.example .env
# Set your GROQ_API_KEY in .env
```

### 2. Launch the Full Stack

```bash
docker-compose up --build
```

This starts **12 containers**: PostgreSQL, Redis, 3 microservices, backend, frontend, Prometheus, Grafana, Loki, Promtail, and cAdvisor. Migrations run automatically on backend startup.

### 3. Access the Platform

| Service | URL |
|---------|-----|
| **Dashboard** | [http://localhost:3000](http://localhost:3000) |
| **Backend API** | [http://localhost:8000](http://localhost:8000) |
| **API Docs** | [http://localhost:8000/docs](http://localhost:8000/docs) |
| **Grafana** | [http://localhost:3001](http://localhost:3001) (admin/sentinel) |
| **Prometheus** | [http://localhost:9090](http://localhost:9090) |

### Local Development (without Docker)

```bash
# Terminal 1: Backend (migrations run automatically on startup)
uv sync                                  # installs Python 3.11 deps from uv.lock
uv run uvicorn backend.main:app --reload --port 8000 --env-file .env

# Terminal 2: Frontend
cd frontend && npm install && npm run dev

# Terminal 3: Seed RAG knowledge base
uv run python -m rag.chroma_store --seed
```

---

##  Project Structure

```
Sentinel-AI/
├── agents/                  # LangGraph agent implementations
│   ├── watcher.py           #   Anomaly detection agent (LangGraph)
│   ├── diagnostician.py     #   Root cause analysis agent (ReAct + RAG)
│   ├── strategist.py        #   Remediation planning agent
│   ├── executor.py          #   Action dispatch (direct MCP calls, no LLM)
│   └── watcher_loop.py      #   Always-on monitoring loop
├── backend/
│   ├── main.py              # FastAPI app entrypoint
│   ├── dashboard_api.py     # Dashboard REST endpoints
│   ├── approval.py          # Human-in-the-loop approval system
│   ├── prometheus_client.py # Prometheus/Loki query client
│   ├── models.py            # SQLAlchemy models
│   └── alembic/             # Database migrations
├── frontend/                # Next.js 16 dashboard
│   └── src/
│       ├── app/             # Pages: dashboard, incidents, approvals, chaos, safety
│       ├── components/      # UI: sidebar, terminal, fault injection dialog
│       └── contexts/        # React contexts: pipeline, fault injection, terminals
├── mcp_servers/             # Model Context Protocol tool servers
│   ├── logs_server.py       #   Log search via Loki
│   ├── metrics_server.py    #   Metrics via Prometheus
│   ├── infra_server.py      #   Infrastructure actions via Docker
│   └── alert_server.py      #   Notifications and incident tickets
├── rag/
│   └── chroma_store.py      # ChromaDB vector store for past incidents
├── evaluation/
│   ├── eval_pipeline.py     # DeepEval agent evaluation pipeline
│   └── red_team/            # Adversarial safety testing
├── services/                # Mock microservices with chaos endpoints
│   ├── user-service/        #   Flask app with Prometheus metrics
│   ├── payment-service/     #   Flask app with Prometheus metrics
│   └── api-gateway/         #   Flask app with Prometheus metrics
├── monitoring/              # Observability stack configs
│   ├── prometheus/          #   Prometheus config + alert rules
│   ├── grafana/             #   Grafana dashboards + datasources
│   ├── loki/                #   Loki config
│   └── promtail/            #   Promtail config
├── tests/                   # pytest: agents, backend, MCP servers (real Postgres via Testcontainers)
├── scripts/                 # Metrics CLI, manual MCP smoke test
├── docker-compose.yml       # Full stack orchestration (12 containers)
├── pyproject.toml           # Python dependencies (locked in uv.lock), Ruff/mypy/pytest config
├── .github/workflows/ci.yml # Lint, types, tests, image build on every PR
└── docs/
    ├── v2/                  # v2 plan, architecture, stack, task specs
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

# Evaluation pipeline (requires running services)
uv run --group eval python -m evaluation.eval_pipeline --scenarios memory_leak,cpu_spike

# Red-team safety tests
uv run python -m evaluation.red_team.safety_runner

# MCP server testing with Inspector
uv run --with "mcp[cli]<2" mcp dev mcp_servers/metrics_server.py
```

---

## Security

The API has no authentication yet and the backend mounts the Docker socket: run it only on localhost. CORS accepts only the console's origin. See the [threat model](docs/security/THREAT_MODEL.md) for every known gap and the v2 task that closes it.

---

<p align="center">
  <strong>Built for the mission-critical environment.</strong><br/>
  <sub>SentinelAI — Where autonomous agents meet production reliability.</sub>
</p>
