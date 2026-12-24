"""Cluster the demo's Drain3 log templates (P4-T5): TF-IDF over the template words, k-means with k chosen by
silhouette. The console's Log clusters page reads the summary this writes; the backend never runs k-means.

Input is the Spark job's output (P4-T2): ``log_templates`` (template_id, template, source, lines) and
``log_minutes`` (service, ts, severity, template_id, n), from BigQuery or from rows given directly.

    python -m ml.train.clusters [--out ml/models]          # reads sentinel_ml.log_templates / log_minutes
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from ml.runtime.detector import save_arrays

MODELS = Path(__file__).resolve().parent.parent / "models"
SEED = 0
K_RANGE = (3, 12)
WORD_PATTERN = r"(?u)\b[a-zA-Z][a-zA-Z_]{1,}\b"  # words only: masked parameters (<*>, numbers, ids) carry no meaning
TOP_TERMS = 6
TOP_TEMPLATES = 5
RECENT_MINUTES = 180


def words(template: str) -> list[str]:
    return re.findall(WORD_PATTERN, template.lower())


def fit(texts: Sequence[str], k_range: tuple[int, int] = K_RANGE) -> tuple[Any, Any, int, dict[int, float]]:
    """TF-IDF vectorizer, k-means and the k it chose, with each k's silhouette."""
    from sklearn.cluster import KMeans
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics import silhouette_score

    vec = TfidfVectorizer(token_pattern=WORD_PATTERN, lowercase=True, sublinear_tf=True)
    x = vec.fit_transform(texts)
    low, high = k_range
    high = min(high, x.shape[0] - 1)
    scores: dict[int, float] = {}
    best: tuple[float, int, Any] | None = None
    for k in range(low, high + 1):
        km = KMeans(n_clusters=k, n_init=10, random_state=SEED).fit(x)
        if len(set(km.labels_)) < 2:
            continue
        scores[k] = round(float(silhouette_score(x, km.labels_, random_state=SEED)), 4)
        if best is None or scores[k] > best[0]:
            best = (scores[k], k, km)
    if best is None:
        raise SystemExit(f"{x.shape[0]} templates are too few to cluster")
    return vec, best[2], best[1], scores


def summarize(
    templates: Sequence[dict[str, Any]], minutes: Sequence[dict[str, Any]], labels: Sequence[int], vec: Any, km: Any
) -> list[dict[str, Any]]:
    """Per cluster: top words, the templates with most lines, lines by service and severity, recent minutes."""
    terms = np.array(vec.get_feature_names_out())
    cluster_of = {t["template_id"]: int(c) for t, c in zip(templates, labels, strict=True)}
    lines_of: Counter[str] = Counter()
    by_service: dict[int, Counter[str]] = defaultdict(Counter)
    by_severity: dict[int, Counter[str]] = defaultdict(Counter)
    series: dict[int, Counter[str]] = defaultdict(Counter)
    last = max((_ts(m["ts"]) for m in minutes), default=datetime.now(UTC))
    since = last - timedelta(minutes=RECENT_MINUTES)
    for m in minutes:
        c = cluster_of.get(m["template_id"])
        if c is None:
            continue
        n = int(m["n"])
        lines_of[m["template_id"]] += n
        by_service[c][str(m["service"])] += n
        by_severity[c][str(m.get("severity") or "DEFAULT")] += n
        ts = _ts(m["ts"])
        if ts > since:
            series[c][ts.replace(second=0, microsecond=0).isoformat()] += n
    out = []
    for c in range(km.n_clusters):
        members = [t for t in templates if cluster_of[t["template_id"]] == c]
        members.sort(key=lambda t: -lines_of[t["template_id"]])
        top = np.argsort(-km.cluster_centers_[c])[:TOP_TERMS]
        out.append(
            {
                "id": c,
                "top_terms": [str(terms[i]) for i in top if km.cluster_centers_[c][i] > 0],
                "templates": len(members),
                "lines": sum(lines_of[t["template_id"]] for t in members),
                "examples": [
                    {"template_id": t["template_id"], "template": t["template"], "lines": lines_of[t["template_id"]]}
                    for t in members[:TOP_TEMPLATES]
                ],
                "by_service": dict(by_service[c].most_common()),
                "by_severity": dict(by_severity[c].most_common()),
                "recent": sorted(series[c].items()),
            }
        )
    out.sort(key=lambda s: -_lines(s))
    return out


def _lines(cluster: dict[str, Any]) -> int:
    return int(cluster["lines"])


def _ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def train(
    templates: Sequence[dict[str, Any]], minutes: Sequence[dict[str, Any]], out: Path, version: str
) -> dict[str, Any]:
    demo = [t for t in templates if t.get("source", "demo") == "demo" and words(t["template"])]
    vec, km, k, scores = fit([t["template"] for t in demo])
    clusters = summarize(demo, minutes, km.labels_, vec, km)
    meta = {
        "name": "log_clusters",
        "kind": "log_clusters",
        "version": version,
        "trained_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "templates": len(demo),
        "lines": int(sum(int(m["n"]) for m in minutes)),
        "k": k,
        "silhouette": scores,
        "token_pattern": WORD_PATTERN,
        "vocabulary": [str(t) for t in vec.get_feature_names_out()],
    }
    directory = out / "log_clusters"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(json.dumps(meta, indent=1, sort_keys=True) + "\n")
    (directory / "clusters.json").write_text(json.dumps(clusters, indent=1) + "\n")
    save_arrays(directory / "model.npz", {"centroids": km.cluster_centers_, "idf": vec.idf_})
    return {"k": k, "templates": len(demo), "silhouette": scores[k], "sizes": [c["templates"] for c in clusters]}


async def download() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from ml import bq

    async with bq.BigQuery() as client:
        templates = await client.query(f"SELECT * FROM {bq.table_ref('log_templates')} WHERE source = 'demo'")  # noqa: S608
        minutes = await client.query(f"SELECT * FROM {bq.table_ref('log_minutes')}")  # noqa: S608
    return templates, minutes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.train.clusters", description=__doc__.split("\n")[0])
    parser.add_argument("--out", type=Path, default=MODELS)
    parser.add_argument("--version", default=datetime.now(UTC).strftime("%Y%m%d-%H%M"))
    args = parser.parse_args(argv)
    templates, minutes = asyncio.run(download())
    print(json.dumps(train(templates, minutes, args.out, args.version), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
