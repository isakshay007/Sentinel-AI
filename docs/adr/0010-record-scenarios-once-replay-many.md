# ADR-0010: Record each scenario once on GKE, replay it for every system and run

Date: 2026-12-25 · Status: accepted

## Context
Phase 5 asks for 100+ scenarios, three systems (Sentinel, thresholds-only, single agent) and three runs each. A
live scenario takes about 12 minutes, so running all of it live is about 180 cluster hours: over the phase's $8
(ADR-0003), and three systems would each see a slightly different fault. A live run also changes with the cloud:
in phase 4 a Spot preemption and incidents left open by one scenario spoiled the next.

The agents already reach the world only through `Ports` (tools, memory, notifier, clock, LLM). The Watcher is the
exception: it reads telemetry and the Kubernetes API directly.

## Options
1. Everything live: true end to end; unaffordable, slow, not repeatable, cannot run in CI.
2. Synthetic telemetry: free; it tests our idea of a fault, not the fault.
3. Record each scenario once on GKE with Sentinel off, then replay it to every system through `Ports`; run a small
   subset live to check that replay and reality agree.

## Decision
Option 3.

- **A recording** holds what the tools would have answered, minute by minute, for every service: health values,
  logs, workload status, rollout history and events, from 10 minutes before the fault until it has cleared. The
  Watcher's inputs carry the delay they had live.
- **A replay** runs the real Watcher decision and the real Commander on a virtual clock against the recording.
- **After an action** the recording cannot know what would have happened. The scenario's ground truth names the
  actions that fix it: one of those switches the replay to the recorded recovery, any other leaves the fault in
  place. So replay measures whether the right fix was chosen, never how long recovery takes.
- **Time to recover is reported from live runs only.**
- **CI** replays a small subset with the model's answers recorded as well, keyed on the full prompt: no
  credentials, no cost, the same result each time. A changed prompt has no recorded answer and fails with the
  command that records it again.

## Why
One recording serves every system, run and later prompt change. At about $0.0025 of LLM per incident (29 incidents
in `sentinel_ml.incidents`), 110 scenarios × 3 runs × 2 LLM systems is about $2–4, against about 180 cluster hours
live. All systems see the same bytes, so a difference between them is theirs.

## Consequences
- Replay is an approximation: tool answers are at most one sample old, and a wrong action has no side effects.
  The live subset measures the gap, and the report states it.
- Recordings are fixtures: large ones stay in Cloud Storage, the CI subset is committed. A new tool, or a new
  argument that changes an answer, needs a new recording or a rule for deriving it.
- Recordings never train the ML models: the journal records their faults with
  `source = eval` outside any labelled session, and the dataset uses only sessions.
