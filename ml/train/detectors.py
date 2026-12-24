"""Train the anomaly detectors (P4-T3): Isolation Forest (baseline) and an LSTM autoencoder (sequence model),
both on normal minutes only, exported as arrays the backend scores with numpy (ml/runtime, ADR-0009).

    uv run --group ml python -m ml.train.detectors [--dataset data/cache/dataset.json] [--out ml/models]

Normal minutes are split into train, calibration and test by 30-minute blocks (neighbouring minutes are nearly
the same, so a random split would leak; ml/dataset.py). The alarm threshold is set on calibration minutes so that
at most FA_QUANTILE of them would alarm; false alarms are counted on the test minutes and detection on every
labelled fault run (ml/evaluate.py), neither of which the detectors see in training or calibration.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from ml import dataset as D
from ml import evaluate
from ml.runtime import detector as R
from ml.runtime import features as F
from ml.runtime.iforest import IsolationForest
from ml.runtime.lstm import LSTMAutoencoder

MODELS = Path(__file__).resolve().parent.parent / "models"
FA_QUANTILE = 0.999  # at most 1 in 1,000 calibration normal minutes over the threshold
MARGIN = 1.05
WINDOW = 10
SEED = 0


def threshold(scores: np.ndarray) -> float:
    return float(np.quantile(scores, FA_QUANTILE) * MARGIN) if len(scores) else 1.0


# --- Isolation Forest --------------------------------------------------------------------------------------


def export_iforest(model: Any) -> IsolationForest:
    """scikit-learn's fitted IsolationForest → padded arrays; tree features mapped through each tree's subset."""
    trees = [e.tree_ for e in model.estimators_]
    width = max(t.node_count for t in trees)
    n = len(trees)
    left = np.full((n, width), -1, dtype=np.int32)
    right = np.full((n, width), -1, dtype=np.int32)
    feature = np.zeros((n, width), dtype=np.int32)
    thresh = np.zeros((n, width))
    samples = np.zeros((n, width))
    for i, (t, cols) in enumerate(zip(trees, model.estimators_features_, strict=True)):
        k = t.node_count
        left[i, :k], right[i, :k] = t.children_left, t.children_right
        feature[i, :k] = np.where(t.feature >= 0, np.asarray(cols)[np.maximum(t.feature, 0)], 0)
        thresh[i, :k] = t.threshold
        samples[i, :k] = t.n_node_samples
    return IsolationForest(left, right, feature, thresh, samples, int(model.max_samples_))


def train_iforest(x: np.ndarray) -> tuple[Any, IsolationForest]:
    from sklearn.ensemble import IsolationForest as SkIsolationForest

    model = SkIsolationForest(n_estimators=100, max_samples=min(256, len(x)), random_state=SEED).fit(x)
    return model, export_iforest(model)


# --- LSTM autoencoder ----------------------------------------------------------------------------------------


def sequences(rows: Sequence[dict[str, Any]], baseline: F.Baseline, window: int = WINDOW) -> np.ndarray:
    """Every window of `window` consecutive minutes of one service (no gaps) from the given rows."""
    by_service: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_service.setdefault(r["service"], []).append(r)
    out = []
    for service_rows in by_service.values():
        service_rows.sort(key=lambda r: r["ts"])
        vecs = F.matrix(service_rows, baseline)
        times = [r["ts"].timestamp() for r in service_rows]
        for end in range(window - 1, len(service_rows)):
            if times[end] - times[end - window + 1] == 60 * (window - 1):
                out.append(vecs[end - window + 1 : end + 1])
    return np.asarray(out) if out else np.zeros((0, window, len(F.FEATURES)))


def train_lstm(windows: np.ndarray, hidden: int = 16, epochs: int = 40) -> LSTMAutoencoder:
    import torch
    from torch import nn

    torch.manual_seed(SEED)
    # The features are already robust z-scores against each service's own normal (ml/runtime/features.py).
    # Standardizing them again by their spread in normal minutes would blow up the ones that are ~0 there
    # (errors, restarts, down): 0.4 over a spread of 0.001 is 400 units. So the scale stays 1.
    mean, std = np.zeros(windows.shape[-1]), np.ones(windows.shape[-1])

    class AE(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.enc = nn.LSTM(windows.shape[-1], hidden, batch_first=True)
            self.dec = nn.LSTM(hidden, hidden, batch_first=True)
            self.out = nn.Linear(hidden, windows.shape[-1])

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            h, _ = self.enc(x)
            d, _ = self.dec(h[:, -1:, :].repeat(1, x.shape[1], 1))
            return self.out(d)

    model = AE()
    z = torch.tensor((windows - mean) / std, dtype=torch.float32)
    opt = torch.optim.Adam(model.parameters(), lr=3e-3)
    gen = torch.Generator().manual_seed(SEED)
    for _ in range(epochs):
        for idx in torch.randperm(len(z), generator=gen).split(128):
            opt.zero_grad()
            loss = ((model(z[idx]) - z[idx]) ** 2).mean()
            loss.backward()
            opt.step()

    def arr(t: Any) -> np.ndarray:  # a Parameter; torch types its module attributes as Tensor | Module
        return t.detach().numpy().astype(float)

    weights = {
        "enc_w_ih": arr(model.enc.weight_ih_l0),
        "enc_w_hh": arr(model.enc.weight_hh_l0),
        "enc_b_ih": arr(model.enc.bias_ih_l0),
        "enc_b_hh": arr(model.enc.bias_hh_l0),
        "dec_w_ih": arr(model.dec.weight_ih_l0),
        "dec_w_hh": arr(model.dec.weight_hh_l0),
        "dec_b_ih": arr(model.dec.bias_ih_l0),
        "dec_b_hh": arr(model.dec.bias_hh_l0),
        "out_w": arr(model.out.weight),
        "out_b": arr(model.out.bias),
        "mean": mean.astype(float),
        "std": std.astype(float),
    }
    return LSTMAutoencoder(weights, windows.shape[1])


# --- training run ----------------------------------------------------------------------------------------


def train(ds: D.Dataset, out: Path, version: str) -> dict[str, dict[str, Any]]:
    train_rows, cal_rows, test_rows = D.split(ds.rows)
    if len(train_rows) < 100:
        raise SystemExit(f"only {len(train_rows)} normal training minutes: collect data first (ml.collect)")
    baseline = F.fit_baseline(train_rows)
    facts = {
        "trained_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "version": version,
        "train_minutes": len(train_rows),
        "calibration_minutes": len(cal_rows),
        "test_minutes": len(test_rows),
        "fault_runs": len(ds.runs),
        "features": list(F.FEATURES),
    }
    results: dict[str, dict[str, Any]] = {}

    x_train = F.matrix(train_rows, baseline)
    _, forest = train_iforest(x_train)
    candidate = R.Detector({"kind": "iforest", "window": 1, "threshold": 1.0}, baseline, forest)
    candidate.meta["threshold"] = threshold(candidate.scores(candidate.windows([[r] for r in cal_rows])))
    results["iforest"] = _finish(candidate, "iforest", ds, out, facts)

    seq_train = sequences(train_rows, baseline)
    seq_cal = sequences(cal_rows, baseline)
    ae = train_lstm(seq_train)
    lstm = R.Detector({"kind": "lstm", "window": WINDOW, "threshold": 1.0}, baseline, ae)
    lstm.meta["threshold"] = threshold(ae.anomaly_score(seq_cal) if len(seq_cal) else ae.anomaly_score(seq_train))
    results["lstm"] = _finish(lstm, "lstm", ds, out, {**facts, "train_windows": len(seq_train)})

    results["thresholds"] = evaluate.report_thresholds(ds)
    return results


def _finish(det: R.Detector, name: str, ds: D.Dataset, out: Path, facts: dict[str, Any]) -> dict[str, Any]:
    report = evaluate.report(det, ds)
    det.meta.update({"name": name, **facts, "evaluation": report})
    R.save(out / name, det.meta, det.baseline, det.model.to_arrays())
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.train.detectors", description=__doc__.split("\n")[0])
    parser.add_argument("--dataset", type=Path, default=D.CACHE)
    parser.add_argument("--out", type=Path, default=MODELS)
    parser.add_argument("--version", default=datetime.now(UTC).strftime("%Y%m%d-%H%M"))
    args = parser.parse_args(argv)
    results = train(D.load(args.dataset), args.out, args.version)
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
