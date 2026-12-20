"""
SentinelAI — Watcher Loop

Always-on monitoring loop that replaces manual "Run Scenario" triggering.
Periodically polls Prometheus for anomalies and, when one is confirmed,
runs the full Watcher → Diagnostician → Strategist pipeline and registers
any required approvals.

Changes from original:
  - Added direct HTTP liveness checks per service (catches dead containers
    that emit no Prometheus metrics, fixing kill_service detection)
  - Added direct Redis PING check every cycle (replaces fragile multi-service
    anomaly heuristic, fixing cache_failure detection)
  - Liveness failures bypass the consecutive-streak threshold for immediate
    pipeline triggering
"""

import asyncio
import logging
import os
import time
from datetime import UTC, datetime

import httpx
import redis as redis_lib

import docker
from backend.background import spawn
from backend.database import SessionLocal
from backend.models import Incident
from backend.prometheus_client import SERVICES, check_anomalies

logger = logging.getLogger(__name__)

POLL_INTERVAL = int(os.getenv("WATCHER_POLL_INTERVAL", "15"))  # seconds
INITIAL_DELAY = 15  # brief wait for Prometheus to have data after startup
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

DEPENDENCIES: dict[str, list[str]] = {
    "api-gateway": ["user-service", "payment-service", "redis"],
    "payment-service": ["redis"],
    "user-service": ["redis"],
}

# Ports for direct HTTP health checks (must match each service's EXPOSE/listen port)
# api-gateway listens on 8003 per docker-compose / services/api-gateway
SERVICE_PORTS: dict[str, int] = {
    "user-service": 8001,
    "payment-service": 8002,
    "api-gateway": 8003,
}


# =============================================================================
# LIVENESS CHECKS
# =============================================================================


async def _check_service_liveness(service: str) -> dict | None:
    """Direct HTTP health check for a service.

    When a container is dead/unresponsive, Prometheus has no fresh data and
    check_anomalies() returns None (= healthy).  This function catches that
    gap by hitting the /health endpoint directly.

    Returns an anomaly dict if the service is DOWN, or None if healthy.
    """
    port = SERVICE_PORTS.get(service)
    if port is None:
        return None  # Not a service we can health-check (e.g. redis)

    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"http://{service}:{port}/health")
            if resp.status_code == 200:
                return None  # Healthy
    except Exception as exc:  # connection refused / timeout / DNS failure = service is down
        logger.debug("[WATCHER_LOOP] %s health check failed: %s", service, exc)

    return {
        "service": service,
        "anomalies": [
            {"metric": "up", "value": 0, "threshold": 1, "severity": "critical"},
        ],
        "worst_severity": "critical",
        "detection_metrics": {"status": "down", "up": 0},
    }


async def _check_redis_liveness() -> bool:
    """Direct Redis PING.  Returns True if reachable, False otherwise."""
    try:
        r = redis_lib.Redis(
            host="redis",
            port=6379,
            socket_timeout=2,
            socket_connect_timeout=2,
        )
        r.ping()
        r.close()
        return True
    except Exception:
        return False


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
    from backend.approval import add_approval_request
    from backend.database import SessionLocal
    from backend.incident_service import (
        mark_investigating_if_open,
        transition_incident_status,
    )
    from backend.models import Incident

    logger.info("WatcherLoop: starting full pipeline for service=%s", service)
    logger.info("[DEMO] Pipeline started | service=%s | reason=%s", service, anomaly.get("worst_severity", "anomaly"))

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
    Monitor a service after remediation. If it is healthy for VERIFICATION_CHECKS
    consecutive polls, log success and, if the service was scaled up, scale back to 1.
    """
    healthy_count = 0
    for _ in range(VERIFICATION_CHECKS * 2):
        await asyncio.sleep(POLL_INTERVAL)
        anomaly = await check_anomalies(service)
        if anomaly is None:
            healthy_count += 1
            if healthy_count >= VERIFICATION_CHECKS:
                try:
                    client = docker.from_env()
                    containers = client.containers.list(filters={"name": f"sentinel-{service}"})
                    if len(containers) > 1:
                        logger.info("Scaling %s back to 1 replica after verified remediation", service)
                        import subprocess

                        await asyncio.to_thread(
                            subprocess.run,
                            ["docker-compose", "up", "-d", "--scale", f"{service}=1"],
                            check=False,
                        )
                except Exception:
                    logger.exception("Failed to scale %s back to 1 replica", service)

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
            # NEW: Direct liveness check (catches dead containers that emit no
            # Prometheus metrics, so check_anomalies would return None = healthy)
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
                        dep for dep in DEPENDENCIES[service] if get_open_incident_for_service(dep)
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

        # ------------------------------------------------------------------
        # NEW: Direct Redis health check every cycle
        # Replaces the old multi-service anomaly heuristic that required 2+
        # services to be anomalous simultaneously AND the Docker container
        # to show as not running — a race condition that caused cache_failure
        # detection timeouts.
        # ------------------------------------------------------------------
        redis_alive = await _check_redis_liveness()
        if not redis_alive and "redis" not in _pipeline_running:
            try:
                if not get_open_incident_for_service("redis"):
                    affected = [s for s in SERVICES]
                    logger.info(
                        "[WATCHER_LOOP] Redis PING failed — triggering cache_failure pipeline. Affected services: %s",
                        affected,
                    )
                    _pipeline_running.add("redis")

                    async def _runner_cache(affected_svcs=affected):
                        try:
                            await _run_full_pipeline_for_service(
                                "redis",
                                {
                                    "service": "redis",
                                    "anomalies": [
                                        {
                                            "metric": "up",
                                            "value": 0,
                                            "threshold": 1,
                                            "severity": "critical",
                                        }
                                    ],
                                    "worst_severity": "critical",
                                    "detection_metrics": {
                                        "status": "down",
                                        "affected_services": affected_svcs,
                                    },
                                },
                            )
                        finally:
                            _pipeline_running.discard("redis")
                            for s in affected_svcs:
                                _anomaly_streak[s] = 0

                    spawn(_runner_cache())
            except Exception as e:
                logger.warning("[WATCHER_LOOP] Redis liveness/dedup check failed: %s", e)
        # ------------------------------------------------------------------
        # END Redis check
        # ------------------------------------------------------------------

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
