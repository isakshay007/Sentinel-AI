# Replay

`evaluation/replay.py` runs a system on a recorded scenario (decision:
[ADR-0010](../adr/0010-record-scenarios-once-replay-many.md); scenarios and recording: [scenarios.md](scenarios.md);
scoring: [metrics.md](metrics.md)).

```bash
export SENTINEL_GCP_PROJECT=<project> DATABASE_URL=postgresql://...   # replays create their own databases there
gcloud storage cp "gs://<project>-ml/eval/recordings/v1/*" data/recordings/
uv run python -m evaluation.replay --system thresholds,sentinel,single-agent --split dev --runs 3 --max-usd 1
```

Results go to `data/evals/replays.jsonl`, a line per run; runs already there are skipped.

## What is real and what is not
| Real | Replaced |
| --- | --- |
| the Watcher's poll, streaks and the champion detector | Google Cloud and the Kubernetes API: the recording answers |
| the Commander, every agent, the policy, Postgres | the clock: virtual, moves only when every incident sleeps or waits |
| the telemetry MCP tools' code | the operator: approves every plan at once |
| Gemini, unless the run is rules only | incident memory: empty, so no scenario learns from another |

- A value shows only from the moment it was visible live, metric delay and late corrections included.
- An action in the scenario's `fixes`, on its target, moves the world to the recorded recovery. Any other action
  succeeds and changes nothing.
- A fault that outlasts its recording holds its last faulty minute, with its times moved along.
- A recovery that outlasts its recording (four minutes) ends calm: latency, errors and restarts go back to what they were
  before the fault, once the outage has left the windows they are read over. The recorder waits for a quiet shop before the
  next scenario, so that is where it ended.
- Events the fault injector wrote about itself (`PodNetworkChaos/...`) are hidden from every system: they name the answer.
- A slow model costs no virtual time, so time to detect is comparable with live runs and time to recover is not
  reported.

## The systems
- **sentinel**: as deployed.
- **thresholds**: the fixed limits the Watcher used before phase 4 and the rules of `agents/rules.py`, no model.
  Deterministic, so one run.
- **single-agent** (`evaluation/single_agent.py`): the same detector, model, read tools, actions and spending cap, in
  one tool-calling loop. No triage, rules, ranked plans, policy guard or verifier; it can wait and look again. Its
  first diagnosis and first action are judged, as Sentinel's first diagnosis and plan are.
