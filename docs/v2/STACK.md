# Sentinel AI v2 — final tech stack

**Rule: one tool per job.** A tool is in the stack only if Sentinel needs it to work *and* it proves a
skill the target roles ask for. Anything else is out. Adding a dependency that isn't listed here needs
an ADR (see `CLAUDE.md`).

The goal this stack serves: an AI SRE platform on GCP that detects, diagnoses and fixes incidents
safely, measured by evals and SLOs, covering the AI Engineer III JD (MLOps, classical ML, LLM agents,
GCP, Kubernetes, Spark) and what frontier labs hire for (agents, evals, post-training).

## Final stack

| Layer | Tool | Why it's needed | Proves |
| --- | --- | --- | --- |
| Language and API | Python 3.11 + uv | One language for agents, ML and API; uv for fast, locked installs | Python, software design |
| | FastAPI | REST API for the console, Slack callbacks and health checks | API development |
| | Next.js + TypeScript | The ops console: incidents, approvals, evals, SLOs | Frontend |
| Data store | Postgres + pgvector (in the cluster; Cloud SQL is the production path, ADR-0003) | One database for incidents, approvals, audit log, agent checkpoints **and** incident memory | SQL, vector search |
| | SQLAlchemy + Alembic | Models and migrations | |
| Agents | LangGraph | Incident Commander state machine; Postgres checkpointer for crash recovery; `interrupt` for human approval | Agent orchestration |
| | MCP Python SDK | Every tool behind an MCP server (telemetry, Kubernetes, GitOps, sandbox); Sentinel also exposes its own MCP server | Tool protocols |
| | `kubernetes` client, `google-auth` | Kubernetes API calls behind the Kubernetes MCP server; tokens for Managed Prometheus and Cloud Logging, read over `httpx` (ADR-0005) | Kubernetes API, GCP auth |
| | `backend/llm.py` on LangChain | One factory for every model call: fallback, budgets, cost per incident (ADR-0007; LiteLLM dropped) | LLM ops |
| | Pydantic | Structured outputs for every agent step | Reliability |
| Models | Gemini via Gemini Enterprise Agent Platform (formerly Vertex AI) | Primary LLM and embeddings; GCP-native auth and billing | Cloud AI services |
| | Gemini Flash; Claude via Model Garden (off) | Fallback model, same billing and auth; Claude only if enabled (ADR-0007) | Multi-model design |
| Classical ML | scikit-learn | Isolation Forest baseline, k-means log clustering | Clustering, baselines |
| | PyTorch | LSTM autoencoder for multivariate anomaly detection | Deep learning |
| | LightGBM (+ TreeSHAP) | Incident-type classifier and time-to-recover regression, with explanations; the backend scores the trees and their SHAP values in numpy (ADR-0009) | Classification, regression, explainability |
| | Drain3 | Log template mining before clustering | Feature engineering |
| | Evidently | Drift reports on detector inputs and outputs | Drift monitoring |
| Data platform | BigQuery | Warehouse for telemetry, incidents, eval results, training data | SQL, warehousing |
| | Dataproc Serverless (PySpark) | Batch processing of LogHub and exported logs into training features | Spark, ETL |
| ML platform | Agent Platform Pipelines (kfp), Experiments, Model Registry, custom training | Retraining pipeline with gates and lineage; GPU training jobs. kfp is its own small uv project (`ml/pipeline/`, ADR-0009) | MLOps, lineage |
| Post-training | Hugging Face TRL + PEFT | SFT then GRPO on a small open model | Fine-tuning, RL |
| | vLLM | Serves the fine-tuned model on one spot GPU in GKE | LLM inference |
| Platform | GKE Standard, one zonal Spot node, short windows (ADR-0004) + kind locally | Runs everything: Sentinel, console, target system, vLLM; gVisor for the sandbox. kind runs the same manifests on the laptop (ADR-0003) | Kubernetes |
| | Terraform | All cloud resources as code | IaC |
| | Helm | Packages Sentinel; installs the OTel Demo, Chaos Mesh, Argo | |
| | Argo CD + Argo Rollouts (ADR-0012) | GitOps deploys for Sentinel **and** GitOps remediation PRs for the target system; canary with automated rollback | CI/CD, canary, rollback |
| | GitHub Actions + Workload Identity Federation | CI and deploys with no service-account keys | CI/CD, security |
| | Artifact Registry, Secret Manager, IAP | Images, secrets, console login | Security |
| Target system | OpenTelemetry Demo + Chaos Mesh | A realistic microservice app and real faults to fix; `faults/` catalogs Chaos Mesh experiments, the demo's flagd flags and bad deploys (P2-T3) | Chaos engineering |
| Observability | OpenTelemetry SDK (Sentinel, straight to Google's OTLP endpoint, P6-T1) + Collector (the demo) → Google Cloud Observability | Metrics (Managed Prometheus), logs (Cloud Logging), traces (Cloud Trace, incl. GenAI agent spans), SLOs and burn-rate alerts (Cloud Monitoring) | Observability, SLOs |
| Evals | pytest + DeepEval | One harness for unit tests, scenario evals, judge metrics and red-team cases | Testing, evals |
| Safety | Model Armor | Prompt-injection and sensitive-data screening on every LLM input and output | AI security |
| | GKE Agent Sandbox (gVisor) | Runs agent-written diagnostic scripts in isolation | AI security |
| Code quality | Ruff, mypy, pre-commit, Testcontainers | Lint, types, real Postgres in tests | Engineering practice |
| Integration | Slack API | Incident updates and approve/reject buttons | Enterprise integration |
| Cost control | Cloud Billing budget + Pub/Sub + one Cloud Run function | Alerts and an automatic billing cut-off at $45 of the $50 credit (`infra/budget_guard/`, ADR-0003). Not used by the app | FinOps |

Groups count as one tool where they're one product family (Agent Platform services, Google Cloud
Observability, Argo).

## Removed, and why

| Removed | Was used for | Why it's out |
| --- | --- | --- |
| CrewAI | Claimed for the Executor | Not actually used; the Executor is deterministic |
| Custom A2A module (`a2a/`) | Agent messages | All agents run in one LangGraph process; A2A adds a network hop with no benefit (ADR-0002) |
| ChromaDB, FAISS, LanceDB | Incident memory | pgvector in the Postgres we already run |
| sentence-transformers, transformers, torch in the backend | Local embeddings | Agent Platform embeddings API; torch stays only in `ml/` and `posttrain/` |
| Groq, Ollama, OpenAI SDKs, LangSmith | LLM calls, tracing | `backend/llm.py` to Gemini (ADR-0006, ADR-0007); tracing via OpenTelemetry |
| Redis | Only the demo services used it | The OTel Demo brings its own cache; Sentinel's locks and dedup live in Postgres |
| Prometheus, Loki, Promtail, cAdvisor, Grafana (self-run) | Telemetry and dashboards | Google Cloud Observability is managed; dashboards live in the console and Cloud Monitoring |
| Docker SDK + mounted `docker.sock` | Restart and scale actions | Root access to the host; replaced by the Kubernetes API with scoped RBAC |
| 3 Flask services + custom chaos endpoints | Target system | OpenTelemetry Demo + Chaos Mesh are realistic and standard |
| Render, Railway configs | Free hosting | GKE is the deployment target |
| PagerDuty and email mocks | Notifications | Slack covers notifications and approvals; escalation is a Slack page |
| pip-freeze `requirements.txt` (~200 packages) | Dependencies | ~15 are imported; `pyproject.toml` with uv lists only what's used |
| Considered for v2 and dropped (for the app; the budget guard uses Pub/Sub and Cloud Run, ADR-0003): Pub/Sub, dbt, Great Expectations, Firestore, Memorystore, Cloud Run, Langfuse, Google ADK, Agent Runtime, GKE Inference Gateway, Unsloth, Sensitive Data Protection, Temporal | — | Each duplicated something already in the stack: Cloud Logging sinks feed BigQuery; feature SQL and data checks live in the pipeline; Postgres covers state; GKE runs the console; Cloud Trace takes GenAI spans; LangGraph covers orchestration and durability; one vLLM replica needs no gateway; Model Armor includes sensitive-data screening |

**Known tradeoff:** no dedicated NoSQL store. Postgres JSONB holds document-shaped data. If an
interviewer asks about NoSQL, the answer is a design choice, not a gap: Sentinel's access patterns are
relational, and a second database would add cost and failure modes for no gain.

## What happens to today's code

| Component | Decision | v2 |
| --- | --- | --- |
| `agents/watcher.py`, `watcher_loop.py` | Rebuild | ML detectors, no LLM on the hot path; challenger detector runs in shadow |
| `agents/diagnostician.py` | Rebuild | Ranked hypotheses with evidence; pgvector memory; sandboxed scripts |
| `agents/strategist.py` | Refactor | Keeps plan generation; approval gating moves to Policy Guard |
| `agents/executor_crew.py` | Rebuild as `executor.py` | Kubernetes API and GitOps PRs; dry-run; idempotency keys |
| `agents/*_db.py` | Replace | One incident store + LangGraph checkpointer |
| — | New | Incident Commander, Triage, Policy Guard, Verifier, Scribe |
| `a2a/` | Remove | ADR-0002 |
| `mcp_servers/logs_server.py`, `metrics_server.py` | Merge | One Telemetry MCP server on Cloud Monitoring and Cloud Logging APIs |
| `mcp_servers/infra_server.py` | Rebuild | Kubernetes MCP server with scoped RBAC |
| `mcp_servers/alert_server.py` | Refactor | Slack only |
| — | New | GitOps MCP server, Sandbox MCP server, Sentinel MCP server (incidents for engineers' tools) |
| `rag/chroma_store.py` | Replace | `memory/` on pgvector |
| `backend/` | Keep | FastAPI, Alembic; approvals use LangGraph `interrupt` |
| `evaluation/` | Keep and extend | DeepEval with a stronger judge; scenario generator; red-team cases in the same harness |
| `services/`, `monitoring/` | Remove | OTel Demo, Chaos Mesh, Google Cloud Observability |
| `frontend/` | Keep | Add SLO, eval and approval pages |
| `docker-compose.yml` | Slim down | Local dev only (P2-T8: ports on 127.0.0.1, reload): Postgres + pgvector, backend, frontend, replay fixtures |
| `render.yaml`, `railway.toml`, `test_llm.py`, `test_chain.py` | Remove | |
