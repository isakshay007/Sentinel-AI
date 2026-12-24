# Sentinel's models (phase 4)

What the classical models do, how they are trained, scored and promoted, and where to see them. The data they
learn from is in [`data.md`](data.md); why they ship as numpy arrays is [ADR-0009](../adr/0009-ml-libraries-and-model-artifacts.md).
Each version's card (what it was trained on, how it scored, its limits) is in [`docs/models/`](../models/).

| Model | Used by | Trained with | Scored in the backend by |
| --- | --- | --- | --- |
| Anomaly detector: Isolation Forest **or** LSTM autoencoder (the pipeline picks one) | The Watcher, every poll; Triage's noise check; `detect_anomaly` | scikit-learn, PyTorch | `ml/runtime/iforest.py`, `lstm.py` |
| Incident-type classifier | Triage: a prior attached to the incident, shown to the Diagnostician as a prior, not evidence | LightGBM | `ml/runtime/gbdt.py` (trees and TreeSHAP) |
| Time-to-recover regression | Triage, with the classifier (`classify_incident`) | LightGBM | same |
| Log template clusters | The console's Models page | Drain3 (Spark), TF-IDF + k-means | — (read-only summary) |

## Detectors
- **Features** (`ml/runtime/features.py`): each health value against that service's own normal: a one-sided robust
  z-score (median and MAD of its normal training minutes, with a floor so a flat service doesn't alarm on noise),
  plus restarts and `down`. One model scores every service; an unseen service uses the pooled baseline.
- **Isolation Forest** on one minute's features; **LSTM autoencoder** on the last 10 minutes' (reconstruction
  error). Both trained on normal train minutes only. The LSTM takes the features as they are: they are already
  in units of each service's normal spread, and standardizing them again by their spread in normal minutes made
  features that are ~0 there (errors, restarts, down) explode (found on the first real data; tested).
- An Isolation Forest cannot score beyond the range it was trained on: a feature that never moved in normal
  minutes (`down`, `restarts`) is never split on, and a value far past the training maximum lands in the same leaf
  as the maximum. Its card reports this; the pipeline picks the LSTM when it finds more.
- **Alarm = score and evidence**: the score over the threshold (the 99.9th percentile of scores on the
  *calibration* minutes, times 1.05) **and** at least one metric past its own normal range at the last minute
  (normal + 3 spreads, a restart, or down), so every alarm names what moved. The first live run showed why: the
  LSTM reconstructs normal windows almost perfectly, so its threshold is tight, and a steady, harmless memory
  offset of 2 spreads after a pod restart raised incidents that named nothing. `Detector.alarms` is the one rule
  for both the Watcher and the evaluation. The Watcher still opens
  an incident only after two anomalous polls in a row.
- **Facts stay facts**: a Deployment with no available replica is down at once, and missing telemetry is an
  "observability degraded" incident; neither waits for a model.
- **Evaluation** (`ml/evaluate.py`): scored as the Watcher runs it, so a minute with no available replica alarms
  as a fact (`model_only_detection_rate` is the model alone).
  - detection: per fault run on the faulted service, found or not, and minutes from the inject to the first alarm;
  - false alarms: alarm episodes that *start* on a held-out normal minute, per 24 service-hours. An alarm that
    began during a fault and outlasts it is the same episode; `slow_to_clear` counts those that run on into
    held-out normal minutes.

  The thresholds the Watcher used before phase 4 are scored the same way, so every number has a baseline.

## Incident type and time to recover
- **Features**: the detector features at the root service now and their maximum over the last 5 minutes.
- **Classifier**: cross-validated by fault run (`GroupKFold`), reported as minute accuracy, run accuracy
  (majority vote over a run's minutes), macro F1 and the confusion matrix, next to the majority class.
  Explanations: the three features with the largest SHAP values for the predicted type.
- **Recovery**: seconds from detection to resolution of real incidents that happened during a fault run on the
  same service (live evals); leave-one-out mean absolute error next to the median's.

## Log clusters
The demo's Drain3 templates (P4-T2) as TF-IDF vectors over their words, k-means with k from 3 to 12 chosen by
silhouette. Each cluster lists its top words, example templates, line counts by service and the last hours'
counts per minute. `GET /api/ml/log-clusters`; the console's **Models** page.

## The pipeline (`ml/pipeline/pipeline.py`, Vertex AI Pipelines)
```
extract → check → train ─┬─ drift
                          └─ evaluate ── register ── [decision = promote] → promote
```
| Step | What it does |
| --- | --- |
| extract | BigQuery → the dataset (metrics, fault journal, incidents) |
| check | Stops the run unless there are ≥ 1,000 rows, ≥ 100 normal training minutes, ≥ 10 fault runs, ≥ 4 categories and nulls under their limits |
| train | Both detectors, the pick, the incident models, log clusters, model cards; one Experiments run with params and metrics |
| drift | Evidently on the detector's features and score: training minutes vs the last 24 hours' minutes that no recorded fault touched (HTML report and metrics) |
| evaluate | Candidate vs champion (or vs the threshold rules when there is none), same runs and minutes; the rollout stage |
| register | A new version under `sentinel-models` in the Model Registry; files in `gs://<project>-ml/models/<version>/` |
| promote | Moves the `champion` alias (and drops `challenger` when the challenger is promoted) |

**Gates** (`ml/promotion.py`): detection rate at most 0.05 lower, false alarms per service-day at most 0.5
higher, median minutes to detect at most 1 higher; incident-type run accuracy at most 0.05 lower.

**Staged rollout**:
- no champion yet: a candidate that passes the gates against the threshold rules becomes `champion`;
- a `challenger` with ≥ 100 shadow polls, no more than 1 % extra alarms over the champion, that still passes the
  gates: promoted;
- otherwise a candidate that passes the gates becomes the `challenger`: the backend scores it on every Watcher
  poll beside the champion, never acting on it, and merges one row per service-minute into BigQuery `shadow`;
- otherwise: hold.

The backend loads the registry's `champion` (and `challenger`) at startup when `SENTINEL_MODEL_SOURCE=registry`
(the chart's default); otherwise, or if the download fails, the copies committed in `ml/models/`.

## Commands
```bash
uv run --group ml python -m ml.steps check --data data/cache/dataset.json --report /tmp/check.json
uv run --group ml python -m ml.train.detectors              # train into ml/models/ from the cached dataset
uv run --group ml python -m ml.drift                        # Evidently report on the cached dataset
uv run --group ml python -m ml.cards                        # cards for ml/models/ into docs/models/
GCP_OWNER=<you> infra/env/build_ml_image.sh                 # the pipeline's image, on Cloud Build
uv run --project ml/pipeline python ml/pipeline/pipeline.py run --image <image> --wait
```

## Results
Two pipeline runs on 2026-12-23. Every number below is from run 2 (`sentinel-training-20261223211950`, data
up to 02:05 UTC): 71 fault runs in 6 categories, 1,149 / 268 / 182 normal minutes for train / calibration / test.
Small samples: read each rate with its count.

**Detectors**, scored as the Watcher runs them, on every fault run and the held-out normal minutes:

| | Detection (runs) | Median minutes to detect | False alarms per service-day (episodes) | Model alone |
| --- | --- | --- | --- | --- |
| LSTM autoencoder (picked) | 0.944 (67 / 71) | 0.9 | 0.0 (0) | 0.944 |
| Isolation Forest | 0.662 (47 / 71) | 1.2 | 0.0 (0) | 0.380 |
| Thresholds before phase 4 | 0.887 (63 / 71) | 1.0 | 7.91 (1) | — |

By category, LSTM / thresholds: bad deployment 16/16 / 16/16, CPU 9/11 / 9/11, error rate 4/4 / 2/4, latency
7/7 / 7/7, memory leak 10/12 / 8/12, service down 21/21 / 21/21. The Isolation Forest finds no memory leak (0/12)
and one latency fault in seven: the range limit above.

**What the LSTM adds.** The evidence rule alone (any metric past its normal range) finds the same 67 runs but
keeps the one false-alarm episode (7.91 per service-day); the LSTM's score is what removes it, at 0.1 minutes
of median delay. It vetoes few minutes: 2 of the 17 normal minutes with evidence, 5 of 522 fault minutes. Its
threshold is the 99.9th percentile of windows made only of calibration normal minutes; a normal minute whose last
10 minutes still hold a fault scores high, so after a fault it is the evidence rule that ends the alarm
(`slow_to_clear`: 3 episodes).

**Incident type**: run accuracy 0.943 over 70 runs (minute accuracy 0.883, macro F1 0.872) against 0.249 for
always saying the majority class (`service_down`). Its main confusion: memory leak read as service down (15
minutes), error-rate spike as bad deployment (10).

**Time to recover**: mean absolute error 75 s against 69 s for always predicting the median (189 s), over 7
incidents. Not better than the median yet: too few resolved incidents; the tool shows both.

**Log clusters**: 345 demo templates in 12 clusters (silhouette 0.068: the groups overlap). The largest are cart
and service lifecycle lines (122 templates, 110 K lines) and the payment's "invalid token" failures (8
templates, 67 K lines).

**Drift**: run 2's step compared the training minutes with every minute of the last 24 hours, injected faults
included, and called 6 of 7 columns drifted: true and useless. It now leaves out minutes a recorded fault touched;
on the same data 5 of 7 still drift, with smaller distances (CPU 0.83, latency 0.29, errors 0.25). Today's
normal minutes include cold starts after redeploys, and there are few of them; the remedy drift asks for, a
retrain, is what run 2 is.

**Rollout**: run 1 (`sentinel-training-20261223174952`) passed the gates against the thresholds and became
`champion` (version 1). Run 2 (version 2) passed them against the champion (the same detection, false alarms
and delay; type run accuracy 0.943 against 0.915) and became `challenger`: it needs 100 shadow polls before it
can be promoted, and the GKE window closed first. `ml/models/` holds version 1, plus run 2's log clusters (the
first run with Spark templates).

**Live**, with version 1 in the Watcher on GKE (`evaluation.live_eval`, six scenarios): every fault was
detected: memory leak 141 s, CPU 70 s, service down 10 s, latency 86 s, cache down 10 s, bad deployment 252 s
(its errors reached Managed Prometheus about 3.5 minutes after the rollout). See the phase 4 Result for what the
live run found.
