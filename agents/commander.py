"""Incident Commander: runs every incident through the state machine of docs/v2/ARCHITECTURE.md.

One LangGraph ``StateGraph`` whose nodes are the states. Each node calls one agent with the incident's state and
the ``Ports`` (agents/ports.py), records what it decided, moves the incident's status and picks the next node.

- **Checkpoints.** The LangGraph Postgres checkpointer stores the state after every node, under ``thread_id`` =
  incident id. After a crash ``recover()`` continues each unfinished incident from its last node; the Executor's
  idempotency keys make sure no action runs twice (situation 15).
- **Pauses.** Waiting for an approval, for a service lock or for a human after an escalation is ``interrupt()``:
  the graph stops and its state stays in Postgres until ``resume()`` brings the answer, whenever that is.
- **Locks.** Before acting, the incident takes the lock of every service its plan changes; if another incident
  holds one it waits in ``queued`` and is woken when the lock is released (situation 9).

Nodes that have side effects and then wait are split in two (``request_approval`` / ``await_approval``,
``escalate`` / ``await_human``, ``queue`` / ``wait_lock``): a resumed node runs again from its start, so only the
waiting half may be re-entered.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy.dialects.postgresql import insert

from agents import diagnostician, executor, locks, policy, scribe, strategist, triage, verifier
from agents.leases import WATCHER, Leases
from agents.ports import Ports, production
from agents.schemas import Diagnosis, Plan, PolicyDecision, Signal, TriageResult
from backend import llm, slo, tracing
from backend.database import SessionLocal
from backend.incident_service import ACTIVE_STATES, emit_incident_event, transition_incident_status
from backend.models import AgentDecision, Approval, Incident, LlmDay
from backend.telemetry import thresholds

logger = logging.getLogger(__name__)

# Limits (fixes per incident, confidence, approval timeout, reopen window, rate limits, freezes) come from
# policy/policy.toml through ``Commander.policy``.

Node = Literal[
    "observe",
    "triage",
    "investigate",
    "plan",
    "policy_check",
    "queue",
    "wait_lock",
    "request_approval",
    "await_approval",
    "execute",
    "verify",
    "resolve",
    "postmortem",
    "escalate",
    "await_human",
    "dismiss",
    "group",
]


class IncidentState(TypedDict, total=False):
    incident_id: str
    signal: dict[str, Any]
    run: int  # 0, then one more on every reopen
    began: float  # when this run began, Unix seconds
    triage: dict[str, Any]
    context: dict[str, Any]  # what the Diagnostician read: workload, rollout history, recent change
    diagnosis: dict[str, Any]
    failed: list[str]  # hypothesis categories a fix already disproved
    plans: list[dict[str, Any]]
    plan_index: int
    rejected: list[int]  # plans a human refused (or let time out)
    tried: list[dict[str, Any]]  # plans that ran and did not fix it: never proposed again for this incident
    human_plan: bool  # the current plan was picked or approved by a human
    decision: dict[str, Any]
    waiting_for: str
    waiting_behind: str  # the incident that held that service's lock
    approval_id: str
    attempts: int
    results: list[dict[str, Any]]
    verification: dict[str, Any]
    root_signal: dict[str, Any]  # the signal at the root service: what the Verifier compares against
    escalation: str
    outcome: str


def _config(incident_id: str) -> RunnableConfig:
    return {"configurable": {"thread_id": incident_id}}


# --- persistence helpers (sync SQLAlchemy, run in a thread) -------------------------------------------------


def _create_incident(signal: Signal) -> str:
    db = SessionLocal()
    try:
        inc = Incident(
            id=str(uuid.uuid4()),
            title=f"{signal.severity.capitalize()} anomaly on {signal.service}"
            if signal.source != "missing_telemetry"
            else f"Observability degraded: no telemetry from {signal.service}",
            severity=signal.severity,
            status="detected",
            metadata_={"service": signal.service, "source": signal.source, "signal": signal.model_dump(mode="json")},
        )
        db.add(inc)
        db.commit()
        return inc.id
    finally:
        db.close()


def _update_incident(incident_id: str, **fields: Any) -> None:
    """Set columns (``severity``, ``root_cause``, ``title``) and merge the rest into ``metadata``."""
    db = SessionLocal()
    try:
        inc = db.get(Incident, incident_id)
        if inc is None:
            return
        for col in ("severity", "root_cause", "title"):
            if col in fields:
                setattr(inc, col, fields.pop(col))
        if fields:
            inc.metadata_ = {**(inc.metadata_ or {}), **fields}  # reassign: JSON columns do not track mutation
        db.commit()
    finally:
        db.close()


KINDS = {
    "triage": "triage",
    "diagnostician": "diagnose",
    "strategist": "plan",
    "policy_guard": "policy",
    "executor": "execute",
    "verifier": "verify",
}


def _decision(incident_id: str, agent: str, reasoning: Any, confidence: float | None = None) -> None:
    kind = KINDS.get(agent, agent)
    db = SessionLocal()
    try:
        db.add(
            AgentDecision(
                incident_id=incident_id,
                agent_name=agent,
                decision_type=kind,
                reasoning=json.dumps(reasoning, default=str),
                confidence=confidence,
            )
        )
        db.commit()
    finally:
        db.close()


def _request_approval(approval_id: str, incident_id: str, plan: Plan, now: datetime) -> None:
    from backend.approval import add_approval_request

    first = plan.actions[0]
    add_approval_request(
        incident_id=incident_id,
        agent_name="strategist",
        action=plan.title,
        tool=first.tool,
        tool_args={**first.args, "plan": plan.model_dump(mode="json")},
        risk_level=plan.tier,
        service=str(first.args.get("service", "")),
        id=approval_id,
        requested_at=now,
    )


def _overdue_approvals(now: datetime, timeout: timedelta) -> list[tuple[str, str]]:
    db = SessionLocal()
    try:
        rows = db.query(Approval).filter(Approval.status == "pending").all()
        out = []
        for r in rows:
            requested = r.requested_at.replace(tzinfo=UTC) if r.requested_at.tzinfo is None else r.requested_at
            if now - requested >= timeout and r.incident_id:
                r.status, r.decided_at, r.decided_by, r.reason = "expired", now, "system", "approval timed out"
                out.append((r.id, r.incident_id))
        db.commit()
        return out
    finally:
        db.close()


def _active_incidents() -> list[str]:
    db = SessionLocal()
    try:
        return [i.id for i in db.query(Incident).filter(Incident.status.in_(ACTIVE_STATES)).all()]
    finally:
        db.close()


def _add_usage(incident_id: str, usage: dict[str, Any]) -> None:
    db = SessionLocal()
    try:
        inc = db.get(Incident, incident_id)
        if inc is None:
            return
        old = (inc.metadata_ or {}).get("llm") or {}
        merged = {k: (old.get(k) or 0) + (usage.get(k) or 0) for k in ("calls", "input_tokens", "output_tokens")}
        cost_old, cost_new = old.get("cost_usd", 0.0), usage.get("cost_usd")
        merged["cost_usd"] = None if cost_old is None or cost_new is None else round(cost_old + cost_new, 6)
        models = dict(old.get("models") or {})
        for m, n in (usage.get("models") or {}).items():
            models[m] = models.get(m, 0) + n
        merged["models"] = models
        inc.metadata_ = {**(inc.metadata_ or {}), "llm": merged}
        spent = {
            "usd": cost_new or 0.0,
            "calls": int(usage.get("calls") or 0),
            "tokens": int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0),
        }
        row = insert(LlmDay).values(day=llm.today(), **spent)
        db.execute(
            row.on_conflict_do_update(
                index_elements=["day"], set_={k: getattr(LlmDay, k) + v for k, v in spent.items()}
            )
        )
        db.commit()
    finally:
        db.close()


def _answers() -> list[tuple[str, dict[str, Any]]]:
    db = SessionLocal()
    try:
        rows = db.query(Incident).filter(
            Incident.status.in_(ACTIVE_STATES), Incident.metadata_["answer"].as_string().isnot(None)
        )
        return [
            (i.id, dict((i.metadata_ or {}).get("answer") or {})) for i in rows if (i.metadata_ or {}).get("answer")
        ]
    finally:
        db.close()


def _forget_answer(incident_id: str, value: dict[str, Any]) -> None:
    """Drop the answer, unless the next question has been answered meanwhile."""
    db = SessionLocal()
    try:
        inc = db.get(Incident, incident_id)
        if inc is not None and (inc.metadata_ or {}).get("answer") == value:
            inc.metadata_ = {k: v for k, v in (inc.metadata_ or {}).items() if k != "answer"}
            db.commit()
    finally:
        db.close()


def _spent(incident_id: str) -> tuple[float, float]:
    """What the model has cost so far: this incident, and today."""
    db = SessionLocal()
    try:
        inc, day = db.get(Incident, incident_id), db.get(LlmDay, llm.today())
        used = ((inc.metadata_ or {}).get("llm") or {}) if inc else {}
        return float(used.get("cost_usd") or 0.0), day.usd if day else 0.0
    finally:
        db.close()


async def _db(fn: Any, *args: Any, **kwargs: Any) -> Any:
    return await asyncio.to_thread(fn, *args, **kwargs)


AGENT_OF: dict[str, str] = {  # the rest are the Commander's own steps
    "triage": "triage",
    "investigate": "diagnostician",
    "plan": "strategist",
    "policy_check": "policy_guard",
    "execute": "executor",
    "verify": "verifier",
    "postmortem": "scribe",
}


def _traced(name: Node, fn: Callable[[IncidentState], Awaitable[Any]]) -> Any:
    """The step as a span of the incident's trace, with where it leads."""

    @functools.wraps(fn)
    async def run(s: IncidentState) -> Any:
        with tracing.step(s["incident_id"], int(s.get("run") or 0), name, AGENT_OF.get(name, "commander")) as span:
            out = await fn(s)
            if isinstance(out, Command) and isinstance(out.goto, str):
                span.set_attribute("sentinel.next", out.goto)
            return out

    return run


# --- the Commander ------------------------------------------------------------------------------------------


class Commander:
    def __init__(
        self, checkpointer: BaseCheckpointSaver[Any], ports: Ports | None = None, leases: Leases | None = None
    ) -> None:
        self.ports = ports or production()
        self.leases = leases  # None: the only process on this database
        self._answering: set[str] = set()
        self._broken: set[str] = set()  # stopped on an error here: not tried again by this process on its own
        self.graph = self._build().compile(checkpointer=checkpointer)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._running: dict[str, asyncio.Lock] = {}
        self._waking: set[str] = set()

    @property
    def policy(self) -> policy.Policy:
        return self.ports.policy or policy.load()

    @classmethod
    @asynccontextmanager
    async def open(cls, database_url: str, ports: Ports | None = None) -> AsyncIterator[Commander]:
        """A Commander whose checkpoints live in ``database_url`` (the app's own Postgres)."""
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        conninfo = database_url.replace("postgresql+psycopg2://", "postgresql://").replace(
            "postgresql+psycopg://", "postgresql://"
        )
        kwargs = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
        async with AsyncConnectionPool(conninfo, kwargs=kwargs, max_size=5, open=False) as pool:
            saver = AsyncPostgresSaver(pool)  # type: ignore[arg-type]  # the pool yields dict-row connections
            await saver.setup()
            leases = Leases(conninfo)
            commander = cls(saver, ports, leases)
            try:
                yield commander
            finally:
                await commander.idle()
                await leases.close()

    # --- public API ---------------------------------------------------------------------------------------

    async def start(self, signal: Signal) -> str:
        """Open an incident for the signal and run it until it ends or waits."""
        incident_id = await _db(_create_incident, signal)
        logger.info("[COMMANDER] incident %s opened for %s (%s)", incident_id[:8], signal.service, signal.source)
        await self._run(
            incident_id,
            {
                "incident_id": incident_id,
                "signal": signal.model_dump(mode="json"),
                "run": 0,
                "attempts": 0,
                "began": time.time(),
            },
        )
        return incident_id

    async def resume(self, incident_id: str, value: Any) -> bool:
        """Answer the incident's pending pause (approval, lock, human). False if it is not waiting."""
        if await self.waiting_on(incident_id) is None:
            logger.warning("[COMMANDER] incident %s is not waiting; resume ignored", incident_id[:8])
            return False
        await self._run(incident_id, Command(resume=value))
        return True

    @property
    def acts(self) -> bool:
        """Whether this process may move incidents forward: the only one, or the one with the Watcher's lease. A release
        that has not proved itself yet never touches the cluster."""
        return self.leases is None or WATCHER in self.leases.held

    async def answer(self, incident_id: str, value: dict[str, Any]) -> None:
        """A person's answer to a waiting incident. It is stored first, so it survives a crash, and it reaches the acting
        process wherever it was given."""
        await _db(_update_incident, incident_id, answer=value)
        if self.acts:
            self.spawn(self.take_answers())

    async def take_answers(self) -> list[str]:
        """Go on with every incident whose answer has come."""
        taken = []
        for incident_id, value in await _db(_answers):
            if incident_id in self._answering:
                continue
            self._answering.add(incident_id)
            try:
                waiting = await self.waiting_on(incident_id)
                if waiting and value.get("approval_id") == waiting.get("approval_id"):
                    taken.append(incident_id)
                    await self.resume(incident_id, value)
                await _db(_forget_answer, incident_id, value)  # used, or for a question no longer asked
            finally:
                self._answering.discard(incident_id)
        return taken

    async def reopen(self, incident_id: str, signal: Signal) -> None:
        """The symptom came back within the reopen window after resolution: triage again, the last fix marked ineffective
        (situation 11). Unless it is over by the end of the observation: then it was the outage's tail, and the
        incident stays resolved."""
        if self.policy.observe_seconds and triage.can_wait(signal):
            await self.ports.clock.sleep(self.policy.observe_seconds)
            signal = await triage.look_again(signal, self.ports)
            if await triage.subsided(self.ports, signal):
                logger.info("[COMMANDER] incident %s stays resolved: %s is over", incident_id[:8], signal.summary)
                await _db(emit_incident_event, incident_id, "echo", {"signal": signal.summary})
                return
        state = (await self.graph.aget_state(_config(incident_id))).values
        plans, idx = state.get("plans") or [], state.get("plan_index", 0)
        last = plans[idx] if idx < len(plans) else None
        failed = list(state.get("failed") or [])
        diagnosis = state.get("diagnosis") or {}
        hyps = diagnosis.get("hypotheses") or []
        if last and last.get("hypothesis", 0) < len(hyps):
            failed.append(hyps[last["hypothesis"]]["category"])
        note = {"plan": last.get("title") if last else None, "reopened_at": self.ports.clock.now().isoformat()}
        meta = (await _db(_get_meta, incident_id)) or {}
        await _db(_update_incident, incident_id, ineffective_fixes=[*(meta.get("ineffective_fixes") or []), note])
        await _db(emit_incident_event, incident_id, "reopened", {**note, "signal": signal.summary})
        if last:
            await self.ports.memory.add(
                "outcome",
                f"{last.get('title')} did not hold: {signal.service} {signal.summary}".strip(),
                {"incident_id": incident_id, "service": signal.service, "effective": False},
            )
        await self._run(
            incident_id,
            {
                "signal": signal.model_dump(mode="json"),
                "run": int(state.get("run", 0)) + 1,
                "began": time.time(),
                "attempts": 0,
                "failed": failed,
                "tried": [*(state.get("tried") or []), *([last] if last else [])],
                "plan_index": 0,
                "rejected": [],
                "human_plan": False,
                "results": [],
                "verification": {},
                "escalation": "",
            },
        )

    async def waiting_on(self, incident_id: str) -> dict[str, Any] | None:
        """The payload of the incident's pending interrupt, or None."""
        snap = await self.graph.aget_state(_config(incident_id))
        for intr in snap.interrupts:
            return dict(intr.value) if isinstance(intr.value, dict) else {"value": intr.value}
        return None

    async def state(self, incident_id: str) -> dict[str, Any]:
        return dict((await self.graph.aget_state(_config(incident_id))).values)

    async def recover(self) -> list[str]:
        """Continue every incident a crash left between two nodes: not those waiting for an answer, and not those that
        this process or another one is working on."""
        resumed = []
        for incident_id in await _db(_active_incidents):
            working = self._running.get(incident_id)
            if incident_id in self._broken or (working and working.locked()):
                continue
            snap = await self.graph.aget_state(_config(incident_id))
            if snap.next and not snap.interrupts and await self._free(incident_id):
                logger.info("[COMMANDER] recovering incident %s at %s", incident_id[:8], snap.next)
                resumed.append(incident_id)
                self.spawn(self._run(incident_id, None))
        return resumed

    async def expire_approvals(self, after: timedelta | None = None) -> list[str]:
        """Answer every approval older than ``after`` (default: the policy's timeout) as timed out (situation 10)."""
        after = after or timedelta(minutes=self.policy.approval_timeout_minutes)
        overdue = await _db(_overdue_approvals, self.ports.clock.now(), after)
        for approval_id, incident_id in overdue:
            logger.info("[COMMANDER] approval %s timed out", approval_id[:8])
            await self.resume(incident_id, {"approved": False, "timeout": True, "by": "system"})
        return [a for a, _ in overdue]

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def idle(self) -> None:
        """Wait until every incident this Commander started or woke has stopped."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # --- running -----------------------------------------------------------------------------------------

    async def _run(self, incident_id: str, value: Any) -> None:
        lock = self._running.setdefault(incident_id, asyncio.Lock())
        async with lock:
            if self.leases and not await self.leases.take(f"incident:{incident_id}"):
                logger.info("[COMMANDER] incident %s is another instance's", incident_id[:8])
                return
            try:
                await self._advance(incident_id, value)
            finally:
                if self.leases:
                    await self.leases.drop(f"incident:{incident_id}")
        await self._wake()

    async def _free(self, incident_id: str) -> bool:
        """Whether no process works on the incident."""
        if self.leases is None:
            return True
        taken = await self.leases.take(f"incident:{incident_id}")
        if taken:
            await self.leases.drop(f"incident:{incident_id}")
        return taken

    async def _advance(self, incident_id: str, value: Any) -> None:
        before, day = await _db(_spent, incident_id)
        llm.remember_day(day)
        with llm.track(before) as usage:
            try:
                await self.graph.ainvoke(value, _config(incident_id))
            except Exception as exc:
                # The checkpoint keeps the last node; recover() or the next resume continues from there.
                self._broken.add(incident_id)
                logger.exception("[COMMANDER] incident %s stopped on an error", incident_id[:8])
                await _db(emit_incident_event, incident_id, "commander_error", {"error": str(exc)[:500]})
        if usage.calls:
            await _db(_add_usage, incident_id, usage.as_dict())
        if tracing.enabled():
            try:
                await self._end_trace(incident_id)
            except Exception:  # a trace is never worth an incident
                logger.exception("[COMMANDER] no root span for incident %s", incident_id[:8])

    async def _end_trace(self, incident_id: str) -> None:
        """Send the trace's root once the incident is over: resolved, dismissed or grouped, and not merely waiting."""
        snap = await self.graph.aget_state(_config(incident_id))
        s = snap.values
        if snap.next or not s.get("began"):
            return
        meta = await _db(_get_meta, incident_id) or {}
        top = ((s.get("diagnosis") or {}).get("hypotheses") or [{}])[0]
        outcome = {
            "service": s["signal"]["service"],
            "root_service": self._root(s),  # type: ignore[arg-type]  # the state's values
            "category": top.get("category"),
            "status": await _db(_status_of, incident_id),
            "llm.cost_usd": (meta.get("llm") or {}).get("cost_usd"),
            "llm.calls": (meta.get("llm") or {}).get("calls"),
        }
        tracing.end_run(incident_id, int(s.get("run") or 0), float(s["began"]), outcome)

    async def _wake(self) -> None:
        """Resume the oldest incident queued on each service whose lock is free."""
        seen: set[str] = set()
        for incident_id, service in await _db(locks.waiters):
            if service in seen or incident_id in self._waking:
                continue
            seen.add(service)
            if await _db(locks.holder, service) is None:
                self._waking.add(incident_id)

                async def wake(iid: str = incident_id, svc: str = service) -> None:
                    try:
                        await self.resume(iid, {"lock": "released", "service": svc})
                    finally:
                        self._waking.discard(iid)

                self.spawn(wake())

    async def _status(self, incident_id: str, status: str, reason: str | None = None) -> None:
        await _db(transition_incident_status, incident_id, status, reason)

    # --- graph -------------------------------------------------------------------------------------------

    def _build(self) -> StateGraph[IncidentState]:
        g: StateGraph[IncidentState] = StateGraph(IncidentState)

        def add(name: Node, fn: Any, *destinations: Node) -> None:
            # Nodes return a Command or a state update
            g.add_node(name, _traced(name, fn), destinations=destinations or None)

        add("observe", self._observe, "triage")
        add("triage", self._triage, "investigate", "dismiss", "escalate", "group")
        add("investigate", self._investigate, "plan", "escalate")
        add("plan", self._plan, "policy_check", "escalate")
        add("policy_check", self._policy_check, "execute", "request_approval", "queue", "escalate")
        add("queue", self._queue, "wait_lock")
        add("wait_lock", self._wait_lock, "policy_check", "investigate", "resolve")
        add("request_approval", self._request_approval, "await_approval")
        add("await_approval", self._await_approval, "execute", "policy_check", "escalate")
        add("execute", self._execute, "verify", "escalate")
        add("verify", self._verify, "resolve", "investigate", "escalate")
        add("resolve", self._resolve, "postmortem")
        add("postmortem", self._postmortem)
        add("escalate", self._escalate, "await_human")
        add("await_human", self._await_human, "policy_check", "resolve", "await_human")
        add("dismiss", self._dismiss)
        add("group", self._group)
        g.add_edge(START, "observe")
        return g

    def _signal(self, s: IncidentState) -> Signal:
        return Signal.model_validate(s["signal"])

    def _root(self, s: IncidentState) -> str:
        return str((s.get("triage") or {}).get("root_service") or s["signal"]["service"])

    async def _observe(self, s: IncidentState) -> Command[Node]:
        """Watch before acting. Many disturbances end by themselves within minutes (a rollout, the after-effects of a
        fault just fixed), and a fault's first minute says little about its cause. The incident is open meanwhile, so
        detection is as fast as before; Triage dismisses what is over by now."""
        signal = self._signal(s)
        if s.get("run") or not self.policy.observe_seconds or not triage.can_wait(signal):  # reopen() has watched
            return Command(goto="triage")
        await self.ports.clock.sleep(self.policy.observe_seconds)
        signal = await triage.look_again(signal, self.ports)
        return Command(update={"signal": signal.model_dump(mode="json")}, goto="triage")

    async def _triage(self, s: IncidentState) -> Command[Node]:
        iid, signal = s["incident_id"], self._signal(s)
        active = [a for a in await _db(_active_roots) if a["id"] != iid]
        result = await triage.triage(signal, self.ports, active)
        await self._status(iid, "triaged", result.reason)
        await _db(_decision, iid, "triage", result.model_dump(mode="json"))
        update: dict[str, Any] = {"triage": result.model_dump(mode="json")}
        if result.root_service != signal.service or result.severity != signal.severity:
            await _db(_update_incident, iid, severity=result.severity, root_service=result.root_service)
        if result.parent_incident_id:
            return Command(update=update, goto="group")
        if not result.real or result.maintenance:
            return Command(update=update, goto="dismiss")
        if signal.source == "missing_telemetry":
            reason = f"Observability degraded: {signal.summary or 'no telemetry from ' + signal.service}"
            return Command(update={**update, "escalation": reason}, goto="escalate")
        return Command(update=update, goto="investigate")

    async def _gather(self, service: str, s: IncidentState) -> dict[str, Any]:
        workload, history = await asyncio.gather(
            self.ports.tools.call("get_workload_status", {"service": service}),
            self.ports.tools.call("get_rollout_history", {"service": service}),
        )
        return {
            "workload": workload,
            "history": history,
            "recent_change": (s.get("triage") or {}).get("recent_change"),
        }

    async def _root_signal(self, signal: Signal, root: str) -> Signal:
        """The signal as seen at the root: when Triage moved the incident upstream, the root's own metrics."""
        if root == signal.service:
            return signal
        out = await self.ports.tools.call("get_current_metrics", {"service": root})
        flat = {**(out.get("metrics") or {}), "up": out.get("up")}
        limits = thresholds(root)
        anomalies = [
            {
                "metric": m,
                "value": v,
                "threshold": limits[m],
                "severity": "critical" if v >= limits[m] * 1.2 else "warning",
            }
            for m, v in flat.items()
            if m in limits and isinstance(v, int | float) and v >= limits[m]
        ]
        if flat.get("up") == 0:
            anomalies.insert(0, {"metric": "up", "value": 0, "threshold": 1, "severity": "critical"})
        summary = (
            ", ".join(f"{a['metric']}={a['value']}" for a in anomalies) or f"symptoms upstream of {signal.service}"
        )
        seen = Signal(
            service=root,
            source=signal.source,
            severity=signal.severity,
            anomalies=anomalies,
            metrics=flat,
            summary=summary,
        )
        # The fixed limits miss a root that fails mildly (7% errors); the detector that raised the alert does not.
        return await triage.look_again(seen, self.ports)

    async def _investigate(self, s: IncidentState) -> Command[Node]:
        iid, signal, root = s["incident_id"], self._signal(s), self._root(s)
        await self._status(iid, "investigating")
        context = await self._gather(root, s)
        evidence = await self._root_signal(signal, root)
        context["cpu_busy"] = any(a.get("metric") == "cpu_percent" for a in evidence.anomalies)
        diagnosis = await diagnostician.diagnose(
            evidence,
            self.ports,
            TriageResult.model_validate(s["triage"]) if s.get("triage") else None,
            context,
            ruled_out=s.get("failed"),
        )
        await self._status(iid, "diagnosed")
        if s.get("began") and not s.get("failed"):  # the first diagnosis of this run
            slo.diagnosed(time.time() - s["began"])
        top = diagnosis.top
        await _db(_decision, iid, "diagnostician", diagnosis.model_dump(mode="json"), top.confidence if top else 0.0)
        if top:
            await _db(_update_incident, iid, root_cause=top.cause)
        update = {
            "diagnosis": diagnosis.model_dump(mode="json"),
            "context": context,
            "root_signal": evidence.model_dump(mode="json"),
        }
        if diagnosis.missing_data or top is None or top.confidence < self.policy.min_confidence:
            ranked = "; ".join(f"{h.cause} ({h.confidence:.0%})" for h in diagnosis.hypotheses) or "none"
            why = "missing data" if diagnosis.missing_data else "low confidence" if top else "no hypothesis left"
            return Command(update={**update, "escalation": f"{why}; ranked hypotheses: {ranked}"}, goto="escalate")
        return Command(update=update, goto="plan")

    async def _plan(self, s: IncidentState) -> Command[Node]:
        iid, root = s["incident_id"], self._root(s)
        diagnosis = Diagnosis.model_validate(s["diagnosis"])
        t = TriageResult.model_validate(s["triage"]) if s.get("triage") else None
        tried = [Plan.model_validate(p) for p in s.get("tried") or []]
        plans = await strategist.plan(
            diagnosis, root, self.ports, t, s.get("context"), tried, self.policy.min_confidence
        )
        for p in plans:
            p.verification.window_seconds = self.policy.verify_window_seconds
        await _db(_decision, iid, "strategist", [p.model_dump(mode="json") for p in plans])
        if not plans:
            return Command(update={"plans": [], "escalation": "no plan fits the diagnosis"}, goto="escalate")
        await self._status(iid, "planned")
        return Command(
            update={"plans": [p.model_dump(mode="json") for p in plans], "plan_index": 0, "rejected": []},
            goto="policy_check",
        )

    async def _policy_check(self, s: IncidentState) -> Command[Node]:
        iid = s["incident_id"]
        await self._status(iid, "policy_check")
        plan = Plan.model_validate(s["plans"][s.get("plan_index", 0)])
        now = self.ports.clock.now()
        decision = policy.decide(
            plan,
            self.policy,
            now=now,
            recent=await _db(executor.recent_writes, now - timedelta(hours=1)),
            quarantined=(s.get("diagnosis") or {}).get("quarantined") or [],
            human_approved=bool(s.get("human_plan")),
        )
        waiting_for = behind = ""
        if decision.verdict in ("allow", "approve"):
            targets = sorted({str(a.args["service"]) for a in plan.actions if a.args.get("service")})
            busy = await _db(locks.acquire, targets, iid)
            if busy:
                owner = await _db(locks.holder, busy)
                behind = owner or ""
                reason = f"{busy} is locked by incident {(owner or '?')[:8]}"
                decision = PolicyDecision(verdict="queue", reasons=[reason], tier=plan.tier)
                waiting_for = busy
        await _db(_decision, iid, "policy_guard", decision.model_dump(mode="json"))
        update: dict[str, Any] = {
            "decision": decision.model_dump(mode="json"),
            "waiting_for": waiting_for,
            "waiting_behind": behind,
        }
        goto: Node = {"allow": "execute", "approve": "request_approval", "queue": "queue", "block": "escalate"}[
            decision.verdict
        ]  # type: ignore[assignment]  # every verdict is mapped
        if decision.verdict == "block":
            update["escalation"] = "Policy Guard blocked the plan: " + "; ".join(decision.reasons)
        return Command(update=update, goto=goto)

    async def _queue(self, s: IncidentState) -> Command[Node]:
        iid, service = s["incident_id"], s.get("waiting_for", "")
        await self._status(iid, "queued", f"waiting for the lock on {service}")
        await _db(_update_incident, iid, waiting_for=service)
        return Command(goto="wait_lock")

    async def _wait_lock(self, s: IncidentState) -> Command[Node]:
        """The plan was made for a service that the lock's holder may have changed since. Then the plan is not run as
        it is: after a rollback, a second one brings the bad version back (found by replay, P5-T3)."""
        service, behind = s.get("waiting_for", ""), s.get("waiting_behind", "")
        interrupt({"type": "lock", "service": service})
        if behind and not await _db(executor.changed, behind, service):
            return Command(goto="policy_check")
        for name in dict.fromkeys((self._root(s), self._signal(s).service)):
            now = await self.ports.tools.call(
                "get_current_metrics", {"service": name, "window_minutes": verifier.RECENT_MINUTES}
            )
            if not verifier.healthy(name, now):
                return Command(goto="investigate")
        who = f"incident {behind[:8]}" if behind else "another incident"
        return Command(update={"outcome": f"{service} is healthy again after the fix of {who}"}, goto="resolve")

    async def _request_approval(self, s: IncidentState) -> Command[Node]:
        iid = s["incident_id"]
        idx = s.get("plan_index", 0)
        plan = Plan.model_validate(s["plans"][idx])
        approval_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{iid}/{s.get('run', 0)}/{s.get('attempts', 0)}/{idx}"))
        await _db(_request_approval, approval_id, iid, plan, self.ports.clock.now())
        await self._status(iid, "awaiting_approval", plan.title)
        await scribe.announce(
            self.ports,
            iid,
            "approval",
            f"Approval needed ({plan.tier}): {plan.title}",
            plan=plan,
            approval_id=approval_id,
        )
        return Command(update={"approval_id": approval_id}, goto="await_approval")

    async def _await_approval(self, s: IncidentState) -> Command[Node]:
        answer = interrupt({"type": "approval", "approval_id": s.get("approval_id")})
        answer = answer if isinstance(answer, dict) else {"approved": bool(answer)}
        if answer.get("approved"):
            return Command(update={"human_plan": True}, goto="execute")
        rejected = [*(s.get("rejected") or []), s.get("plan_index", 0)]
        remaining = [i for i in range(len(s.get("plans") or [])) if i not in rejected]
        if remaining:
            return Command(
                update={"rejected": rejected, "plan_index": remaining[0], "human_plan": False}, goto="policy_check"
            )
        how = "timed out" if answer.get("timeout") else f"rejected by {answer.get('by', 'a human')}"
        oncall = await self.ports.tools.call("get_on_call_engineer", {})
        who = oncall.get("name") or oncall.get("on_call") or "the on-call engineer"
        return Command(
            update={"rejected": rejected, "escalation": f"Approval {how}; no other plan. Paging {who}."},
            goto="escalate",
        )

    async def _execute(self, s: IncidentState) -> Command[Node]:
        iid, idx = s["incident_id"], s.get("plan_index", 0)
        await self._status(iid, "executing")
        plan = Plan.model_validate(s["plans"][idx])
        attempts = int(s.get("attempts", 0)) + 1
        keyed = [(f"{iid}/{s.get('run', 0)}/{attempts}/{idx}/{i}", a) for i, a in enumerate(plan.actions)]
        problem = await executor.preflight(keyed, self.ports)
        if problem:
            await _db(_decision, iid, "executor", {"preflight": problem}, 0.0)
            return Command(update={"attempts": attempts, "escalation": problem}, goto="escalate")
        results = []
        for key, action in keyed:
            r = await executor.run(action, key, iid, self.ports)
            results.append(r.model_dump(mode="json"))
            if not r.ok:
                break
        await _db(_decision, iid, "executor", results, 1.0 if all(r["ok"] for r in results) else 0.0)
        update = {"attempts": attempts, "results": results, "human_plan": False}
        bad = next((r for r in results if not r["ok"]), None)
        if bad:
            err = str(bad["output"].get("error") or bad["output"])[:200]
            return Command(update={**update, "escalation": f"{bad['tool']} failed: {err}"}, goto="escalate")
        return Command(update=update, goto="verify")

    async def _verify(self, s: IncidentState) -> Command[Node]:
        iid, root, idx = s["incident_id"], self._root(s), s.get("plan_index", 0)
        await self._status(iid, "verifying")
        plan = Plan.model_validate(s["plans"][idx])
        before = Signal.model_validate(s.get("root_signal") or s["signal"])
        v = await verifier.verify(plan, before, root, self.ports, self.policy.verify_recheck_seconds)
        await _db(_decision, iid, "verifier", v.model_dump(mode="json"), 1.0 if v.recovered else 0.0)
        update: dict[str, Any] = {"verification": v.model_dump(mode="json")}
        if v.recovered:
            return Command(update={**update, "outcome": f"{plan.title}: {v.reason}"}, goto="resolve")
        if v.unknown:  # cannot tell whether it worked: a human checks rather than another fix on top
            update["escalation"] = f"Could not verify {plan.title}: {v.reason}. Telemetry degraded."
            return Command(update=update, goto="escalate")
        update["tried"] = [*(s.get("tried") or []), plan.model_dump(mode="json")]
        if plan.rollback:  # the fix did not help: put back what it changed before trying anything else
            key = f"{iid}/{s.get('run', 0)}/{s.get('attempts', 0)}/{idx}/undo"
            undo = await executor.run(plan.rollback, key, iid, self.ports)
            await _db(emit_incident_event, iid, "undo", undo.model_dump(mode="json"))
            if not undo.ok:
                err = str(undo.output.get("error") or undo.output)[:200]
                update["escalation"] = f"{plan.title} did not work and undoing it failed: {err}"
                return Command(update=update, goto="escalate")
        diagnosis = Diagnosis.model_validate(s["diagnosis"])
        h = diagnosis.hypotheses[plan.hypothesis] if plan.hypothesis < len(diagnosis.hypotheses) else None
        tried = [Plan.model_validate(p) for p in update["tried"]]
        untried = [
            p
            for p in (Plan.model_validate(x) for x in s.get("plans") or [])
            if p.hypothesis == plan.hypothesis and all(p.actions != t.actions for t in tried)
        ]
        # One failed fix disproves its hypothesis only when no other fix for it is left: a restart that did not
        # cure a bad deploy says nothing about the rollback (live run, P3).
        if h and not untried:
            update["failed"] = [*(s.get("failed") or []), h.category]
        if int(s.get("attempts", 0)) >= self.policy.max_attempts:
            update["escalation"] = f"{self.policy.max_attempts} fixes tried, none worked; last: {v.reason}"
            return Command(update=update, goto="escalate")
        return Command(update=update, goto="investigate")

    async def _resolve(self, s: IncidentState) -> Command[Node]:
        iid = s["incident_id"]
        await _db(_update_incident, iid, fixed_at=self.ports.clock.now().isoformat())
        await self._status(iid, "resolved", s.get("outcome"))
        await _db(locks.release, iid)
        await scribe.announce(self.ports, iid, "resolved", f"Resolved: {s.get('outcome') or 'fixed'}")
        return Command(goto="postmortem")

    async def _postmortem(self, s: IncidentState) -> dict[str, Any]:
        await scribe.postmortem(self.ports, dict(s))
        return {}

    async def _escalate(self, s: IncidentState) -> Command[Node]:
        iid = s["incident_id"]
        reason = s.get("escalation") or "needs a human"
        await self._status(iid, "escalated", reason)
        await _db(locks.release, iid)
        await _db(_update_incident, iid, escalation=reason)
        await scribe.announce(self.ports, iid, "escalation", f"Escalated: {reason}", plans=s.get("plans") or [])
        return Command(goto="await_human")

    async def _await_human(self, s: IncidentState) -> Command[Node]:
        answer = interrupt({"type": "escalation", "reason": s.get("escalation"), "plans": len(s.get("plans") or [])})
        answer = answer if isinstance(answer, dict) else {}
        action = answer.get("action")
        if action == "plan" and isinstance(answer.get("plan"), int) and 0 <= answer["plan"] < len(s.get("plans") or []):
            return Command(update={"plan_index": answer["plan"], "human_plan": True}, goto="policy_check")
        if action in ("resolved", "fixed"):
            note = answer.get("note") or f"fixed by {answer.get('by', 'a human')}"
            return Command(update={"outcome": note}, goto="resolve")
        return Command(goto="await_human")

    async def _dismiss(self, s: IncidentState) -> dict[str, Any]:
        iid = s["incident_id"]
        t = TriageResult.model_validate(s["triage"])
        await self._status(iid, "dismissed", t.reason)
        # The label goes back to the detector (phase 4 trains on these).
        label = "maintenance" if t.maintenance else "false_positive"
        await _db(emit_incident_event, iid, "detector_label", {"service": s["signal"]["service"], "label": label})
        return {"outcome": f"dismissed: {t.reason}"}

    async def _group(self, s: IncidentState) -> dict[str, Any]:
        iid = s["incident_id"]
        parent = s["triage"]["parent_incident_id"]
        await self._status(iid, "grouped", f"part of incident {parent[:8]}")
        await _db(_update_incident, iid, parent_incident_id=parent)
        return {"outcome": f"grouped under {parent}"}


def _active_roots() -> list[dict[str, Any]]:
    """Open incidents: id and root service (Triage groups cascades under them). One not triaged yet has no root, only
    the service that alerted; it comes with its signal, so that Triage can check that it still fails. The last ones
    resolved come with ``fixed_at``: what depended on them is still settling."""
    db = SessionLocal()
    try:
        rows = db.query(Incident).filter(Incident.status.in_(ACTIVE_STATES)).order_by(Incident.detected_at).all()
        out = []
        for r in rows:
            meta = r.metadata_ or {}
            root = meta.get("root_service") or meta.get("service")
            if root and r.status not in ("detected", "triaged"):
                out.append({"id": r.id, "root_service": root, "fixing": r.status in ("executing", "verifying")})
            elif root and r.status == "detected" and meta.get("source") == "metrics" and meta.get("signal"):
                out.append({"id": r.id, "root_service": root, "signal": meta["signal"]})
        done = db.query(Incident).filter(Incident.status == "resolved").order_by(Incident.resolved_at.desc()).limit(20)
        for r in done:
            meta = r.metadata_ or {}
            if meta.get("fixed_at"):
                root = meta.get("root_service") or meta.get("service")
                out.append({"id": r.id, "root_service": root, "fixed_at": meta["fixed_at"]})
        return out
    finally:
        db.close()


def _status_of(incident_id: str) -> str | None:
    db = SessionLocal()
    try:
        inc = db.get(Incident, incident_id)
        return str(inc.status) if inc else None
    finally:
        db.close()


def _get_meta(incident_id: str) -> dict[str, Any] | None:
    db = SessionLocal()
    try:
        inc = db.get(Incident, incident_id)
        return dict(inc.metadata_ or {}) if inc else None
    finally:
        db.close()


# --- the process-wide Commander (the backend app opens it on startup) ---------------------------------------

_current: Commander | None = None


def current() -> Commander | None:
    return _current


def install(commander: Commander | None) -> None:
    global _current
    _current = commander
