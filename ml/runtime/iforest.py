"""Isolation Forest scored with numpy from exported trees (ADR-0009): the same numbers as scikit-learn's
``IsolationForest.score_samples``, without scikit-learn or pickle in the backend.

An anomaly is isolated in few splits. Each tree's path length to x (plus the expected length of the subtree
left at the leaf) is averaged over trees and normalized by the expected path length of a random tree; the
score is ``-2 ** (-mean / c(max_samples))``: near -1 for anomalies, near -0.5 for normal points.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

EULER_GAMMA = 0.5772156649015329


def average_path_length(n: np.ndarray | float) -> np.ndarray:
    """c(n): the average path length of an unsuccessful search in a binary search tree of n points."""
    n = np.asarray(n, dtype=float)
    out = np.zeros_like(n)
    two = n == 2
    many = n > 2
    out[two] = 1.0
    out[many] = 2.0 * (np.log(n[many] - 1.0) + EULER_GAMMA) - 2.0 * (n[many] - 1.0) / n[many]
    return out


@dataclass
class IsolationForest:
    left: np.ndarray  # (trees, nodes) child index, -1 at a leaf; padded with -1
    right: np.ndarray
    feature: np.ndarray  # column of x (already mapped through the tree's feature subset)
    threshold: np.ndarray
    samples: np.ndarray  # training points that reached each node
    max_samples: int

    def path_lengths(self, x: np.ndarray) -> np.ndarray:
        """Mean over trees of the path length of each row of x."""
        x = np.asarray(x, dtype=np.float32)  # scikit-learn's trees compare in float32
        total = np.zeros(len(x))
        rows = np.arange(len(x))
        for t in range(self.left.shape[0]):
            node = np.zeros(len(x), dtype=np.int64)
            depth = np.zeros(len(x))
            while True:
                inner = self.left[t, node] != -1
                if not inner.any():
                    break
                f = self.feature[t, node[inner]]
                go_left = x[rows[inner], f] <= self.threshold[t, node[inner]]
                node[inner] = np.where(go_left, self.left[t, node[inner]], self.right[t, node[inner]])
                depth[inner] += 1
            total += depth + average_path_length(self.samples[t, node])
        return total / self.left.shape[0]

    def score_samples(self, x: np.ndarray) -> np.ndarray:
        """scikit-learn's convention: higher is more normal."""
        norm = float(average_path_length(np.array([self.max_samples]))[0])
        return -(2.0 ** (-self.path_lengths(x) / norm))

    def anomaly_score(self, x: np.ndarray) -> np.ndarray:
        """Higher is more anomalous (0.5 typical, towards 1 for anomalies)."""
        return -self.score_samples(x)

    def to_arrays(self) -> dict[str, np.ndarray]:
        return {
            "left": self.left,
            "right": self.right,
            "feature": self.feature,
            "threshold": self.threshold,
            "samples": self.samples,
            "max_samples": np.array(self.max_samples),
        }

    @classmethod
    def from_arrays(cls, a: dict[str, np.ndarray]) -> IsolationForest:
        return cls(a["left"], a["right"], a["feature"], a["threshold"], a["samples"], int(a["max_samples"]))
