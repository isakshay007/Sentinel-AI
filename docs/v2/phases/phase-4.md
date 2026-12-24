# Phase 4 — Data and classical ML

Branch: `v2/phase-4-ml` · Dates: 2027-04-05 → 2027-05-16 (started early, 2026-12-23)

## Goal
The Watcher decides with trained detectors instead of hand-set thresholds, Triage gets a learned prior on the
incident type, and every model comes out of one repeatable pipeline: telemetry and logs land in BigQuery, Spark
turns logs into features, a Vertex AI (Agent Platform) pipeline checks the data, trains, evaluates against the
current model, registers and promotes only a better one, with lineage in ML Metadata. A challenger detector
runs in shadow next to the champion, and a drift job says when the inputs have moved.

## Starting point (2026-12-23)
- `backend/telemetry.check_anomalies` compares five PromQL values per service with fixed thresholds
  (`THRESHOLDS`, `LATENCY_MS`, tuned by hand on GKE); the Watcher signals after two anomalous polls in a row.
- No warehouse: incidents live in the window's Postgres, which `down.sh` deletes; logs stay 30 days in Cloud
  Logging; GKE system metrics (CPU, memory, restarts) 6 weeks and span metrics 24 months in Managed Prometheus.
- Labels exist only as fault start and end times in the live eval's JSON files (2026-12-21/22 windows), plus
  `detector_label` events that Triage writes when it dismisses an alert (P3-T3).
- No ML libraries in the project.

## Approach

**Data (T1).** A BigQuery dataset `sentinel_ml` in the env layer (free to keep, inside the 10 GB free tier):
- `metrics`: one row per service per minute with the six health values (the Watcher's own PromQL, run as
  range queries). `python -m ml.export_metrics` exports a time range; the Helm chart runs it as a CronJob every
  15 minutes while a window is up, and `down.sh` runs a last export before closing. Rows are keyed on
  (service, minute), so overlapping exports do not duplicate. A backfill brings in the December windows before
  their system metrics expire.
- `logs`: a Cloud Logging sink (Terraform) of the demo namespace's container logs.
- `faults`: every injected fault with start, end and category (`faults/runner` records it; the December
  windows are backfilled from the eval results).
- `incidents`: the window's incidents and events (detection, outcome, time to recover, Triage labels),
  exported by the same CronJob.

**Spark (T2).** One PySpark job (`ml/spark/log_features.py`) runs Drain3 template mining per partition over
LogHub HDFS (11 M lines, downloaded once to a Cloud Storage bucket) and the demo logs from BigQuery, and writes
template and per-service, per-minute template-count tables. It runs locally (`spark-submit`, tests in CI) and
once on Dataproc Serverless on the full data. LogHub's labelled blocks give the template features a
benchmark (anomaly detection on HDFS blocks) that does not depend on our small demo dataset.

**Detectors (T3).** Features per service per minute: each health value against that service's own baseline
(robust z-score, one-sided: only "worse" counts), plus `up`. Isolation Forest is the baseline; an LSTM
autoencoder over the last 10 minutes is the sequence model. Both are trained in `ml/` (scikit-learn, PyTorch)
and exported as plain arrays (Isolation Forest trees, LSTM weights) that the backend scores with numpy: no
PyTorch or scikit-learn in the backend image (STACK.md keeps torch in `ml/`), and no pickle is ever loaded
(ADR-0009). A detector reports which metrics moved, so the Signal keeps the shape the Diagnostician uses.
Evaluation is per fault run: detection rate, minutes to detect, false alarms per service-hour on fault-free
minutes, compared with today's thresholds. `detect_anomaly` (MCP) and `check_anomalies` use the champion.

**Classifier and regression (T4).** LightGBM on the features around detection predicts the incident type
(service_down, cpu_overload, memory_leak, latency_spike, error_rate_spike, bad_deployment); Triage attaches the
probabilities as a prior that the Diagnostician sees. A second LightGBM model estimates time to recover. SHAP
values come from a numpy TreeSHAP equal to LightGBM's `pred_contrib` at runtime and from `shap` in the model card. Evaluation is
grouped by fault run, so minutes of one run never sit in both train and test.

**Log clusters (T5).** k-means over TF-IDF of Drain3 templates; the console gets a page of clusters (top
templates, counts by service, recent minutes) from the artifact the pipeline produces.

**Pipeline (T6).** A Vertex AI pipeline (Kubeflow Pipelines SDK) with components in one `ml` image:
extract from BigQuery → data checks (schema, row counts, label coverage, drift) → train detectors, classifier,
regression, clusters → evaluate the candidate against the current champion on the same held-out runs →
register in Model Registry as a new version (alias `challenger`) → promote to `champion` only when it passes the
gates. Parameters and metrics go to Vertex AI Experiments; artifacts and their lineage to ML Metadata. The
backend loads the `champion` (and `challenger`) artifacts from the registry, or the copies committed under
`ml/models/` when there is no registry (local, CI).

**Shadow, drift, cards (T7).** The Watcher scores every poll with champion and challenger; only the champion
decides, the challenger's verdicts go to a shadow table and are compared in the pipeline's promotion gate.
An Evidently report compares recent detector inputs with the training reference (a pipeline step and a command);
model cards (`docs/models/`) are written by the pipeline: data, metrics, limits, intended use.

**Windows.** Two GKE windows: one to collect labelled data (the demo under load, Sentinel's Watcher off so
faults are not fixed, a scheduler injecting every catalog fault several times with quiet gaps, ~3 hours), one at
the end to run the live scenarios with the ML Watcher. Dataproc and the pipeline run without a cluster.

**Order:** T1 → T2 → T3 → T4 → T5 → T6 → T7, with the data window after T1 (exporter and fault records in
place) and the verification window after T7.

## Risks
- **Little labelled data.** Eleven fault types, a few runs each. Mitigation: the data window repeats every
  fault; evaluation is grouped by run and reported with its sample size; LogHub HDFS gives the log features a
  real benchmark; no claim beyond what the numbers show.
- **ML detectors worse than the tuned thresholds.** The gate compares against the thresholds on the same runs;
  the README reports both. If a detector misses a fault class, the features are fixed, not the threshold
  quietly kept.
- **Image size and supply chain.** torch, scikit-learn, Spark, Evidently and the pipeline SDK stay in the `ml`
  dependency group and the `ml` image; the backend gains only numpy (ADR-0009).
- **Cost** (phase budget $6): two windows (~$1), one Dataproc Serverless batch (~$0.20), a few pipeline runs
  (~$0.10–0.30 each), BigQuery inside its free tier, ~1.5 GB of LogHub in Cloud Storage (~$0.03/month).
- **System metrics expire after 6 weeks.** The December backfill runs in T1, before they do.

## Exit checks
- [x] The Watcher runs only on ML detectors (liveness and missing telemetry stay facts, not anomaly scores):
  `check_anomalies` is deleted; the live check ran with the registry's champion (version 1, LSTM) in the Watcher
- [x] Retraining is one pipeline run: run 2 retrained every model on the new data and registered a challenger
- [x] Lineage visible in ML Metadata: run 2's graph (8 artifacts, 8 executions, 20 events); both runs in
  Experiments `sentinel-ml`

## Result
Phase 4 finished on 2026-12-23 (EST). Numbers in `docs/ml/models.md`; data in `docs/ml/data.md`.

- **Data**: one BigQuery dataset holds 18,199 service-minutes, 71 labelled fault runs in 6 categories, 70
  incidents, the demo's logs and LogHub's HDFS benchmark. One Dataproc Serverless batch mined 46 HDFS templates
  (all 575,061 blocks, LogHub's anomaly count exactly) and 356 demo templates.
- **Detector**: the LSTM autoencoder found 67 of 71 fault runs, median 0.9 minutes, with no false alarm on the
  182 held-out normal minutes; the old thresholds found 63, with 7.91 false alarms per service-day. The evidence
  rule finds the faults; the LSTM's score is what removes the false alarm. Small samples, stated as such.
- **Incident type**: run accuracy 0.943 against 0.249 for the majority class. **Time to recover**: not better than
  the median yet (7 incidents).
- **Pipeline**: two Vertex AI runs. Run 1 made the LSTM set the first `champion` against the thresholds; run 2
  retrained on the live-check data and registered version 2 as `challenger`, waiting for its shadow record.
- **Live check** (GKE, the champion in the Watcher): all six scenario faults detected (10 s to 252 s); 5 of 6
  resolved. What the live check found:
  - the Spot node was preempted mid-run: every pod down for 5 minutes, barely visible in the metrics. Real
    incidents for every service, which then blocked the next scenarios; the scenarios were rerun, and the
    preemption is recorded as a disruption so its minutes are not labelled (`python -m faults disruption`);
  - alarms that named nothing (a steady 2-spread memory offset over the LSTM's tight threshold): an alarm now
    needs a metric past its normal range as well;
  - back-to-back scenarios leave incidents open (a cascade, a cold start after the previous scenario's cleanup, a
    reopened incident escalated to a human), and an open incident holds its service: the CPU scenario was
    detected but queued behind one and not fixed in time. Lifecycle, not detection: a phase 5 eval concern;
  - the Diagnostician still named the wrong root cause in 3 of 6 scenarios with the type prior attached.
- **Cost**: two GKE windows, one Dataproc batch (~$0.08), two pipeline runs, four image builds: an estimated
  $2–3, inside the $6 budget (billing lags a day).
