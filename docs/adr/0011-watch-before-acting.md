# ADR-0011: Watch a service that still works for two minutes before acting on it

Date: 2026-12-26 · Status: accepted

## Context
Replays of the dev recordings (P5-T3) showed Sentinel changing the cluster when it should have waited. A rollout that
changes nothing made `ad` slow and a few percent of requests fail for some minutes; Sentinel restarted three services and
rolled one back. After-effects of a fault it had just fixed got a second fix. And a fault's first minute misleads: CPU at
10%, one minute before 96%, was diagnosed as "low confidence" and handed to a human.

## Options
1. Act at once, as before: fastest recovery; acts on what would have ended by itself, on the weakest evidence.
2. A slower Watcher (more polls before a signal): same patience, but every fault is detected later, and nobody is told.
3. Open the incident at once, then watch before triage; act at once only when the service is down or restarting.

## Decision
Option 3. `observe.seconds = 120` in `policy/policy.toml`. The incident is open and visible from the first signal. When
the time is up the values are read again: calm for the last two minutes → dismissed as transient; else triage and
diagnosis start from the values of that moment. A reopening is watched in the same way. Two minutes, because the short
metric window is two minutes long: a shorter wait would still read the disturbance itself.

## Consequences
- Time to detect is unchanged. Time to recover grows by two minutes for slow, failing or busy services; replay cannot
  measure that (ADR-0010), the live subset does.
- Services that are down or restarting are handled as fast as before.
- A fault that comes and goes within two minutes is dismissed each time. The dismissals are kept, so it can be seen.
- Fewer model calls: what is dismissed costs none.
