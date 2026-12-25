"""P4-T6 and P4-T7: promotion gates, the rollout stages, data checks, the Model Registry client, the challenger in
shadow, the registry champion at startup, drift."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend import detection, telemetry
from ml import bq, promotion, registry, shadow, steps
from ml import dataset as D
from tests.ml.fake_bigquery import FakeBigQuery
from tests.tiny_detector import write_models

pytestmark = pytest.mark.anyio

T0 = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


# --- gates ---------------------------------------------------------------------------------------------------


def test_pick_prefers_detection_then_fewer_false_alarms() -> None:
    reports = {
        "iforest": {"detection_rate": 0.90, "false_alarms_per_day": 2.0, "median_delay_min": 2.0},
        "lstm": {"detection_rate": 0.91, "false_alarms_per_day": 0.5, "median_delay_min": 3.0},
    }
    assert promotion.pick(reports) == "lstm"
    reports["iforest"]["detection_rate"] = 0.99
    assert promotion.pick(reports) == "iforest"


def test_a_candidate_may_be_slightly_worse_but_not_more() -> None:
    champion = {"detection_rate": 0.9, "false_alarms_per_day": 1.0, "median_delay_min": 2.0}
    close = {"detection_rate": 0.86, "false_alarms_per_day": 1.4, "median_delay_min": 2.5}
    assert promotion.decide(close, champion).promote
    worse = {**close, "detection_rate": 0.8}
    decision = promotion.decide(worse, champion)
    assert not decision.promote and any(r.startswith("FAIL detection_rate") for r in decision.reasons)
    noisy = promotion.decide(close, champion, shadow={"polls": 1000, "challenger_only_alarms": 30})
    assert not noisy.promote and any("shadow" in r for r in noisy.reasons)
    typed = promotion.decide(close, champion, {"run_accuracy": 0.7}, {"run_accuracy": 0.9})
    assert not typed.promote


# --- data and stages -----------------------------------------------------------------------------------------


def synthetic(runs: int = 12, slow: float = 900.0) -> D.Dataset:
    """Two services, a session of normal minutes with latency faults on payment every 20 minutes."""
    events: list[dict[str, Any]] = [{"ts": T0, "event": "session_start", "session_id": "s", "source": "test"}]
    for k in range(runs):
        start = T0 + timedelta(minutes=30 + 20 * k)
        for event, ts in (("inject", start), ("recover", start + timedelta(minutes=6))):
            events.append(
                {"ts": ts, "event": event, "fault_id": f"f{k}", "target": "payment", "category": "latency_spike"}
            )
    end = T0 + timedelta(minutes=40 + 20 * runs)
    events.append({"ts": end, "event": "session_end", "session_id": "s"})
    rows = []
    for i in range(int((end - T0).total_seconds() // 60) + 60):
        t = T0 + timedelta(minutes=i)
        for service in ("cart", "payment"):
            hot = service == "payment" and any(
                e["event"] == "inject" and e["ts"] <= t < e["ts"] + timedelta(minutes=6) for e in events
            )
            base = {"up": 1.0, "cpu_percent": 20.0, "memory_percent": 20.0, "error_rate": 0.0, "restarts": 0.0}
            rows.append({"ts": t, "service": service, **base, "response_time_ms": slow if hot else 100.0 + i % 3})
    return D.label(rows, events)


def test_data_checks_pass_on_good_data_and_say_what_fails() -> None:
    ds = synthetic()
    report = steps.check(ds)
    assert report["runs"] == 12 and report["labels"]["latency_spike"] > 0
    assert not report["ok"] and "1 fault categories < 4" in report["failures"]  # one kind of fault only
    few = steps.check(D.Dataset(ds.rows[:50], ds.runs[:2]))
    assert any("rows" in f for f in few["failures"]) and any("fault runs" in f for f in few["failures"])


def test_the_first_model_is_promoted_when_it_matches_the_threshold_rules(tmp_path: Path) -> None:
    candidate = write_models(tmp_path / "candidate")
    result = steps.stage(synthetic(), candidate, None)
    assert result["action"] == "promote_candidate", result["reasons"]
    assert result["candidate"]["detection_rate"] == 1.0 and "threshold rules" in result["reasons"][0]


def test_with_a_champion_a_good_candidate_shadows_it_first(tmp_path: Path) -> None:
    ds = synthetic()
    champion = write_models(tmp_path / "champion", version="1")
    candidate = write_models(tmp_path / "candidate", version="2")
    assert steps.stage(ds, candidate, champion)["action"] == "challenger"
    blind = write_models(tmp_path / "blind", feature="error_z")  # never looks at latency: misses every run
    assert steps.stage(ds, blind, champion)["action"] == "hold"


def test_a_challenger_with_a_clean_shadow_record_is_promoted(tmp_path: Path) -> None:
    ds = synthetic()
    champion = write_models(tmp_path / "champion", version="1")
    challenger = write_models(tmp_path / "challenger", version="2")
    candidate = write_models(tmp_path / "candidate", version="3")
    clean = {"polls": 500, "champion_only_alarms": 2, "challenger_only_alarms": 1}
    result = steps.stage(ds, candidate, champion, challenger, clean)
    assert result["action"] == "promote_challenger" and result["challenger"]["shadow_ready"]
    young = {"polls": 20, "champion_only_alarms": 0, "challenger_only_alarms": 0}
    assert steps.stage(ds, candidate, champion, challenger, young)["action"] == "challenger"


def test_flat_metrics_for_experiments() -> None:
    report = {
        "version": "v",
        "detectors": {
            "iforest": {"detection_rate": 0.9, "false_alarms_per_day": 1.0},
            "thresholds": {"detection_rate": 0.7},
        },
        "incident_type": {"run_accuracy": 0.8},
        "recovery": {"mae_s": 60.0},
    }
    assert steps.flat_metrics(report) == {
        "iforest_detection_rate": 0.9,
        "iforest_false_alarms_per_day": 1.0,
        "thresholds_detection_rate": 0.7,
        "type_run_accuracy": 0.8,
        "recovery_mae_s": 60.0,
    }
    assert steps.gcs_uri("/gcs/bucket/a/b") == "gs://bucket/a/b" and steps.gcs_uri("gs://x/y") == "gs://x/y"


# --- Model Registry over REST --------------------------------------------------------------------------------


class FakeVertex:
    """Model Registry and Cloud Storage, enough for ml/registry.py. Strict where the real API is (found on the
    first pipeline run): a version's name ends in ``@<id>``, ``…@1@1`` is a bad request, and ``-alias`` is refused
    for an alias the version does not hold."""

    def __init__(self) -> None:
        self.versions: list[dict[str, Any]] = []
        self.objects = {"models/v1/CHAMPION": b"tiny\n", "models/v1/tiny/meta.json": b"{}"}
        self.uploads: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        name = "projects/p/locations/us-central1/models/42"
        if path.endswith("/models") and method == "GET":
            return httpx.Response(200, json={"models": [{"name": name}]} if self.versions else {})
        if path.count("@") > 1:
            return httpx.Response(400, json={"error": {"code": 400, "message": "bad model name"}})
        if "@" in path and method == "GET":
            alias = path.rsplit("@", 1)[1]
            v = next((v for v in self.versions if alias in v["versionAliases"] or alias == v["versionId"]), None)
            return httpx.Response(200, json=v) if v else httpx.Response(404, json={"error": {"code": 404}})
        if path.endswith("models:upload"):
            body = json.loads(request.content)
            self.uploads.append(body)
            vid = str(len(self.versions) + 1)
            for v in self.versions:
                v["versionAliases"] = [a for a in v["versionAliases"] if a not in body["model"]["versionAliases"]]
            self.versions.append(
                {
                    "name": f"{name}@{vid}",
                    "versionId": vid,
                    "versionAliases": body["model"]["versionAliases"],
                    "artifactUri": body["model"]["artifactUri"],
                }
            )
            return httpx.Response(
                200, json={"name": "op", "done": True, "response": {"model": name, "modelVersionId": vid}}
            )
        if path.endswith(":mergeVersionAliases"):
            vid = path.split("@")[1].split(":")[0]
            changes = json.loads(request.content)["versionAliases"]
            target = next(v for v in self.versions if v["versionId"] == vid)
            if any(c.startswith("-") and c[1:] not in target["versionAliases"] for c in changes):
                return httpx.Response(400, json={"error": {"code": 400, "message": "alias not on this version"}})
            for v in self.versions:
                for c in changes:
                    if c.startswith("-") and v["versionId"] == vid:
                        v["versionAliases"] = [a for a in v["versionAliases"] if a != c[1:]]
                    elif not c.startswith("-"):
                        v["versionAliases"] = [a for a in v["versionAliases"] if a != c]
                        if v["versionId"] == vid:
                            v["versionAliases"].append(c)
            return httpx.Response(200, json=next(v for v in self.versions if v["versionId"] == vid))
        if path.endswith("/o") and method == "GET":
            prefix = request.url.params["prefix"]
            return httpx.Response(200, json={"items": [{"name": n} for n in self.objects if n.startswith(prefix)]})
        if "/o/" in path and method == "GET":
            from urllib.parse import unquote

            return httpx.Response(200, content=self.objects[unquote(path.split("/o/", 1)[1])])
        return httpx.Response(404, json={"error": {"message": f"fake has no {method} {path}"}})


@pytest.fixture(autouse=True)
def _fresh_detection_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(detection, "_loaded", {"source": "local", "champion_version": None, "challenger_version": None})


@pytest.fixture
def vertex(monkeypatch: pytest.MonkeyPatch) -> FakeVertex:
    fake = FakeVertex()
    monkeypatch.setattr(telemetry, "PROJECT", "p")

    async def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))

    monkeypatch.setattr(telemetry, "_async_client", client)
    return fake


async def test_registry_versions_aliases_and_downloads(vertex: FakeVertex, tmp_path: Path) -> None:
    async with registry.Registry() as r:
        assert await r.find() is None and await r.version("champion") is None
        first = await r.upload("gs://b/models/v1", "img", ["challenger"], {"version": "v1"}, "first")
        assert first["versionId"] == "1" and vertex.uploads[0]["model"]["containerSpec"]["imageUri"] == "img"
        assert "parentModel" not in vertex.uploads[0]
        await r.set_aliases(first["name"], "1", ["champion"], ["challenger"])
        second = await r.upload("gs://b/models/v2", "img", ["challenger"], {}, "second")
        assert vertex.uploads[1]["parentModel"] == "projects/p/locations/us-central1/models/42"
        assert (await r.version("champion"))["versionId"] == "1"  # type: ignore[index]
        assert (await r.version("challenger"))["versionId"] == second["versionId"]  # type: ignore[index]
    got = await registry.fetch("champion", tmp_path / "champ")
    assert got is not None and (tmp_path / "champ" / "CHAMPION").read_text() == "tiny\n"


async def test_a_download_never_writes_outside_its_directory(vertex: FakeVertex, tmp_path: Path) -> None:
    vertex.objects["models/v1/../../escape"] = b"x"
    async with registry.Registry() as r:
        with pytest.raises(ValueError, match="outside"):
            await r.download("gs://b/models/v1", tmp_path / "d")


async def test_the_backend_loads_the_registry_champion_at_startup(
    vertex: FakeVertex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_models(tmp_path / "committed")
    monkeypatch.setattr(detection, "MODEL_DIR", tmp_path / "committed")
    monkeypatch.setattr(detection, "CHALLENGER_DIR", None)
    monkeypatch.setattr(detection, "MODEL_CACHE", tmp_path / "cache")
    monkeypatch.setattr(detection, "MODEL_SOURCE", "registry")
    monkeypatch.setenv("SENTINEL_MODEL_DIR", "unset")
    vertex.versions.append(
        {"name": "m", "versionId": "7", "versionAliases": ["champion"], "artifactUri": "gs://b/models/v1"}
    )
    loaded = await detection.load_registry()
    assert loaded["source"] == "registry" and loaded["champion_version"] == "7" and loaded["challenger_version"] is None
    assert tmp_path / "cache" / "champion" == detection.MODEL_DIR
    import os

    assert os.environ["SENTINEL_MODEL_DIR"] == str(tmp_path / "cache" / "champion")
    detection.reset()


async def test_without_a_registry_the_committed_models_stay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_models(tmp_path / "committed")
    monkeypatch.setattr(detection, "MODEL_DIR", tmp_path / "committed")
    monkeypatch.setattr(detection, "MODEL_SOURCE", "registry")
    monkeypatch.setattr(detection, "MODEL_CACHE", tmp_path / "cache")

    async def broken(alias: str, dest: Path) -> None:
        raise httpx.ConnectError("no network")

    monkeypatch.setattr(registry, "fetch", broken)
    loaded = await detection.load_registry()
    assert tmp_path / "committed" == detection.MODEL_DIR and loaded["source"] == "local"
    detection.reset()


# --- shadow ----------------------------------------------------------------------------------------------------


async def test_the_challenger_is_scored_in_shadow_and_never_decides(
    champion: dict[str, list[dict]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shadow, "_buffer", {})
    challenger = write_models(tmp_path / "challenger", feature="memory_z", version="ch")  # alarms on memory only
    monkeypatch.setattr(detection, "CHALLENGER_DIR", challenger)
    minute = {"ts": T0, "service": "cart", "up": 1.0, "memory_percent": 90.0, "response_time_ms": 100.0}
    champion["rows"] = [minute]
    assert await detection.check("cart") is None  # the champion sees nothing: no signal, whatever the challenger says
    assert await detection.check("cart") is None  # a second poll in the same minute replaces the first
    [row] = shadow.pending()
    assert row["service"] == "cart" and row["challenger_version"] == "ch" and row["champion_version"] == "test"
    assert row["challenger_alarm"] is True and row["champion_alarm"] is False

    fake = FakeBigQuery()
    monkeypatch.setattr(telemetry, "PROJECT", "p")
    monkeypatch.setattr(bq, "configured", lambda: True)
    monkeypatch.setattr(bq, "POLL_S", 0)

    async def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))

    monkeypatch.setattr(telemetry, "_async_client", client)
    assert await shadow.flush() == 1 and shadow.pending() == []
    assert fake.tables["shadow"][0]["challenger_alarm"] is True


async def test_the_tool_does_not_record_shadow_verdicts(
    champion: dict[str, list[dict]], tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(shadow, "_buffer", {})
    monkeypatch.setattr(detection, "CHALLENGER_DIR", write_models(tmp_path / "challenger"))
    champion["rows"] = [{"ts": T0, "service": "cart", "up": 1.0, "response_time_ms": 100.0}]
    assert await detection.assess("cart") is not None and shadow.pending() == []


# --- drift ---------------------------------------------------------------------------------------------------


def test_drift_finds_the_feature_that_moved(tmp_path: Path) -> None:
    pytest.importorskip("evidently")
    from ml import drift
    from ml.runtime import detector as R

    det = R.load(write_models(tmp_path) / "tiny")
    ref = [
        {"ts": T0 + timedelta(minutes=i), "service": "cart", "response_time_ms": 100.0 + i % 7, "memory_percent": 20.0}
        for i in range(300)
    ]
    cur = [{**r, "response_time_ms": r["response_time_ms"] + 40.0} for r in ref[:200]]
    summary, _snapshot = drift.report(det, ref, cur)
    assert summary["drifted_columns"] >= 1 and summary["columns"]["latency_z"]["value"] < 0.05
    calm, _ = drift.report(det, ref, ref[:200])
    assert calm["columns"]["latency_z"]["value"] > 0.05
    with pytest.raises(ValueError, match="too few"):
        drift.report(det, ref[:10], cur)


def test_drift_compares_normal_minutes_not_the_faults_that_were_injected() -> None:
    from ml import dataset as D
    from ml import drift

    rows = [
        {"ts": T0 + timedelta(minutes=i), "service": "cart", "label": label, "run": None, "faulted": False}
        for i, label in enumerate(["normal"] * 3 + ["memory_leak", "other_fault", None, "normal"])
    ]
    rows.append({**rows[-1], "label": None, "faulted": True})  # an evaluation recording: unlabelled, not normal
    reference, current = drift.split_recent(D.Dataset(rows, []), hours=24)
    assert [r["label"] for r in current] == ["normal", "normal", "normal", None, "normal"]
    assert all(r["label"] == "normal" for r in reference)


async def test_promote_moves_champion_onto_a_fresh_candidate_that_holds_no_challenger_alias(vertex: FakeVertex) -> None:
    async with registry.Registry() as r:
        old = await r.upload("gs://b/models/v1", "img", ["champion"], {}, "old")
        new = await r.upload("gs://b/models/v2", "img", [], {}, "new")
    registered = {"name": new["name"], "version_id": new["versionId"], "aliases": []}
    out = await steps.promote(registered, {"action": "promote_candidate"})
    assert out["aliases"] == ["champion"]
    assert vertex.versions[0]["versionAliases"] == [] and old["versionId"] == "1"
    async with registry.Registry() as r:
        assert await r.version("challenger") is None  # a model with no challenger: None, not an error
