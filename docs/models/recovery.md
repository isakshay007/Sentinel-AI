# Time-to-recover regression

LightGBM (L1 loss), scored with numpy. Version 20261223-2249, trained 2026-12-23T23:04:00+00:00.

## Intended use
An estimate, shown with the type prior, of how long recovery usually takes for this kind of fault and severity.

## Data and evaluation
Incidents Sentinel resolved during a fault run (6: bad_deployment 1, cpu_overload 1, memory_leak 1, service_down 3),
target seconds from detection to recovery (median 183.8 s). Leave one incident out:

| | |
|---|---|
| MAE | 64.5 s |
| MAE of always guessing the median | 64.5 s |

## Limits
- Trained on faults injected into one OpenTelemetry Demo cluster (one Spot node, synthetic load): a few runs per kind of fault, not production traffic. Numbers are from those runs and say so; they are not a claim about other systems.
- It never acts: a signal goes to Triage, every action through the Policy Guard and, when risky, a human.
- Very few incidents: treat the estimate as a rough order of magnitude until the live evals add more.
