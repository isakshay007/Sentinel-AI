"""
SentinelAI — Watcher loop: the detector in front of the Incident Commander.

Every poll it checks each demo service: liveness from the Kubernetes API first (a Deployment with no available
replica is down at once), then error rate, p95 latency, CPU, memory and restarts from Google Cloud
(backend.telemetry). An anomaly seen on CONSECUTIVE_THRESHOLD polls in a row, a down service, or a running
service whose telemetry has vanished for MISSING_THRESHOLD polls becomes a ``Signal``; the Commander
(agents/commander.py) takes it from there.

A service that already has an active incident raises no second one; one resolved within the policy's reopen window
is reopened instead (situation 11). Latency, errors and restarts are read over five minutes, which hold an outage for
minutes after it ended, so an alert on them must also show in the last RECENT_MINUTES: without that the Watcher
reopened incidents its own fix had just solved (found by replay, P5-T3). Which of several anomalous services is the cause is Triage's call: each
signal lists the other services anomalous in the same poll.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from agents.commander import Commander
from agents.schemas import Signal
from agents.verifier import RECENT_MINUTES, grew, steady_memory
from backend import slo, telemetry
from backend.database import SessionLocal
from backend.detection import check as check_anomalies  # the champion ML detector (P4-T3)
from backend.incident_service import ACTIVE_STATES
from backend.models import Incident
from backend.telemetry import SERVICES, get_all_services_health, get_service_health

logger = logging.getLogger(__name__)

POLL_INTERVAL = int(os.getenv("WATCHER_POLL_INTERVAL", "15"))  # seconds
INITIAL_DELAY = 15  # brief wait after startup before the first poll
STARTUP_GRACE_SECONDS = int(os.getenv("WATCHER_STARTUP_GRACE", "90"))  # ignore liveness for N s after start
CONSECUTIVE_THRESHOLD = 2  # anomalous polls in a row before a signal
WINDOWED = ("response_time_ms", "error_rate", "restarts")  # the metrics that look back five minutes
MISSING_THRESHOLD = 4  # polls with no telemetry from a running service before "observability degraded"

_anomaly_streak: dict[str, int] = {svc: 0 for svc in SERVICES}
_missing_streak: dict[str, int] = {svc: 0 for svc in SERVICES}
_first_bad: dict[str, datetime] = {}  # the first bad minute of the current streak
_starting: set[str] = set()  # services whose signal is being handed to the Commander
_last_check: str | None = None
_process_began = time.monotonic()


# =============================================================================
# LIVENESS
# =============================================================================


def _down(service: str) -> dict[str, Any]:
    return {
        "service": service,
        "anomalies": [{"metric": "up", "value": 0, "threshold": 1, "severity": "critical"}],
        "worst_severity": "critical",
        "detection_metrics": {"status": "down", "up": 0},
    }


async def _replicas(service: str) -> tuple[int, int] | None:
    from mcp_servers.k8s_server import replica_counts

    try:
        return await asyncio.to_thread(replica_counts, service)
    except Exception as exc:
        logger.debug("[WATCHER_LOOP] %s liveness unavailable: %s", service, exc)
        return None


async def _check_service_liveness(service: str) -> dict[str, Any] | None:
    """Liveness from the Kubernetes API: the Deployment wants replicas and has none available.

    Metrics reach Managed Prometheus a minute or two late, and a service with no pods emits no spans, so the
    API is the fast and direct signal. None if it is up or the API cannot be read (the metric checks still run).
    """
    counts = await _replicas(service)
    return _down(service) if counts is not None and counts[0] == 0 and counts[1] > 0 else None


async def _still_there(anomaly: dict[str, Any]) -> bool:
    """Whether an anomaly is over its limit in the last RECENT_MINUTES as well, not only in the outage before them.

    Memory below its limit counts only while it grows. Yes when it cannot tell: a failed read, a metric that does not look back, or no request answered in the short
    window (telemetry says 0 ms then), which a service that hangs looks like."""
    found = anomaly.get("anomalies") or []
    if steady_memory(found, telemetry.thresholds(anomaly["service"])["memory_percent"]):
        try:
            history = await telemetry.get_metric_history(anomaly["service"], "memory_percent", 6)
        except Exception as exc:
            logger.warning("[WATCHER_LOOP] memory of %s unreadable: %s", anomaly["service"], exc)
            return True
        return not history["values"] or grew(history["values"], by=0.75)
    if not found or any(a.get("metric") not in WINDOWED or a.get("threshold") is None for a in found):
        return True
    try:
        now = await get_service_health(anomaly["service"], RECENT_MINUTES)
    except Exception as exc:
        logger.warning("[WATCHER_LOOP] last minutes of %s unreadable: %s", anomaly["service"], exc)
        return True
    silent = not now.get("response_time_ms")
    return any(
        (silent and a["metric"] != "restarts") or float(now.get(a["metric"]) or 0.0) >= float(a["threshold"])
        for a in found
    )


# =============================================================================
# INCIDENT LOOKUPS
# =============================================================================


def get_open_incident_for_service(service: str) -> Incident | None:
    """The newest active incident (any state that is not done) for the service, or the active incident its
    latest alert was grouped under: a symptom already part of an open cascade raises nothing new."""
    db = SessionLocal()
    try:
        rows = db.query(Incident).filter(Incident.status.in_(ACTIVE_STATES)).order_by(Incident.detected_at.desc()).all()
        for inc in rows:
            meta = inc.metadata_ or {}
            if service in (meta.get("service"), meta.get("root_service")):
                db.expunge(inc)
                return inc
        active = {inc.id: inc for inc in rows}
        grouped = db.query(Incident).filter(Incident.status == "grouped").order_by(Incident.detected_at.desc()).all()
        for g in grouped:
            meta = g.metadata_ or {}
            if meta.get("service") == service:
                parent = active.get(str(meta.get("parent_incident_id")))
                if parent is not None:
                    db.expunge(parent)
                    return parent
                break  # its newest grouping is over: nothing open for it
    finally:
        db.close()
    return None


def recently_resolved(service: str, now: datetime | None = None, minutes: int = 30) -> Incident | None:
    """An incident for the service resolved less than ``minutes`` ago."""
    now = now or datetime.now(UTC)
    since = (now - timedelta(minutes=minutes)).replace(tzinfo=None)
    db = SessionLocal()
    try:
        rows = (
            db.query(Incident)
            .filter(Incident.status == "resolved", Incident.resolved_at.isnot(None), Incident.resolved_at >= since)
            .order_by(Incident.resolved_at.desc())
            .all()
        )
        for inc in rows:
            if (inc.metadata_ or {}).get("service") == service:
                db.expunge(inc)
                return inc
    finally:
        db.close()
    return None


def _as_time(minute: Any) -> datetime:
    if isinstance(minute, str):
        minute = datetime.fromisoformat(minute)
    if not isinstance(minute, datetime):
        return datetime.now(UTC)
    return minute if minute.tzinfo else minute.replace(tzinfo=UTC)


def to_signal(anomaly: dict[str, Any], related: list[str], source: str = "metrics") -> Signal:
    worst = anomaly.get("worst_severity", "warning")
    return Signal(
        service=anomaly["service"],
        source=source,  # type: ignore[arg-type]  # one of the Signal sources by construction
        severity="critical" if worst == "critical" else "high",
        anomalies=anomaly.get("anomalies", []),
        metrics=anomaly.get("detection_metrics", {}),
        summary=", ".join(f"{a['metric']}={a['value']}" for a in anomaly.get("anomalies", [])),
        related=[s for s in related if s != anomaly["service"]],
    )


async def hand_over(commander: Commander, signal: Signal) -> str | None:
    """Give the signal to the Commander unless the service already has an incident. Returns the incident id."""
    service = signal.service
    if service in _starting:
        return None
    active = await asyncio.to_thread(get_open_incident_for_service, service)
    if active is not None:
        return None
    _starting.add(service)
    try:
        minutes = commander.policy.reopen_minutes
        earlier = await asyncio.to_thread(recently_resolved, service, None, minutes)
        if earlier is not None:
            logger.info("[WATCHER_LOOP] %s is back within %d min: reopening %s", service, minutes, earlier.id[:8])
            await commander.reopen(earlier.id, signal)
            return earlier.id
        logger.info("[WATCHER_LOOP] signal for %s (%s): %s", service, signal.source, signal.summary)
        slo.detected(_first_bad.get(service) or datetime.now(UTC))
        return await commander.start(signal)
    finally:
        _starting.discard(service)


# =============================================================================
# ONE POLL
# =============================================================================


async def poll(commander: Commander, in_grace: bool = False, standby: bool = False) -> list[Signal]:
    """Check every service once and hand each confirmed signal to the Commander (in the background). ``standby``: only
    look, another instance has the Watcher's lease (agents/leases.py)."""
    global _last_check
    _last_check = datetime.now(UTC).isoformat()
    confirmed: list[tuple[dict[str, Any], str]] = []
    try:
        health = {h["service"]: h for h in await get_all_services_health()}
    except Exception as e:
        logger.warning("[WATCHER_LOOP] telemetry unavailable: %s", e)
        health = {}
    readable = any(h.get("status") != "unknown" for h in health.values())
    judged = unjudged = 0  # services the detector could and could not look at

    for service in SERVICES:
        down = await _check_service_liveness(service)
        if down is not None:
            _first_bad[service] = datetime.now(UTC)  # the Kubernetes API answers for this moment
            if not in_grace:
                confirmed.append((down, "liveness"))
            _anomaly_streak[service] = 0
            continue
        h = health.get(service)
        if h is not None and h.get("status") == "unknown":
            counts = await _replicas(service)
            _missing_streak[service] = _missing_streak.get(service, 0) + 1 if counts and counts[0] > 0 else 0
            if _missing_streak[service] >= MISSING_THRESHOLD:
                confirmed.append(
                    (
                        {
                            "service": service,
                            "anomalies": [],
                            "worst_severity": "warning",
                            "detection_metrics": h,
                        },
                        "missing_telemetry",
                    )
                )
            continue
        _missing_streak[service] = 0
        try:
            anomaly = await check_anomalies(service)
        except Exception as e:
            logger.warning("[WATCHER_LOOP] check_anomalies failed for %s: %s", service, e)
            _anomaly_streak[service] = 0
            unjudged += 1
            continue
        judged += 1
        if anomaly is None:
            _anomaly_streak[service] = 0
            continue
        _anomaly_streak[service] = _anomaly_streak.get(service, 0) + 1
        if _anomaly_streak[service] == 1:
            _first_bad[service] = _as_time(anomaly.get("minute"))
        if _anomaly_streak[service] >= CONSECUTIVE_THRESHOLD:
            if await _still_there(anomaly):
                confirmed.append((anomaly, "metrics"))
            else:
                _first_bad[service] = _as_time(anomaly.get("minute"))  # only the tail of what is over: not bad yet

    slo.polled(complete=readable and judged >= unjudged)
    related = [a["service"] for a, _ in confirmed]
    signals = [to_signal(a, related, source) for a, source in confirmed]
    for sig in [] if standby else signals:
        if sig.source == "missing_telemetry":
            sig.summary = f"{sig.service} is running but has sent no metrics for {MISSING_THRESHOLD} polls"
        commander.spawn(hand_over(commander, sig))
    return signals


async def watcher_loop(commander: Commander, standby: bool = False) -> None:
    """Poll forever."""
    logger.info(
        "WatcherLoop starting%s with POLL_INTERVAL=%ss, services=%s, startup_grace=%ss",
        " on standby" if standby else "",
        POLL_INTERVAL,
        ", ".join(SERVICES),
        STARTUP_GRACE_SECONDS,
    )
    await asyncio.sleep(INITIAL_DELAY)
    while True:
        await poll(commander, (time.monotonic() - _process_began) < STARTUP_GRACE_SECONDS, standby)
        await asyncio.sleep(POLL_INTERVAL)
