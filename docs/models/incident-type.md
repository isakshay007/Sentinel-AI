# Incident-type classifier

LightGBM (80 rounds), scored with numpy; SHAP values from a numpy TreeSHAP equal to LightGBM's
`pred_contrib` (ADR-0009). Version 20261223-2249, trained 2026-12-23T23:04:00+00:00.

## Intended use
A prior for the Diagnostician: Triage attaches the probabilities over bad_deployment, cpu_overload, error_rate_spike, latency_spike, memory_leak, service_down and the features that
decided them. The Diagnostician weighs it against the evidence; nothing acts on it.

## Data
Every minute of a fault run on its own service, labelled with the fault's catalog category: 560
minutes from 59 runs (bad_deployment 12, cpu_overload 10, error_rate_spike 4, latency_spike 5, memory_leak 11, service_down 17).
Features: each detector feature now and its maximum over the last 5 minutes.

## Evaluation
Cross-validated by fault run (5 folds): a run's minutes are never on both sides.

| | |
|---|---|
| Run accuracy (mean probability over the run) | 92% |
| Minute accuracy | 86% |
| Minute macro F1 | 0.854 |
| Majority class, for comparison | service_down (23% of minutes) |

| true \ predicted | bad_deployment | cpu_overload | error_rate_spike | latency_spike | memory_leak | service_down |
|---|---|---|---|---|---|---|
| bad_deployment | 88 | 1 | 2 | 1 | 1 | 0 |
| cpu_overload | 2 | 109 | 1 | 3 | 2 | 9 |
| error_rate_spike | 12 | 1 | 30 | 0 | 1 | 1 |
| latency_spike | 2 | 1 | 0 | 52 | 0 | 1 |
| memory_leak | 1 | 5 | 0 | 0 | 97 | 10 |
| service_down | 0 | 13 | 0 | 0 | 11 | 103 |

## Explanations
Mean |SHAP| over the training minutes, largest first:

| | |
|---|---|
| latency_z_max5 | 5.015 |
| error_z_max5 | 3.1937 |
| down_max5 | 2.6212 |
| latency_z_now | 2.261 |
| cpu_z_max5 | 2.1308 |
| restarts_max5 | 1.3924 |
| error_z_now | 0.9816 |
| restarts_now | 0.6073 |

## Limits
- Trained on faults injected into one OpenTelemetry Demo cluster (one Spot node, synthetic load): a few runs per kind of fault, not production traffic. Numbers are from those runs and say so; they are not a claim about other systems.
- It never acts: a signal goes to Triage, every action through the Policy Guard and, when risky, a human.
- Kinds of fault never injected (error_rate_spike when absent above) cannot be predicted.
