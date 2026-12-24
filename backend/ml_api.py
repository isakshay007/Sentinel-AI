"""SentinelAI — the trained models, read-only for the console (P4-T5): which detector decides, how every model
scored when it was trained, and the log template clusters. Reads the artifact directory the Watcher uses
(backend/detection.MODEL_DIR); nothing here trains or changes a model.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from backend import detection

router = APIRouter(prefix="/api/ml", tags=["ml"])

SUMMARY_KEYS = ("name", "kind", "version", "trained_at", "threshold", "window", "runs", "classes", "k", "templates")


def _meta(directory: Path) -> dict[str, Any] | None:
    path = directory / "meta.json"
    return json.loads(path.read_text()) if path.exists() else None


@router.get("/models")
def models() -> dict[str, Any]:
    """Each trained model: what it is, when it was trained, its evaluation; and which detector is the champion."""
    root = detection.MODEL_DIR
    try:
        champion = detection.champion_name()
    except OSError:
        champion = None
    out = []
    for directory in sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []:
        meta = _meta(directory)
        if meta is None:
            continue
        out.append(
            {
                "directory": directory.name,
                "champion": directory.name == champion,
                **{k: meta[k] for k in SUMMARY_KEYS if k in meta},
                "evaluation": meta.get("evaluation")
                or ({"silhouette": meta["silhouette"]} if "silhouette" in meta else None),
            }
        )
    return {"champion": champion, "loaded": detection.versions(), "models": out}


@router.get("/log-clusters")
def log_clusters() -> dict[str, Any]:
    """The k-means clusters of the demo's log templates: top words, example templates, lines by service and
    severity, and the last minutes' counts."""
    directory = detection.MODEL_DIR / "log_clusters"
    meta = _meta(directory)
    if meta is None or not (directory / "clusters.json").exists():
        return {"available": False, "clusters": []}
    meta.pop("vocabulary", None)
    return {"available": True, "meta": meta, "clusters": json.loads((directory / "clusters.json").read_text())}
