"""P4-T3: features, numpy scorers equal to scikit-learn and PyTorch, artifacts, labels and evaluation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from ml import dataset as D
from ml import evaluate
from ml.runtime import detector as R
from ml.runtime import features as F

T0 = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def row(service: str, minute: int, **values) -> dict:
    base = {
        "up": 1.0,
        "cpu_percent": None,
        "memory_percent": 40.0,
        "response_time_ms": 20.0,
        "error_rate": 0.0,
        "restarts": 0.0,
    }
    return {"ts": T0 + timedelta(minutes=minute), "service": service, **base, **values}


def normal_rows(n: int = 600, services: tuple[str, ...] = ("cart", "payment")) -> list[dict]:
    rng = np.random.default_rng(0)
    return [
        row(
            s,
            i,
            memory_percent=40 + rng.normal(0, 1),
            response_time_ms=20 + rng.normal(0, 2),
            error_rate=abs(rng.normal(0, 0.002)),
        )
        for s in services
        for i in range(n)
    ]


# --- features --------------------------------------------------------------------------------------------


def test_features_count_only_worse_than_normal_and_mark_down_and_restarts() -> None:
    baseline = F.fit_baseline(normal_rows())
    calm = F.vector(row("cart", 0), baseline)
    assert np.allclose(calm, 0, atol=1.0)
    faster = F.vector(row("cart", 0, response_time_ms=1.0), baseline)
    assert faster[2] == 0  # lower latency is not an incident
    bad = F.vector(row("cart", 0, response_time_ms=2000.0, up=0.0, restarts=9.0), baseline)
    assert bad[2] == F.Z_CAP and bad[4] == F.RESTART_CAP and bad[5] == 1.0


def test_an_unseen_service_uses_the_pooled_baseline_and_missing_values_are_neutral() -> None:
    baseline = F.fit_baseline(normal_rows())
    v = F.vector(row("brand-new", 0, memory_percent=95.0, cpu_percent=None), baseline)
    assert v[1] > 10 and v[0] == 0


def test_spread_has_a_floor_so_a_flat_service_does_not_alarm_on_noise() -> None:
    flat = [row("ad", i, memory_percent=50.0) for i in range(100)]
    baseline = F.fit_baseline(flat)
    assert baseline["ad"]["memory_percent"] == (50.0, F.FLOORS["memory_percent"])
    assert F.vector(row("ad", 0, memory_percent=51.0), baseline)[1] == pytest.approx(0.5)


# --- numpy scorers equal the libraries ------------------------------------------------------------------


def test_numpy_isolation_forest_scores_exactly_like_scikit_learn() -> None:
    pytest.importorskip("sklearn")
    from ml.train.detectors import train_iforest

    rng = np.random.default_rng(1)
    x = np.abs(rng.normal(0, 1, (500, len(F.FEATURES))))
    model, forest = train_iforest(x)
    probe = np.vstack([x[:50], np.abs(rng.normal(5, 3, (50, len(F.FEATURES))))])
    assert np.allclose(forest.score_samples(probe), model.score_samples(probe), atol=1e-9)


def test_numpy_lstm_autoencoder_matches_pytorch() -> None:
    torch = pytest.importorskip("torch")
    from ml.train.detectors import train_lstm

    rng = np.random.default_rng(2)
    windows = np.abs(rng.normal(0, 1, (64, 10, len(F.FEATURES))))
    ae = train_lstm(windows, hidden=8, epochs=2)
    w = ae.weights
    lstm_enc = torch.nn.LSTM(len(F.FEATURES), 8, batch_first=True)
    lstm_dec = torch.nn.LSTM(8, 8, batch_first=True)
    out = torch.nn.Linear(8, len(F.FEATURES))
    with torch.no_grad():
        for mod, p in ((lstm_enc, "enc"), (lstm_dec, "dec")):
            mod.weight_ih_l0.copy_(torch.tensor(w[f"{p}_w_ih"]))
            mod.weight_hh_l0.copy_(torch.tensor(w[f"{p}_w_hh"]))
            mod.bias_ih_l0.copy_(torch.tensor(w[f"{p}_b_ih"]))
            mod.bias_hh_l0.copy_(torch.tensor(w[f"{p}_b_hh"]))
        out.weight.copy_(torch.tensor(w["out_w"]))
        out.bias.copy_(torch.tensor(w["out_b"]))
        z = torch.tensor((windows - w["mean"]) / w["std"], dtype=torch.float64)
        lstm_enc, lstm_dec, out = lstm_enc.double(), lstm_dec.double(), out.double()
        h, _ = lstm_enc(z)
        d, _ = lstm_dec(h[:, -1:, :].repeat(1, z.shape[1], 1))
        expected = out(d).numpy()
    assert np.allclose(ae.reconstruct(windows), expected, atol=1e-9)


# --- artifacts -------------------------------------------------------------------------------------------


def test_a_saved_detector_loads_without_pickle_and_scores_the_same(tmp_path: Path) -> None:
    pytest.importorskip("sklearn")
    from ml.train.detectors import train_iforest

    rows = normal_rows()
    baseline = F.fit_baseline(rows)
    _, forest = train_iforest(F.matrix(rows, baseline))
    det = R.Detector({"name": "iforest", "kind": "iforest", "window": 1, "threshold": 0.6}, baseline, forest)
    R.save(tmp_path / "d", det.meta, baseline, forest.to_arrays())
    loaded = R.load(tmp_path / "d")
    probe = [row("cart", 0, response_time_ms=900.0)]
    assert loaded.score(probe).score == pytest.approx(det.score(probe).score)
    with np.load(tmp_path / "d" / "model.npz", allow_pickle=False) as data:
        assert all(data[k].dtype != object for k in data.files)


def test_a_verdict_names_the_metrics_that_moved_in_the_signal_shape() -> None:
    pytest.importorskip("sklearn")
    from ml.train.detectors import train_iforest

    rows = normal_rows()
    baseline = F.fit_baseline(rows)
    _, forest = train_iforest(F.matrix(rows, baseline))
    det = R.Detector({"name": "iforest", "kind": "iforest", "window": 1, "threshold": 0.55}, baseline, forest)
    slow = row("payment", 0, response_time_ms=800.0)
    verdict = det.score([slow])
    assert verdict.anomalous
    anomalies = det.anomalies(slow, verdict)
    assert [a["metric"] for a in anomalies] == ["response_time_ms"]
    assert anomalies[0]["value"] == 800.0 and anomalies[0]["threshold"] < 800.0
    calm = det.score([row("payment", 0)])
    assert not calm.anomalous and det.anomalies(row("payment", 0), calm) == []


# --- labels and evaluation -------------------------------------------------------------------------------


def events(session: tuple[int, int], *runs: tuple[str, str, str, int, int]) -> list[dict]:
    out = [
        {"ts": T0 + timedelta(minutes=session[0]), "event": "session_start", "session_id": "s1", "source": "collector"},
        {"ts": T0 + timedelta(minutes=session[1]), "event": "session_end", "session_id": "s1", "source": "collector"},
    ]
    for fault, target, category, a, b in runs:
        common = {"fault_id": fault, "target": target, "category": category, "session_id": "s1", "source": "collector"}
        out += [
            {"ts": T0 + timedelta(minutes=a), "event": "inject", **common},
            {"ts": T0 + timedelta(minutes=b), "event": "recover", **common},
        ]
    return out


def test_minutes_are_labelled_by_session_and_fault_run_with_a_lag() -> None:
    rows = [row("payment", m) for m in range(0, 40)] + [row("cart", m) for m in range(0, 40)]
    ds = D.label(rows, events((5, 35), ("payment-down", "payment", "service_down", 10, 15)))
    label = {(r["service"], int((r["ts"] - T0).total_seconds() // 60)): r["label"] for r in ds.rows}
    assert label[("payment", 2)] is None  # before the session
    assert label[("payment", 9)] is None  # the session's first minutes: the demo may still be warming up
    assert label[("payment", 12)] == label[("payment", 19)] == "service_down"  # 15 + 5 minutes of lag
    assert label[("payment", 20)] == "normal"
    assert label[("cart", 12)] == "other_fault"  # a cascade is neither normal nor a false alarm
    assert label[("cart", 36)] is None


def test_a_recorded_disruption_unlabels_its_minutes_and_drops_the_fault_run_it_cut_short() -> None:
    rows = [row(s, m) for s in ("payment", "cart") for m in range(0, 120)]
    evs = events(
        (5, 120),
        ("cart-leak", "cart", "memory_leak", 30, 39),  # ended before the disruption: only its lag overlaps
        ("payment-cpu", "payment", "cpu", 40, 48),
        ("cart-latency", "cart", "latency", 70, 75),
    )
    evs += [
        {"ts": T0 + timedelta(minutes=42), "event": "disruption_start", "note": "spot node preempted"},
        {"ts": T0 + timedelta(minutes=45), "event": "disruption_end", "note": "spot node preempted"},
    ]
    ds = D.label(rows, evs)
    label = {(r["service"], int((r["ts"] - T0).total_seconds() // 60)): r["label"] for r in ds.rows}
    assert [r.fault_id for r in ds.runs] == ["cart-leak", "cart-latency"]  # the cut-short run is neither
    assert label[("cart", 35)] == "memory_leak"  # found nor missed; the one that ended first stays
    assert label[("payment", 41)] is None  # its minutes before the disruption say nothing reliable either
    assert label[("cart", 43)] is None  # the disruption itself: pods were down, the metrics barely showed it
    assert label[("payment", 52)] is None  # the run's lag
    assert label[("payment", 55)] == "normal"
    assert label[("cart", 72)] == "latency"
    assert label[("payment", 72)] == "other_fault"
    assert all(r["run"] is None for r in ds.rows if r["label"] is None)


def test_evaluation_counts_runs_found_delays_and_false_alarms() -> None:
    rows = [row("payment", m) for m in range(0, 2000)]
    rows[30]["up"] = 0.0  # down during the run, at minute 30 (run starts at 28)
    ev = events(
        (0, 2000),
        ("payment-down", "payment", "service_down", 28, 33),
        ("payment-failure", "payment", "error_rate_spike", 100, 105),
    )
    ds = D.label(rows, ev)
    result = evaluate.report_thresholds(ds)
    assert result["runs"] == 2 and result["detected"] == 1
    assert result["median_delay_min"] == 2.0
    assert result["by_category"] == {"error_rate_spike": "0/1", "service_down": "1/1"}
    assert result["false_alarm_episodes"] == 0


def test_an_alarm_that_outlasts_its_fault_is_slow_to_clear_and_a_new_one_is_a_false_alarm() -> None:
    rows = [row("payment", m) for m in range(0, 3000)]
    probe = D.label(rows, events((0, 3000)))
    test_minutes = sorted(int((r["ts"] - T0).total_seconds() // 60) for r in D.split(probe.rows).test)
    block = next(m for m in test_minutes if m >= 100 and m % 30 == 0)  # a held-out 30-minute block
    inject, recover = block - 15, block - 5  # labelled as the fault until `block` (5 minutes of lag)
    ds = D.label(rows, events((0, 3000), ("payment-failure", "payment", "error_rate_spike", inject, recover)))
    alarming = set(range(inject + 1, block + 3)) | {block + 10}  # the fault, 3 minutes past it, then a new alarm

    def alarms(service: str, rs: list[dict]) -> list[bool]:
        return [int((r["ts"] - T0).total_seconds() // 60) in alarming for r in rs]

    result = evaluate.summarize(ds, alarms)
    assert result["detected"] == 1
    assert result["slow_to_clear"] == 1
    assert result["false_alarm_episodes"] == 1  # only the alarm that started on a normal minute


def test_a_down_service_alarms_as_a_fact_whatever_the_model_says() -> None:
    pytest.importorskip("sklearn")
    from ml.train.detectors import train_iforest

    rows = normal_rows(300)
    baseline = F.fit_baseline(rows)
    _model, forest = train_iforest(F.matrix(rows, baseline))
    det = R.Detector({"name": "iforest", "kind": "iforest", "window": 1, "threshold": 10.0}, baseline, forest)
    down = [*rows[:5], row("cart", 5, up=0.0)]
    assert evaluate.detector_alarms(det)("cart", down)[-1] is True
    assert evaluate.detector_alarms(det, facts=False)("cart", down)[-1] is False


def test_lstm_inputs_are_not_restandardized_so_a_flat_feature_cannot_explode() -> None:
    pytest.importorskip("torch")
    from ml.train.detectors import train_lstm

    rng = np.random.default_rng(0)
    windows = np.abs(rng.normal(0, 0.3, size=(64, 5, len(F.FEATURES))))
    windows[:, :, F.FEATURES.index("restarts")] = 0.0  # never moves in normal minutes
    model = train_lstm(windows, hidden=4, epochs=3)
    assert np.all(model.weights["std"] == 1.0) and np.all(model.weights["mean"] == 0.0)
    nudged = windows[:1].copy()
    nudged[:, -1, F.FEATURES.index("restarts")] = 0.5
    assert model.anomaly_score(nudged)[0] < 10  # was ~250,000 when standardized by a 0.001 spread


def test_an_alarm_needs_a_metric_past_its_normal_range_not_only_a_high_score() -> None:
    pytest.importorskip("sklearn")
    from ml.train.detectors import train_iforest

    rows = normal_rows(300)
    baseline = F.fit_baseline(rows)
    _model, forest = train_iforest(F.matrix(rows, baseline))
    det = R.Detector({"name": "iforest", "kind": "iforest", "window": 1, "threshold": 0.0}, baseline, forest)
    mem_median, mem_scale = baseline["cart"]["memory_percent"]
    offset = row("cart", 0, memory_percent=mem_median + 2 * mem_scale)  # steady, harmless: 2 spreads up
    leak = row("cart", 0, memory_percent=mem_median + 6 * mem_scale)
    calm, moved = det.score([offset]), det.score([leak])
    assert calm.score >= det.threshold and not calm.anomalous and det.anomalies(offset, calm) == []
    assert moved.anomalous and [a["metric"] for a in det.anomalies(leak, moved)] == ["memory_percent"]
    assert det.alarms([[offset], [leak]]).tolist() == [
        False,
        True,
    ]  # what the evaluation counts is what the Watcher acts on


def test_an_evaluation_recording_is_never_training_data_nor_normal() -> None:
    """The recorder journals its faults outside any session (P5-T1)."""
    rows = [row("cart", m) for m in range(0, 40)]
    recording = {"fault_id": "delay-cart-300ms", "target": "cart", "category": "latency_spike", "source": "eval"}
    evs = [
        {"ts": T0 + timedelta(minutes=10), "event": "inject", **recording},
        {"ts": T0 + timedelta(minutes=17), "event": "recover", **recording},
    ]
    ds = D.label(rows, evs)
    assert ds.labelled() == []
    assert sum(r["faulted"] for r in ds.rows) == 12  # 7 minutes and the lag: drift leaves them out


def test_memory_alarms_when_it_grows_or_nears_the_limit_not_when_it_rests_higher_than_a_young_pod() -> None:
    from ml.train.detectors import train_lstm

    baseline = F.fit_baseline(normal_rows(300))
    model = train_lstm(np.abs(np.random.default_rng(0).normal(0, 0.3, size=(64, 5, len(F.FEATURES)))), 4, epochs=3)
    det = R.Detector({"name": "lstm", "kind": "lstm", "window": 5, "threshold": 0.0}, baseline, model)

    def minutes(*memory: float) -> list[dict]:
        return [row("cart", m, memory_percent=v) for m, v in enumerate(memory)]

    rested = minutes(74.0, 74.0, 74.1, 74.1, 74.2)  # hours old: well past its normal 40%, and harmless
    leak = minutes(41.0, 48.0, 56.0, 65.0, 74.2)
    full = minutes(92.0, 92.0, 92.0, 92.0, 92.0)
    assert det.alarms([rested, leak, full]).tolist() == [False, True, True]
    slow = [{**r, "response_time_ms": 900.0} for r in rested]
    verdict = det.score(slow)
    assert [a["metric"] for a in det.anomalies(slow[-1], verdict)] == ["response_time_ms"]  # memory is not blamed
