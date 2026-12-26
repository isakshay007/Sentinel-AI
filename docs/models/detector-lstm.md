# Detector: lstm (champion)

LSTM autoencoder over the last 10 minutes, trained on normal minutes only and scored in the backend with
numpy (ml/runtime, ADR-0009). Version 20261223-2249, trained 2026-12-23T23:03:43+00:00.

## Intended use
Decide, every Watcher poll, whether a service's last minutes look like a fault; name the metrics that moved so
the Signal and the Diagnostician read the same evidence as before. Liveness and missing telemetry stay facts the
Watcher checks itself.

## Data
| | |
|---|---|
| Features | cpu_z, memory_z, latency_z, error_z, restarts, down |
| Training minutes (normal) | 1100 |
| Calibration minutes (threshold) | 237 |
| Test minutes (false alarms) | 171 |
| Fault runs (detection) | 60 |

## Evaluation
As measured when this version was trained, on the data of that run (later comparisons: docs/ml/models.md).
Threshold 0.0117: at most 1 in 1,000 calibration minutes above it. Detection is per fault run
on its own service, from injection to recovery + 5 minutes; false alarms are episodes on held-out normal minutes.

| | |
|---|---|
| Runs detected | 58 of 60 (97%) |
| Median minutes to detect | 0.7 |
| False alarms per service-day | 8.42 |
| By kind of fault | bad_deployment 13/13, cpu_overload 10/10, error_rate_spike 4/4, latency_spike 5/5, memory_leak 9/11, service_down 17/17 |

## Explanations
An alarm needs the score over the threshold and at least one metric past its normal range: more than 3 spreads
above the service's normal (robust z-score), a restart, or down. It lists those metrics, with that bound as the
threshold. Memory must also be near its limit (85%) or have grown by 3 spreads within the detector's window: pods that
run for hours rest higher than the ones the normal was learned from.

## Limits
- Trained on faults injected into one OpenTelemetry Demo cluster (one Spot node, synthetic load): a few runs per kind of fault, not production traffic. Numbers are from those runs and say so; they are not a claim about other systems.
- It never acts: a signal goes to Triage, every action through the Policy Guard and, when risky, a human.
- Normal is each service's median and spread in the training minutes: a release that changes a service's normal
  needs retraining (the drift report shows it).
