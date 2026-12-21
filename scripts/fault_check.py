"""Run faults against a live cluster and record what each does to the shop's traffic (P2-T3).

For each fault: inject, let it settle, measure the load generator's traffic, recover, let it settle, measure
again. Writes a Markdown table to docs/v2/reports/faults-<date>-<time>.md after every fault.

    uv run python -m scripts.fault_check --context <kube-context> [--only id,id] [--fault-window 90]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from faults import catalog
from faults.runner import Kubectl, inject, recover

REPORTS = Path(__file__).resolve().parent.parent / "docs" / "v2" / "reports"
PORT = 18089
IGNORED = {"Aggregated", "/prompt"}  # /prompt goes to the disabled LLM agent
KUBECTL = shutil.which("kubectl") or "kubectl"


@dataclass
class Window:
    requests: int
    failure_rate: float
    p95_ms: float
    checkout: str  # failed/total
    cart: str  # failed/total


class LoadGenerator:
    def __init__(self, context: str) -> None:
        self.context = context
        self.proc: subprocess.Popen[bytes] | None = None

    def _forward(self) -> None:
        if self.proc and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen(  # noqa: S603 - fixed kubectl argv
            [
                KUBECTL,
                "--context",
                self.context,
                "-n",
                "otel-demo",
                "port-forward",
                "svc/load-generator",
                f"{PORT}:8089",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(3)

    def _call(self, path: str, method: str = "GET") -> dict:
        for attempt in range(3):
            self._forward()
            try:
                req = urllib.request.Request(f"http://localhost:{PORT}{path}", method=method)
                with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 - localhost
                    body = r.read()
                    return json.loads(body) if body.strip().startswith(b"{") else {}
            except OSError:
                if self.proc:
                    self.proc.kill()
                    self.proc = None
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"load generator unreachable at {path}")

    def measure(self, seconds: int) -> Window:
        self._call("/stats/reset", "POST")
        time.sleep(seconds)
        stats = self._call("/stats/requests")["stats"]
        rows = [s for s in stats if s["name"] not in IGNORED]
        total = sum(s["num_requests"] for s in rows)
        failed = sum(s["num_failures"] for s in rows)
        agg = next(s for s in stats if s["name"] == "Aggregated")
        p95 = agg.get("response_time_percentile_0.95") or agg.get("ninetieth_response_time") or 0.0

        def group(word: str) -> str:
            g = [s for s in rows if word in s["name"]]
            return f"{sum(s['num_failures'] for s in g)}/{sum(s['num_requests'] for s in g)}"

        return Window(total, failed / max(total, 1), float(p95), group("checkout"), group("/api/cart"))

    def close(self) -> None:
        if self.proc:
            self.proc.kill()


def restarts(kubectl: Kubectl, component: str) -> int:
    out = kubectl("get", "pods", "-l", f"app.kubernetes.io/component={component}", "-o", "json")
    return sum(
        c.get("restartCount", 0) for p in json.loads(out)["items"] for c in p["status"].get("containerStatuses", [])
    )


def fmt(w: Window) -> str:
    return f"{w.requests} req, {w.failure_rate:.1%} failed, p95 {w.p95_ms:.0f} ms, checkout {w.checkout}, cart {w.cart}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--context", required=True)
    parser.add_argument("--only", default="")
    parser.add_argument("--fault-window", type=int, default=90)
    parser.add_argument("--settle", type=int, default=30)
    args = parser.parse_args()

    faults = [catalog.get(i) for i in args.only.split(",")] if args.only else list(catalog.FAULTS)
    kubectl = Kubectl(args.context)
    lg = LoadGenerator(args.context)
    stamp = dt.datetime.now(dt.UTC)
    # One file per run, rewritten after every fault, so an interrupted run keeps what it measured.
    path = REPORTS / f"faults-{stamp:%Y-%m-%d-%H%M}.md"
    rows: list[str] = []
    try:
        baseline = lg.measure(60)
        print(f"baseline: {fmt(baseline)}", flush=True)
        for f in faults:
            before = restarts(kubectl, f.target)
            inject(f, kubectl)
            try:
                time.sleep(args.settle)
                during = lg.measure(args.fault_window)
                restarted = restarts(kubectl, f.target) - before
            finally:
                recover(f, kubectl)
            time.sleep(args.settle + 15)
            after = lg.measure(60)
            print(f"{f.id}: during {fmt(during)} | restarts {restarted} | after {fmt(after)}", flush=True)
            rows.append(
                f"| `{f.id}` | {f.mechanism} | {', '.join(f.slos)} | {during.failure_rate:.1%} | {during.p95_ms:.0f} | "
                f"{during.checkout} | {during.cart} | {restarted} | {after.failure_rate:.1%} | {after.p95_ms:.0f} |"
            )
            write_report(path, stamp, args, baseline, rows, len(faults))
    finally:
        lg.close()
    print(f"report: {path}")


def write_report(
    path: Path, stamp: dt.datetime, args: argparse.Namespace, baseline: Window, rows: list[str], planned: int
) -> None:
    status = "" if len(rows) == planned else f" (partial: {len(rows)} of {planned} faults)"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# Fault check — {stamp:%Y-%m-%d %H:%M} UTC{status}\n\n"
        f"Context `{args.context}`. Load generator traffic (5 users) measured for {args.fault_window} s after a "
        f"{args.settle} s settle, and for 60 s after recovery. `/prompt` (disabled LLM agent) excluded.\n\n"
        f"Baseline: {fmt(baseline)}.\n\n"
        "| Fault | Mechanism | SLOs | Failed (during) | p95 ms (during) | Checkout failed | Cart failed | "
        "Target restarts | Failed (after) | p95 ms (after) |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n" + "\n".join(rows) + "\n"
    )


if __name__ == "__main__":
    main()
