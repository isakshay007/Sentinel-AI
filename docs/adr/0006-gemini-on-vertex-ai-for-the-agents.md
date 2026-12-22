# ADR-0006: Gemini on Vertex AI for the agents, ahead of LiteLLM

Date: 2026-12-21 · Status: accepted (LiteLLM and the Claude fallback: see ADR-0007) · Amends: PLAN.md P2-T6 (first half done in P2-T5e)

## Context
The first live run on GKE (P2-T5e) found Groq returning 404 for `llama-3.1-8b-instant`: the model the Watcher,
Diagnostician and Strategist call had been retired. Every agent fell back to its rules, so the run measured
the fallbacks, not the agents. P2-T6 already plans to remove Groq and put Gemini first behind LiteLLM, with
Claude as fallback. The project owner asked to drop Groq now and use a basic Gemini model.

## Options
1. Pick another Groq model: one more API key to hold, billed outside the Google Cloud credit, and the same
   retirement risk.
2. Gemini API (AI Studio) with an API key: free tier, but a key to store and rate limits that differ from Vertex.
3. Gemini on Vertex AI through `langchain-google-genai` (`vertexai=True`): billed to the project's credit, no key
   (the credentials telemetry already uses: Workload Identity on GKE, ADC or the gcloud login locally).
4. Do all of P2-T6 now (LiteLLM, Claude fallback, budgets): more than the live run needs today.

## Decision
Option 3. `backend/llm.py` is the one factory (`get_llm`); the agents, the DeepEval judge, the red-team runner
and the live report all call it. Model `gemini-3.5-flash-lite` on the `global` endpoint (Gemini 3.x is served
there; this project gets 404 for the 2.5 models), overridable with `SENTINEL_LLM_MODEL` and
`SENTINEL_LLM_LOCATION`. `aiplatform.googleapis.com` is enabled in `infra/env`. `langchain-groq` is removed.

## Why
No key to store or rotate; spend lands on the same $50 credit, budget and billing cut-off as everything else
(ADR-0003); the Flash-Lite tier is the cheapest model the project can call, and Sentinel only calls it while an
incident runs. One factory means P2-T6 changes one file to put LiteLLM behind it.

## Consequences
- The Sentinel workload's Google service account needs `roles/aiplatform.user` when it runs on GKE (P2-T7).
- Gemini 3.x ignores `temperature` (fixed sampling); the agents' JSON parsing and rule fallbacks stay.
- The DeepEval judge is still the agents' own model; phase 5 adds an independent judge.
- P2-T6 keeps LiteLLM, the Claude fallback, per-incident cost and budgets.
