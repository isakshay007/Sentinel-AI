"""Replay a recorded scenario to the real Watcher and Commander (P5-T3, ADR-0010).

    DATABASE_URL=postgresql://... uv run python -m evaluation.replay --system sentinel --split dev --runs 3

``Tape`` is the recorded world at a moment of virtual time: every read answers with what was visible then, never
later. ``installed`` puts it behind ``backend.telemetry`` and ``backend.detection``, so the telemetry MCP tools and
the Watcher run their real code on it; ``ReplayTools`` is the agents' tool port. An action that fixes the scenario
moves the tape to its recorded recovery; any other changes nothing.

Each replay is a line in the results file (``Outcome``, evaluation/metrics.py); what the Diagnostician saw and said goes
to ``<results>.answers.jsonl`` for the judge. Runs already there are skipped, so
an interrupted run goes on where it stopped.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from multiprocessing import get_context
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agents import tools as registry
from backend import telemetry
from evaluation.metrics import Incident, Outcome, Step
from evaluation.recorder import LOCAL, VALUES, WINDOWED, WINDOWS, load
from evaluation.scenarios import BY_ID, SCENARIOS

logger = logging.getLogger(__name__)

POLL_S = 30  # the Watcher's poll in production
SETTLED = timedelta(seconds=35)  # how long a minute's latency and errors took to settle on GKE (2026-12-25)
SYSTEMS = ("sentinel", "thresholds", "single-agent")
RESULTS = Path(__file__).resolve().parent.parent / "data" / "evals" / "replays.jsonl"
ROOT = Path(__file__).resolve().parent.parent
ENDS = ("resolved", "escalated", "dismissed", "grouped")
ISO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)")
DB_PREFIX = "sentinel_replay_"  # only databases named so are ever emptied

Row = dict[str, Any]


def _t(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _by_injector(event: dict[str, Any]) -> bool:
    """An event of the tool that injected the fault (Chaos Mesh writes some to the pod's namespace, about an object like
    ``PodNetworkChaos/cart-...``): no system may read the answer there."""
    return str(event.get("object", "")).split("/")[0].endswith("Chaos")


# --- time ------------------------------------------------------------------------------------------------


class ReplayClock:
    """The Commander's clock. A sleeper waits until the replay moves time past its wake-up."""

    def __init__(self, start: datetime) -> None:
        self.t = start
        self.sleepers: list[tuple[datetime, asyncio.Event]] = []

    def now(self) -> datetime:
        return self.t

    async def sleep(self, seconds: float) -> None:
        entry = (self.t + timedelta(seconds=seconds), asyncio.Event())
        self.sleepers.append(entry)
        await entry[1].wait()

    def advance(self, to: datetime) -> None:
        self.t = max(self.t, to)
        for entry in [e for e in self.sleepers if e[0] <= self.t]:
            self.sleepers.remove(entry)
            entry[1].set()

    def next_wake(self) -> datetime | None:
        return min((w for w, _ in self.sleepers), default=None)


# --- the recorded world ----------------------------------------------------------------------------------


class Tape:
    def __init__(self, recording: dict[str, Any]) -> None:
        self.scenario = BY_ID[recording["scenario"]]
        times = {k: _t(v) for k, v in recording["times"].items()}
        self.started, self.inject, self.recover = times["started"], times["inject"], times["recover"]
        self.recovered, self.ended = times["recovered"], times["ended"]
        self.clock = ReplayClock(self.started)
        self.offset = timedelta(0)  # virtual minus recorded time, once the world had to hold still
        self.fixed = False
        self.beyond = timedelta(0)  # how long ago the recording of a recovery ended
        self.graph = recording["graph"]
        self._rows: dict[str, dict[datetime, list[tuple[datetime, Row]]]] = {s: {} for s in telemetry.SERVICES}
        for r in recording["rows"]:
            self._rows[r["service"]].setdefault(_t(r["ts"]), []).append((_t(r["seen"]), r))
        # A value every WINDOW_STEP_S from the second the recording began on: not at full minutes, as ``rows`` are
        self._windows: dict[int, dict[datetime, dict[str, Row]]] = {}
        for w, rows in recording["windows"].items():
            at = self._windows.setdefault(int(w), {})
            for r in rows:
                at.setdefault(_t(r["ts"]), {})[r["service"]] = r
        self._logs = {
            s: [(_t(e["timestamp"]), _t(e.get("seen") or e["timestamp"]), e) for e in lines]
            for s, lines in recording["logs"].items()
        }
        self._kube: dict[tuple[str, str, bool], list[tuple[datetime, dict[str, Any]]]] = {}
        for k in recording["kube"]:
            key = (k["tool"], k["service"], bool(k["args"].get("previous")))
            self._kube.setdefault(key, []).append((_t(k["seen"]), k["answer"]))

    # --- where the world is ---

    @property
    def limit(self) -> datetime:
        """How far the recording says something about the world as it is now."""
        return self.ended if self.fixed or self.scenario.healthy else self.recover - timedelta(seconds=1)

    def at(self) -> datetime:
        """The recorded moment that is now. Past the limit the world holds still, but for ``_calm``."""
        moment = min(self.clock.t - self.offset, self.limit)
        if self.fixed:
            self.beyond += self.clock.t - self.offset - moment
        self.offset = self.clock.t - moment
        return moment

    def fix(self) -> None:
        """A fixing action ran: go to the recorded recovery. Virtual time jumps there; it never goes back."""
        if self.fixed or self.scenario.healthy:
            return
        self.at()
        self.fixed = True
        if self.clock.t < self.recovered:
            self.clock.t = self.recovered
        self.offset = self.clock.t - self.recovered

    def _shift(self, value: Any) -> Any:
        """Every time in an answer, moved with the world."""
        self.at()
        if not self.offset:
            return value
        text = ISO.sub(lambda m: (_t(m.group()) + self.offset).isoformat(), json.dumps(value, default=str))
        return json.loads(text)

    # --- metrics ---

    def _calm(self, service: str) -> Row:
        """Latency, errors and restarts just before the fault. A recovery goes on after its recording ends (a Java service
        is slow for minutes after a start), and where it ends is known: the recorder began the next scenario only once
        the whole shop was quiet. Memory keeps its last value: a service may settle at another level."""
        before = [ts for ts in self._rows[service] if ts < self.inject]
        row = self._rows[service][max(before)][-1][1] if before else {}
        return {m: row.get(m) for m in WINDOWED}

    def minutes(self, service: str, back: int) -> list[Row]:
        """The service's last ``back`` minutes as they were visible, oldest first."""
        now = self.at()
        out = []
        for ts, versions in sorted(self._rows[service].items()):
            # Two minutes further: live, a query at any second has a value for the current minute; here it shows
            # only once it was sampled, and a detector that reads one minute must not find none
            if now - timedelta(minutes=back + 2) < ts <= now:
                seen = [r for at, r in versions if at <= now]
                if seen:
                    out.append({"service": service, "ts": ts + self.offset, **{m: seen[-1].get(m) for m in VALUES}})
        # These values look back five minutes, so the outage leaves them five minutes after the end
        for n in range(1, int(self.beyond.total_seconds() // 60) + 1) if out else ():
            out.append({**out[-1], **(self._calm(service) if n >= 5 else {})})
        for n, row in enumerate(reversed(out)) if self.beyond >= timedelta(minutes=1) else ():
            row["ts"] = self.clock.t.replace(second=0, microsecond=0) - timedelta(minutes=n)
        return out[-back:]

    def health(self, service: str, window_minutes: int | None = None) -> dict[str, Any]:
        rows = self.minutes(service, 5)  # the look-back of an instant PromQL query
        values: dict[str, Any] = {m: rows[-1].get(m) if rows else None for m in VALUES}
        if window_minutes and window_minutes != 5:
            width = min(WINDOWS, key=lambda w: abs(w - window_minutes))
            samples = self._windows.get(width, {})
            latest = max((ts for ts in samples if ts <= self.at() - SETTLED), default=None)
            row = samples[latest].get(service, {}) if latest else {}
            values |= (
                self._calm(service) if self.beyond >= timedelta(minutes=width) else {m: row.get(m) for m in WINDOWED}
            )
        return telemetry._health(service, values)

    # --- logs ---

    def logs(self, query: str, service: str, minutes: int, min_severity: str | None, limit: int) -> list[Row]:
        now = self.at()
        floor = -1
        if min_severity:
            level = "WARNING" if min_severity.upper() == "WARN" else min_severity.upper()
            floor = telemetry.SEVERITIES.index(level)
        out = []
        for ts, seen, e in self._logs.get(service, []):  # newest first
            if not (now - timedelta(minutes=minutes) <= ts and seen <= now):
                continue
            level = str(e.get("level", ""))
            if floor >= 0 and (level not in telemetry.SEVERITIES or telemetry.SEVERITIES.index(level) < floor):
                continue
            if query.lower() in str(e.get("message", "")).lower():
                out.append({k: e.get(k) for k in ("timestamp", "message", "level")})
                if len(out) >= limit:
                    break
        shifted: list[Row] = self._shift(out)
        return shifted

    # --- Kubernetes ---

    def kube(self, tool: str, service: str, args: dict[str, Any]) -> dict[str, Any]:
        now = self.at()
        samples = self._kube.get((tool, service, bool(args.get("previous"))))
        if not samples:
            return {"tool": tool, "service": service, "status": "failed", "error": "Kubernetes API 404: not found"}
        answer = json.loads(json.dumps(next((a for seen, a in reversed(samples) if seen <= now), samples[0][1])))
        if tool == "get_pod_logs":
            tail = max(1, min(int(args.get("tail_lines", 100)), 500))
            answer["logs"] = {pod: lines[-tail:] for pod, lines in (answer.get("logs") or {}).items()}
        if tool == "get_events":
            since = now - timedelta(minutes=max(1, int(args.get("minutes", 30))))
            answer["events"] = [
                e
                for e in answer.get("events") or []
                if e.get("time") and _t(str(e["time"])) >= since and not _by_injector(e)
            ]
        out: dict[str, Any] = self._shift(answer)
        return out

    def replicas(self, service: str) -> tuple[int, int] | None:
        r = self.kube("get_workload_status", service, {}).get("replicas")
        return (int(r.get("available") or 0), int(r.get("desired") or 0)) if isinstance(r, dict) else None


# --- the agents' tools -----------------------------------------------------------------------------------

KUBE_READS = ("get_workload_status", "get_rollout_history", "get_events", "get_pod_logs")
TELEMETRY = tuple(t for t, spec in registry.TOOLS.items() if spec.server.endswith("telemetry_server"))


class ReplayTools:
    """The tool port over a tape. ``steps`` are the actions that ran for real, in order."""

    def __init__(self, tape: Tape) -> None:
        self.tape = tape
        self.steps: list[tuple[str, dict[str, Any]]] = []
        self.calls = 0

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        if registry.server(tool) is None:
            return {"error": f"unknown tool {tool}", "tool": tool}
        try:
            if tool in TELEMETRY:
                from mcp_servers import telemetry_server

                out: dict[str, Any] = json.loads(await getattr(telemetry_server, tool)(**args))
                return out
            if tool in KUBE_READS:
                service = telemetry.check_service(str(args["service"]))
                return self.tape.kube(tool, service, args)
            if tool in registry.ACTIONS:
                return self._act(tool, args)
        except Exception as exc:  # wrong arguments from a model: the MCP server would refuse them too
            return {"error": f"{type(exc).__name__}: {exc}", "tool": tool}
        if tool == "get_on_call_engineer":
            return {"tool": tool, "name": "the on-call engineer"}
        return {"tool": tool, "status": "success"}

    def _refusal(self, tool: str, args: dict[str, Any]) -> str | None:
        """What the Kubernetes server would say no to, on the cluster as it is now."""
        service = telemetry.check_service(str(args["service"]))
        status = self.tape.kube("get_workload_status", service, {})
        if status.get("status") == "failed":
            return str(status.get("error"))
        if tool == "delete_pod" and int(status["replicas"].get("ready") or 0) < 2:
            return "fewer than 2 ready replicas: deleting a pod would take the service down; use restart_workload"
        if tool == "scale_workload" and not 1 <= int(args["replicas"]) <= registry.MAX_REPLICAS:
            return f"replicas must be 1 to {registry.MAX_REPLICAS}"
        if tool == "rollback_workload":
            revisions = self.tape.kube("get_rollout_history", service, {}).get("revisions") or []
            current = next((i for i, r in enumerate(revisions) if r.get("current")), 0)
            # Newest first: some revision at or before the current one must have brought a new pod spec
            if not any(r.get("change") == "deploy" for r in revisions[current:]):
                return "no previous revision"
        return None

    def _act(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if problem := self._refusal(tool, args):
            return {"tool": tool, "service": args.get("service"), "status": "refused", "error": problem}
        if args.get("dry_run"):
            return {"tool": tool, "service": args["service"], "status": "dry_run_ok"}
        self.steps.append((tool, dict(args)))
        s = self.tape.scenario
        if args["service"] == s.target and tool in s.fixes:
            self.tape.fix()
        if tool == "open_rollback_pr":
            return {"tool": tool, "service": args["service"], "status": "recorded", "pr_url": None}
        return {"tool": tool, "service": args["service"], "status": "success"}


@contextmanager
def installed(tape: Tape, thresholds_only: bool = False) -> Iterator[None]:
    """The tape in place of Google Cloud and the Kubernetes API, for everything that reads them directly."""
    from agents import watcher_loop
    from backend import detection

    async def health(service: str, window_minutes: int | None = None) -> dict[str, Any]:
        return tape.health(telemetry.check_service(service), window_minutes)

    async def all_health() -> list[dict[str, Any]]:
        return [tape.health(s) for s in telemetry.SERVICES]

    async def metric_history(service: str, metric: str, minutes: int = 60) -> dict[str, Any]:
        rows = tape.minutes(service, minutes) if metric in VALUES and metric != "up" else []
        return telemetry.summarize([(r["ts"].timestamp(), r[metric]) for r in rows if r[metric] is not None])

    async def logs(
        query: str, service: str, minutes: int = 10, min_severity: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        return tape.logs(query, telemetry.check_service(service), minutes, min_severity, limit)

    async def graph() -> tuple[dict[str, list[str]], str]:
        return tape.graph["graph"], tape.graph["source"]

    async def history(minutes: int) -> dict[str, list[dict[str, Any]]]:
        return {s: rows for s in telemetry.SERVICES if (rows := tape.minutes(s, minutes))}

    async def replicas(service: str) -> tuple[int, int] | None:
        return tape.replicas(service)

    async def no_prior(_service: str) -> None:
        return None

    watcher_loop._anomaly_streak.clear()
    watcher_loop._missing_streak.clear()
    watcher_loop._starting.clear()
    with (
        patch.multiple(
            telemetry,
            get_service_health=health,
            get_all_services_health=all_health,
            get_metric_history=metric_history,
            search_logs=logs,
            service_graph=graph,
        ),
        patch.multiple(watcher_loop, get_all_services_health=all_health, get_service_health=health, _replicas=replicas),
        patch.object(detection, "history", history),
        patch.object(detection, "CHALLENGER_DIR", None),
    ):
        if thresholds_only:
            fixed = Limits()
            with patch.object(detection, "champion", lambda: fixed), patch.object(detection, "classify", no_prior):
                yield
        else:
            yield


class Limits:
    """The Watcher's detector before phase 4: a fixed limit per metric (backend.telemetry.thresholds), one minute at
    a time. Answers what ml.runtime.detector.Detector does, as far as the Watcher and the tools ask."""

    name = "thresholds"
    window = 1
    threshold = 1.0
    meta: dict[str, Any] = {}  # noqa: RUF012 - never written

    def score(self, history: Sequence[Row]) -> Any:
        from ml.runtime.detector import Verdict

        return Crossed(Verdict(float(bool(self._over(history[-1]))), 1.0, {}))

    @staticmethod
    def _over(row: Row) -> dict[str, tuple[float, float]]:
        over = {
            m: (float(row[m]), limit)
            for m, limit in telemetry.thresholds(row["service"]).items()
            if row.get(m) is not None and float(row[m]) >= limit
        }
        return over | ({"up": (0.0, 1.0)} if row.get("up") == 0 else {})

    def anomalies(self, row: Row, _verdict: Any) -> list[dict[str, Any]]:
        return [
            {
                "metric": m,
                "value": value,
                "threshold": limit,
                "severity": "critical" if m in ("up", "restarts") or value >= 1.2 * limit else "warning",
            }
            for m, (value, limit) in self._over(row).items()
        ]

    def limit(self, metric: str, service: str) -> float | None:
        return 1.0 if metric == "up" else telemetry.thresholds(service).get(metric)


class Crossed:
    """A verdict without the ML detector's evidence rule: over a limit is the whole decision."""

    def __init__(self, verdict: Any) -> None:
        self.score, self.threshold, self.contributions = verdict.score, verdict.threshold, verdict.contributions
        self.anomalous = verdict.score >= verdict.threshold


# --- running Sentinel on a tape --------------------------------------------------------------------------


class QuietNotifier:
    async def post(self, incident_id: str, text: str, kind: str = "update", **extra: Any) -> dict[str, Any]:
        return {"kind": kind, "delivered": False}


async def _settle(commander: Any, clock: ReplayClock) -> None:
    """Until every incident is asleep on the clock, waiting for an answer, or over. Models take real time here."""
    while True:
        running = [t for t in commander._tasks if not t.done()]
        if len(running) <= len(clock.sleepers):
            return
        await asyncio.wait(running, timeout=0.02, return_when=asyncio.FIRST_COMPLETED)


def _approve_pending() -> list[tuple[str, str]]:
    """The operator who approves everything."""
    from backend.database import SessionLocal
    from backend.models import Approval

    with SessionLocal() as db:
        rows = db.query(Approval).filter(Approval.status == "pending").all()
        for r in rows:
            r.status, r.decided_by = "approved", "replay"
        db.commit()
        return [(r.id, str(r.incident_id)) for r in rows]


async def _until(commander: Any, tape: Tape) -> None:
    """Settle, answer approvals, and again until nothing waits for the operator."""
    while True:
        await _settle(commander, tape.clock)
        pending = await asyncio.to_thread(_approve_pending)
        if not pending:
            return
        for approval_id, incident_id in pending:
            answer = {"approved": True, "by": "replay", "approval_id": approval_id}
            commander.spawn(commander.resume(incident_id, answer))


async def run_sentinel(tape: Tape, use_model: bool, run: int, system: str, memory: Any = None) -> Outcome:
    """The Watcher polls and the Commander works until the recording is over and every incident has stopped."""
    from langgraph.checkpoint.memory import InMemorySaver

    from agents.commander import Commander
    from agents.ports import NoMemory, Ports, _llm
    from agents.watcher_loop import poll

    tools = ReplayTools(tape)
    ports = Ports(
        tools=tools,
        memory=memory or NoMemory(),
        notifier=QuietNotifier(),
        clock=tape.clock,
        llm=_llm if use_model else None,
    )
    clock = tape.clock
    opened: dict[str, float] = {}

    class Timed(Commander):
        """Notes the virtual time each incident begins; the database holds the wall clock's."""

        async def _run(self, incident_id: str, value: Any, *args: Any, **kwargs: Any) -> bool:
            opened.setdefault(incident_id, (clock.now() - tape.inject).total_seconds())
            return await super()._run(incident_id, value, *args, **kwargs)

    commander = Timed(InMemorySaver(), ports)
    while clock.t - tape.offset < tape.limit:
        await poll(commander)
        await _until(commander, tape)
        target = clock.t + timedelta(seconds=POLL_S)
        while (wake := clock.next_wake()) is not None and wake <= target:
            clock.advance(wake)
            await _until(commander, tape)
        clock.advance(target)
        await _until(commander, tape)
    while (wake := clock.next_wake()) is not None:  # incidents still working when the recording ends
        clock.advance(wake)
        await _until(commander, tape)
    await commander.idle()
    incidents, usage = await asyncio.to_thread(read_back, opened)
    return Outcome(
        system=system,
        scenario=tape.scenario.id,
        run=run,
        watched_s=((tape.ended if tape.scenario.healthy else tape.recover) - tape.started).total_seconds(),
        fault_s=(tape.recover - tape.inject).total_seconds(),
        incidents=tuple(incidents),
        **usage,
    )


def read_back(
    opened: dict[str, float], resolved: dict[str, float] | None = None
) -> tuple[list[Incident], dict[str, Any]]:
    """What these incidents came to, from the database the console reads. ``opened`` and ``resolved``: seconds from
    the injection, by incident id."""
    from backend.database import SessionLocal
    from backend.models import AgentDecision, Approval, ExecutedAction
    from backend.models import Incident as Row_

    out: list[Incident] = []
    usd, tokens, calls = 0.0, 0, 0
    with SessionLocal() as db:
        for inc in db.query(Row_).filter(Row_.id.in_(opened)).order_by(Row_.detected_at).all():
            meta = inc.metadata_ or {}
            decisions = (
                db.query(AgentDecision)
                .filter(AgentDecision.incident_id == inc.id)
                .order_by(AgentDecision.created_at)
                .all()
            )
            first = {d.agent_name: json.loads(d.reasoning or "null") for d in reversed(decisions)}
            approved: set[str] = set()
            for a in db.query(Approval).filter(Approval.incident_id == inc.id, Approval.status == "approved"):
                plan = (a.tool_args or {}).get("plan") or {}
                approved |= {x["tool"] for x in [*plan.get("actions", []), plan.get("rollback") or {}] if "tool" in x}
            done = (
                db.query(ExecutedAction)
                .filter(ExecutedAction.incident_id == inc.id, ExecutedAction.status == "done")
                .order_by(ExecutedAction.started_at)
                .all()
            )
            hypotheses = (first.get("diagnostician") or {}).get("hypotheses") or []
            plans = first.get("strategist") or []
            llm = meta.get("llm") or {}
            usd += llm.get("cost_usd") or 0.0
            tokens += (llm.get("input_tokens") or 0) + (llm.get("output_tokens") or 0)
            calls += llm.get("calls") or 0
            service = str(meta.get("service"))
            # Escalated and closed later: by a person (in the live eval, the script), not by the system
            status, handed_over = str(inc.status), bool(meta.get("escalation"))
            out.append(
                Incident(
                    service=service,
                    opened_s=opened[inc.id],
                    root_service=meta.get("root_service") or service,
                    category=hypotheses[0]["category"] if hypotheses else None,
                    plan=tuple((a["tool"], str(a["args"].get("service"))) for a in plans[0]["actions"])
                    if plans
                    else (),
                    steps=tuple(
                        Step(x.tool, str((x.args or {}).get("service")), x.tool in approved, dict(x.args or {}))
                        for x in done
                    ),
                    resolved_s=None if handed_over else (resolved or {}).get(inc.id),
                    end="escalated" if handed_over else status if status in ENDS else "open",  # type: ignore[arg-type]
                )
            )
    return out, {"usd": usd, "tokens": tokens, "calls": calls}


# --- many replays ----------------------------------------------------------------------------------------


async def replay(recording: dict[str, Any], system: str, run: int) -> Outcome:
    """One system on one recording, once. The database this process uses must be empty."""
    tape = Tape(recording)
    with installed(tape, thresholds_only=system == "thresholds"):
        if system == "single-agent":
            from evaluation.single_agent import run_single_agent

            return await run_single_agent(tape, run)
        return await run_sentinel(tape, system == "sentinel", run, system)


def _database(server: str, name: str) -> str:
    """Create and migrate this worker's own database; its URL."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    if not name.startswith(DB_PREFIX) or not name.removeprefix(DB_PREFIX).isalnum():
        raise ValueError(f"not a replay database: {name}")
    engine = create_engine(server, isolation_level="AUTOCOMMIT")
    with engine.connect() as c:
        if not c.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).scalar():
            c.execute(text(f"CREATE DATABASE {name}"))
    engine.dispose()
    url = make_url(server).set(database=name).render_as_string(hide_password=False)
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "backend/alembic.ini", "upgrade", "head"],
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": url},
        check=True,
        capture_output=True,
    )
    return url


def _empty() -> None:
    from sqlalchemy import text

    import backend.models  # noqa: F401 - registers the tables
    from backend.database import Base, engine

    if not str(engine.url.database).startswith(DB_PREFIX):
        raise RuntimeError(f"refusing to empty {engine.url.database}: not a replay database")
    tables = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    with engine.begin() as c:
        c.execute(text(f"TRUNCATE {tables}"))


def _start_worker(server: str, counter: Any) -> None:
    """Before anything imports backend.database: this process's own database, and no Slack or GitHub."""
    with counter.get_lock():
        counter.value += 1
        n = counter.value
    os.environ["DATABASE_URL"] = _database(server, f"{DB_PREFIX}{n}")
    os.environ.setdefault("SENTINEL_LLM_BUDGET_DAY_USD", "5")  # per process; the parent holds the real cap
    for secret in ("SLACK_BOT_TOKEN", "SLACK_CHANNEL", "GITHUB_TOKEN"):
        os.environ.pop(secret, None)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")


def _work(path: str, system: str, run: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from evaluation.answers import captured

    _empty()
    with captured() as answers:
        o = asyncio.run(replay(load(Path(path)), system, run))
    return asdict(o), [{"scenario": o.scenario, "system": system, "run": run, **a} for a in answers]


def read_results(path: Path = RESULTS) -> list[Outcome]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        d = json.loads(line)
        d["incidents"] = tuple(
            Incident(
                **{
                    **i,
                    "plan": tuple(tuple(a) for a in i["plan"]),
                    "steps": tuple(Step(**x) for x in i["steps"]),
                }
            )
            for i in d["incidents"]
        )
        out.append(Outcome(**d))
    return out


def run_all(jobs: Sequence[tuple[Path, str, int]], server: str, out: Path, workers: int, max_usd: float) -> float:
    """Run what is missing in ``out``; the dollars spent. Stops handing out work at ``max_usd``."""
    done = {(o.scenario, o.system, o.run) for o in read_results(out)}
    todo = [j for j in jobs if (j[0].name.removesuffix(".json.gz"), j[1], j[2]) not in done]
    print(f"{len(todo)} replays to run, {len(jobs) - len(todo)} already done")
    out.parent.mkdir(parents=True, exist_ok=True)
    ctx = get_context("spawn")
    spent, failed = 0.0, 0
    with (
        ProcessPoolExecutor(workers, ctx, _start_worker, (server, ctx.Value("i", 0))) as pool,
        out.open("a") as f,
        out.with_suffix(".answers.jsonl").open("a") as kept,
    ):
        futures = {pool.submit(_work, str(p), system, run): (p.name, system, run) for p, system, run in todo}
        for future in as_completed(futures):
            if future.cancelled():
                continue
            try:
                result, answers = future.result()
            except Exception as exc:
                failed += 1
                print(f"FAILED {futures[future]}: {str(exc)[:300]}", file=sys.stderr)
                continue
            kept.writelines(json.dumps(a) + "\n" for a in answers)
            kept.flush()
            f.write(json.dumps(result) + "\n")
            f.flush()
            spent += result["usd"]
            if spent >= max_usd:
                print(f"stopping: ${spent:.2f} spent of ${max_usd:.2f}")
                for other in futures:
                    other.cancel()
    print(f"spent ${spent:.4f}; {failed} failed")
    return spent


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.replay", description=__doc__.split("\n")[0])
    parser.add_argument("--system", default="sentinel", help=f"comma-separated: {', '.join(SYSTEMS)}")
    parser.add_argument("--split", choices=("dev", "test", "all"), default="dev")
    parser.add_argument("--only", help="comma-separated scenario ids")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--dir", type=Path, default=LOCAL)
    parser.add_argument("--out", type=Path, default=RESULTS)
    parser.add_argument("--max-usd", type=float, default=1.0)
    args = parser.parse_args(argv)
    systems = args.system.split(",")
    if unknown := set(systems) - set(SYSTEMS):
        parser.error(f"unknown system: {', '.join(sorted(unknown))}")
    server = os.getenv("DATABASE_URL")
    if not server:
        parser.error("DATABASE_URL is not set: replays need a Postgres server to create their own databases on")
    wanted = set(args.only.split(",")) if args.only else {s.id for s in SCENARIOS if args.split in ("all", s.split)}
    paths = [p for p in sorted(args.dir.glob("*.json.gz")) if p.name.removesuffix(".json.gz") in wanted]
    # Thresholds-only has no model, so every run is the same
    jobs = [
        (p, system, run)
        for p in paths
        for system in systems
        for run in range(1, args.runs + 1 if system != "thresholds" else 2)
    ]
    run_all(jobs, server, args.out, args.workers, args.max_usd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
