"""The Watcher's anomaly detection: the champion ML detector over each service's last minutes (P4-T3).

The champion is an artifact directory (ml/runtime/detector.py) named in ``<models>/CHAMPION``. ``<models>`` is
the Model Registry's ``champion`` version, downloaded at startup when ``SENTINEL_MODEL_SOURCE=registry`` (P4-T6),
else ``SENTINEL_MODEL_DIR`` or the copies committed under ``ml/models/``. A ``challenger`` version, when the
registry has one, is scored next to it in shadow: it never decides, its verdicts go to BigQuery (ml/shadow.py).
Each service's minutes come from the same range queries the BigQuery export runs (``ml.export.metric_rows``),
so the Watcher scores exactly the rows the detector was trained and evaluated on.

Liveness (no available replica) and missing telemetry stay facts the Watcher checks directly; everything else
it signals comes from here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ml.runtime import detector as R
from ml.runtime import incidents as I

logger = logging.getLogger(__name__)

MODEL_DIR = Path(os.getenv("SENTINEL_MODEL_DIR", Path(__file__).resolve().parent.parent / "ml" / "models"))
CHALLENGER_DIR: Path | None = Path(p) if (p := os.getenv("SENTINEL_CHALLENGER_DIR")) else None
MODEL_SOURCE = os.getenv("SENTINEL_MODEL_SOURCE", "local")  # "registry": the Model Registry's champion
MODEL_CACHE = Path(os.getenv("SENTINEL_MODEL_CACHE", "/tmp/sentinel-models"))  # noqa: S108  # the pod's emptyDir
CACHE_SECONDS = 20.0  # the data changes once a minute; the Watcher polls every 15-30 s
SHADOW_FLUSH_SECONDS = 300.0

_champion: R.Detector | None = None
_challenger: R.Detector | None = None
_loaded: dict[str, Any] = {"source": "local", "champion_version": None, "challenger_version": None}
_history: tuple[float, int, dict[str, list[dict[str, Any]]]] | None = None  # when, minutes, rows
_incident_models: tuple[I.TypeModel | None, I.RecoveryModel | None] | None = None


def champion_name(directory: Path | None = None) -> str:
    return (Path(directory or MODEL_DIR) / "CHAMPION").read_text().strip()


def champion() -> R.Detector:
    """The detector the Watcher decides with, loaded once."""
    global _champion
    if _champion is None:
        name = champion_name()
        _champion = R.load(MODEL_DIR / name)
        logger.info("detector: champion %s (%s, threshold %.4f)", name, _champion.meta.get("kind"), _champion.threshold)
    return _champion


def challenger() -> R.Detector | None:
    """The detector in shadow, when there is one."""
    global _challenger
    if _challenger is None and CHALLENGER_DIR is not None and (CHALLENGER_DIR / "CHAMPION").exists():
        _challenger = R.load(CHALLENGER_DIR / champion_name(CHALLENGER_DIR))
        logger.info("detector: challenger %s in shadow", _challenger.name)
    return _challenger


def versions() -> dict[str, Any]:
    """Where the models came from and which versions run (the console's Models page)."""
    champ = _loaded["champion_version"] or _meta_version(MODEL_DIR)
    chal = _loaded["challenger_version"] or _meta_version(CHALLENGER_DIR)
    return {**_loaded, "champion_version": champ, "challenger_version": chal, "model_dir": str(MODEL_DIR)}


def _meta_version(directory: Path | None) -> str | None:
    """The version a model set's chosen detector records (committed copies have no registry version)."""
    if directory is None or not (directory / "CHAMPION").exists():
        return None
    meta = directory / champion_name(directory) / "meta.json"
    return str(json.loads(meta.read_text()).get("version", "local")) if meta.exists() else None


async def load_registry() -> dict[str, Any]:
    """At startup, with SENTINEL_MODEL_SOURCE=registry: download the registry's champion (and challenger) and use
    them, here and in the MCP servers this process starts. Keeps the committed copies when the registry has no
    champion or cannot be reached: the Watcher must start either way."""
    global MODEL_DIR, CHALLENGER_DIR
    if MODEL_SOURCE != "registry":
        return versions()
    from ml import registry

    for alias in ("champion", "challenger"):
        dest = MODEL_CACHE / alias
        try:
            await asyncio.to_thread(shutil.rmtree, dest, True)
            found = await registry.fetch(alias, dest)
        except Exception as e:
            logger.warning("model registry: could not load the %s (%s); keeping %s", alias, e, MODEL_DIR)
            continue
        if found is None:
            logger.info("model registry: no %s version", alias)
            continue
        if alias == "champion":
            MODEL_DIR = dest
            os.environ["SENTINEL_MODEL_DIR"] = str(dest)  # the telemetry MCP server reads the same models
        else:
            CHALLENGER_DIR = dest
        _loaded[f"{alias}_version"] = str(found.get("versionId"))
        _loaded["source"] = "registry"
        logger.info("model registry: %s is version %s", alias, found.get("versionId"))
    reset()
    return versions()


async def shadow_forever() -> None:
    """Merge the challenger's buffered verdicts into BigQuery every few minutes, while there is a challenger."""
    from ml import shadow

    while True:
        await asyncio.sleep(SHADOW_FLUSH_SECONDS)
        try:
            n = await shadow.flush()
            if n:
                logger.info("shadow: %d challenger minutes recorded", n)
        except Exception as e:
            logger.warning("shadow: flush failed (%s); kept in memory", e)


def reset() -> None:
    """Forget the loaded detectors and cached minutes (tests; a new champion)."""
    global _champion, _challenger, _history, _incident_models
    _champion = None
    _challenger = None
    _history = None
    _incident_models = None


async def history(minutes: int) -> dict[str, list[dict[str, Any]]]:
    """Every watched service's last ``minutes`` minutes, oldest first, cached for CACHE_SECONDS."""
    global _history
    if _history and time.monotonic() - _history[0] < CACHE_SECONDS and _history[1] >= minutes:
        return {svc: rows[-minutes:] for svc, rows in _history[2].items()}
    from ml.export import metric_rows

    now = datetime.now(UTC).replace(second=0, microsecond=0)
    rows = await metric_rows(now - timedelta(minutes=minutes - 1), now + timedelta(minutes=1))
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["service"], []).append(r)
    _history = (time.monotonic(), minutes, out)
    return out


def _health(row: dict[str, Any]) -> dict[str, Any]:
    """The minute's values in the health shape the Signal and the Verifier use."""
    from ml.export import METRICS

    return {"service": row["service"], **{m: row.get(m) for m in METRICS}}


async def assess(service: str, shadow: bool = False) -> dict[str, Any] | None:
    """The champion's view of one service now: score, threshold, whether it is anomalous, the metrics that moved
    (empty when it is not anomalous) and the latest minute. None when the service has no minutes. ``shadow``:
    also score the challenger on the same minutes and record both verdicts (the Watcher's polls)."""
    det = champion()
    chal = challenger() if shadow else None
    rows = (await history(max(det.window, chal.window if chal else 0))).get(service, [])
    if not rows:
        return None
    verdict = det.score(rows)
    if chal is not None:
        _shadow(service, rows, verdict, chal)
    return {
        "detector": det,
        "verdict": verdict,
        "anomalies": det.anomalies(rows[-1], verdict) if verdict.anomalous else [],
        "row": rows[-1],
    }


def _shadow(service: str, rows: list[dict[str, Any]], verdict: R.Verdict, chal: R.Detector) -> None:
    from ml import shadow

    try:
        theirs = chal.score(rows)
        ts = rows[-1]["ts"]
        minute = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))
        v = versions()
        shadow.observe(
            service,
            minute,
            v["champion_version"],
            (verdict.score, verdict.anomalous),
            str(v["challenger_version"]),
            (theirs.score, theirs.anomalous),
        )
    except Exception as e:  # the shadow never gets in the champion's way
        logger.warning("shadow: scoring the challenger failed for %s: %s", service, e)


async def check(service: str) -> dict[str, Any] | None:
    """None when the champion sees nothing; otherwise the metrics that moved, with severities and the score.
    The Watcher's call: the challenger, when there is one, is scored in shadow."""
    seen = await assess(service, shadow=True)
    if seen is None or not seen["verdict"].anomalous:
        return None
    det, verdict, anomalies = seen["detector"], seen["verdict"], seen["anomalies"]
    worst = "critical" if any(a["severity"] == "critical" for a in anomalies) else "warning"
    return {
        "service": service,
        "anomalies": anomalies,
        "worst_severity": worst,
        "detection_metrics": _health(seen["row"]),
        "minute": seen["row"].get("ts"),
        "detector": {"name": det.name, "score": round(verdict.score, 4), "threshold": round(det.threshold, 4)},
    }


def incident_models() -> tuple[I.TypeModel | None, I.RecoveryModel | None]:
    """The incident-type classifier and the time-to-recover regression (P4-T4), when trained; loaded once."""
    global _incident_models
    if _incident_models is None:
        found: list[I.TypeModel | I.RecoveryModel | None] = []
        for name in ("incident_type", "recovery"):
            path = MODEL_DIR / name
            found.append(I.load(path) if (path / "meta.json").exists() else None)
        kind, recovery = found
        _incident_models = (
            kind if isinstance(kind, I.TypeModel) else None,
            recovery if isinstance(recovery, I.RecoveryModel) else None,
        )
    return _incident_models


async def classify(service: str) -> dict[str, Any] | None:
    """What kind of fault a service's last minutes look like, with the features that decided it (SHAP) and the
    expected seconds from now to recovery. None without a model or without minutes."""
    kind, recovery = incident_models()
    if kind is None:
        return None
    rows = (await history(I.WINDOW)).get(service, [])
    if not rows:
        return None
    out = kind.predict(rows)
    if recovery is not None:
        out["recovery"] = recovery.predict(out["top"], rows)
    return out
