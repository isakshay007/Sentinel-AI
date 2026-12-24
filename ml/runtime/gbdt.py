"""LightGBM models scored with numpy (ADR-0009): the booster's JSON dump flattened into arrays, predictions equal
to ``Booster.predict`` and SHAP values equal to ``Booster.predict(pred_contrib=True)`` (path-dependent TreeSHAP,
Lundberg et al. 2018, Algorithm 2, with the training-data counts as cover). The backend never loads LightGBM's
native library or a pickle.

Only what the models here use: numerical splits with ``<=``, no missing values at inference (the features are
never NaN), objectives ``multiclass`` (softmax over per-class tree sums) and regressions (the raw sum).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass
class GBDT:
    left: np.ndarray  # (trees, nodes): child index, -1 at a leaf; padded with -1
    right: np.ndarray
    feature: np.ndarray
    threshold: np.ndarray
    value: np.ndarray  # leaf value at leaves
    count: np.ndarray  # training rows that reached the node (TreeSHAP's cover)
    num_class: int
    softmax: bool
    num_features: int

    # --- prediction ------------------------------------------------------------------------------------

    def _leaf(self, t: int, x: np.ndarray) -> int:
        node = 0
        while self.left[t, node] != -1:
            node = int(
                self.left[t, node] if x[self.feature[t, node]] <= self.threshold[t, node] else self.right[t, node]
            )
        return node

    def raw(self, x: np.ndarray) -> np.ndarray:
        """(rows, classes) sums of tree outputs."""
        x = np.atleast_2d(np.asarray(x, dtype=float))
        out = np.zeros((len(x), self.num_class))
        for t in range(self.left.shape[0]):
            for r in range(len(x)):
                out[r, t % self.num_class] += self.value[t, self._leaf(t, x[r])]
        return out

    def predict(self, x: np.ndarray) -> np.ndarray:
        """Probabilities (rows, classes) for multiclass; values (rows,) otherwise."""
        raw = self.raw(x)
        if not self.softmax:
            return raw[:, 0]
        e = np.exp(raw - raw.max(axis=1, keepdims=True))
        return e / e.sum(axis=1, keepdims=True)

    # --- SHAP ------------------------------------------------------------------------------------------

    def contributions(self, x: np.ndarray) -> np.ndarray:
        """(classes, features + 1) SHAP values of one row; the last column is the expected value (bias). Each
        class's row sums to its raw score, as LightGBM's ``pred_contrib``."""
        x = np.asarray(x, dtype=float).ravel()
        phi = np.zeros((self.num_class, self.num_features + 1))
        for t in range(self.left.shape[0]):
            k = t % self.num_class
            _tree_shap(self, t, x, phi[k])
            leaves = self.left[t] == -1
            leaves &= self.count[t] > 0
            phi[k, -1] += float((self.value[t][leaves] * self.count[t][leaves]).sum() / self.count[t, 0])
        return phi

    # --- artifacts -------------------------------------------------------------------------------------

    def to_arrays(self) -> dict[str, np.ndarray]:
        return {
            "left": self.left,
            "right": self.right,
            "feature": self.feature,
            "threshold": self.threshold,
            "value": self.value,
            "count": self.count,
            "num_class": np.array(self.num_class),
            "softmax": np.array(int(self.softmax)),
            "num_features": np.array(self.num_features),
        }

    @classmethod
    def from_arrays(cls, a: dict[str, np.ndarray]) -> GBDT:
        return cls(
            a["left"],
            a["right"],
            a["feature"],
            a["threshold"],
            a["value"],
            a["count"],
            int(a["num_class"]),
            bool(int(a["softmax"])),
            int(a["num_features"]),
        )

    @classmethod
    def from_dump(cls, dump: dict[str, Any]) -> GBDT:
        """From ``Booster.dump_model()``."""
        trees = [_flatten(info["tree_structure"]) for info in dump["tree_info"]]
        size = max(len(t) for t in trees)
        n = len(trees)
        left = np.full((n, size), -1, dtype=np.int64)
        right = np.full((n, size), -1, dtype=np.int64)
        feature = np.zeros((n, size), dtype=np.int64)
        threshold = np.zeros((n, size))
        value = np.zeros((n, size))
        count = np.zeros((n, size))
        for i, nodes in enumerate(trees):
            for j, (lft, rgt, f, thr, val, cnt) in enumerate(nodes):
                left[i, j], right[i, j], feature[i, j] = lft, rgt, f
                threshold[i, j], value[i, j], count[i, j] = thr, val, cnt
        objective = str(dump.get("objective", ""))
        return cls(
            left,
            right,
            feature,
            threshold,
            value,
            count,
            int(dump.get("num_class", 1)),
            objective.startswith("multiclass"),
            int(dump["max_feature_idx"]) + 1,
        )


def _flatten(root: dict[str, Any]) -> list[tuple[int, int, int, float, float, float]]:
    """Nodes in preorder as (left, right, feature, threshold, leaf value, count); the root is node 0."""
    nodes: list[tuple[int, int, int, float, float, float]] = []

    def visit(node: dict[str, Any]) -> int:
        index = len(nodes)
        if "leaf_value" in node or "split_feature" not in node:
            nodes.append((-1, -1, 0, 0.0, float(node.get("leaf_value", 0.0)), float(node.get("leaf_count", 0))))
            return index
        if node.get("decision_type", "<=") != "<=":
            raise ValueError(f"unsupported split {node.get('decision_type')!r}")
        nodes.append((0, 0, 0, 0.0, 0.0, 0.0))
        lft = visit(node["left_child"])
        rgt = visit(node["right_child"])
        nodes[index] = (
            lft,
            rgt,
            int(node["split_feature"]),
            float(node["threshold"]),
            0.0,
            float(node["internal_count"]),
        )
        return index

    visit(root)
    return nodes


# --- path-dependent TreeSHAP ---------------------------------------------------------------------------------
# A path element is [feature, zero_fraction, one_fraction, weight]; element 0 is a placeholder (feature -1).


def _extend(path: list[list[float]], zero: float, one: float, feature: int) -> list[list[float]]:
    path = [list(e) for e in path]
    depth = len(path)
    path.append([feature, zero, one, 1.0 if depth == 0 else 0.0])
    for i in range(depth - 1, -1, -1):
        path[i + 1][3] += one * path[i][3] * (i + 1) / (depth + 1)
        path[i][3] = zero * path[i][3] * (depth - i) / (depth + 1)
    return path


def _unwind(path: list[list[float]], index: int) -> list[list[float]]:
    path = [list(e) for e in path]
    depth = len(path) - 1
    zero, one = path[index][1], path[index][2]
    nxt = path[depth][3]
    for i in range(depth - 1, -1, -1):
        if one != 0:
            tmp = path[i][3]
            path[i][3] = nxt * (depth + 1) / ((i + 1) * one)
            nxt = tmp - path[i][3] * zero * (depth - i) / (depth + 1)
        else:
            path[i][3] = path[i][3] * (depth + 1) / (zero * (depth - i))
    for i in range(index, depth):
        path[i][0], path[i][1], path[i][2] = path[i + 1][0], path[i + 1][1], path[i + 1][2]
    path.pop()
    return path


def _unwound_sum(path: list[list[float]], index: int) -> float:
    depth = len(path) - 1
    zero, one = path[index][1], path[index][2]
    nxt = path[depth][3]
    total = 0.0
    for i in range(depth - 1, -1, -1):
        if one != 0:
            tmp = nxt * (depth + 1) / ((i + 1) * one)
            total += tmp
            nxt = path[i][3] - tmp * zero * (depth - i) / (depth + 1)
        elif zero != 0:
            total += (path[i][3] / zero) / ((depth - i) / (depth + 1))
    return total


def _tree_shap(m: GBDT, t: int, x: np.ndarray, phi: np.ndarray) -> None:
    left, right, feature, threshold, value, count = (
        m.left[t],
        m.right[t],
        m.feature[t],
        m.threshold[t],
        m.value[t],
        m.count[t],
    )

    def recurse(j: int, path: list[list[float]], zero: float, one: float, feat: int) -> None:
        path = _extend(path, zero, one, feat)
        if left[j] == -1:
            for i in range(1, len(path)):
                phi[int(path[i][0])] += _unwound_sum(path, i) * (path[i][2] - path[i][1]) * value[j]
            return
        f = int(feature[j])
        hot, cold = (left[j], right[j]) if x[f] <= threshold[j] else (right[j], left[j])
        in_zero, in_one = 1.0, 1.0
        k = next((i for i in range(1, len(path)) if int(path[i][0]) == f), None)
        if k is not None:
            in_zero, in_one = path[k][1], path[k][2]
            path = _unwind(path, k)
        recurse(int(hot), path, in_zero * count[hot] / count[j], in_one, f)
        recurse(int(cold), path, in_zero * count[cold] / count[j], 0.0, f)

    recurse(0, [], 1.0, 1.0, -1)
