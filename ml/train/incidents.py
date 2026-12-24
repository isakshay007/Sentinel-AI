"""Train the incident-type classifier and the time-to-recover regression (P4-T4): LightGBM, evaluated grouped by
fault run so minutes of one run never sit on both sides of a split.

- **Type.** Every minute of a fault run on its own service (labelled with the fault's catalog category) is a
  sample; features are the minute's detector features and their maximum over the last 5 minutes. Evaluation is
  cross-validated by run: minute accuracy and macro F1, and run accuracy (mean probability over the run's
  minutes). The majority class is the floor to beat.
- **Recovery.** Every incident Sentinel resolved during a fault run (the incidents table: exported from the
  console's database; December's backfilled from the live evals) is a sample: the run's category and how hard
  the fault hit in the minutes up to detection; the target is seconds from detection to recovery. Evaluated leave
  one out, against always predicting the median.

    python -m ml.train.incidents [--dataset data/cache/dataset.json] [--out ml/models]
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from faults import catalog
from ml import dataset as D
from ml.runtime import features as F
from ml.runtime import incidents as I
from ml.runtime.gbdt import GBDT

MODELS = Path(__file__).resolve().parent.parent / "models"
SEED = 0
TYPE_PARAMS = {
    "objective": "multiclass",
    "num_leaves": 8,
    "min_data_in_leaf": 5,
    "learning_rate": 0.1,
    "feature_fraction": 0.9,
    "lambda_l2": 1.0,
    "verbose": -1,
    "seed": SEED,
    "deterministic": True,
    "num_threads": 1,
}
TYPE_ROUNDS = 80
RECOVERY_PARAMS = {
    "objective": "regression_l1",
    "num_leaves": 4,
    "min_data_in_leaf": 3,
    "learning_rate": 0.1,
    "lambda_l2": 1.0,
    "verbose": -1,
    "seed": SEED,
    "deterministic": True,
    "num_threads": 1,
}
RECOVERY_ROUNDS = 40


# --- incident type ---------------------------------------------------------------------------------------


def type_samples(ds: D.Dataset, baseline: F.Baseline) -> tuple[np.ndarray, list[str], list[str]]:
    """(minutes, 12) features, each minute's category and run key: the fault-run minutes of their own service."""
    xs, ys, groups = [], [], []
    for rows in ds.by_service().values():
        for i, r in enumerate(rows):
            if r["label"] in catalog.CATEGORIES and r["run"]:
                history = [
                    h for h in rows[max(0, i - I.WINDOW + 1) : i + 1] if r["ts"] - h["ts"] < timedelta(minutes=I.WINDOW)
                ]
                xs.append(I.window_features(history, baseline))
                ys.append(r["label"])
                groups.append(r["run"])
    return (np.vstack(xs) if xs else np.zeros((0, len(I.FEATURE_NAMES)))), ys, groups


def _fit_type(x: np.ndarray, y: np.ndarray, classes: list[str]) -> Any:
    import lightgbm

    data = lightgbm.Dataset(x, label=y, feature_name=I.FEATURE_NAMES, free_raw_data=False)
    return lightgbm.train({**TYPE_PARAMS, "num_class": len(classes)}, data, num_boost_round=TYPE_ROUNDS)


def evaluate_type(x: np.ndarray, labels: list[str], groups: list[str], classes: list[str]) -> dict[str, Any]:
    """Cross-validated by run (GroupKFold): minute and run accuracy, macro F1, the majority-class floor."""
    from sklearn.metrics import confusion_matrix, f1_score
    from sklearn.model_selection import GroupKFold

    y = np.array([classes.index(c) for c in labels])
    g = np.array(groups)
    folds = min(5, len(set(groups)))
    probs = np.zeros((len(y), len(classes)))
    for train_idx, test_idx in GroupKFold(n_splits=folds).split(x, y, g):
        model = _fit_type(x[train_idx], y[train_idx], classes)
        probs[test_idx] = model.predict(x[test_idx])
    pred = probs.argmax(axis=1)
    runs = sorted(set(groups))
    run_true = [y[g == run][0] for run in runs]
    run_pred = [int(probs[g == run].mean(axis=0).argmax()) for run in runs]
    majority = Counter(labels).most_common(1)[0][0]
    return {
        "folds": folds,
        "minutes": len(y),
        "runs": len(runs),
        "minute_accuracy": round(float((pred == y).mean()), 3),
        "minute_macro_f1": round(float(f1_score(y, pred, average="macro")), 3),
        "run_accuracy": round(float(np.mean(np.array(run_true) == np.array(run_pred))), 3),
        "majority_class": majority,
        "majority_minute_accuracy": round(labels.count(majority) / len(labels), 3),
        "confusion": {
            "classes": classes,
            "matrix": confusion_matrix(y, pred, labels=list(range(len(classes)))).tolist(),
        },
        "runs_by_class": dict(Counter(labels[groups.index(run)] for run in runs)),
    }


def train_type(ds: D.Dataset, baseline: F.Baseline, out: Path, facts: dict[str, Any]) -> dict[str, Any]:
    x, labels, groups = type_samples(ds, baseline)
    classes = sorted(set(labels))
    if len(set(groups)) < 4 or len(classes) < 2:
        raise SystemExit(f"only {len(set(groups))} fault runs in {len(classes)} categories: collect data first")
    report = evaluate_type(x, labels, groups, classes)
    model = _fit_type(x, np.array([classes.index(c) for c in labels]), classes)
    meta = {
        "name": "incident_type",
        "kind": "incident_type",
        "classes": classes,
        "features": I.FEATURE_NAMES,
        "params": TYPE_PARAMS,
        "rounds": TYPE_ROUNDS,
        "runs": report["runs"],
        "evaluation": report,
        **facts,
    }
    I.save(out / "incident_type", meta, baseline, GBDT.from_dump(model.dump_model()))
    return report


# --- time to recover -------------------------------------------------------------------------------------


def recovery_samples(ds: D.Dataset) -> list[dict[str, Any]]:
    """Incidents Sentinel resolved during a fault run on the same service: the run's category, the service's
    minutes from the run's start to detection, and seconds from detection to recovery."""
    services = ds.by_service()
    out = []
    for inc in ds.incidents:
        detected, resolved = inc.get("detected_at"), inc.get("resolved_at")
        if not detected or not resolved or inc.get("status") != "resolved" or resolved <= detected:
            continue
        run = next((r for r in ds.runs if r.target == inc.get("service") and r.start <= detected < r.end + D.LAG), None)
        if run is None:
            continue
        history = [r for r in services.get(run.target, []) if run.start - timedelta(minutes=1) <= r["ts"] <= detected]
        if not history:
            continue
        seconds = (resolved - detected).total_seconds()
        out.append({"category": run.category, "history": history, "seconds": seconds, "run": run.key})
    return out


def _fit_recovery(x: np.ndarray, y: np.ndarray, names: list[str]) -> Any:
    import lightgbm

    data = lightgbm.Dataset(x, label=y, feature_name=names, free_raw_data=False, params={"min_data_in_bin": 1})
    return lightgbm.train(RECOVERY_PARAMS, data, num_boost_round=RECOVERY_ROUNDS)


def train_recovery(ds: D.Dataset, baseline: F.Baseline, out: Path, facts: dict[str, Any]) -> dict[str, Any]:
    samples = recovery_samples(ds)
    if len(samples) < 6:
        raise SystemExit(f"only {len(samples)} resolved incidents during fault runs: run the live evals first")
    categories = list(catalog.CATEGORIES)
    names = [f"category_{c}" for c in categories] + [f"{f}_max{I.WINDOW}" for f in F.FEATURES]
    meta: dict[str, Any] = {"name": "recovery", "kind": "recovery", "categories": categories, "features": names}
    shell = I.RecoveryModel(meta, baseline, None)
    x = np.vstack([shell.row(s["category"], s["history"]) for s in samples])
    y = np.array([s["seconds"] for s in samples])
    errors, floor = [], []
    for i in range(len(y)):  # leave one run out
        keep = np.arange(len(y)) != i
        model = _fit_recovery(x[keep], y[keep], names)
        errors.append(abs(float(model.predict(x[i : i + 1])[0]) - y[i]))
        floor.append(abs(float(np.median(y[keep])) - y[i]))
    report = {
        "scenarios": len(y),
        "by_category": dict(Counter(s["category"] for s in samples)),
        "median_s": round(float(np.median(y)), 1),
        "mae_s": round(float(np.mean(errors)), 1),
        "median_baseline_mae_s": round(float(np.mean(floor)), 1),
    }
    model = _fit_recovery(x, y, names)
    meta.update({"params": RECOVERY_PARAMS, "rounds": RECOVERY_ROUNDS, "evaluation": report, **facts})
    I.save(out / "recovery", meta, baseline, GBDT.from_dump(model.dump_model()))
    return report


def train(ds: D.Dataset, out: Path, version: str) -> dict[str, Any]:
    train_rows = D.split(ds.rows).train
    baseline = F.fit_baseline(train_rows)
    facts = {"trained_at": datetime.now(UTC).isoformat(timespec="seconds"), "version": version}
    return {
        "incident_type": train_type(ds, baseline, out, facts),
        "recovery": train_recovery(ds, baseline, out, facts),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.train.incidents", description=__doc__.split("\n")[0])
    parser.add_argument("--dataset", type=Path, default=D.CACHE)
    parser.add_argument("--out", type=Path, default=MODELS)
    parser.add_argument("--version", default=datetime.now(UTC).strftime("%Y%m%d-%H%M"))
    args = parser.parse_args(argv)
    print(json.dumps(train(D.load(args.dataset), args.out, args.version), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
