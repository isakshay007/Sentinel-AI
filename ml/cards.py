"""Model cards (P4-T7): one Markdown page per model of a trained set, from its artifact and evaluation, with the
data it saw, how it scored against today's threshold rules, what explains its answers, and its limits. The
training step writes them into every registered version (``<set>/cards/``); ``docs/models/`` holds the
champion's.

    python -m ml.cards [--models ml/models] [--dataset data/cache/dataset.json] [--out docs/models]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np

from ml import dataset as D

LIMITS = (
    "Trained on faults injected into one OpenTelemetry Demo cluster (one Spot node, synthetic load): a few runs per "
    "kind of fault, not production traffic. Numbers are from those runs and say so; they are not a claim about "
    "other systems.",
    "It never acts: a signal goes to Triage, every action through the Policy Guard and, when risky, a human.",
)


def _meta(path: Path) -> dict[str, Any] | None:
    return json.loads((path / "meta.json").read_text()) if (path / "meta.json").exists() else None


def _table(rows: list[tuple[str, Any]]) -> str:
    return "\n".join(["| | |", "|---|---|", *[f"| {k} | {v} |" for k, v in rows]])


def _pct(value: Any) -> str:
    return f"{value:.0%}" if isinstance(value, int | float) else "n/a"


def detector_card(meta: dict[str, Any], champion: bool) -> str:
    e = meta.get("evaluation", {})
    kind = {"iforest": "Isolation Forest (100 trees)", "lstm": "LSTM autoencoder over the last 10 minutes"}
    return f"""# Detector: {meta.get("name")} {"(champion)" if champion else ""}

{kind.get(meta.get("kind", ""), meta.get("kind"))}, trained on normal minutes only and scored in the backend with
numpy (ml/runtime, ADR-0009). Version {meta.get("version")}, trained {meta.get("trained_at")}.

## Intended use
Decide, every Watcher poll, whether a service's last minutes look like a fault; name the metrics that moved so
the Signal and the Diagnostician read the same evidence as before. Liveness and missing telemetry stay facts the
Watcher checks itself.

## Data
{
        _table(
            [
                ("Features", ", ".join(meta.get("features", []))),
                ("Training minutes (normal)", meta.get("train_minutes")),
                ("Calibration minutes (threshold)", meta.get("calibration_minutes")),
                ("Test minutes (false alarms)", meta.get("test_minutes")),
                ("Fault runs (detection)", meta.get("fault_runs")),
            ]
        )
    }

## Evaluation
As measured when this version was trained, on the data of that run (later comparisons: docs/ml/models.md).
Threshold {meta.get("threshold"):.4f}: at most 1 in 1,000 calibration minutes above it. Detection is per fault run
on its own service, from injection to recovery + 5 minutes; false alarms are episodes on held-out normal minutes.

{
        _table(
            [
                ("Runs detected", f"{e.get('detected')} of {e.get('runs')} ({_pct(e.get('detection_rate'))})"),
                ("Median minutes to detect", e.get("median_delay_min")),
                ("False alarms per service-day", e.get("false_alarms_per_day")),
                ("By kind of fault", ", ".join(f"{k} {v}" for k, v in (e.get("by_category") or {}).items())),
            ]
        )
    }

## Explanations
An alarm needs the score over the threshold and at least one metric past its normal range: more than 3 spreads
above the service's normal (robust z-score), a restart, or down. It lists those metrics, with that bound as the
threshold. Memory must also be near its limit (85%) or have grown by 3 spreads within the detector's window: pods that
run for hours rest higher than the ones the normal was learned from.

## Limits
{chr(10).join(f"- {limit}" for limit in LIMITS)}
- Normal is each service's median and spread in the training minutes: a release that changes a service's normal
  needs retraining (the drift report shows it).
"""


def mean_abs_shap(model: Any, features: np.ndarray, names: list[str]) -> list[tuple[str, float]]:
    """Mean |SHAP| per feature over samples (all classes summed), largest first."""
    totals = np.zeros(len(names))
    for x in features:
        totals += np.abs(model.contributions(x)[:, : len(names)]).sum(axis=0)
    order = np.argsort(-totals)
    return [(names[i], round(float(totals[i] / max(len(features), 1)), 4)) for i in order if totals[i] > 0]


def type_card(meta: dict[str, Any], shap: list[tuple[str, float]]) -> str:
    e = meta.get("evaluation", {})
    matrix = e.get("confusion", {})
    classes = matrix.get("classes", [])
    header = "| true \\ predicted | " + " | ".join(classes) + " |\n|---|" + "---|" * len(classes)
    rows = "\n".join(
        f"| {c} | " + " | ".join(str(n) for n in r) + " |"
        for c, r in zip(classes, matrix.get("matrix", []), strict=False)
    )
    return f"""# Incident-type classifier

LightGBM ({meta.get("rounds")} rounds), scored with numpy; SHAP values from a numpy TreeSHAP equal to LightGBM's
`pred_contrib` (ADR-0009). Version {meta.get("version")}, trained {meta.get("trained_at")}.

## Intended use
A prior for the Diagnostician: Triage attaches the probabilities over {", ".join(classes)} and the features that
decided them. The Diagnostician weighs it against the evidence; nothing acts on it.

## Data
Every minute of a fault run on its own service, labelled with the fault's catalog category: {e.get("minutes")}
minutes from {e.get("runs")} runs ({", ".join(f"{k} {v}" for k, v in (e.get("runs_by_class") or {}).items())}).
Features: each detector feature now and its maximum over the last 5 minutes.

## Evaluation
Cross-validated by fault run ({e.get("folds")} folds): a run's minutes are never on both sides.

{
        _table(
            [
                ("Run accuracy (mean probability over the run)", _pct(e.get("run_accuracy"))),
                ("Minute accuracy", _pct(e.get("minute_accuracy"))),
                ("Minute macro F1", e.get("minute_macro_f1")),
                (
                    "Majority class, for comparison",
                    f"{e.get('majority_class')} ({_pct(e.get('majority_minute_accuracy'))} of minutes)",
                ),
            ]
        )
    }

{header}
{rows}

## Explanations
Mean |SHAP| over the training minutes, largest first:

{_table([(name, value) for name, value in shap[:8]])}

## Limits
{chr(10).join(f"- {limit}" for limit in LIMITS)}
- Kinds of fault never injected (error_rate_spike when absent above) cannot be predicted.
"""


def recovery_card(meta: dict[str, Any]) -> str:
    e = meta.get("evaluation", {})
    return f"""# Time-to-recover regression

LightGBM (L1 loss), scored with numpy. Version {meta.get("version")}, trained {meta.get("trained_at")}.

## Intended use
An estimate, shown with the type prior, of how long recovery usually takes for this kind of fault and severity.

## Data and evaluation
Incidents Sentinel resolved during a fault run ({e.get("scenarios")}: {", ".join(f"{k} {v}" for k, v in (e.get("by_category") or {}).items())}),
target seconds from detection to recovery (median {e.get("median_s")} s). Leave one incident out:

{_table([("MAE", f"{e.get('mae_s')} s"), ("MAE of always guessing the median", f"{e.get('median_baseline_mae_s')} s")])}

## Limits
{chr(10).join(f"- {limit}" for limit in LIMITS)}
- Very few incidents: treat the estimate as a rough order of magnitude until the live evals add more.
"""


def clusters_card(meta: dict[str, Any], clusters: list[dict[str, Any]]) -> str:
    rows = [(", ".join(c["top_terms"][:4]), f"{c['templates']} templates, {c['lines']:,} lines") for c in clusters]
    return f"""# Log template clusters

k-means (k = {meta.get("k")}, chosen by silhouette) over TF-IDF of {meta.get("templates")} Drain3 templates of the
demo's logs ({meta.get("lines"):,} lines). Version {meta.get("version")}.

## Intended use
The console's Models page: which kinds of log line each service writes and how often, so a person can see what
changed during an incident. Not used by any agent's decision.

## Clusters
{_table(rows)}

## Silhouette by k
{_table([(k, v) for k, v in sorted(meta.get("silhouette", {}).items(), key=lambda kv: int(kv[0]))])}

## Limits
- Templates come from a few hours of the demo; a new release brings new templates that fall into the nearest
  cluster until the next training run.
"""


def write(models: Path, out: Path, dataset: Path | None = None) -> list[Path]:
    """Every card a model set supports into ``out``."""
    from ml.runtime import features as F
    from ml.runtime import incidents as I

    out.mkdir(parents=True, exist_ok=True)
    champion = (models / "CHAMPION").read_text().strip() if (models / "CHAMPION").exists() else None
    written = []
    for name in ("iforest", "lstm"):
        meta = _meta(models / name)
        if meta:
            written.append(out / f"detector-{name}.md")
            written[-1].write_text(detector_card(meta, name == champion))
    meta = _meta(models / "incident_type")
    if meta:
        model = I.load(models / "incident_type")
        shap: list[tuple[str, float]] = []
        if dataset is not None and dataset.exists() and isinstance(model, I.TypeModel):
            from ml.train.incidents import type_samples

            ds = D.load(dataset)
            x, _, _ = type_samples(ds, F.fit_baseline(D.split(ds.rows).train))
            shap = mean_abs_shap(model.model, x, I.FEATURE_NAMES)
        written.append(out / "incident-type.md")
        written[-1].write_text(type_card(meta, shap))
    meta = _meta(models / "recovery")
    if meta:
        written.append(out / "recovery.md")
        written[-1].write_text(recovery_card(meta))
    meta = _meta(models / "log_clusters")
    if meta and (models / "log_clusters" / "clusters.json").exists():
        written.append(out / "log-clusters.md")
        written[-1].write_text(clusters_card(meta, json.loads((models / "log_clusters" / "clusters.json").read_text())))
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.cards", description=__doc__.split("\n")[0])
    parser.add_argument("--models", type=Path, default=Path(__file__).resolve().parent / "models")
    parser.add_argument("--dataset", type=Path, default=D.CACHE)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent / "docs" / "models")
    args = parser.parse_args(argv)
    for path in write(args.models, args.out, args.dataset):
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
