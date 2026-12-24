"""A hand-built detector for tests: one isolation tree that isolates a minute at once when its latency is more than
3 spreads above normal (normal 100 ms, spread 10 ms), so scores are known: about 0.47 calm, 0.93 slow."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from ml.runtime import detector as R
from ml.runtime import features as F
from ml.runtime.iforest import IsolationForest

BASELINE: F.Baseline = {F.DEFAULT: {**{m: (20.0, 2.0) for m in F.METRICS}, "response_time_ms": (100.0, 10.0)}}


def tree(feature: str = "latency_z", split: float = 3.0) -> IsolationForest:
    return IsolationForest(
        left=np.array([[1, -1, -1]]),
        right=np.array([[2, -1, -1]]),
        feature=np.array([[F.FEATURES.index(feature), 0, 0]]),
        threshold=np.array([[split, 0.0, 0.0]]),
        samples=np.array([[256, 250, 1]]),
        max_samples=256,
    )


def write_models(
    directory: Path, name: str = "tiny", threshold: float = 0.7, version: str = "test", **tree_args
) -> Path:
    """A model set like ml/models/: one detector and the CHAMPION file naming it."""
    meta = {"name": name, "kind": "iforest", "window": 1, "threshold": threshold, "version": version}
    R.save(directory / name, meta, BASELINE, tree(**tree_args).to_arrays())
    (directory / "CHAMPION").write_text(name + "\n")
    return directory
