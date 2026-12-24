# ADR-0009: ML libraries stay out of the backend; models ship as plain arrays

Date: 2026-12-23 · Status: accepted

## Context
Phase 4 trains an Isolation Forest and an LSTM autoencoder (anomaly detection), LightGBM models (incident type,
time to recover) and k-means log clusters, mines log templates with Drain3, runs Spark on Dataproc Serverless,
checks drift with Evidently and orchestrates it all in a Vertex AI (Agent Platform) pipeline. STACK.md names
every one of these tools; it also says torch stays in `ml/` and `posttrain/`, out of the backend.

The Watcher, inside the backend, must score the detectors every poll. Two problems if it loads the trained
objects as they are:
- **Size and supply chain.** PyTorch, scikit-learn (with SciPy), Spark, Evidently and the pipeline SDK would add
  well over a gigabyte and hundreds of transitive packages to an image that today has about 30.
- **Code execution on load.** scikit-learn and PyTorch models are saved with pickle; loading a pickle runs code.
  Models come from the registry, which is written by the pipeline; a poisoned artifact (THREAT_MODEL T19) would
  become code running as Sentinel.

## Options
1. Load the native models in the backend (pickle / `torch.load`) — simplest; fails both problems.
2. Serve the models behind an endpoint (Vertex AI Endpoints or a model server in the cluster) — a per-hour
   endpoint cost and another network hop on the Watcher's hot path, for models that take microseconds.
3. Export each model to plain arrays and score it in the backend with numpy — a few dozen lines per model,
   checked against the native library's own output in tests.
4. ONNX Runtime for every model — one runtime, but a new dependency outside the stack for what numpy does.

## Decision
Option 3, for every model, LightGBM included:
- **`ml` dependency group** (training, the pipeline image, CI): scikit-learn, torch (CPU wheels from PyTorch's
  index on Linux), lightgbm, drain3, evidently (with `pandas<3`, which its 0.7 line needs), pyspark,
  google-cloud-aiplatform (Experiments only). `shap` is not installed: the numpy TreeSHAP below gives the same
  values (tests compare it with LightGBM's own `pred_contrib`).
- **kfp in its own uv project** (`ml/pipeline/`, own lock): kfp pins `kubernetes<31` and Sentinel's Kubernetes
  MCP server needs a newer client. kfp only compiles and submits the pipeline; its steps are container steps
  running `python -m ml.steps` in the `ml` image, which has no kfp.
- **No Vertex AI SDK in the backend**: it downloads the registry's champion over REST with `httpx` and
  `google-auth` (`ml/registry.py`), which it already has.
- **Backend image** adds only `numpy`. LightGBM models are scored from their JSON dump (`dump_model`) flattened
  into arrays, and their SHAP values come from a numpy port of path-dependent TreeSHAP; tests require both to
  equal `Booster.predict` and `pred_contrib`. (Loading LightGBM itself was the first plan: its native library
  needs OpenMP, which the slim image and a stock macOS lack, so `shap` and `lightgbm` both stay offline.)
- **Artifacts** are `.npz` arrays (`allow_pickle=False`) plus JSON metadata: Isolation Forest trees
  (feature, threshold, children, node sizes), LSTM weights, k-means centroids and vocabulary,
  LightGBM trees (children, feature, threshold, leaf value, node counts).
  `ml/runtime/` holds the numpy scorers; tests require them to match scikit-learn, PyTorch and LightGBM on the
  same inputs.
- The pipeline image (`docker/Dockerfile.ml`) carries the `ml` group; Spark jobs get Drain3 as a zip on
  Dataproc's Python path.

## Why
It keeps the hot path local and fast, keeps the backend image small, and removes the pickle-on-load risk
entirely, at the price of one numpy scorer per model type, which tests pin to the library's own scores.

## Consequences
- A new model type means a new scorer in `ml/runtime/` and its equivalence test.
- Training and serving can drift only if a scorer is wrong; the equivalence tests and the pipeline's evaluation
  (scored by the same runtime the Watcher uses) catch that.
- CI installs the `ml` group to test training code; the CPU-only torch index keeps that install small.
- Two lockfiles: `uv.lock` and `ml/pipeline/uv.lock`. The second changes only when the pipeline's tooling does.
