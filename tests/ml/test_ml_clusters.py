"""P4-T5: k-means over TF-IDF of the demo's log templates, and the read-only API the console uses."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

TEMPLATES = [
    ("t1", "Charge request received amount <*> currency <*>"),
    ("t2", "Charge request failed card declined <*>"),
    ("t3", "Charge request succeeded transaction <*>"),
    ("t4", "GET /api/cart <*> status <*> in <*> ms"),
    ("t5", "GET /api/products <*> status <*> in <*> ms"),
    ("t6", "GET /api/recommendations <*> status <*> in <*> ms"),
    ("t7", "connection refused to valkey cart <*>"),
    ("t8", "connection reset by peer valkey <*>"),
    ("t9", "connection timeout to valkey cart after <*> ms"),
    ("t10", "<*> <*>"),  # only masked parameters: nothing to cluster on
]


def data() -> tuple[list[dict], list[dict]]:
    templates = [{"template_id": tid, "template": text, "source": "demo", "lines": 0} for tid, text in TEMPLATES]
    templates.append({"template_id": "h1", "template": "Receiving block <*> src <*> dest <*>", "source": "hdfs"})
    minutes = []
    for i in range(30):
        for tid, service, n in (("t1", "payment", 5), ("t2", "payment", 1), ("t4", "frontend", 9), ("t7", "cart", 2)):
            minutes.append(
                {"service": service, "ts": T0 + timedelta(minutes=i), "severity": "INFO", "template_id": tid, "n": n}
            )
    return templates, minutes


def test_templates_cluster_by_what_they_say(tmp_path: Path) -> None:
    pytest.importorskip("sklearn")
    from ml.train import clusters

    templates, minutes = data()
    result = clusters.train(templates, minutes, tmp_path, "test")
    assert result["templates"] == 9  # the HDFS template and the all-parameter one are left out
    summary = json.loads((tmp_path / "log_clusters" / "clusters.json").read_text())
    groups = [{e["template_id"] for e in c["examples"]} for c in summary]
    assert {"t1", "t2", "t3"} in groups and {"t4", "t5", "t6"} in groups and {"t7", "t8", "t9"} in groups
    biggest = summary[0]
    assert biggest["lines"] == 270 and biggest["by_service"] == {"frontend": 270} and "get" in biggest["top_terms"]
    assert len(biggest["recent"]) == 30
    meta = json.loads((tmp_path / "log_clusters" / "meta.json").read_text())
    assert meta["k"] == result["k"] and "charge" in meta["vocabulary"]


def app_with(model_dir: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from backend import detection
    from backend.ml_api import router

    monkeypatch.setattr(detection, "MODEL_DIR", model_dir)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_the_api_serves_clusters_and_model_summaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("sklearn")
    from ml.train import clusters

    clusters.train(*data(), tmp_path, "test")
    (tmp_path / "iforest").mkdir()
    (tmp_path / "iforest" / "meta.json").write_text(
        json.dumps({"name": "iforest", "kind": "iforest", "threshold": 0.6, "evaluation": {"detection_rate": 0.9}})
    )
    (tmp_path / "CHAMPION").write_text("iforest\n")
    client = app_with(tmp_path, monkeypatch)

    body = client.get("/api/ml/log-clusters").json()
    assert body["available"] and len(body["clusters"]) == body["meta"]["k"] and "vocabulary" not in body["meta"]
    models = client.get("/api/ml/models").json()
    assert models["champion"] == "iforest"
    by_dir = {m["directory"]: m for m in models["models"]}
    assert by_dir["iforest"]["champion"] and by_dir["iforest"]["evaluation"] == {"detection_rate": 0.9}
    assert by_dir["log_clusters"]["evaluation"]["silhouette"]


def test_the_api_without_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = app_with(tmp_path / "none", monkeypatch)
    assert client.get("/api/ml/log-clusters").json() == {"available": False, "clusters": []}
    body = client.get("/api/ml/models").json()
    assert body["champion"] is None and body["models"] == [] and body["loaded"]["champion_version"] is None
