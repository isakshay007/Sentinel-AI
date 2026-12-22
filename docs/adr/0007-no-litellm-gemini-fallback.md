# ADR-0007: No LiteLLM; Gemini Flash as the fallback, cost and budgets in `backend/llm.py`

Date: 2026-12-21 · Status: accepted · Amends: ADR-0002 (lean stack), STACK.md, PLAN.md P2-T6, P6-T3, P7-T4

## Context
STACK.md put LiteLLM in front of every model for fallbacks, budgets and cost per incident, with Claude on
Vertex Model Garden as the fallback. When P2-T6 started (2026-12-21):
- LiteLLM had shipped malicious, credential-stealing releases on PyPI twice in 2026: 1.82.7 and 1.82.8
  (March) and 1.107.0 (October), OSV MAL-2026-2144. Sentinel runs with cluster and Google Cloud credentials.
- It adds 14 packages (boto3, tiktoken and others Sentinel does not use), downloads its price table from
  GitHub at import unless told not to, and authenticates to Vertex only with ADC or a key file, not the gcloud
  login telemetry falls back to locally.
- Its LangChain adapter (`langchain-litellm`) needs `mcp` 2.x; Sentinel is on 1.x until its MCP migration.
- Claude on Model Garden needs enabling in the console, bills per call, and the NEU credit may not cover
  partner models. The project owner chose a Gemini fallback with Claude off.

## Options
1. LiteLLM, locked down: hash-pinned, bad versions excluded, OSV check in CI, local price table.
2. No LiteLLM: LangChain's `with_fallbacks` over the Gemini client the agents already use, a price table and
   budgets in `backend/llm.py`.

## Decision
Option 2, chosen by the project owner. `get_llm` returns `gemini-3.5-flash-lite` with `gemini-3.5-flash` behind
it (`SENTINEL_LLM_FALLBACK`; empty disables it). A callback records each response's tokens and cost into the
running pipeline (`track()`) and the day's total; the Watcher loop stores the result on the incident
(`metadata.llm`, `llm_usage` event). `get_llm` raises `BudgetExceeded` past $0.05 per incident or $1.00 per
day (`SENTINEL_LLM_BUDGET_INCIDENT_USD`, `SENTINEL_LLM_BUDGET_DAY_USD`), and the agents fall back to their rules.

## Why
Two models need about 10 lines of price table and one LangChain call for the fallback; LiteLLM's value is
many providers behind one API, which Sentinel does not have yet. No new dependency, no new supply-chain
exposure, and local runs keep working on the gcloud login.

## Consequences
- Prices are ours to keep current (`PRICES_PER_M`, from Vertex AI's pricing page); an unpriced model records
  its cost as unknown and does not count against budgets.
- Adding Claude later means its LangChain client (`langchain-anthropic` for Vertex) as one more fallback in
  `get_llm`; the fine-tuned model on vLLM (P7-T4) is an OpenAI-compatible endpoint, also one LangChain client.
- If Sentinel ends up with three or more providers, revisit a gateway, with the safeguards of option 1.
