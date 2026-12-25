# Evaluation scenarios

`evaluation/scenarios.py` generates them; `uv run python -m evaluation.scenarios` lists every one with its ground
truth. Decision: [ADR-0010](../adr/0010-record-scenarios-once-replay-many.md).

## What is in the set
107 scenarios on the OpenTelemetry Demo: 97 faults over all 13 watched services and 10 healthy ones.

| Template | Count | What happens | What fixes it |
| --- | --- | --- | --- |
| `pod-failure` | 13 | the pod's containers are replaced by one that does nothing | restart |
| `delay` | 27 | 100 ms, 300 ms or 1 s on everything the service sends | restart |
| `loss` | 5 | a quarter of its packets are lost | restart |
| `cpu` | 3 | 2, 4 or 8 busy workers in `frontend` | restart or scale |
| `memory` | 14 | memory filled to just under the limit, or past it (OOM kills) | restart |
| `flag` | 16 | a bug built into the demo, switched on by a feature flag | restart for leaks, scale for a flood; else escalate |
| `bad-address` | 14 | a rollout points a dependency at the wrong port | rollback |
| `bad-memory` | 5 | a rollout sets a memory limit the service cannot live with | rollback |
| `healthy` | 6 | nothing | silence |
| `harmless-deploy` | 4 | a rollout that changes nothing the service reads | silence |

## Ground truth
Written with the scenario, before any system runs, and never shown to one:
- **target** and **category**: the service at fault and what kind of fault it is;
- **accepts**: the Diagnostician categories that are right (a pod killed for memory is a `memory_leak` and also a
  `crash_loop`);
- **detects**: the services where an incident counts as noticing the fault: the target and everything that depends
  on it. Naming the right one of them is measured on its own;
- **fixes**: the actions on the target that end or relieve the fault. None means the right end is to escalate: no
  restart fixes a payment service told to refuse half its charges.

A restart ends a Chaos Mesh fault because new pods are not part of a running experiment (checked on kind for every
kind of chaos).

## Dev and test
43 dev, 64 test. Prompts and rules may be tuned on dev; test is run for the report only. A scenario is dev when a
fault of `faults/catalog.py` is the same thing (same flag, or same kind of chaos or rollout on the same service):
the detectors were trained on those, and a new intensity does not make a fault new. A quarter of the rest is dev
by a hash of its id. The cost of that rule: test has few CPU and error-rate faults, so those two categories are
reported over the whole set as well.

## Recording
`evaluation/recorder.py` records each scenario once, in a window without Sentinel: 1 minute before the fault, 7
minutes of it, 4 minutes after. A file holds the Kubernetes tools' answers for every service once a minute, the
Watcher's metric rows with the time each value became visible, the other metric windows, the logs and the service
graph. A run during which a node or a telemetry pod changed, sampling stopped for over 3 minutes, or Chaos Mesh
did not reach the pod is thrown away and done again.

```bash
TARGET_ONLY=1 GCP_OWNER=<owner> infra/env/up.sh   # the demo and Chaos Mesh, no Sentinel
GCP_OWNER=<owner> infra/env/record.sh             # a Job in the cluster; goes on where the last window stopped
GCP_OWNER=<owner> infra/env/down.sh               # when it is done
```

At most 20,000 log lines a service are kept, newest first; a recording lists the services that had more
(`logs_cut`), and `python -m evaluation.recorder --refill` reads those again from Cloud Logging, which keeps them 30
days.

Recordings are in `gs://<project>-ml/eval/recordings/v1/`, one `<scenario>.json.gz` each. They never train the
detectors: their faults are journalled outside any labelled session.
