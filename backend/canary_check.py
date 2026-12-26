"""Is the new release fit to take over? Runs as a Kubernetes Job in the middle of a rollout (P6-T4).

    python -m backend.canary_check --url http://sentinel-canary:8000 --version <release>

Asks the new instance itself, by the same definitions as Sentinel's SLOs (backend/slo.py), because Cloud Monitoring would
be minutes late and a console nobody is using sends no requests:

- **It is the new one.** The version it reports is the one being released.
- **Its API answers** (S8): reads what the console reads, for a minute. The errors it has counted since it began, of real
  users included, must stay within the objective, and the slowest answers below a limit.
- **Its Watcher sees.** It is on standby (agents/leases.py) but polls: a poll must have read telemetry, and most must.
  A release that starts well and is blind, a wrong project say, is what a readiness probe does not find.

Exit code 0: go on. 1: the rollout is aborted and the old release stays.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

PATHS = ("/health/ready", "/api/incidents", "/api/approvals", "/api/watcher/status", "/api/llm/spend")
ERROR_SHARE = 0.005  # S8: 99.5% of requests answered
P95_S = 2.0
POLLS_SEEN = 0.8  # of its polls, how many must have read telemetry


def judge(own: dict[str, Any], version: str, seconds: Sequence[float], failed: int) -> list[str]:
    """What speaks against the release; empty when nothing does."""
    out = []
    if own.get("version") != version:
        return [f"asked for release {version} and {own.get('version')} answered"]
    if failed:
        out.append(f"{failed} of {len(seconds) + failed} requests of this check failed")
    http = own["counts"]["sentinel_http_requests"]
    total = http["good"] + http["bad"]
    if total and http["bad"] / total > ERROR_SHARE:
        out.append(f"{http['bad']} of {total} requests since it began ended in a server error")
    if seconds and sorted(seconds)[int(0.95 * (len(seconds) - 1))] > P95_S:
        out.append(f"slow: p95 {sorted(seconds)[int(0.95 * (len(seconds) - 1))]:.1f} s, limit {P95_S:.0f} s")
    polls = own["counts"]["sentinel_polls"]
    looked = polls["good"] + polls["bad"]
    if not looked:
        out.append("its Watcher has not polled once")
    elif polls["good"] / looked < POLLS_SEEN:
        out.append(f"its Watcher is blind: only {polls['good']} of {looked} polls could read telemetry")
    return out


def run(client: httpx.Client, version: str, seconds: float, sleep: Callable[[float], None] = time.sleep) -> list[str]:
    took: list[float] = []
    failed = 0
    rounds = max(1, int(seconds / 2))
    for _ in range(rounds):
        for path in PATHS:
            began = time.monotonic()
            try:
                client.get(path).raise_for_status()
            except httpx.HTTPError as exc:
                failed += 1
                print(f"{path}: {type(exc).__name__}", file=sys.stderr)
            else:
                took.append(time.monotonic() - began)
        sleep(2)
    try:
        own = client.get("/api/slo").raise_for_status().json()
    except httpx.HTTPError as exc:
        return [f"it does not say how it is doing: {type(exc).__name__}"]
    return judge(own, version, took, failed)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.canary_check", description=__doc__.split("\n")[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--seconds", type=float, default=60)
    args = parser.parse_args(argv)
    with httpx.Client(base_url=args.url, timeout=10) as client:
        against = run(client, args.version, args.seconds)
    for reason in against:
        print(f"against {args.version}: {reason}")
    if not against:
        print(f"{args.version} is fit to take over")
    return 1 if against else 0


if __name__ == "__main__":
    raise SystemExit(main())
