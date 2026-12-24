"""P4-T4: the incident-type classifier and time-to-recover regression, scored with numpy (ml/runtime/gbdt.py)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from ml.runtime import features as F
from ml.runtime import incidents as I
from ml.runtime.gbdt import GBDT

pytestmark = pytest.mark.anyio


def lightgbm_or_skip() -> Any:
    """LightGBM is in the ml group, and its native library needs OpenMP: skip where either is missing."""
    try:
        import lightgbm
    except (ImportError, OSError) as e:
        pytest.skip(f"lightgbm unavailable: {e}")
    return lightgbm


def stump(feature: int, threshold: float, low: float, high: float, n_low: int = 10, n_high: int = 30) -> dict:
    """One split as LightGBM's dump_model writes it."""
    return {
        "tree_structure": {
            "split_feature": feature,
            "threshold": threshold,
            "decision_type": "<=",
            "internal_count": n_low + n_high,
            "left_child": {"leaf_value": low, "leaf_count": n_low},
            "right_child": {"leaf_value": high, "leaf_count": n_high},
        }
    }


def test_a_stump_predicts_and_explains_by_hand() -> None:
    m = GBDT.from_dump(
        {"objective": "regression", "num_class": 1, "max_feature_idx": 1, "tree_info": [stump(0, 1.0, -1.0, 3.0)]}
    )
    assert m.predict(np.array([[0.0, 9.0], [2.0, 9.0]])).tolist() == [-1.0, 3.0]
    phi = m.contributions(np.array([0.0, 9.0]))
    expected = (-1 * 10 + 3 * 30) / 40  # 2.0
    assert phi.tolist() == [[-1.0 - expected, 0.0, expected]]  # feature 1 never splits: no credit


def test_shap_values_add_up_to_the_raw_score() -> None:
    trees = [stump(0, 0.5, -1, 1), stump(1, 0.0, 0.5, -0.5, 25, 15), stump(0, 2.0, 0.2, -0.3, 30, 10)]
    m = GBDT.from_dump({"objective": "regression", "num_class": 1, "max_feature_idx": 2, "tree_info": trees})
    for x in np.random.default_rng(0).normal(0, 2, (20, 3)):
        assert m.contributions(x).sum() == pytest.approx(m.raw(x)[0, 0])


def test_numpy_trees_and_tree_shap_equal_lightgbm() -> None:
    lightgbm = lightgbm_or_skip()
    rng = np.random.default_rng(0)
    x = rng.normal(size=(300, 6))
    y = (x[:, 0] + 2 * x[:, 1] > 0).astype(int) + (x[:, 2] > 1)
    params = {"objective": "multiclass", "num_class": 3, "num_leaves": 8, "min_data_in_leaf": 5, "verbose": -1}
    booster = lightgbm.train(params, lightgbm.Dataset(x, label=y), 30)
    m = GBDT.from_dump(booster.dump_model())
    probe = rng.normal(size=(20, 6))
    assert np.allclose(m.predict(probe), booster.predict(probe), atol=1e-12)
    contrib = booster.predict(probe, pred_contrib=True)
    for i in range(len(probe)):
        assert np.allclose(m.contributions(probe[i]).ravel(), contrib[i], atol=1e-9)


# --- the models as Triage uses them -----------------------------------------------------------------------

BASELINE: F.Baseline = {F.DEFAULT: {**{m: (20.0, 2.0) for m in F.METRICS}, "response_time_ms": (100.0, 10.0)}}
LATENCY_MAX = I.FEATURE_NAMES.index("latency_z_max5")


def type_model(directory: Path) -> None:
    """cpu_overload unless latency was more than 3 spreads up in the last minutes, then latency_spike."""
    dump = {
        "objective": "multiclass num_class:2",
        "num_class": 2,
        "max_feature_idx": len(I.FEATURE_NAMES) - 1,
        "tree_info": [stump(LATENCY_MAX, 3.0, 2.0, -2.0), stump(LATENCY_MAX, 3.0, -2.0, 2.0)],
    }
    meta = {"name": "incident_type", "kind": "incident_type", "classes": ["cpu_overload", "latency_spike"], "runs": 12}
    I.save(directory / "incident_type", meta, BASELINE, GBDT.from_dump(dump))


def minute(service: str, ts: int, **values: float) -> dict[str, Any]:
    base = {
        "up": 1.0,
        "cpu_percent": 20.0,
        "memory_percent": 20.0,
        "response_time_ms": 100.0,
        "error_rate": 0.0,
        "restarts": 0.0,
    }
    return {"ts": datetime(2026, 12, 23, tzinfo=UTC) + timedelta(minutes=ts), "service": service, **base, **values}


def test_the_type_model_names_the_kind_of_fault_and_why(tmp_path: Path) -> None:
    type_model(tmp_path)
    model = I.load(tmp_path / "incident_type")
    assert isinstance(model, I.TypeModel)
    slow = model.predict([minute("cart", 0), minute("cart", 1, response_time_ms=900.0), minute("cart", 2)])
    assert slow["top"] == "latency_spike" and slow["probabilities"]["latency_spike"] > 0.9  # the peak a minute ago
    assert slow["explanation"][0]["feature"] == "latency_z_max5"
    assert sum(slow["probabilities"].values()) == pytest.approx(1.0, abs=1e-3)
    assert model.predict([minute("cart", 0)])["top"] == "cpu_overload"


async def test_classify_through_the_backend_and_the_tool(champion: dict[str, list[dict]]) -> None:
    from backend import detection
    from mcp_servers import telemetry_server as ts

    type_model(detection.MODEL_DIR)
    detection.reset()
    champion["rows"] = [minute("cart", 0), minute("cart", 1, response_time_ms=900.0)]
    out = await detection.classify("cart")
    assert out is not None and out["top"] == "latency_spike" and "recovery" not in out
    reply = json.loads(await ts.classify_incident("cart"))
    assert reply["available"] is True and reply["top"] == "latency_spike" and reply["trained_on_runs"] == 12
    assert json.loads(await ts.classify_incident("payment"))["available"] is False  # no minutes
    assert "error" in json.loads(await ts.classify_incident("Bad Name!"))


def test_training_end_to_end_on_a_small_labelled_set(tmp_path: Path) -> None:
    lightgbm_or_skip()
    pytest.importorskip("sklearn")
    from ml import dataset as D
    from ml.train import incidents as T

    rng = np.random.default_rng(3)
    rows, events = [], []
    t0 = datetime(2026, 12, 23, tzinfo=UTC)
    events.append({"ts": t0, "event": "session_start", "session_id": "s1", "source": "test"})
    for k in range(12):
        start = t0 + timedelta(minutes=30 + 20 * k)
        kind, service = ("cpu_overload", "cart") if k % 2 else ("latency_spike", "payment")
        events.append(
            {
                "ts": start,
                "event": "inject",
                "fault_id": f"f{k}",
                "target": service,
                "category": kind,
                "session_id": "s1",
            }
        )
        events.append(
            {
                "ts": start + timedelta(minutes=6),
                "event": "recover",
                "fault_id": f"f{k}",
                "target": service,
                "category": kind,
                "session_id": "s1",
            }
        )
    for i in range(30 + 20 * 12 + 10):
        t = t0 + timedelta(minutes=i)
        for service in ("cart", "payment"):
            hot = any(
                e["event"] == "inject" and e["target"] == service and e["ts"] <= t < e["ts"] + timedelta(minutes=6)
                for e in events
            )
            cpu = 90.0 if hot and service == "cart" else 20 + rng.normal(0, 1)
            latency = 900.0 if hot and service == "payment" else 100 + rng.normal(0, 5)
            rows.append(
                {
                    "ts": t,
                    "service": service,
                    "up": 1.0,
                    "cpu_percent": cpu,
                    "memory_percent": 30.0,
                    "response_time_ms": latency,
                    "error_rate": 0.0,
                    "restarts": 0.0,
                }
            )
    events.append({"ts": t0 + timedelta(minutes=30 + 20 * 12 + 10), "event": "session_end", "session_id": "s1"})
    ds = D.label(rows, events)
    baseline = F.fit_baseline(D.split(ds.rows).train)
    report = T.train_type(ds, baseline, tmp_path, {"version": "test"})
    assert report["runs"] == 12 and report["run_accuracy"] == 1.0
    model = I.load(tmp_path / "incident_type")
    assert isinstance(model, I.TypeModel) and model.classes == ["cpu_overload", "latency_spike"]
