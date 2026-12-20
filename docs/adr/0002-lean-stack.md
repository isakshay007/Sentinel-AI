# ADR-0002: Lean v2 stack, one tool per job

Date: 2026-12-20 · Status: accepted

## Context
v1 lists about 200 pinned packages but imports about 15. The first v2 draft added more: Pub/Sub, dbt,
Firestore, Langfuse, ADK, Agent Runtime, Inference Gateway and others. Every extra tool costs setup,
money, failure modes and interview questions we can't answer deeply.

## Options
1. Keep the broad stack to match as many job-posting keywords as possible.
2. One tool per job: keep a tool only if Sentinel needs it and it proves a skill the target roles ask for.

## Decision
Option 2. The final list, the removals and the per-component decisions are in `docs/v2/STACK.md`.
Notable calls:
- **No A2A.** All agents run inside one LangGraph process under the Incident Commander; A2A would add a
  network hop and a second protocol with no benefit. MCP stays for tools.
- **Postgres for everything stateful,** including vector memory (pgvector) and agent checkpoints. No Redis,
  Firestore or vector database.
- **Managed observability** (Google Cloud Observability via OpenTelemetry) instead of running Prometheus,
  Loki and Grafana ourselves, and instead of a separate LLM-tracing product.
- **No streaming layer.** Cloud Logging sinks and a scheduled metrics export feed BigQuery; the Watcher polls
  Managed Prometheus, which is enough for 15-second detection.
- **Argo CD serves two jobs:** deploying Sentinel and applying GitOps remediation PRs to the target system.

## Why
Depth over breadth: every remaining tool is used in production paths and can be explained end to end.
It also cuts monthly GCP cost and the number of things that can break during a demo.

## Consequences
- No dedicated NoSQL store; Postgres JSONB covers document-shaped data (stated as a design choice).
- A new dependency requires a new ADR that updates `docs/v2/STACK.md`.
