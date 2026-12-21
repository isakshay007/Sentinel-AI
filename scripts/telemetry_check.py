"""Check that the demo's telemetry reaches Google Cloud and that the SLOs burn under a fault (P2-T4).

    uv run python -m scripts.telemetry_check --project <id> signals
    uv run python -m scripts.telemetry_check --project <id> watch --context <kube-context> --fault <id>

`signals` shows what arrived in the last 10 minutes: span-metric label sets in Managed Prometheus (to check
against the SLO filters in infra/env/observability.tf), cluster metrics, traces, logs, billed samples per
hour, and each SLO's burn rates. `watch` injects a fault, prints burn rates every minute until the fault's
SLO pages or the time runs out, recovers, and writes docs/v2/reports/telemetry-<date>-<time>.md.
Uses the active gcloud login (CLOUDSDK_CORE_ACCOUNT); reads only, apart from the fault.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from faults import catalog
from faults.runner import Kubectl, inject, recover

REPORTS = Path(__file__).resolve().parent.parent / "docs" / "v2" / "reports"
GCLOUD = shutil.which("gcloud") or "gcloud"
SERVICE = "otel-demo"
PAGE_RATE = 14.4  # page when both the 1 h and 5 min burn rates exceed this (docs/v2/slo.md)
SLO_WINDOWS = ("3600s", "300s")

Fetch = Callable[[str, str, dict[str, Any] | None], dict[str, Any]]


def gcloud_fetch() -> Fetch:
    token = subprocess.run(  # noqa: S603 - fixed argv
        [GCLOUD, "auth", "print-access-token"], capture_output=True, text=True, check=True
    ).stdout.strip()

    def fetch(method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 - Google API URLs only
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
            out: dict[str, Any] = json.loads(r.read() or b"{}")
            return out

    return fetch


# --- pure helpers (unit-tested) ------------------------------------------------------------------------


def promql_url(project: str, query: str) -> str:
    base = f"https://monitoring.googleapis.com/v1/projects/{project}/location/global/prometheus/api/v1/query"
    return f"{base}?{urllib.parse.urlencode({'query': query})}"


def prom_rows(resp: dict[str, Any]) -> list[tuple[dict[str, str], float]]:
    """(labels, value) per series of an instant PromQL vector result."""
    return [(r["metric"], float(r["value"][1])) for r in resp.get("data", {}).get("result", [])]


def latest_value(resp: dict[str, Any]) -> float | None:
    """Newest point of the first series in a timeSeries.list response (points come newest first)."""
    for series in resp.get("timeSeries", []):
        for point in series.get("points", []):
            value = point["value"]
            return float(value.get("doubleValue", value.get("int64Value", 0)))
    return None


def burn_filter(slo_name: str, window: str) -> str:
    return f'select_slo_burn_rate("{slo_name}", "{window}")'


def pages(rates: dict[str, float | None]) -> bool:
    values = [rates.get(w) for w in SLO_WINDOWS]
    return all(v is not None and v > PAGE_RATE for v in values)


@dataclass
class Watch:
    fault: str
    slos: list[str]
    rows: list[str] = field(default_factory=list)
    peak: dict[str, float] = field(default_factory=dict)
    paged_at: dict[str, int] = field(default_factory=dict)

    def record(self, minute: int, rates: dict[str, dict[str, float | None]]) -> str:
        cells = []
        for slo in self.slos:
            long_rate = rates[slo].get("3600s")
            if long_rate is not None:
                self.peak[slo] = max(self.peak.get(slo, 0.0), long_rate)
            if pages(rates[slo]) and slo not in self.paged_at:
                self.paged_at[slo] = minute
            cells.append(_fmt(rates[slo]))
        row = f"| {minute} | " + " | ".join(cells) + " |"
        self.rows.append(row)
        return row

    def markdown(self, stamp: dt.datetime, project: str) -> str:
        head = "| Minute | " + " | ".join(self.slos) + " |\n|" + " --- |" * (len(self.slos) + 1)
        paged = ", ".join(f"{s} at minute {m}" for s, m in self.paged_at.items()) or "none"
        peaks = ", ".join(f"{s} {v:.1f}" for s, v in self.peak.items())
        return (
            f"# Telemetry check — fault `{self.fault}`, {stamp:%Y-%m-%d %H:%M} UTC\n\n"
            f"Project `{project}`. Burn rates of each SLO (1 h / 5 min windows), read from Cloud Monitoring "
            f"every minute after injecting the fault. Page threshold: both above {PAGE_RATE}.\n\n"
            f"Paged: {paged}. Peak 1 h burn rate: {peaks}.\n\n" + head + "\n" + "\n".join(self.rows) + "\n"
        )


def _fmt(rates: dict[str, float | None]) -> str:
    return " / ".join("n/a" if rates.get(w) is None else f"{rates[w]:.1f}" for w in SLO_WINDOWS)


# --- Google Cloud reads -----------------------------------------------------------------------------


def promql(fetch: Fetch, project: str, query: str) -> list[tuple[dict[str, str], float]]:
    return prom_rows(fetch("GET", promql_url(project, query), None))


def slo_names(fetch: Fetch, project: str) -> list[str]:
    url = f"https://monitoring.googleapis.com/v3/projects/{project}/services/{SERVICE}/serviceLevelObjectives"
    return sorted(s["name"] for s in fetch("GET", url, None).get("serviceLevelObjectives", []))


def burn_rates(fetch: Fetch, project: str, slo: str) -> dict[str, float | None]:
    now = dt.datetime.now(dt.UTC)
    out: dict[str, float | None] = {}
    for window in SLO_WINDOWS:
        params = {
            "filter": burn_filter(slo, window),
            "interval.startTime": (now - dt.timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
            "interval.endTime": now.isoformat().replace("+00:00", "Z"),
        }
        url = f"https://monitoring.googleapis.com/v3/projects/{project}/timeSeries?{urllib.parse.urlencode(params)}"
        out[window] = latest_value(fetch("GET", url, None))
    return out


def signals(fetch: Fetch, project: str) -> None:
    print("Span metrics in Managed Prometheus (server spans and SLO operations, last 10 min):")
    query = (
        "sum by (job, span_name, span_kind) (increase(traces_span_metrics_calls_total"
        '{span_kind="SPAN_KIND_SERVER"}[10m]))'
    )
    for labels, value in sorted(promql(fetch, project, query), key=lambda r: (r[0].get("job", ""), -r[1]))[:40]:
        print(f"  {value:8.0f}  job={labels.get('job')}  span={labels.get('span_name')}")
    # Managed Prometheus does not accept a regex on __name__, so sample two cluster metrics.
    for metric in ("k8s_pod_phase", "k8s_container_restarts"):
        found = promql(fetch, project, f"count({metric})")
        print(f"Cluster metric {metric}: {int(found[0][1]) if found else 0} series")
    samples = promql(
        fetch, project, "sum(rate(monitoring_googleapis_com:collection_attribution_write_sample_count[10m])) * 3600"
    )
    print(f"Billed samples per hour (Managed Prometheus): {samples[0][1]:.0f}" if samples else "Billed samples: n/a")

    start = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    traces = fetch(
        "GET",
        f"https://cloudtrace.googleapis.com/v1/projects/{project}/traces?"
        + urllib.parse.urlencode({"pageSize": 100, "startTime": start}),
        None,
    )
    print(f"Traces in Cloud Trace (last 10 min, first page): {len(traces.get('traces', []))}")
    logs = fetch(
        "POST",
        "https://logging.googleapis.com/v2/entries:list",
        {
            "resourceNames": [f"projects/{project}"],
            "filter": f'logName="projects/{project}/logs/otel-demo" timestamp>="{start}"',
            "pageSize": 50,
        },
    )
    entries = logs.get("entries", [])
    print(f"Demo log entries in Cloud Logging (last 10 min, first page): {len(entries)}")
    if entries:
        print(f"  e.g. {json.dumps(entries[0].get('jsonPayload') or entries[0].get('textPayload'))[:160]}")

    print("SLO burn rates (1 h / 5 min):")
    for slo in slo_names(fetch, project):
        print(f"  {slo.rsplit('/', 1)[1]}: {_fmt(burn_rates(fetch, project, slo))}")


def watch(fetch: Fetch, project: str, context: str, fault_id: str, minutes: int) -> Path:
    fault = catalog.get(fault_id)
    names = slo_names(fetch, project)
    short = {n: n.rsplit("/", 1)[1] for n in names}
    w = Watch(fault_id, list(short.values()))
    kubectl = Kubectl(context)
    inject(fault, kubectl)
    try:
        for minute in range(1, minutes + 1):
            time.sleep(60)
            print(w.record(minute, {short[n]: burn_rates(fetch, project, n) for n in names}), flush=True)
            if w.paged_at:
                break
    finally:
        recover(fault, kubectl)
    stamp = dt.datetime.now(dt.UTC)
    path = REPORTS / f"telemetry-{stamp:%Y-%m-%d-%H%M}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(w.markdown(stamp, project))
    return path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("signals")
    w = sub.add_parser("watch")
    w.add_argument("--context", required=True)
    w.add_argument("--fault", required=True)
    w.add_argument("--minutes", type=int, default=12)
    args = parser.parse_args()
    fetch = gcloud_fetch()
    if args.command == "signals":
        signals(fetch, args.project)
    else:
        print(f"report: {watch(fetch, args.project, args.context, args.fault, args.minutes)}")


if __name__ == "__main__":
    main()
