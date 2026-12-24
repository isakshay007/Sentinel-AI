"""The training pipeline's steps (P4-T6), one command each, run in the ``ml`` image by the Vertex AI pipeline
(ml/pipeline/) or by hand:

    python -m ml.steps extract  --out DIR                    BigQuery → dataset.json, logs.json
    python -m ml.steps check    --data DIR --report FILE     schema, row counts, label coverage; fails the run
    python -m ml.steps train    --data DIR --out DIR --report FILE --version V
    python -m ml.steps drift    --data DIR --models DIR --html FILE --report FILE   Evidently, detector in and out
    python -m ml.steps evaluate --data DIR --candidate DIR --report FILE --decision FILE [--champion-dir DIR]
    python -m ml.steps register --candidate-uri gs://… --report FILE --version V --image IMAGE --out FILE
    python -m ml.steps promote  --registered FILE            moves ``champion`` onto the registered version

``evaluate`` scores the candidate and the current champion (from the Model Registry, or ``--champion-dir``) with
the same runtime on the same data and applies ml/promotion.py, and decides the rollout (``stage``):

- no champion yet: the candidate is promoted when it matches today's threshold rules;
- a challenger with a long enough live shadow record that still passes the gates on today's data: promoted;
- otherwise a candidate that passes the gates becomes the challenger, to prove itself in shadow (P4-T7).

``register`` gives the candidate the ``challenger`` alias when the stage says so; ``promote`` moves ``champion``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ml import dataset as D
from ml import evaluate, promotion
from ml.runtime import detector as R

logger = logging.getLogger(__name__)

MIN_ROWS = 1000
MIN_TRAIN_MINUTES = 100
MIN_RUNS = 10
MIN_CATEGORIES = 4
# Missing too often means the export broke. Not gated: error_rate (no error spans means no errors, not no data)
# and cpu_percent (a percent of a CPU limit most demo containers do not set); the features treat both as normal.
MAX_NULL_SHARE = {"up": 0.3, "memory_percent": 0.3, "response_time_ms": 0.5}
DETECTORS = ("iforest", "lstm")


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str) + "\n")


# --- extract and check -----------------------------------------------------------------------------------


def extract(out: Path) -> dict[str, int]:
    from ml.train import clusters

    metrics, events, incidents = asyncio.run(D.download())
    D.save_cache(metrics, events, out / "dataset.json", incidents)
    try:
        templates, minutes = asyncio.run(clusters.download())
    except Exception as e:  # no Spark run yet: the log tables do not exist
        logger.warning("no log templates: %s", e)
        templates, minutes = [], []
    _write(out / "logs.json", {"templates": templates, "minutes": minutes})
    return {
        "metrics": len(metrics),
        "events": len(events),
        "incidents": len(incidents),
        "templates": len(templates),
        "log_minutes": len(minutes),
    }


def check(ds: D.Dataset) -> dict[str, Any]:
    """Data checks before any training: enough rows, the expected columns, labels for enough runs and kinds of
    fault, and no metric missing too often. ``ok`` is False when any fails."""
    rows = ds.rows
    labels = Counter(r["label"] for r in rows)
    split = D.split(rows)
    runs_by_category = Counter(run.category for run in ds.runs)
    nulls = {m: round(sum(r.get(m) is None for r in rows) / max(len(rows), 1), 3) for m in D.METRIC_COLUMNS}
    missing = sorted({c for r in rows[:1000] for c in ("ts", "service", *D.METRIC_COLUMNS) if c not in r})
    failures = []
    if len(rows) < MIN_ROWS:
        failures.append(f"{len(rows)} rows < {MIN_ROWS}")
    if missing:
        failures.append(f"missing columns {missing}")
    if len(split.train) < MIN_TRAIN_MINUTES:
        failures.append(f"{len(split.train)} normal training minutes < {MIN_TRAIN_MINUTES}")
    if len(ds.runs) < MIN_RUNS:
        failures.append(f"{len(ds.runs)} fault runs < {MIN_RUNS}")
    if len(runs_by_category) < MIN_CATEGORIES:
        failures.append(f"{len(runs_by_category)} fault categories < {MIN_CATEGORIES}")
    failures += [f"{m} missing in {nulls[m]:.0%} of rows" for m, limit in MAX_NULL_SHARE.items() if nulls[m] > limit]
    return {
        "ok": not failures,
        "failures": failures,
        "rows": len(rows),
        "labels": dict(labels.most_common()),
        "train_minutes": len(split.train),
        "calibration_minutes": len(split.calibration),
        "test_minutes": len(split.test),
        "runs": len(ds.runs),
        "runs_by_category": dict(runs_by_category),
        "null_share": nulls,
    }


# --- train -------------------------------------------------------------------------------------------------


def train(data: Path, out: Path, version: str) -> dict[str, Any]:
    from ml.train import clusters, detectors, incidents

    ds = D.load(data / "dataset.json")
    report: dict[str, Any] = {"version": version}
    report["detectors"] = detectors.train(ds, out, version)
    picked = promotion.pick({k: report["detectors"][k] for k in DETECTORS})
    (out / "CHAMPION").write_text(picked + "\n")
    report["picked"] = picked
    try:
        report.update(incidents.train(ds, out, version))
    except SystemExit as e:  # too few runs for a model: the set ships without it, and says so
        report["incidents_skipped"] = str(e)
    logs = json.loads((data / "logs.json").read_text()) if (data / "logs.json").exists() else {}
    if logs.get("templates"):
        try:
            report["log_clusters"] = clusters.train(logs["templates"], logs["minutes"], out, version)
        except SystemExit as e:
            report["log_clusters_skipped"] = str(e)
    from ml import cards

    report["cards"] = [p.name for p in cards.write(out, out / "cards", data / "dataset.json")]
    return report


def flat_metrics(report: dict[str, Any]) -> dict[str, float]:
    """The numbers worth plotting across runs, for Vertex AI Experiments."""
    out: dict[str, float] = {}
    for name in DETECTORS:
        r = report.get("detectors", {}).get(name, {})
        for key in ("detection_rate", "median_delay_min", "false_alarms_per_day"):
            if isinstance(r.get(key), int | float):
                out[f"{name}_{key}"] = float(r[key])
    thresholds = report.get("detectors", {}).get("thresholds", {})
    for key in ("detection_rate", "false_alarms_per_day"):
        if isinstance(thresholds.get(key), int | float):
            out[f"thresholds_{key}"] = float(thresholds[key])
    for key in ("run_accuracy", "minute_macro_f1", "majority_minute_accuracy"):
        value = report.get("incident_type", {}).get(key)
        if isinstance(value, int | float):
            out[f"type_{key}"] = float(value)
    for key in ("mae_s", "median_baseline_mae_s"):
        value = report.get("recovery", {}).get(key)
        if isinstance(value, int | float):
            out[f"recovery_{key}"] = float(value)
    if isinstance(report.get("log_clusters", {}).get("silhouette"), int | float):
        out["clusters_silhouette"] = float(report["log_clusters"]["silhouette"])
    return out


def log_experiment(report: dict[str, Any], params: dict[str, Any]) -> str | None:
    """One Vertex AI Experiments run per training run, when SENTINEL_EXPERIMENT names the experiment."""
    experiment = os.getenv("SENTINEL_EXPERIMENT")
    if not experiment:
        return None
    from google.cloud import aiplatform

    from backend import telemetry

    aiplatform.init(
        project=telemetry._project(), location=os.getenv("SENTINEL_ML_LOCATION", "us-central1"), experiment=experiment
    )
    run = f"train-{report['version']}".lower().replace("_", "-")
    aiplatform.start_run(run)
    aiplatform.log_params({k: str(v) for k, v in params.items()})
    metrics: dict[str, float | int | str] = dict(flat_metrics(report))
    aiplatform.log_metrics(metrics)
    aiplatform.end_run()
    return run


# --- evaluate, register, promote ---------------------------------------------------------------------------


def evaluate_against(
    ds: D.Dataset, candidate: Path, champion: Path | None, shadow: dict[str, Any] | None = None
) -> dict[str, Any]:
    cand_name = (candidate / "CHAMPION").read_text().strip()
    cand = evaluate.report(R.load(candidate / cand_name), ds)
    cand_type = _type_eval(candidate)
    if champion is not None and (champion / "CHAMPION").exists():
        champ_name = (champion / "CHAMPION").read_text().strip()
        base = evaluate.report(R.load(champion / champ_name), ds)
        decision = promotion.decide(
            cand, base, cand_type, _type_eval(champion), shadow, against=f"champion ({champ_name})"
        )
    else:
        base = evaluate.report_thresholds(ds)
        decision = promotion.decide(cand, base, against="threshold rules (no champion yet)")
    return {"candidate": {"detector": cand_name, **cand}, "baseline": base, **decision.as_dict()}


def _type_eval(directory: Path) -> dict[str, Any] | None:
    meta = directory / "incident_type" / "meta.json"
    return json.loads(meta.read_text()).get("evaluation") if meta.exists() else None


async def _stage_from_registry(ds: D.Dataset, candidate: Path) -> dict[str, Any]:
    """stage() with the registry's champion and challenger, and the challenger's shadow record from BigQuery."""
    from ml import shadow
    from ml.registry import Registry

    with tempfile.TemporaryDirectory() as tmp:
        dirs: dict[str, Path | None] = {}
        found: dict[str, dict[str, Any] | None] = {}
        async with Registry() as r:
            for alias in ("champion", "challenger"):
                found[alias] = await r.version(alias)
                dirs[alias] = Path(tmp) / alias if found[alias] else None
                if found[alias]:
                    await r.download(found[alias]["artifactUri"], Path(tmp) / alias)  # type: ignore[index]
        record = None
        if found["challenger"]:
            try:
                record = await shadow.record(str(found["challenger"].get("versionId")))
            except Exception as e:  # no shadow table yet
                logger.warning("no shadow record: %s", e)
        result = stage(ds, candidate, dirs["champion"], dirs["challenger"], record)
    for alias in ("champion", "challenger"):
        v = found[alias]
        result[f"{alias}_version"] = {"name": v["name"], "version_id": v.get("versionId")} if v else None
    return result


def gcs_uri(path_or_uri: str) -> str:
    """Vertex mounts Cloud Storage at /gcs/<bucket>/…; the registry wants gs://<bucket>/…."""
    return "gs://" + path_or_uri[len("/gcs/") :] if path_or_uri.startswith("/gcs/") else path_or_uri


def stage(
    ds: D.Dataset,
    candidate: Path,
    champion: Path | None,
    challenger: Path | None = None,
    shadow: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The rollout decision. ``action``: promote_candidate, promote_challenger, challenger (the candidate shadows
    the champion next) or hold (the candidate is registered for the record only)."""
    result = evaluate_against(ds, candidate, champion)
    if champion is None or not (champion / "CHAMPION").exists():
        result["action"] = "promote_candidate" if result["promote"] else "hold"
        return result
    if challenger is not None and (challenger / "CHAMPION").exists():
        ready = bool(shadow and shadow.get("polls", 0) >= promotion.SHADOW_MIN_POLLS)
        theirs = evaluate_against(ds, challenger, champion, shadow if ready else None)
        result["challenger"] = {**theirs, "shadow": shadow, "shadow_ready": ready}
        if ready and theirs["promote"]:
            result["action"] = "promote_challenger"
            return result
    result["action"] = "challenger" if result["promote"] else "hold"
    return result


async def register(candidate_uri: str, report: dict[str, Any], version: str, image: str) -> dict[str, Any]:
    from ml.registry import Registry

    labels = {"version": version.lower().replace(":", "-")[:63], "detector": str(report.get("picked", "unknown"))}
    description = f"Sentinel models {version}: detector {report.get('picked')}; " + "; ".join(
        report.get("reasons", [])[:4]
    )
    async with Registry() as r:
        aliases = ["challenger"] if report.get("action") in ("challenger", "promote_candidate") else []
        model = await r.upload(gcs_uri(candidate_uri), image, aliases, labels, description[:2000])
    return {"name": model["name"], "version_id": model.get("versionId"), "aliases": model.get("versionAliases", [])}


async def promote(registered: dict[str, Any], evaluation: dict[str, Any]) -> dict[str, Any]:
    """Move ``champion`` onto the candidate just registered, or onto the challenger that earned it in shadow."""
    from ml.registry import Registry

    if evaluation.get("action") == "promote_challenger":
        target = evaluation["challenger_version"]
    elif evaluation.get("action") == "promote_candidate":
        target = registered
    else:
        return {"promoted": None}
    async with Registry() as r:
        aliases = await r.set_aliases(target["name"], str(target["version_id"]), ["champion"], ["challenger"])
    return {"promoted": target, "aliases": aliases}


# --- CLI ---------------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m ml.steps", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="step", required=True)
    s = sub.add_parser("extract")
    s.add_argument("--out", type=Path, required=True)
    s = sub.add_parser("check")
    s.add_argument("--data", type=Path, required=True)
    s.add_argument("--report", type=Path, required=True)
    s = sub.add_parser("train")
    s.add_argument("--data", type=Path, required=True)
    s.add_argument("--out", type=Path, required=True)
    s.add_argument("--report", type=Path, required=True)
    s.add_argument("--version", default=datetime.now(UTC).strftime("%Y%m%d-%H%M"))
    s = sub.add_parser("drift")
    s.add_argument("--data", type=Path, required=True)
    s.add_argument("--models", type=Path, required=True)
    s.add_argument("--html", type=Path, required=True)
    s.add_argument("--report", type=Path, required=True)
    s.add_argument("--hours", type=int, default=24)
    s = sub.add_parser("evaluate")
    s.add_argument("--data", type=Path, required=True)
    s.add_argument("--candidate", type=Path, required=True)
    s.add_argument("--champion-dir", type=Path, help="instead of the registry's champion (local runs)")
    s.add_argument("--report", type=Path, required=True)
    s.add_argument("--decision", type=Path, required=True, help="gets 'promote' or 'hold'")
    s = sub.add_parser("register")
    s.add_argument("--candidate-uri", required=True)
    s.add_argument("--report", type=Path, required=True, help="the evaluate report")
    s.add_argument("--train-report", type=Path)
    s.add_argument("--version", required=True)
    s.add_argument("--image", required=True)
    s.add_argument("--out", type=Path, required=True)
    s = sub.add_parser("promote")
    s.add_argument("--registered", type=Path, required=True)
    s.add_argument("--evaluation", type=Path, required=True)
    sub.add_parser("describe", help="what a registered version holds (its container command)")
    args = p.parse_args(argv)

    if args.step == "extract":
        print(json.dumps(extract(args.out)))
    elif args.step == "check":
        report = check(D.load(args.data / "dataset.json"))
        _write(args.report, report)
        print(json.dumps(report, indent=2))
        if not report["ok"]:
            print("data checks failed: " + "; ".join(report["failures"]), file=sys.stderr)
            return 1
    elif args.step == "train":
        report = train(args.data, args.out, args.version)
        report["experiment_run"] = log_experiment(report, {"version": args.version, "picked": report["picked"]})
        _write(args.report, report)
        print(json.dumps(flat_metrics(report), indent=2))
    elif args.step == "drift":
        from ml import drift

        with tempfile.TemporaryDirectory() as tmp:
            try:
                summary = drift.run(args.data / "dataset.json", args.models, args.hours, Path(tmp))
                args.html.parent.mkdir(parents=True, exist_ok=True)
                args.html.write_bytes((Path(tmp) / "drift.html").read_bytes())
            except ValueError as e:  # too little data to compare: say so, do not fail the run
                summary = {"skipped": str(e)}
                args.html.parent.mkdir(parents=True, exist_ok=True)
                args.html.write_text(f"<p>No drift report: {e}</p>")
        _write(args.report, summary)
        print(json.dumps(summary, indent=2))
    elif args.step == "evaluate":
        ds = D.load(args.data / "dataset.json")
        if args.champion_dir is not None:
            result = stage(ds, args.candidate, args.champion_dir)
        else:
            result = asyncio.run(_stage_from_registry(ds, args.candidate))
        _write(args.report, result)
        args.decision.parent.mkdir(parents=True, exist_ok=True)
        args.decision.write_text("promote" if result["action"].startswith("promote") else result["action"])
        print(json.dumps(result, indent=2))
    elif args.step == "register":
        report = json.loads(args.report.read_text())
        if args.train_report and args.train_report.exists():
            report["picked"] = json.loads(args.train_report.read_text()).get("picked")
        registered = asyncio.run(register(args.candidate_uri, report, args.version, args.image))
        _write(args.out, registered)
        print(json.dumps(registered))
    elif args.step == "promote":
        evaluation = json.loads(args.evaluation.read_text())
        print(json.dumps(asyncio.run(promote(json.loads(args.registered.read_text()), evaluation))))
    elif args.step == "describe":
        print("Sentinel models: an artifact set scored in process by the backend (ml/runtime); never served here.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
