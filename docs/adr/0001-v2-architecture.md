# ADR-0001: Incident Commander state machine with 8 specialist agents

Date: 2026-12-16 · Status: accepted

## Context
v1 runs a fixed chain (Watcher → Diagnostician → Strategist → Executor). It can't loop back when a fix
fails, has no defined path for escalation, maintenance windows, concurrent incidents or its own failures,
and mixes approval gating into the Strategist.

## Options
1. Keep the linear chain and add special cases — least work, but every new situation adds branching inside agents.
2. One large agent with all tools — simple, but hard to evaluate, secure or reason about.
3. A supervisor (Incident Commander) running an explicit incident state machine, with narrow specialist agents.

## Decision
Option 3. States and transitions are defined in `docs/v2/ARCHITECTURE.md`. Deterministic components
(Policy Guard, Executor, Verifier) don't use an LLM.

## Why
- Every situation maps to a transition, so each can be tested end to end.
- Checkpointing per transition gives crash recovery without duplicate actions.
- Safety-critical decisions stay deterministic and auditable.
- Narrow agents are easier to evaluate and to replace with a fine-tuned small model later.

## Consequences
More components to build and test (phase 3). Agent-to-agent messages need a stable schema (A2A).
