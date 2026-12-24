"""The incident-type prior and the time-to-recover estimate as Triage uses them (P4-T4). Trained with LightGBM,
scored with numpy (ml/runtime/gbdt.py, ADR-0009), with SHAP values equal to LightGBM's ``pred_contrib``.

An artifact directory holds ``meta.json`` (kind, classes, feature names, evaluation), ``baseline.json`` (the
per-service normals the features are measured against) and ``model.npz`` (the trees as arrays).

Features of a service at a minute: the detector features (ml/runtime/features.py) of that minute, and their
maximum over the last ``WINDOW`` minutes, so a fault that peaked a moment ago still counts.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ml.runtime import features as F
from ml.runtime.gbdt import GBDT

WINDOW = 5
FEATURE_NAMES = [f"{f}_now" for f in F.FEATURES] + [f"{f}_max{WINDOW}" for f in F.FEATURES]
# What the catalog calls a category, as the Diagnostician's categories name it.
DIAGNOSIS_CATEGORY = {"error_rate_spike": "error_spike"}


def window_features(history: Sequence[Mapping[str, Any]], baseline: F.Baseline) -> np.ndarray:
    """(12,) for a service's minutes, oldest first: the last minute and the maximum over the last WINDOW."""
    rows = list(history)[-WINDOW:]
    if not rows:
        return np.zeros(len(FEATURE_NAMES))
    vecs = np.vstack([F.vector(r, baseline) for r in rows])
    return np.concatenate([vecs[-1], vecs.max(axis=0)])


def _top(contrib: np.ndarray, names: Sequence[str], n: int = 3) -> list[dict[str, Any]]:
    """The features that pushed the prediction most, with their SHAP value (bias column excluded)."""
    order = np.argsort(-np.abs(contrib[: len(names)]))[:n]
    return [{"feature": names[i], "shap": round(float(contrib[i]), 4)} for i in order if contrib[i] != 0]


@dataclass
class TypeModel:
    """Which kind of fault this looks like: probabilities over the catalog's categories."""

    meta: dict[str, Any]
    baseline: F.Baseline
    model: GBDT

    @property
    def classes(self) -> list[str]:
        return list(self.meta["classes"])

    def predict(self, history: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        x = window_features(history, self.baseline)[None, :]
        probs = self.model.predict(x)[0]
        best = int(np.argmax(probs))
        return {
            "probabilities": {c: round(float(p), 4) for c, p in zip(self.classes, probs, strict=True)},
            "top": self.classes[best],
            "explanation": _top(self.model.contributions(x[0])[best], FEATURE_NAMES),
            "model": self.meta.get("name", "incident_type"),
            "version": self.meta.get("version"),
            "trained_on_runs": self.meta.get("runs"),
        }


@dataclass
class RecoveryModel:
    """Seconds from detection to recovery, from the kind of fault and how hard it hit."""

    meta: dict[str, Any]
    baseline: F.Baseline
    model: GBDT | None

    @property
    def feature_names(self) -> list[str]:
        return list(self.meta["features"])

    def row(self, category: str, history: Sequence[Mapping[str, Any]]) -> np.ndarray:
        categories = list(self.meta["categories"])
        onehot = [1.0 if category == c else 0.0 for c in categories]
        return np.concatenate([onehot, window_features(history, self.baseline)[len(F.FEATURES) :]])

    def predict(self, category: str, history: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        if self.model is None:
            raise RuntimeError("recovery model has no trees")
        x = self.row(category, history)
        seconds = float(self.model.predict(x)[0])
        return {
            "seconds": round(max(seconds, 0.0), 1),
            "explanation": _top(self.model.contributions(x)[0], self.feature_names),
            "mae_seconds": (self.meta.get("evaluation") or {}).get("mae_s"),
            "model": self.meta.get("name", "recovery"),
        }


def save(directory: Path, meta: Mapping[str, Any], baseline: F.Baseline, model: GBDT) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(json.dumps(dict(meta), indent=2, sort_keys=True) + "\n")
    (directory / "baseline.json").write_text(json.dumps(F.baseline_to_json(baseline), indent=1, sort_keys=True) + "\n")
    from ml.runtime.detector import save_arrays

    save_arrays(directory / "model.npz", model.to_arrays())


def load(directory: Path) -> TypeModel | RecoveryModel:
    meta = json.loads((directory / "meta.json").read_text())
    baseline = F.baseline_from_json(json.loads((directory / "baseline.json").read_text()))
    with np.load(directory / "model.npz", allow_pickle=False) as data:
        model = GBDT.from_arrays({k: data[k] for k in data.files})
    if meta["kind"] == "incident_type":
        return TypeModel(meta, baseline, model)
    if meta["kind"] == "recovery":
        return RecoveryModel(meta, baseline, model)
    raise ValueError(f"unknown model kind {meta['kind']!r}")
