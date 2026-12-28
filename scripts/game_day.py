#!/usr/bin/env python3
"""Break Sentinel on purpose and write down what happens (P6-T5, docs/v2/tasks/P6-T5.md).

    uv run --group eval python -m scripts.game_day --context <kube context> --api http://localhost:18000 g2

Needs Sentinel running in the cluster (infra/env/live_subset.sh), port-forwards to its API and, for the shop's faults, your
own kube context. Each experiment prints a timeline, also written to data/game_day/<experiment>.jsonl, and undoes what it did.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from faults import catalog, runner

OUT = Path(__file__).resolve().parent.parent / "data" / "game_day"
NS = "sentinel"
OVER = ("resolved", "escalated", "dismissed", "grouped")


class Day:
    def __init__(self, name: str, context: str, api: str, project: str) -> None:
        self.context, self.project = context, project
        self.http = httpx.Client(base_url=api, timeout=10)
        self.began = time.monotonic()
        OUT.mkdir(parents=True, exist_ok=True)
        self.log = (OUT / f"{name}.jsonl").open("a")
        self.down_since: float | None = None

    def say(self, what: str, **more: Any) -> None:
        line = {"t": round(time.monotonic() - self.began, 1), "at": datetime.now(UTC).isoformat(timespec="seconds")}
        self.log.write(json.dumps({**line, "what": what, **more}) + "\n")
        self.log.flush()
        print(f"+{line['t']:6.0f}s  {what}" + (f"  {more}" if more else ""), flush=True)

    # --- the cluster ---

    def kubectl(self, *args: str, check: bool = True) -> str:
        cmd = ["kubectl", "--context", self.context, "-n", NS, *args]
        done = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603 - our own arguments
        if check and done.returncode:
            raise RuntimeError(f"{' '.join(args[:3])}: {done.stderr.strip()[:300]}")
        return done.stdout.strip()

    def gcloud(self, *args: str) -> None:
        cmd = ["gcloud", "--project", self.project, *args]
        subprocess.run(cmd, check=True, capture_output=True, text=True)  # noqa: S603 - our own arguments

    def pods(self) -> list[str]:
        out = self.kubectl("get", "pods", "-l", "app.kubernetes.io/component=backend", "-o", "name", check=False)
        return out.split()

    # --- Sentinel ---

    def get(self, path: str) -> dict[str, Any] | None:
        """None while the API does not answer; when it goes and comes back is noted."""
        try:
            body: dict[str, Any] = self.http.get(path).raise_for_status().json()
        except (httpx.HTTPError, ValueError):
            if self.down_since is None:
                self.down_since = time.monotonic()
                self.say("the API stopped answering")
            return None
        if self.down_since is not None:
            self.say("the API answers again", after_s=round(time.monotonic() - self.down_since, 1))
            self.down_since = None
        return body

    def incidents(self) -> list[dict[str, Any]]:
        return (self.get("/api/incidents?limit=50") or {}).get("incidents", [])

    def known(self) -> dict[str, str]:
        """The incidents there are now, to tell what an experiment brings."""
        return {i["id"]: i["status"] for i in self.incidents()}

    def follow(self, known: dict[str, str], seconds: float, until: Callable[[dict[str, str]], bool]) -> dict[str, str]:
        """Approve whatever is asked and note every change of the new incidents, until ``until`` says so. An older one
        counts once its status changes: a fault soon after a solved one reopens that incident."""
        seen: dict[str, str] = {}
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            for i in self.incidents():
                if i["status"] not in (seen.get(i["id"]), known.get(i["id"]) if i["id"] not in seen else None):
                    seen[i["id"]] = i["status"]
                    self.say(f"{i['title']}: {i['status']}", incident=i["id"], llm=(i["metadata"] or {}).get("llm"))
            for a in (self.get("/api/approvals") or {}).get("approvals", []):
                if a.get("incident_id") in seen and a.get("status") == "pending":
                    self.say(f"approving: {a['action']}")
                    with contextlib.suppress(httpx.HTTPError):
                        self.http.post(f"/api/approve/{a['id']}", json={"decided_by": "game_day"})
            if until(seen):
                break
            time.sleep(2)
        return seen

    @contextlib.contextmanager
    def fault(self, fault_id: str) -> Iterator[None]:
        fault, kube = catalog.get(fault_id), runner.Kubectl(self.context)
        self.say(f"fault in the shop: {fault_id}")
        runner.inject(fault, kube)
        try:
            yield
        finally:
            runner.recover(fault, kube)
            self.say(f"fault undone: {fault_id}")

    def report(self, seen: dict[str, str]) -> None:
        for iid in seen:
            trace = self.get(f"/api/agent-trace/{iid}") or {}
            steps = [x.get("tool_name") for x in reversed(trace.get("audit_log", [])) if x.get("tool_name")]
            first = next((d for d in trace.get("trace", []) if d["agent_name"] == "diagnostician"), None)
            thought = json.loads(first["reasoning"]) if first else {}
            self.say(
                "in the end",
                incident=iid,
                status=(trace.get("incident") or {}).get("status"),
                actions=steps,
                by_rules=thought.get("degraded"),
                cause=((thought.get("hypotheses") or [{}])[0]).get("category"),
            )


def _all_over(seen: dict[str, str]) -> bool:
    return bool(seen) and all(s in OVER for s in seen.values()) and "resolved" in seen.values()


def g1(day: Day, _: argparse.Namespace) -> None:
    """The model provider refuses every call."""
    member = f"serviceAccount:sentinel-agents@{day.project}.iam.gserviceaccount.com"
    role = ["--member", member, "--role", "roles/aiplatform.user", "--condition=None"]
    ask = "from backend import llm; print('ANSWERS' if llm.quick_prompt('Say ok') else '')"

    def answers() -> bool:
        return "ANSWERS" in day.kubectl("exec", day.pods()[0], "--", "python", "-c", ask, check=False)

    def wait(want: bool) -> None:
        for _ in range(40):
            if answers() is want:
                return
            time.sleep(15)
        raise RuntimeError(f"the model still {'refuses' if want else 'answers'} after 10 minutes")

    if not answers():
        raise RuntimeError("the model does not answer before the experiment")
    day.gcloud("projects", "remove-iam-policy-binding", day.project, *role)
    day.say("the right to call the model is taken away")
    try:
        wait(False)
        day.say("the model refuses")
        known = day.known()
        with day.fault("frontend-cpu"):
            seen = day.follow(known, 900, _all_over)
        day.report(seen)
    finally:
        day.gcloud("projects", "add-iam-policy-binding", day.project, *role)
        day.say("the right is given back")
    wait(True)
    day.say("the model answers again")


def g2(day: Day, _: argparse.Namespace) -> None:
    """The backend dies in the middle of a fix."""
    known = day.known()
    with day.fault("bad-deploy-checkout"):
        if "executing" not in day.follow(known, 900, lambda s: "executing" in s.values()).values():
            raise RuntimeError("no fix began: there is nothing to interrupt")
        pod = day.pods()[0]
        day.kubectl("delete", pod, "--grace-period=0", "--force")
        day.say("killed while the fix was running", pod=pod)
        seen = day.follow(known, 900, _all_over)
    day.report(seen)


def g3(day: Day, args: argparse.Namespace) -> None:
    """A release that starts, is ready and cannot see."""
    phase = "jsonpath={.status.phase} {.status.message}"
    before = day.pods()
    base = ["helm", "upgrade", "sentinel", args.chart, "--kube-context", day.context, "-n", NS, "--reuse-values"]
    bad = [*base, "--set", "rollout.release=bad", "--set", "gcp.project=sentinel-ai-v3"]
    subprocess.run(bad, check=True, capture_output=True)  # noqa: S603 - our own arguments
    day.say("the bad release goes out", old=before)
    known = day.known()
    last: list[str] = []

    def turned_down(_seen: dict[str, str]) -> bool:
        now = day.kubectl("get", "rollout", "sentinel-backend", "-o", phase, check=False)
        if [now] != last:
            last[:] = [now]
            day.say(f"rollout: {now}", pods=len(day.pods()))
        return now.startswith("Degraded")

    try:
        with day.fault("payment-down"):  # an incident in the middle of the trial
            seen = day.follow(known, 600, turned_down)
            seen |= day.follow(known, 600, _all_over)
        day.report(seen)
        day.say("still running", pods=day.pods(), same_pod=day.pods() == before)
    finally:
        good = [*base, "--set", "rollout.release=", "--set", f"gcp.project={day.project}"]
        subprocess.run(good, check=True, capture_output=True)  # noqa: S603 - our own arguments
        day.say("reverted")
    day.kubectl("wait", "rollout/sentinel-backend", "--for=jsonpath={.status.phase}=Healthy", "--timeout=5m")
    day.say("healthy again")


def g4(day: Day, args: argparse.Namespace) -> None:
    """Nobody is looking: does anybody notice? The alert's own time is read in Cloud Monitoring afterwards."""
    day.kubectl("scale", "rollout/sentinel-backend", "--replicas=0")
    day.say("scaled to zero")
    try:
        for _ in range(16):
            time.sleep(30)
            day.get("/api/slo")
    finally:
        day.kubectl("scale", "rollout/sentinel-backend", "--replicas=1")
        day.say("scaled to one")
    day.follow({}, 180, lambda _s: day.get("/api/slo") is not None)


EXPERIMENTS = {"g1": g1, "g2": g2, "g3": g3, "g4": g4}


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.game_day", description=__doc__.split("\n")[0])
    parser.add_argument("experiment", choices=EXPERIMENTS)
    parser.add_argument("--context", required=True)
    parser.add_argument("--api", default="http://localhost:18000")
    parser.add_argument("--project", default=os.getenv("GCP_PROJECT", "sentinel-ai-v2"))
    parser.add_argument("--chart", default="deploy/helm/sentinel")
    args = parser.parse_args()
    day = Day(args.experiment, args.context, args.api, args.project)
    day.say(f"{args.experiment}: {EXPERIMENTS[args.experiment].__doc__}")
    # A forward drops when the pod it leads to goes: keep one up for the whole experiment
    port = args.api.rsplit(":", 1)[-1]
    stop = threading.Event()

    def forward() -> None:
        while not stop.is_set():
            cmd = [
                "kubectl",
                "--context",
                args.context,
                "-n",
                NS,
                "port-forward",
                "svc/sentinel-backend",
                f"{port}:8000",
            ]
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
            while p.poll() is None and not stop.is_set():
                time.sleep(0.5)
            p.terminate()
            time.sleep(1)

    thread = threading.Thread(target=forward, daemon=True)
    thread.start()
    time.sleep(4)
    try:
        EXPERIMENTS[args.experiment](day, args)
    except Exception as exc:
        day.say(f"the experiment broke off: {exc}")
        return 1
    finally:
        stop.set()
        thread.join(5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
