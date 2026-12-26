"""Record evaluation scenarios once on the cluster, with Sentinel off, so they can be replayed (ADR-0010).

    uv run python -m evaluation.recorder --context <kube context> --hours 9 [--only id,id] [--out gs://bucket/dir/]

For each scenario not recorded yet: wait until the shop is quiet, inject the fault for FAULT_S, recover, keep
watching for RECOVERY_S. A recording holds what the agents' tools would have answered at each moment:

- ``kube``: the Kubernetes tools' own answers for every service, once a minute, kept when they change;
- ``rows``: the Watcher's metric rows, re-read every 30 s and stored with the time each value became visible, so a
  replay sees Google Cloud's real delay (and its later corrections);
- ``windows``: latency, errors and restarts over the other window lengths the tools accept, read once at the end;
- ``logs``: the containers' Cloud Logging entries; ``graph``: the traces' service graph.

A run touched by something nobody injected (a preempted node, a restarted collector, a gap in the samples, an
experiment Chaos Mesh never applied) is not saved and is tried again later. Killed at any moment, it recovers the
fault; started again, it clears what is left and goes on with the scenarios that are missing.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import os
import signal
import tempfile
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, Protocol

from backend import telemetry
from evaluation.scenarios import BY_ID, SCENARIOS, Scenario, recording_order
from faults import journal, runner
from faults.catalog import Fault

logger = logging.getLogger(__name__)

VERSION = 1
PRE_S = 60  # sampled before the fault, on top of HISTORY of metrics and logs
FAULT_S = 420  # the live eval's detection limit
RECOVERY_S = 240  # the Verifier looks 2 minutes after a fix; the rest is the way back
ROWS_EVERY_S = 30  # the Watcher's poll in production
KUBE_EVERY_S = 60
HISTORY = timedelta(minutes=30)  # what the Diagnostician reads back
REREAD = timedelta(minutes=12)  # late samples correct the last minutes
MAX_GAP_S = 180
QUIET_S = 600  # longest wait for a quiet shop; half way, what is still unwell is restarted
WINDOWS = (1, 2, 3, 10, 15)  # minutes; 5 is in ``rows``
WINDOW_STEP_S = 15  # a value a minute made a replay read a window up to a minute older than a live query would
MAX_LOG_LINES = 20_000  # per service: payment writes 350 a minute, and 2000 lost the start of its own faults
REFILL_PAUSE = 2.0  # half the quota, so a refill cannot starve a recorder that is running
ATTEMPTS = 2
GIVE_UP_AFTER = 3  # invalid runs in a row: something is wrong with the cluster, not with a scenario
INFRA = ("flagd-", "otel-collector-", "load-generator-", "astronomy-db-")  # pods a scenario must not lose
LOCAL = Path(__file__).resolve().parent.parent / "data" / "recordings"
KUBE_CALLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("get_workload_status", {}),
    ("get_rollout_history", {}),
    ("get_events", {"minutes": 30}),
    ("get_pod_logs", {"tail_lines": 100, "previous": False}),
    ("get_pod_logs", {"tail_lines": 100, "previous": True}),
)
VALUES = ("up", "cpu_percent", "memory_percent", "response_time_ms", "error_rate", "restarts")
WINDOWED = ("response_time_ms", "error_rate", "restarts")

Row = dict[str, Any]


class Invalid(RuntimeError):
    """The run says nothing about the scenario; record it again."""


# --- where the answers come from -------------------------------------------------------------------------


class Source(Protocol):
    """The live system, as the agents' tools read it."""

    async def kube(self, tool: str, service: str, args: dict[str, Any]) -> dict[str, Any]: ...

    async def rows(self, start: datetime, end: datetime) -> list[Row]: ...

    async def windows(self, start: datetime, end: datetime, minutes: int) -> list[Row]: ...

    async def logs(self, service: str, start: datetime, end: datetime) -> tuple[list[Row], bool]: ...

    async def graph(self) -> dict[str, Any]: ...


class Live:
    """Google Cloud and the Kubernetes API, through the same code the MCP tools run."""

    def __init__(self, log_pause: float = 0.0) -> None:
        self.log_pause = log_pause  # seconds before each page of logs: a project may read 60 a minute, all told

    async def kube(self, tool: str, service: str, args: dict[str, Any]) -> dict[str, Any]:
        from mcp_servers import k8s_server

        out: dict[str, Any] = json.loads(await asyncio.to_thread(getattr(k8s_server, tool), service, **args))
        return out

    async def rows(self, start: datetime, end: datetime) -> list[Row]:
        from ml.export import metric_rows

        return await metric_rows(start, end)

    async def windows(self, start: datetime, end: datetime, minutes: int) -> list[Row]:
        found: dict[tuple[str, str], Row] = {}
        for metric, (query, label) in telemetry.batch_queries().items():
            if metric not in WINDOWED:
                continue
            wide = query.replace("[5m]", f"[{minutes}m]")
            series = await telemetry.prom_range_vector(wide, label, start.timestamp(), end.timestamp(), WINDOW_STEP_S)
            for service, points in series.items():
                if service in telemetry.SERVICES:
                    for ts, value in points:
                        t = datetime.fromtimestamp(ts, UTC).isoformat()
                        found.setdefault((t, service), {"ts": t, "service": service})[metric] = value
        return [found[k] for k in sorted(found)]

    async def logs(self, service: str, start: datetime, end: datetime) -> tuple[list[Row], bool]:
        """Newest first, at most MAX_LOG_LINES; whether older ones were left out."""
        out: list[Row] = []
        body: dict[str, Any] = {
            "resourceNames": [f"projects/{telemetry._project()}"],
            "filter": " AND ".join(
                [
                    'resource.type="k8s_container"',
                    f'resource.labels.namespace_name="{telemetry.NAMESPACE}"',
                    f'resource.labels.container_name="{telemetry.check_service(service)}"',
                    f'timestamp>="{start.isoformat()}"',
                    f'timestamp<="{end.isoformat()}"',
                ]
            ),
            "orderBy": "timestamp desc",
            "pageSize": 1000,
        }
        async with await telemetry._async_client() as client:
            while True:
                await asyncio.sleep(self.log_pause)
                r = await telemetry._send(client, "POST", "https://logging.googleapis.com/v2/entries:list", json=body)
                page = r.json()
                out += [{**telemetry._entry(e), "seen": e.get("receiveTimestamp")} for e in page.get("entries", [])]
                if not page.get("nextPageToken") or len(out) >= MAX_LOG_LINES:
                    return out[:MAX_LOG_LINES], bool(page.get("nextPageToken")) or len(out) > MAX_LOG_LINES
                body["pageToken"] = page["nextPageToken"]

    async def graph(self) -> dict[str, Any]:
        graph, source = await telemetry.service_graph()
        return {"source": source, "graph": graph}


class Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


# --- sampling --------------------------------------------------------------------------------------------


class Sampler:
    """Reads the source in the background and keeps what changed, with when it was seen."""

    def __init__(self, source: Source, clock: Clock) -> None:
        self.source, self.clock = source, clock
        self.kube: list[Row] = []
        self.rows: list[Row] = []
        self._last_kube: dict[str, str] = {}
        self._last_row: dict[tuple[str, str], Row] = {}
        self.good: dict[str, list[datetime]] = {"rows": [], "kube": []}  # when each kind of sample succeeded

    async def sample_rows(self, back: timedelta) -> None:
        now = self.clock.now()
        for r in await self.source.rows(now - back, now + timedelta(minutes=1)):
            ts = r["ts"].isoformat() if isinstance(r["ts"], datetime) else str(r["ts"])
            values = {m: r.get(m) for m in VALUES}
            key = (r["service"], ts)
            if self._last_row.get(key) != values:
                self._last_row[key] = values
                self.rows.append({"seen": now.isoformat(), "ts": ts, "service": r["service"], **values})
        self.good["rows"].append(now)

    async def sample_kube(self) -> None:
        limit = asyncio.Semaphore(4)

        async def one(service: str, tool: str, args: dict[str, Any]) -> bool:
            async with limit:
                answer = await self.source.kube(tool, service, args)
            if answer.get("status") == "failed":  # our own call failed; the agents would have retried it
                return False
            text = json.dumps(answer, sort_keys=True, default=str)
            key = f"{tool}|{service}|{json.dumps(args, sort_keys=True)}"
            if self._last_kube.get(key) != text:
                self._last_kube[key] = text
                self.kube.append(
                    {"seen": self.clock.now().isoformat(), "tool": tool, "service": service, "args": args}
                    | {"answer": json.loads(text)}
                )
            return True

        now = self.clock.now()
        done = await asyncio.gather(*(one(s, t, a) for s in telemetry.SERVICES for t, a in KUBE_CALLS))
        if all(done):
            self.good["kube"].append(now)

    async def forever(self, every_s: float, sample: Callable[[], Awaitable[None]]) -> None:
        while True:
            began = self.clock.now()
            try:
                await sample()
            except Exception as exc:
                logger.warning("sample failed: %s", str(exc)[:200])
            await self.clock.sleep(max(1.0, every_s - (self.clock.now() - began).total_seconds()))

    def gap(self, start: datetime, end: datetime) -> float:
        """The longest stretch without a good sample of either kind, in seconds."""
        worst = 0.0
        for times in self.good.values():
            points = [start, *(t for t in times if start <= t <= end), end]
            worst = max(worst, *((b - a).total_seconds() for a, b in pairwise(points)))
        return worst


def unwell(rows: Iterable[Row]) -> list[str]:
    """Services whose newest visible minute crosses a threshold or is down."""
    newest: dict[str, Row] = {}
    for r in rows:
        if r["service"] not in newest or r["ts"] >= newest[r["service"]]["ts"]:
            newest[r["service"]] = r
    return sorted(
        s
        for s, r in newest.items()
        if telemetry.classify({"service": s, **{m: r.get(m) or 0.0 for m in VALUES if m != "up"}, "up": r.get("up")})
        != "healthy"
    )


# --- storage ---------------------------------------------------------------------------------------------


class Store:
    """Recordings as <id>.json.gz in a directory and, when ``uri`` is set, in Cloud Storage too."""

    def __init__(self, directory: Path = LOCAL, uri: str | None = None) -> None:
        self.directory, self.uri = directory, uri

    async def done(self) -> set[str]:
        found = {p.name.removesuffix(".json.gz") for p in self.directory.glob("*.json.gz")}
        if self.uri:
            from ml.registry import STORAGE, split_gcs

            bucket, prefix = split_gcs(self.uri)
            token: str | None = None
            async with await telemetry._async_client() as client:
                while True:
                    params = {"prefix": prefix, **({"pageToken": token} if token else {})}
                    page = (await telemetry._send(client, "GET", f"{STORAGE}/b/{bucket}/o", params=params)).json()
                    found |= {
                        o["name"].rsplit("/", 1)[-1].removesuffix(".json.gz")
                        for o in page.get("items", [])
                        if o["name"].endswith(".json.gz")
                    }
                    token = page.get("nextPageToken")
                    if not token:
                        break
        return found

    async def save(self, recording: dict[str, Any]) -> Path:
        path = self.directory / f"{recording['scenario']}.json.gz"
        content = gzip.compress(json.dumps(recording, default=str).encode(), mtime=0)
        self.directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as f:
            f.write(content)
        os.replace(f.name, path)  # never half a file under the final name: ``done`` would count it
        if self.uri:
            from ml.registry import split_gcs

            bucket, prefix = split_gcs(self.uri)
            async with await telemetry._async_client() as client:
                await telemetry._send(
                    client,
                    "POST",
                    f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o",
                    params={"uploadType": "media", "name": prefix + path.name},
                    content=content,
                    headers={"Content-Type": "application/gzip"},
                )
        return path


async def read_logs(
    source: Source, services: Iterable[str], start: datetime, end: datetime
) -> tuple[dict[str, list[Row]], list[str]]:
    """Each service's log lines, and the services with more than MAX_LOG_LINES."""
    logs, cut = {}, []
    for service in services:
        logs[service], more = await source.logs(service, start, end)
        if more:
            cut.append(service)
    return logs, cut


async def read_windows(source: Source, start: datetime, end: datetime) -> dict[str, list[Row]]:
    return {str(w): await source.windows(start, end, w) for w in WINDOWS}


async def refill(store: Store, source: Source) -> list[str]:
    """Read what older recordings lack again: logs that were cut (Cloud Logging keeps them 30 days, with or without
    the cluster) and windows with a value a minute."""
    done = []
    for path in sorted(store.directory.glob("*.json.gz")):
        rec = load(path)
        coarse = rec.get("window_step_s") != WINDOW_STEP_S
        if not rec["logs_cut"] and not coarse:
            continue
        start, end = (datetime.fromisoformat(rec["times"][k]) for k in ("started", "ended"))
        logs, rec["logs_cut"] = await read_logs(source, rec["logs_cut"], start - HISTORY, end)
        rec["logs"] |= logs
        if coarse:
            rec["windows"], rec["window_step_s"] = await read_windows(source, start - HISTORY, end), WINDOW_STEP_S
        await store.save(rec)
        done.append(rec["scenario"])
        logger.info("%s: %s", rec["scenario"], {s: len(lines) for s, lines in logs.items()})
    return done


def load(path: Path) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(gzip.decompress(path.read_bytes()))
    if out.get("version") != VERSION:
        raise ValueError(f"{path.name} is a version {out.get('version')} recording; this code reads {VERSION}")
    return out


# --- the cluster -----------------------------------------------------------------------------------------


def _mebibytes(quantity: str) -> int:
    return int(quantity.removesuffix("Gi")) * 1024 if quantity.endswith("Gi") else int(quantity.removesuffix("Mi"))


def drift(deployments: dict[str, Any], scenarios: Sequence[Scenario] = SCENARIOS) -> dict[str, list[Fault]]:
    """Rollout faults whose good values are not what runs: {service: [faults to recover]}. Left by a recorder
    that was killed, or the scenario file is wrong about the chart."""
    containers = {
        d["metadata"]["name"]: next(
            (c for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == d["metadata"]["name"]), None
        )
        for d in deployments["items"]
    }
    out: dict[str, list[Fault]] = {}
    for s in scenarios:
        f = s.fault
        if f is None or f.mechanism != "rollout":
            continue
        c = containers.get(f.target) or {}
        env = {e["name"]: e.get("value", "") for e in c.get("env", [])}
        wrong = any(env.get(k, "") != v for k, v in f.good_env.items())
        if f.good_memory:
            limit = c.get("resources", {}).get("limits", {}).get("memory", "0Mi")
            wrong = _mebibytes(limit) != _mebibytes(f.good_memory[0])
        if wrong:
            out.setdefault(f.target, []).append(f)
    return out


class Recorder:
    def __init__(
        self,
        kubectl: runner.Kubectl,
        store: Store,
        source: Source | None = None,
        clock: Clock | None = None,
        journalled: bool = True,
    ) -> None:
        self.kubectl, self.store = kubectl, store
        self.source, self.clock = source or Live(), clock or Clock()
        self.journalled = journalled

    async def _kubectl(self, *args: str) -> str:
        return await asyncio.to_thread(self.kubectl, *args)

    async def clean(self) -> None:
        """Start from the shop as installed: no fault left over, and every rollout's good values in place."""
        await asyncio.to_thread(runner.clear, self.kubectl)
        for attempt in range(2):
            wrong = drift(json.loads(await self._kubectl("get", "deployments", "-o", "json")))
            if not wrong:
                return
            if attempt:
                raise RuntimeError(f"the shop does not match evaluation/scenarios.py: {sorted(wrong)}")
            for faults in wrong.values():
                for f in faults:
                    logger.warning("putting %s back (%s)", f.target, f.id)
                    await asyncio.to_thread(runner.recover, f, self.kubectl)

    async def _infrastructure(self) -> dict[str, Any]:
        """What a scenario must not lose: the nodes and the pods that carry telemetry, traffic and flags."""
        nodes = json.loads(await self._kubectl("get", "nodes", "-o", "json"))["items"]
        pods = json.loads(await self._kubectl("get", "pods", "-o", "json"))["items"]
        return {
            "nodes": sorted(n["metadata"]["uid"] for n in nodes),
            "pods": sorted(
                f"{p['metadata']['name']}:{sum(c.get('restartCount', 0) for c in p['status'].get('containerStatuses', []))}"
                for p in pods
                if p["metadata"]["name"].startswith(INFRA)
            ),
        }

    async def _injected(self, fault: Fault) -> None:
        """Wait until Chaos Mesh says it reached every pod it selected."""
        if fault.mechanism != "chaos" or not fault.generated:
            return
        kind, name = fault.generated["kind"].lower(), fault.generated["metadata"]["name"]
        for _ in range(12):
            status = json.loads(await self._kubectl("get", kind, name, "-o", "json")).get("status", {})
            held = {c["type"]: c["status"] for c in status.get("conditions", [])}
            if held.get("Selected") == "True" and held.get("AllInjected") == "True":
                return
            await self.clock.sleep(5)
        raise Invalid(f"Chaos Mesh did not inject {name}")

    async def _quiet(self, sampler: Sampler) -> None:
        """Every replica available and every service healthy on two looks in a row."""
        began, looks, restarted = self.clock.now(), 0, False
        while True:
            deployments = json.loads(await self._kubectl("get", "deployments", "-o", "json"))["items"]
            missing = [
                d["metadata"]["name"]
                for d in deployments
                if (d["status"].get("availableReplicas") or 0) < (d["spec"].get("replicas") or 0)
            ]
            busy = sorted({*missing, *unwell(sampler.rows)})
            looks = 0 if busy else looks + 1
            if looks >= 2:
                return
            waited = (self.clock.now() - began).total_seconds()
            if waited > QUIET_S:
                raise Invalid(f"the shop is not quiet: {busy}")
            if waited > QUIET_S / 2 and busy and not restarted:
                restarted = True
                logger.warning("still not quiet, restarting %s", busy)
                await self._kubectl("rollout", "restart", *[f"deployment/{s}" for s in busy])
            await self.clock.sleep(ROWS_EVERY_S)

    async def _journal(self, event: Any, s: Scenario) -> None:
        if self.journalled and s.fault is not None and not s.healthy:
            await journal.record(event, s.fault, source="eval", note=s.id)

    async def record(self, s: Scenario) -> dict[str, Any]:
        """One scenario, start to end. Raises Invalid when the run must be repeated."""
        sampler = Sampler(self.source, self.clock)
        await sampler.sample_rows(HISTORY + timedelta(minutes=10))
        tasks = [
            asyncio.create_task(sampler.forever(ROWS_EVERY_S, lambda: sampler.sample_rows(REREAD))),
            asyncio.create_task(sampler.forever(KUBE_EVERY_S, sampler.sample_kube)),
        ]
        broken = False
        times: dict[str, datetime] = {}
        try:
            await self._quiet(sampler)
            before = await self._infrastructure()
            times["started"] = self.clock.now()
            await self.clock.sleep(PRE_S)
            times["inject"] = self.clock.now()
            if s.fault is not None:
                broken = True
                await self._journal("inject", s)
                await asyncio.to_thread(runner.inject, s.fault, self.kubectl)
                await self._injected(s.fault)
            times["injected"] = self.clock.now()
            await self.clock.sleep(FAULT_S)
            graph = await self.source.graph()
            times["recover"] = self.clock.now()
            if s.fault is not None:
                await asyncio.to_thread(runner.recover, s.fault, self.kubectl)
                broken = False
                await self._journal("recover", s)
            times["recovered"] = self.clock.now()
            await self.clock.sleep(RECOVERY_S)
            times["ended"] = self.clock.now()
            after = await self._infrastructure()
        finally:
            for t in tasks:
                t.cancel()
            if broken and s.fault is not None:
                logger.warning("stopping: recovering %s", s.id)
                await asyncio.shield(asyncio.to_thread(runner.recover, s.fault, self.kubectl))
                await self._journal("recover", s)
        await asyncio.gather(*tasks, return_exceptions=True)

        if after != before:
            raise Invalid(f"the cluster changed during the run: {before} -> {after}")
        if (gap := sampler.gap(times["started"], times["ended"])) > MAX_GAP_S:
            raise Invalid(f"no sample for {gap:.0f} s")
        start = times["started"] - HISTORY
        end = times["ended"]
        logs, cut = await read_logs(self.source, telemetry.SERVICES, start, end)
        return {
            "version": VERSION,
            "scenario": s.id,
            "times": {k: t.isoformat() for k, t in times.items()},
            "rows": sampler.rows,
            "kube": sampler.kube,
            "windows": await read_windows(self.source, start, end),
            "window_step_s": WINDOW_STEP_S,
            "logs": logs,
            "logs_cut": cut,  # services with more than MAX_LOG_LINES: the oldest lines are missing
            "graph": graph,
            "infrastructure": before,
        }

    async def run(self, scenarios: Sequence[Scenario], until: datetime | None = None) -> dict[str, list[str]]:
        """Record what is missing, in order; an invalid run goes to the back of the queue once."""
        done = await self.store.done()
        queue = [s for s in scenarios if s.id not in done]
        tries: dict[str, int] = {}
        out: dict[str, list[str]] = {"recorded": [], "failed": []}
        need = timedelta(seconds=PRE_S + FAULT_S + RECOVERY_S + 180)
        in_a_row = 0
        logger.info("%d scenarios to record, %d already done", len(queue), len(scenarios) - len(queue))
        while queue:
            if until is not None and self.clock.now() + need > until:
                logger.info("time is up with %d scenarios left", len(queue))
                break
            s = queue.pop(0)
            tries[s.id] = tries.get(s.id, 0) + 1
            logger.info("recording %s (%d left)", s.id, len(queue))
            try:
                await self.store.save(await self.record(s))
            except Exception as exc:  # Invalid, or the cluster did not answer; a cancel is not caught
                logger.warning("%s: %s", s.id, str(exc)[:300])
                in_a_row += 1
                if tries[s.id] < ATTEMPTS:
                    queue.append(s)
                else:
                    out["failed"].append(s.id)
                if in_a_row >= GIVE_UP_AFTER:
                    raise RuntimeError(f"{in_a_row} runs in a row were invalid; the last: {exc}") from exc
                with suppress(Exception):
                    await self.clean()
                continue
            in_a_row = 0
            out["recorded"].append(s.id)
            logger.info("saved %s", s.id)
        out["left"] = [s.id for s in queue]
        return out


async def _main(args: argparse.Namespace) -> int:
    if args.refill:
        print(f"refilled {len(await refill(Store(args.dir, args.out), Live(REFILL_PAUSE)))} recordings")
        return 0
    until = args.until or (datetime.now(UTC) + timedelta(hours=args.hours) if args.hours else None)
    store = Store(args.dir, args.out)
    if args.only:
        wanted = [BY_ID[i] for i in args.only.split(",")]
    else:  # ordered without what is done, or skipping it would put two on the same target side by side
        done = await store.done()
        wanted = recording_order([s for s in SCENARIOS if s.id not in done])
    recorder = Recorder(runner.Kubectl(args.context), store)
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: task.cancel() if task else None)
    await recorder.clean()
    out = await recorder.run(wanted, until)
    print(json.dumps({k: len(v) for k, v in out.items()} | {"failed_ids": out["failed"]}))
    return 1 if out["failed"] else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.recorder", description=__doc__.split("\n")[0])
    parser.add_argument("--context", default="", help="kube context; empty inside the cluster")
    parser.add_argument("--hours", type=float, help="start no scenario that would end later than this from now")
    parser.add_argument(
        "--until",
        type=datetime.fromisoformat,
        help="the same as a time with a zone: a restarted Job keeps the window's end",
    )
    parser.add_argument("--refill", action="store_true", help="only read again what the recordings in --dir lack")
    parser.add_argument("--only", help="comma-separated scenario ids (default: all, in recording order)")
    parser.add_argument("--dir", type=Path, default=LOCAL)
    parser.add_argument("--out", help="gs:// directory to keep the recordings in as well")
    args = parser.parse_args(argv)
    if args.until is not None and args.until.tzinfo is None:
        parser.error("--until needs a time zone")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
