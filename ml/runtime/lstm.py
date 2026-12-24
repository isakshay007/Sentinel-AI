"""LSTM autoencoder scored with numpy from exported weights (ADR-0009): the same numbers as the PyTorch model
in ``ml/train/detectors.py``, without PyTorch in the backend.

The encoder reads a window of feature vectors and keeps its last hidden state; the decoder unrolls that state
over the window and a linear layer maps it back to features. A window unlike the normal minutes it was trained
on reconstructs badly: the mean squared error is the anomaly score.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + np.tanh(0.5 * x))  # = 1 / (1 + e^-x), without overflow for large negative x


def lstm(x: np.ndarray, w_ih: np.ndarray, w_hh: np.ndarray, b_ih: np.ndarray, b_hh: np.ndarray) -> np.ndarray:
    """One PyTorch-style LSTM layer over (batch, steps, inputs); every hidden state, (batch, steps, hidden).
    Gate order as in PyTorch: input, forget, cell, output."""
    batch, steps, _ = x.shape
    hidden = w_hh.shape[1]
    h = np.zeros((batch, hidden))
    c = np.zeros((batch, hidden))
    out = np.zeros((batch, steps, hidden))
    for t in range(steps):
        gates = x[:, t] @ w_ih.T + b_ih + h @ w_hh.T + b_hh
        i, f, g, o = np.split(gates, 4, axis=1)
        c = _sigmoid(f) * c + _sigmoid(i) * np.tanh(g)
        h = _sigmoid(o) * np.tanh(c)
        out[:, t] = h
    return out


@dataclass
class LSTMAutoencoder:
    weights: dict[str, np.ndarray]  # enc_*, dec_* (w_ih, w_hh, b_ih, b_hh), out_w, out_b, mean, std
    window: int

    def reconstruct(self, x: np.ndarray) -> np.ndarray:
        w = self.weights
        z = (x - w["mean"]) / w["std"]
        enc = lstm(z, w["enc_w_ih"], w["enc_w_hh"], w["enc_b_ih"], w["enc_b_hh"])
        repeated = np.repeat(enc[:, -1:, :], z.shape[1], axis=1)
        dec = lstm(repeated, w["dec_w_ih"], w["dec_w_hh"], w["dec_b_ih"], w["dec_b_hh"])
        return dec @ w["out_w"].T + w["out_b"]

    def anomaly_score(self, x: np.ndarray) -> np.ndarray:
        """Mean squared reconstruction error of each window (batch, window, features), in standardized units."""
        x = np.asarray(x, dtype=float)
        z = (x - self.weights["mean"]) / self.weights["std"]
        return np.mean((self.reconstruct(x) - z) ** 2, axis=(1, 2))

    def feature_errors(self, x: np.ndarray) -> np.ndarray:
        """Per-feature squared error at the last minute: which signals the model could not explain."""
        x = np.asarray(x, dtype=float)
        z = (x - self.weights["mean"]) / self.weights["std"]
        return (self.reconstruct(x)[:, -1] - z[:, -1]) ** 2

    def to_arrays(self) -> dict[str, np.ndarray]:
        return {**self.weights, "window": np.array(self.window)}

    @classmethod
    def from_arrays(cls, a: dict[str, np.ndarray]) -> LSTMAutoencoder:
        weights = {k: np.asarray(v, dtype=float) for k, v in a.items() if k != "window"}
        return cls(weights, int(a["window"]))
