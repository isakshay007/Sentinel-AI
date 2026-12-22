"""
SentinelAI — Watcher Loop

Always-on monitoring loop. Every poll it checks each demo service: first liveness from the Kubernetes API
(a Deployment with no available replica), then error rate, p95 latency, CPU and memory from Google Cloud
(backend.telemetry). A confirmed anomaly runs the Watcher → Diagnostician → Strategist pipeline and registers
any approvals. Liveness failures skip the consecutive-anomaly threshold; a service whose dependency already
has an incident or a running pipeline is treated as a cascade.
"""

import asyncio
import logging
import os
import time
from datetime import UTC, datetime

from backend.background import spawn
from backend.database import SessionLocal
from backend.models import Incident
from backend.telemetry import SERVICES, check_anomalies

logger = logging.getLogger(__name__)

POLL_INTERVAL = int(os.getenv("WATCHER_POLL_INTERVAL", "15"))  # seconds
INITIAL_DELAY = 15  # brief wait after startup before the first poll
STARTUP_GRACE_SECONDS = int(
    os.getenv("WATCHER_STARTUP_GRACE", "90")
)  # ignore liveness failures for N sec after loop start
CONSECUTIVE_THRESHOLD = 2  # require N consecutive anomalous checks before alerting
VERIFICATION_CHECKS = 3
HEALTHY_RESOLVE_STREAK = 3  # consecutive healthy polls before auto-resolving

_anomaly_streak: dict[str, int] = {svc: 0 for svc in SERVICES}
_healthy_streak: dict[str, int] = {svc: 0 for svc in SERVICES}
_cooldown: dict[str, int] = {}  # service → remaining cooldown cycles
_pipeline_running: set[str] = set()
_last_check: str | None = None

# What each demo service calls (OpenTelemetry Demo architecture). When a service it depends on already has an
# incident or a running pipeline, its own symptoms are treated as a cascade and not investigated twice.
DEPENDENCIES: dict[str, list[str]] = {
    "frontend-proxy": ["frontend"],
    "frontend": ["ad", "cart", "checkout", "currency", "product-catalog", "recommendation", "shipping"],
    "checkout": ["cart", "currency", "email", "payment", "product-catalog", "shipping"],
    "cart": ["valkey-cart"],
    "recommendation": ["product-catalog"],
    "shipping": ["quote"],
}


# =============================================================================
# LIVENESS CHECKS
# =============================================================================


def _down(service: str) -> dict:
    return {
        "service": service,
        "anomalies": [
            {"metric": "up", "value": 0, "threshold": 1, "severity": "critical"},
        ],
        "worst_severity": "critical",
        "detection_metrics": {"status": "down", "up": 0},
    }


async def _check_service_liveness(service: str) -> dict | None:
    """Liveness from the Kubernetes API: the Deployment has no available replica.

    Metrics reach Managed Prometheus a minute or two late, and a service with no pods emits no spans, so the
    API is the fast and direct signal. Returns an anomaly dict if the service is down, None if it is up or
    the API cannot be read (the metric checks still run).
    """
    from mcp_servers.k8s_server import replica_counts

    try:
        available, _desired = await asyncio.to_thread(replica_counts, service)
    except Exception as exc:
        logger.debug("[WATCHER_LOOP] %s liveness unavailable: %s", service, exc)
        return None
    return _down(service) if available == 0 else None


# =============================================================================
# PIPELINE RUNNER
# =============================================================================


async def _run_full_pipeline_for_service(service: str, anomaly: dict) -> None:
    """
    Run full pipeline (Watcher → Diagnostician → Strategist) for a service,
    then persist results and register approvals. This mirrors the previous
    /api/run-scenario implementation but triggered automatically.
    """
    from agents.diagnostician_db import persist_diagnostician_result
    from agents.strategist import full_pipeline
    from agents.strategist_db import persist_strategist_result
    from agents.watcher_db import persist_watcher_result
    from backend import llm
    from backend.approval import add_approval_request
    from backend.database import SessionLocal
    from backend.incident_service import (
        mark_investigating_if_open,
        record_llm_usage,
        transition_incident_status,
    )
    from backend.models import Incident

    logger.info("WatcherLoop: starting full pipeline for service=%s", service)
    logger.info("[DEMO] Pipeline started | service=%s | reason=%s", service, anomaly.get("worst_severity", "anomaly"))

    with llm.track() as usage:
        result = await full_pipeline(service, None, detection_context=anomaly)
    watcher = result.get("watcher", {}) or {}
    diag = result.get("diagnostician")
    strat = result.get("strategist")

    # Persist watcher (incident + decision + audits)
    try:
        persist_watcher_result(watcher, service, None)
    except Exception as e:
        logger.exception("WatcherLoop: failed to persist watcher result: %s", e)
        return

    incident_id_for_log = watcher.get("incident_id") or (strat.get("incident_id") if strat else None)
    if incident_id_for_log:
        logger.info(
            "[DEMO] Watcher | incident_id=%s | severity=%s", incident_id_for_log[:8], watcher.get("severity", "?")
        )

    # Persist diagnostician if we got a diagnosis
    if diag:
        try:
            persist_diagnostician_result(diag)
        except Exception:
            logger.exception("WatcherLoop: failed to persist diagnostician result")

    # Persist strategist and register pending actions for approval UI
    incident_id = watcher.get("incident_id") or (strat.get("incident_id") if strat else None)
    if incident_id:
        record_llm_usage(incident_id, usage.as_dict())
        logger.info("[DEMO] LLM usage | incident_id=%s | %s", incident_id[:8], usage.as_dict())
    pending_count = 0
    if strat:
        try:
            persist_strategist_result(strat)
        except Exception:
            logger.exception("WatcherLoop: failed to persist strategist result")

        if incident_id:
            pending_count = len(strat.get("pending_actions", []))
            if pending_count == 0:
                transition_incident_status(incident_id, "resolved")
            else:
                mark_investigating_if_open(incident_id)

        for action in strat.get("pending_actions", []):
            add_approval_request(
                incident_id=incident_id or "",
                agent_name="strategist",
                action=action.get("action", ""),
                tool=action.get("tool", ""),
                tool_args=action.get("tool_args", {}),
                risk_level=action.get("risk_level", "risky"),
                service=action.get("tool_args", {}).get("service", service),
                id=action.get("approval_id"),
            )

    # Structured log
    final_status = "N/A"
    if incident_id_for_log:
        db = SessionLocal()
        try:
            inc = db.query(Incident).filter(Incident.id == incident_id_for_log).first()
            final_status = inc.status if inc else "N/A"
        except Exception:
            logger.exception("WatcherLoop: failed to read incident status for log")
        finally:
            db.close()

    logger.info(
        "WatcherLoop pipeline complete: incident_id=%s final_status=%s pending_approvals=%s",
        incident_id_for_log,
        final_status,
        pending_count,
    )
    short_id = (incident_id_for_log or "")[:8]
    logger.info(
        "[DEMO] Pipeline done | incident_id=%s | status=%s | pending_approvals=%s",
        short_id,
        final_status,
        pending_count,
    )


def get_open_incident_for_service(service: str) -> Incident | None:
    """Return the first open/investigating incident for a given service, if any."""
    db = SessionLocal()
    try:
        rows = (
            db.query(Incident)
            .filter(Incident.status.in_(("open", "investigating")))
            .order_by(Incident.detected_at.desc())
            .all()
        )
        for inc in rows:
            meta = inc.metadata_ or {}
            if str(meta.get("service")) == service:
                return inc
    finally:
        db.close()
    return None


async def verify_remediation(service: str, incident_id: str) -> bool:
    """
    Monitor a service after remediation: verified when it is healthy for VERIFICATION_CHECKS consecutive
    polls. Replica counts are left as the approved action set them (P3's Verifier decides on scaling back).
    """
    healthy_count = 0
    for _ in range(VERIFICATION_CHECKS * 2):
        await asyncio.sleep(POLL_INTERVAL)
        anomaly = await check_anomalies(service)
        if anomaly is None:
            healthy_count += 1
            if healthy_count >= VERIFICATION_CHECKS:
                logger.info("Remediation verified for %s incident=%s", service, incident_id)
                return True
        else:
            healthy_count = 0

    logger.warning("%s still anomalous after remediation for incident %s", service, incident_id)
    return False


# =============================================================================
# MAIN LOOP
# =============================================================================


async def watcher_loop() -> None:
    """
    Always-on loop that checks each service for anomalies and triggers
    the full agent pipeline when anomalies persist.
    """
    global _last_check
    _loop_start = time.monotonic()

    logger.info(
        "WatcherLoop starting with POLL_INTERVAL=%ss, services=%s, startup_grace=%ss",
        POLL_INTERVAL,
        ", ".join(SERVICES),
        STARTUP_GRACE_SECONDS,
    )

    await asyncio.sleep(INITIAL_DELAY)

    while True:
        _last_check = datetime.now(UTC).isoformat()

        for service in SERVICES:
            # Post-pipeline cooldown — skip 1 cycle after completion
            if _cooldown.get(service, 0) > 0:
                _cooldown[service] -= 1
                continue

            # ------------------------------------------------------------------
            # Liveness first: a Deployment with no available replica emits no
            # spans, so the metric checks alone would see it late or not at all
            # ------------------------------------------------------------------
            liveness_fail = await _check_service_liveness(service)
            if liveness_fail is not None:
                # During startup grace, do not trigger pipeline (services may not be ready yet)
                if (time.monotonic() - _loop_start) < STARTUP_GRACE_SECONDS:
                    logger.debug(
                        "[WATCHER_LOOP] %s health check failed — inside startup grace, skipping",
                        service,
                    )
                    continue
                logger.warning(
                    "[WATCHER_LOOP] %s FAILED health check — treating as critical",
                    service,
                )
                _healthy_streak[service] = 0
                _anomaly_streak[service] = 0

                # Still respect dedup: skip if open incident exists
                try:
                    if get_open_incident_for_service(service):
                        continue
                except Exception as e:
                    logger.warning("[WATCHER_LOOP] DB dedup check failed for %s: %s", service, e)
                    continue

                if service not in _pipeline_running:
                    logger.info(
                        "[WATCHER_LOOP] TRIGGERING PIPELINE for DOWN service=%s",
                        service,
                    )
                    _pipeline_running.add(service)

                    # Use default args to capture current values (closure fix)
                    async def _runner_down(svc=service, a=liveness_fail):
                        try:
                            await _run_full_pipeline_for_service(svc, a)
                            logger.info("[WATCHER_LOOP] Pipeline completed for DOWN service=%s", svc)
                        except Exception as exc:
                            logger.error("[WATCHER_LOOP] Pipeline FAILED for %s: %s", svc, exc)
                        finally:
                            _pipeline_running.discard(svc)
                            _anomaly_streak[svc] = 0
                            _cooldown[svc] = 1

                    spawn(_runner_down())
                continue
            # ------------------------------------------------------------------
            # END liveness check
            # ------------------------------------------------------------------

            try:
                anomaly = await check_anomalies(service)
            except Exception as e:
                logger.exception("WatcherLoop: check_anomalies failed for %s: %s", service, e)
                _anomaly_streak[service] = 0
                continue

            if anomaly is None:
                _anomaly_streak[service] = 0
                _healthy_streak[service] = _healthy_streak.get(service, 0) + 1

                # Auto-resolve when healthy for N consecutive polls
                if _healthy_streak[service] >= HEALTHY_RESOLVE_STREAK:
                    try:
                        open_inc = get_open_incident_for_service(service)
                        if open_inc:
                            from backend.incident_service import transition_incident_status

                            resolved = transition_incident_status(open_inc.id, "resolved")
                            if resolved:
                                logger.info(
                                    "[WATCHER_LOOP] Auto-resolved incident %s for service=%s (healthy for %d polls)",
                                    open_inc.id[:12],
                                    service,
                                    _healthy_streak[service],
                                )
                    except Exception as e:
                        logger.warning("[WATCHER_LOOP] auto-resolve DB check failed for %s: %s", service, e)
                continue

            # Anomaly detected — reset healthy streak
            _healthy_streak[service] = 0
            _anomaly_streak[service] = _anomaly_streak.get(service, 0) + 1
            logger.info(
                "WatcherLoop: anomaly on %s, streak=%s, worst_severity=%s",
                service,
                _anomaly_streak[service],
                anomaly.get("worst_severity"),
            )

            # Cascading failure deduplication
            try:
                if service in DEPENDENCIES:
                    upstream_with_incidents = [
                        dep
                        for dep in DEPENDENCIES[service]
                        if dep in _pipeline_running or get_open_incident_for_service(dep)
                    ]
                    if upstream_with_incidents:
                        logger.info(
                            "WatcherLoop: skipping %s — upstream %s has open incident(s) (cascading failure)",
                            service,
                            upstream_with_incidents,
                        )
                        _anomaly_streak[service] = 0
                        continue

                # Dedup — skip if open incident already exists for this service
                if get_open_incident_for_service(service):
                    continue
            except Exception as e:
                logger.warning("[WATCHER_LOOP] DB dedup check failed for %s: %s", service, e)
                continue

            if _anomaly_streak[service] >= CONSECUTIVE_THRESHOLD and service not in _pipeline_running:
                logger.info(
                    "[WATCHER_LOOP] TRIGGERING PIPELINE for service=%s streak=%d", service, _anomaly_streak[service]
                )
                _pipeline_running.add(service)

                async def _runner(svc=service, a=anomaly):
                    try:
                        await _run_full_pipeline_for_service(svc, a)
                        logger.info("[WATCHER_LOOP] Pipeline completed for service=%s", svc)
                    except Exception as exc:
                        logger.error("[WATCHER_LOOP] Pipeline FAILED for service=%s error=%s", svc, exc)
                    finally:
                        _pipeline_running.discard(svc)
                        _anomaly_streak[svc] = 0
                        _cooldown[svc] = 1

                spawn(_runner())
            elif service in _pipeline_running:
                pass

        await asyncio.sleep(POLL_INTERVAL)


__all__ = [
    "INITIAL_DELAY",
    "POLL_INTERVAL",
    "SERVICES",
    "_anomaly_streak",
    "_cooldown",
    "_healthy_streak",
    "_last_check",
    "watcher_loop",
]
