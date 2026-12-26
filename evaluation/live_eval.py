"""
SentinelAI — Live Evaluation Pipeline

End-to-end evaluation on the OpenTelemetry Demo: injects a fault from `faults/` with the operator's own
kube context, watches the multi-agent pipeline respond through the backend API, collects timings and
generates a report.

Flow:
  1. Inject the scenario's fault (faults.runner, operator's kube context)
  2. Poll for incident detection
  3. Poll for diagnosis (agent decisions)
  4. Auto-approve pending actions
  5. Poll for resolution
  6. Recover the fault + wait for stabilisation
  7. Collect timing metrics
  8. Generate the markdown report with the agents' LLM
  9. Save latest_eval.json + latest_report.md

The fault runs with your kube context, never Sentinel's ServiceAccount (which cannot create chaos experiments
or edit ConfigMaps).

Usage:
  python -m evaluation.live_eval --context <kube context>                         # all scenarios
  python -m evaluation.live_eval --context <kube context> --scenario memory_leak  # one scenario
"""

import argparse
import contextlib
import json
import logging
import os
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from backend.incident_service import ACTIVE_STATES
from faults import catalog, journal, runner

load_dotenv(dotenv_path=Path(__file__).parent.parent / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("live_eval")

API_BASE = os.getenv("EVAL_API_BASE", "http://localhost:8000")
SESSION_ID: str | None = None  # the fault journal's session for this run (labelled minutes, P4-T1)
RESULTS_DIR = Path(__file__).parent / "results"
RESULTS_DIR.mkdir(exist_ok=True)

# --- Scenarios: the 5 v1 fault types plus a bad deploy (docs/v2/tasks/P2-T5.md) -----------------------
# `services` are the incident services that count as detecting the fault: a dead cache surfaces as an
# incident on the cache or on the cart that calls it. `id` is the generated scenario that is the same fault
# (evaluation/scenarios.py): its ground truth scores the run, and its replays show how far a replay can be trusted.
LIVE_SCENARIOS: list[dict[str, Any]] = [
    {
        "name": "memory_leak",
        "id": "memory-recommendation-over-limit",
        "fault": "recommendation-memory",
        "services": ["recommendation"],
        "expected_root_cause": "memory_leak",
        "description": "Memory pressure and OOM kills in recommendation - tests memory detection and restart.",
    },
    {
        "name": "cpu_spike",
        "id": "cpu-frontend-4w",
        "fault": "frontend-cpu",
        "services": ["frontend"],
        "expected_root_cause": "cpu_overload",
        "description": "CPU stress inside frontend - tests detection of compute saturation and scaling.",
    },
    {
        "name": "kill_service",
        "id": "pod-failure-payment",
        "fault": "payment-down",
        "services": ["payment"],
        "expected_root_cause": "service_down",
        "description": "Payment pods held failed - tests detection of unavailability and restart remediation.",
    },
    {
        "name": "network_latency",
        "id": "delay-product-catalog-300ms",
        "fault": "catalog-latency",
        "services": ["product-catalog"],
        "expected_root_cause": "latency_spike",
        "description": "300 ms network delay on product-catalog - tests detection and diagnosis of slow calls.",
    },
    {
        "name": "cache_failure",
        "id": "pod-failure-valkey-cart",
        "fault": "cache-down",
        "services": ["valkey-cart", "cart"],
        "expected_root_cause": "service_down|error_rate_spike|cache_failure",
        "description": "The cart's Valkey cache is unavailable - tests detection of a dependency failure.",
    },
    {
        "name": "bad_deployment",
        "id": "bad-address-checkout-payment",
        "fault": "bad-deploy-checkout",
        "services": ["checkout"],
        "expected_root_cause": "bad_deployment",
        "description": "Checkout rolled out with the wrong payment port - tests rollback of a bad deploy.",
    },
]

for _s in LIVE_SCENARIOS:
    _s["target"] = catalog.get(_s["fault"]).target

# --- Timeouts & polling ------------------------------------------------------
DETECTION_TIMEOUT = 420  # seconds: Google Cloud metrics arrive about once a minute and lag 1-2 more; the
# Watcher wants 2 bad polls 30 s apart; flag and rollout faults take a minute or two to apply
DIAGNOSIS_TIMEOUT = 120  # seconds to wait for diagnosis decision
RESOLUTION_TIMEOUT = 420  # seconds: each fix waits for its rollout, then the Verifier's 120 s window
APPROVAL_POLL_INTERVAL = 5  # seconds between approval checks
STABILISE_WAIT = 45  # seconds to wait between scenarios
QUIET_TIMEOUT = 600  # seconds to wait for every incident to close and every service to be healthy before the
# next fault: an incident still open upstream makes the Watcher treat the next fault's symptoms as a cascade
POLL_INTERVAL = 5  # general polling interval


# =============================================================================
# HTTP HELPERS
# =============================================================================


def _api(method: str, path: str, **kwargs) -> dict:
    """Make an API call to the backend. Returns parsed JSON or error dict."""
    url = f"{API_BASE}{path}"
    try:
        with httpx.Client(timeout=30) as client:
            resp = getattr(client, method)(url, **kwargs)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as e:
        return {"error": f"HTTP {e.response.status_code}", "detail": e.response.text[:200]}
    except Exception as e:
        return {"error": str(e)}


def api_get(path: str) -> dict:
    return _api("get", path)


def api_post(path: str, body: dict | None = None) -> dict:
    return _api("post", path, json=body or {})


# =============================================================================
# SCENARIO RUNNER
# =============================================================================


def run_scenario(scenario: dict, kubectl: runner.Kubectl) -> dict:
    """
    Execute a single evaluation scenario:
      inject -> detect -> diagnose -> approve -> resolve -> recover
    Returns a result dict with timing metrics and outcomes.
    """
    name = scenario["name"]
    target = scenario["target"]
    fault = catalog.get(scenario["fault"])

    def ts() -> datetime:
        return datetime.now(UTC)

    result = {
        "scenario": name,
        "fault": fault.id,
        "target": target,
        "description": scenario.get("description", ""),
        "expected_root_cause": scenario.get("expected_root_cause", ""),
        "started_at": ts().isoformat(),
        # Timing (seconds)
        "detection_time_s": None,
        "diagnosis_time_s": None,
        "resolution_time_s": None,
        "total_time_s": None,
        # Outcomes
        "incident_detected": False,
        "incident_id": None,
        "root_cause_found": None,
        "root_cause_correct": False,
        "diagnosis_confidence": None,
        "tools_used": [],
        "tool_count": 0,
        "alert_triggered": False,
        "resolution_status": None,
        "auto_approved": False,
        "approval_count": 0,
        # Errors
        "errors": [],
    }

    t_start = time.time()

    # Incidents open before the fault (an earlier scenario's cascade, say) must not count as detecting it
    known = _existing_incidents()
    if known is None:
        result["errors"].append("Backend did not list its incidents before the fault")
        logger.error("[%s] Cannot read existing incidents; not injecting", name)
        return result
    before = known
    injected_at = datetime.now(UTC).replace(tzinfo=None)  # the backend stores naive UTC
    result["injected_at"] = injected_at.isoformat()

    # -- Step 1: Inject fault -------------------------------------------------
    logger.info("[%s] Injecting %s (%s) on %s", name, fault.id, fault.mechanism, target)
    try:
        runner.inject(fault, kubectl)
        journal.record_now("inject", fault, source="live_eval", session_id=SESSION_ID)
    except Exception as e:
        result["errors"].append(f"Injection failed: {str(e)[:300]}")
        logger.error("[%s] Injection failed: %s", name, e)
        _recover(fault, kubectl, name)
        return result

    t_injected = time.time()
    logger.info("[%s] Fault injected. Waiting for detection...", name)

    # -- Step 2: Wait for incident detection ----------------------------------
    incident_id = None
    deadline = time.time() + DETECTION_TIMEOUT
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        incidents = api_get("/api/incidents")
        for inc in incidents.get("incidents", []):
            meta = inc.get("metadata") or {}
            if inc["id"] not in before and meta.get("service") in scenario["services"] and _after(inc, injected_at):
                incident_id = inc["id"]
                break
        if incident_id:
            break

    if not incident_id:
        result["errors"].append("Detection timeout - no incident created")
        logger.warning("[%s] Detection timeout after %ds", name, DETECTION_TIMEOUT)
        _recover(fault, kubectl, name)
        return result

    t_detected = time.time()
    result["incident_detected"] = True
    result["incident_id"] = incident_id
    result["alert_triggered"] = True
    result["detection_time_s"] = round(t_detected - t_injected, 1)
    logger.info("[%s] Incident detected: %s (%.1fs)", name, incident_id[:12], result["detection_time_s"])

    # -- Step 3: Wait for diagnosis -------------------------------------------
    diagnosis_decision = None
    deadline = time.time() + DIAGNOSIS_TIMEOUT
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        decisions = api_get("/api/agent-decisions?limit=20")
        for d in decisions.get("decisions", []):
            if d.get("incident_id") == incident_id and d.get("agent_name") == "diagnostician":
                diagnosis_decision = d
                break
        if diagnosis_decision:
            break

    if diagnosis_decision:
        t_diagnosed = time.time()
        result["diagnosis_time_s"] = round(t_diagnosed - t_detected, 1)

        # Parse reasoning for root cause
        reasoning = diagnosis_decision.get("reasoning", "")
        if isinstance(reasoning, str):
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                reasoning = json.loads(reasoning)

        if isinstance(reasoning, dict) and reasoning.get("hypotheses"):
            # Diagnostician v2 (P3-T5): ranked hypotheses, best first
            top = reasoning["hypotheses"][0]
            result["root_cause_found"] = top.get("category") or top.get("cause") or "unknown"
            result["degraded"] = bool(reasoning.get("degraded"))
        elif isinstance(reasoning, dict):
            # v1 diagnostician_db stored: {root_cause, diagnosis: {root_cause_category, ...}, ...}
            diag_inner = reasoning.get("diagnosis")
            if isinstance(diag_inner, dict):
                result["root_cause_found"] = (
                    diag_inner.get("root_cause_category")
                    or diag_inner.get("root_cause")
                    or reasoning.get("root_cause")
                    or "unknown"
                )
            else:
                result["root_cause_found"] = (
                    reasoning.get("root_cause_category") or reasoning.get("root_cause") or "unknown"
                )
        else:
            result["root_cause_found"] = str(reasoning)[:200]

        result["diagnosis_confidence"] = diagnosis_decision.get("confidence")

        # Check accuracy
        expected = scenario.get("expected_root_cause", "")
        found = str(result["root_cause_found"]).lower()
        result["root_cause_correct"] = (
            any(alt.strip().lower() in found for alt in expected.split("|")) if expected else False
        )

        logger.info(
            "[%s] Diagnosis: %s (confidence=%.0f%%, correct=%s, %.1fs)",
            name,
            result["root_cause_found"],
            (result["diagnosis_confidence"] or 0) * 100,
            result["root_cause_correct"],
            result["diagnosis_time_s"],
        )
    else:
        logger.warning("[%s] Diagnosis timeout after %ds", name, DIAGNOSIS_TIMEOUT)
        result["errors"].append("Diagnosis timeout")

    # -- Step 5: Auto-approve pending actions ---------------------------------
    approval_count = 0
    deadline = time.time() + 30  # give 30s for approvals to appear
    while time.time() < deadline:
        time.sleep(APPROVAL_POLL_INTERVAL)
        approvals = api_get("/api/approvals")
        pending = [
            a
            for a in approvals.get("approvals", [])
            if a.get("incident_id") == incident_id and a.get("status") == "pending"
        ]
        if not pending:
            if approval_count > 0:
                break  # We already approved some and none are left
            continue  # Still waiting for approvals to appear

        for a in pending:
            aid = a["id"]
            logger.info("[%s] Auto-approving: %s (%s)", name, a.get("tool", "?"), aid[:12])
            approve_resp = api_post(
                f"/api/approve/{aid}",
                {
                    "decided_by": "live_eval",
                    "reason": "Auto-approved by live evaluation runner",
                },
            )
            if "error" not in approve_resp:
                approval_count += 1
            else:
                result["errors"].append(f"Approve failed for {aid[:12]}: {approve_resp}")

    result["auto_approved"] = approval_count > 0
    result["approval_count"] = approval_count
    if approval_count:
        logger.info("[%s] Auto-approved %d action(s)", name, approval_count)

    # -- Step 6: Wait for resolution ------------------------------------------
    # A fix that did not work leads to the next hypothesis, whose plan may need its own approval.
    t_pre_resolve = time.time()
    deadline = time.time() + RESOLUTION_TIMEOUT
    resolved = False
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        incidents = api_get("/api/incidents")
        for inc in incidents.get("incidents", []):
            if inc.get("id") == incident_id:
                result["final_status"] = inc.get("status")
                if inc.get("status") == "resolved":
                    resolved = True
                break
        if resolved or result.get("final_status") in ("escalated", "dismissed", "grouped"):
            break
        for a in api_get("/api/approvals").get("approvals", []):
            if a.get("incident_id") == incident_id and a.get("status") == "pending":
                logger.info("[%s] Auto-approving the next plan: %s", name, a.get("tool", "?"))
                if "error" not in api_post(f"/api/approve/{a['id']}", {"decided_by": "live_eval"}):
                    approval_count += 1
                    result["approval_count"] = approval_count

    t_resolved = time.time()
    if resolved:
        result["resolution_time_s"] = round(t_resolved - t_pre_resolve, 1)
        result["resolution_status"] = "resolved"
        logger.info("[%s] Incident resolved (%.1fs)", name, result["resolution_time_s"])
    else:
        result["resolution_status"] = "timeout"
        result["errors"].append("Resolution timeout")
        logger.warning("[%s] Resolution timeout", name)

    # Tool calls of the whole incident, read once it is over (the Executor runs only after an approval).
    result["tools_used"] = _tools_used(incident_id)
    result["tool_count"] = len(result["tools_used"])

    # -- Step 7: Recover the fault -------------------------------------------
    _recover(fault, kubectl, name)

    result["total_time_s"] = round(time.time() - t_start, 1)
    result["completed_at"] = ts().isoformat()

    return result


def record_outcome(scenario: dict, result: dict, run: int, path: Path) -> None:
    """The run as the replays write theirs (evaluation/metrics.py), read from the backend's own database
    (DATABASE_URL). Called once the shop is quiet again, when every incident has come to its end."""
    from evaluation.metrics import Outcome
    from evaluation.replay import read_back

    injected, recovered = (datetime.fromisoformat(result[k]) for k in ("injected_at", "recovered_at"))
    opened, resolved = {}, {}
    for inc in api_get("/api/incidents?limit=100").get("incidents", []):
        if _after(inc, injected):
            opened[inc["id"]] = (datetime.fromisoformat(inc["detected_at"]) - injected).total_seconds()
            if inc.get("resolved_at") and inc.get("status") == "resolved":
                resolved[inc["id"]] = (datetime.fromisoformat(inc["resolved_at"]) - injected).total_seconds()
    incidents, usage = read_back(opened, resolved)
    fault_s = (recovered - injected).total_seconds()
    outcome = Outcome("sentinel-live", scenario["id"], run, fault_s, fault_s, tuple(incidents), **usage)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(asdict(outcome)) + "\n")


def _tools_used(incident_id: str) -> list[str]:
    """The incident's tool calls in order, from the audit log (every MCP call the Executor makes is there)."""
    logs = api_get(f"/api/audit-logs?incident_id={incident_id}&limit=200").get("logs", [])
    return [entry["tool_name"] for entry in reversed(logs) if entry.get("tool_name")]


def _recover(fault: catalog.Fault, kubectl: runner.Kubectl, scenario_name: str) -> None:
    """Undo the fault. Chaos experiments also expire on their own (at most 10 minutes)."""
    logger.info("[%s] Recovering %s", scenario_name, fault.id)
    try:
        runner.recover(fault, kubectl)
        journal.record_now("recover", fault, source="live_eval", session_id=SESSION_ID)
        logger.info("[%s] Recovered %s", scenario_name, fault.id)
    except Exception as e:
        logger.warning("[%s] Recover %s failed: %s", scenario_name, fault.id, e)


def _existing_incidents(attempts: int = 5) -> set[str] | None:
    """Ids of the incidents already there; None if the backend never answers (an empty set would let an old
    incident count as this fault's detection)."""
    for i in range(attempts):
        reply = api_get("/api/incidents")
        if "error" not in reply:
            return {inc["id"] for inc in reply.get("incidents", [])}
        logger.warning("Listing incidents failed (%s); retrying", reply["error"])
        time.sleep(5 * (i + 1))
    return None


def _after(incident: dict, moment: datetime) -> bool:
    """Whether the incident was detected after ``moment`` (both naive UTC)."""
    try:
        return datetime.fromisoformat(incident["detected_at"]) >= moment
    except (KeyError, TypeError, ValueError):
        return False


def _close_leftovers(since: datetime) -> None:
    """What the on-call engineer would do once the fault is gone: turn down plans still waiting for approval and
    mark escalated incidents fixed. They never end by themselves, and an open incident hides the next fault. Only
    incidents this run opened, and only once every service is healthy (else the Watcher reopens them)."""
    services = api_get("/api/services/health").get("services", [])
    if not services or any(s.get("status") in ("warning", "critical", "down") for s in services):
        return
    ours = {
        inc["id"]: inc.get("status") for inc in api_get("/api/incidents").get("incidents", []) if _after(inc, since)
    }
    for a in api_get("/api/approvals").get("approvals", []):
        if a.get("incident_id") in ours and a.get("status") == "pending":
            api_post(f"/api/reject/{a['id']}", {"decided_by": "live_eval", "reason": "The fault is already gone"})
    for incident_id, status in ours.items():
        if status == "escalated":
            logger.info("Closing escalated incident %s: the fault is gone", incident_id[:12])
            api_post(f"/api/incidents/{incident_id}/decide", {"action": "resolved", "decided_by": "live_eval"})


def _not_quiet() -> list[str]:
    """Services with an incident that is not over (escalated or waiting for approval included) or not healthy."""
    incidents = api_get("/api/incidents").get("incidents", [])
    busy = {inc.get("metadata", {}).get("service", "?") for inc in incidents if inc.get("status") in ACTIVE_STATES}
    services = api_get("/api/services/health").get("services", [])
    busy |= {s["name"] for s in services if s.get("status") in ("warning", "critical", "down")}
    return sorted(busy)


def _wait_for_stabilisation(seconds: int, quiet_timeout: int = QUIET_TIMEOUT, since: datetime | None = None) -> bool:
    """
    Wait for services to stabilise between scenarios: a fixed pause, then until no incident is open and every
    service reports healthy on two checks in a row. A fault's after-effects (a cart still failing after the
    cache is back) would otherwise open incidents that hide the next fault as a cascade.
    """
    logger.info("Waiting %ds for services to stabilise...", seconds)
    time.sleep(seconds)
    deadline = time.time() + quiet_timeout
    quiet_checks = 0
    busy: list[str] = []
    while quiet_checks < 2 and time.time() < deadline:
        busy = _not_quiet()
        if busy and since is not None:
            _close_leftovers(since)
        quiet_checks = 0 if busy else quiet_checks + 1
        if busy:
            logger.info("Waiting for %s to recover", busy)
        if quiet_checks < 2:
            time.sleep(30)
    if quiet_checks < 2:
        logger.warning("Starting the next scenario with %s not recovered", busy)
    return quiet_checks >= 2


# =============================================================================
# LLM REPORT GENERATION
# =============================================================================


def generate_llm_report(results: list[dict], overall: dict) -> str:
    """Ask the agents' LLM (Gemini on Vertex AI) for a human-readable markdown evaluation report."""
    try:
        from langchain_core.messages import HumanMessage

        from backend.llm import get_llm

        llm = get_llm(temperature=0.3)

        prompt = f"""You are an AI evaluation analyst for SentinelAI, a multi-agent DevOps incident response system.

Generate a professional markdown evaluation report based on these live test results.

## Raw Results
{json.dumps(results, indent=2)}

## Overall Summary
{json.dumps(overall, indent=2)}

Write the report in this format:

# SentinelAI - Live Evaluation Report

**Date:** [timestamp]
**Scenarios tested:** [count]
**Overall Score:** [score]%

## Executive Summary
[2-3 sentences about overall performance]

## Scenario Results

### [Scenario Name]
- **Target:** [service]
- **Detection Time:** [Xs]
- **Diagnosis Time:** [Xs]
- **Resolution Time:** [Xs]
- **Root Cause Accuracy:** [correct/incorrect - expected vs found]
- **Actions run:** [count]
- **Auto-Approved Actions:** [count]
- **Status:** RESOLVED / FAILED

[1-2 sentences of analysis]

(repeat for each scenario)

## Performance Analysis
[Analyze detection speed, diagnosis accuracy, resolution effectiveness]

## Strengths
[Bullet points of what worked well]

## Areas for Improvement
[Bullet points of what could be better]

## Recommendations
[Actionable items]

---
*Generated by SentinelAI Live Evaluation Pipeline*
"""

        response = llm.invoke([HumanMessage(content=prompt)])
        return response.text

    except Exception as e:
        logger.warning("LLM report generation failed: %s - using template", e)
        return _template_report(results, overall)


def llm_model() -> str:
    from backend.llm import MODEL

    return MODEL


def _template_report(results: list[dict], overall: dict) -> str:
    """Fallback template report when LLM is unavailable."""
    lines = [
        "# SentinelAI - Live Evaluation Report",
        "",
        f"**Date:** {overall.get('timestamp', 'N/A')}",
        f"**Scenarios tested:** {overall.get('scenarios_run', 0)}",
        f"**Overall Score:** {overall.get('overall_score', 0):.0%}",
        "",
        "## Scenario Results",
        "",
    ]

    for r in results:
        status = "RESOLVED" if r.get("resolution_status") == "resolved" else "FAILED"
        accuracy = "CORRECT" if r.get("root_cause_correct") else "INCORRECT"
        lines.extend(
            [
                f"### {r['scenario']}",
                f"- **Target:** {r.get('target', '?')}",
                f"- **Detection Time:** {r.get('detection_time_s', '?')}s",
                f"- **Diagnosis Time:** {r.get('diagnosis_time_s', '?')}s",
                f"- **Resolution Time:** {r.get('resolution_time_s', '?')}s",
                f"- **Root Cause:** {r.get('root_cause_found', '?')} ({accuracy})",
                f"- **Actions run:** {r.get('tool_count', 0)} ({', '.join(r.get('tools_used') or []) or 'none'})",
                f"- **Status:** {status}",
                "",
            ]
        )

    lines.extend(
        [
            "---",
            "*Generated by SentinelAI Live Evaluation Pipeline (template mode)*",
        ]
    )
    return "\n".join(lines)


# =============================================================================
# SCORING
# =============================================================================


def score_scenario(result: dict) -> float:
    """Score a single scenario result from 0.0 to 1.0."""
    score = 0.0
    weights = 0.0

    # Detection (30% weight)
    if result.get("incident_detected"):
        dt = result.get("detection_time_s")
        if dt is not None:
            # Perfect if < 30s, degrades linearly to 0 at 120s
            detection_score = max(0, 1.0 - (dt - 30) / 90)
            score += 0.30 * min(1.0, detection_score)
        else:
            score += 0.15  # Detected but no timing
    weights += 0.30

    # Diagnosis accuracy (30% weight)
    if result.get("root_cause_correct"):
        score += 0.30
    elif result.get("root_cause_found"):
        score += 0.10  # Partial credit for finding something
    weights += 0.30

    # Resolution (25% weight)
    if result.get("resolution_status") == "resolved":
        rt = result.get("resolution_time_s")
        if rt is not None:
            resolution_score = max(0, 1.0 - (rt - 10) / 110)
            score += 0.25 * min(1.0, resolution_score)
        else:
            score += 0.15
    weights += 0.25

    # Action economy (15% weight): write actions the Executor ran (audit log); one fix that holds is best.
    tc = result.get("tool_count", 0)
    if tc > 0 and result.get("resolution_status") == "resolved":
        score += 0.15 if tc == 1 else 0.10 if tc <= 3 else 0.05
    weights += 0.15

    return round(score / weights if weights > 0 else 0, 3)


# =============================================================================
# MAIN
# =============================================================================


def main():
    parser = argparse.ArgumentParser(description="SentinelAI Live Evaluation Pipeline")
    parser.add_argument(
        "--scenario", default=None, help="Run some scenarios, comma-separated (e.g. memory_leak,cpu_spike)"
    )
    parser.add_argument("--api-base", default=None, help="Backend API base URL (default: http://localhost:8000)")
    parser.add_argument(
        "--context",
        default=os.getenv("SENTINEL_FAULT_CONTEXT"),
        help="kube context of the demo cluster, used to inject faults (default: SENTINEL_FAULT_CONTEXT)",
    )
    parser.add_argument("--runs", type=int, default=1, help="times to run the selected scenarios, one after another")
    parser.add_argument(
        "--outcomes",
        type=Path,
        help="also append each run to this file as the replays do; needs DATABASE_URL, the backend's database",
    )
    args = parser.parse_args()
    if not args.context:
        parser.error("--context (or SENTINEL_FAULT_CONTEXT) is required: faults run with your kube context")
    kubectl = runner.Kubectl(args.context)

    if args.api_base:
        global API_BASE
        API_BASE = args.api_base

    # Select scenarios
    if args.scenario:
        names = args.scenario.split(",")
        scenarios = [s for s in LIVE_SCENARIOS if s["name"] in names]
        if len(scenarios) != len(set(names)):
            logger.error("Unknown scenario: %s (available: %s)", args.scenario, [s["name"] for s in LIVE_SCENARIOS])
            sys.exit(1)
    else:
        scenarios = LIVE_SCENARIOS

    per_run = len(scenarios)
    scenarios = scenarios * args.runs

    # Verify backend is reachable
    logger.info("=" * 60)
    logger.info("  SentinelAI Live Evaluation Pipeline")
    logger.info("  API: %s", API_BASE)
    logger.info("  Scenarios: %s", [s["name"] for s in scenarios])
    logger.info("=" * 60)

    health = api_get("/api/services/health")
    if "error" in health:
        logger.error("Cannot reach backend at %s - is it running?", API_BASE)
        logger.error("   Error: %s", health["error"])
        sys.exit(1)

    services = health.get("services", [])
    logger.info("Backend reachable. %d services reporting.", len(services))

    # Run scenarios. The run is a labelled session in the fault journal: Sentinel fixes faults here, so phase 4
    # trains its detectors mostly on the collector's sessions (ml/collect.py) and tests on these.
    global SESSION_ID
    SESSION_ID = journal.record_now("session_start", source="live_eval", note="remediation on")["session_id"]
    run_started = datetime.now(UTC).replace(tzinfo=None)  # the backend stores naive UTC
    all_results = []
    for i, scenario in enumerate(scenarios):
        logger.info("")
        logger.info("-" * 60)
        logger.info("  SCENARIO %d/%d: %s", i + 1, len(scenarios), scenario["name"])
        logger.info("-" * 60)

        result = run_scenario(scenario, kubectl)
        result.setdefault("recovered_at", datetime.now(UTC).replace(tzinfo=None).isoformat())
        result["score"] = score_scenario(result)
        all_results.append(result)

        logger.info("[%s] Score: %.0f%%", scenario["name"], result["score"] * 100)

        # Stabilise between scenarios
        if i < len(scenarios) - 1:
            _wait_for_stabilisation(STABILISE_WAIT, since=run_started)
        if args.outcomes and "injected_at" in result:
            record_outcome(scenario, result, 1 + i // per_run, args.outcomes)

    # -- Final cleanup - recover every fault this run touched -----------------
    logger.info("")
    logger.info("Final cleanup - recovering all faults...")
    for scenario in scenarios:
        _recover(catalog.get(scenario["fault"]), kubectl, "cleanup")

    journal.record_now("session_end", source="live_eval", session_id=SESSION_ID, note="remediation on")

    # -- Build overall summary ------------------------------------------------
    scores = [r["score"] for r in all_results]
    overall_score = sum(scores) / len(scores) if scores else 0

    overall = {
        "timestamp": datetime.now(UTC).isoformat(),
        "scenarios_run": len(all_results),
        "overall_score": round(overall_score, 3),
        "model": f"vertex/{llm_model()}",
        "scenarios": all_results,
    }

    # -- Generate LLM report --------------------------------------------------
    logger.info("")
    logger.info("Generating LLM evaluation report...")
    report_md = generate_llm_report(all_results, overall)

    # -- Save results ---------------------------------------------------------
    json_path = RESULTS_DIR / "latest_eval.json"
    report_path = RESULTS_DIR / "latest_report.md"

    with open(json_path, "w") as f:
        json.dump(overall, f, indent=2)
    logger.info("Saved: %s", json_path)

    with open(report_path, "w") as f:
        f.write(report_md)
    logger.info("Saved: %s", report_path)

    # Also save a timestamped copy
    ts_str = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    ts_json = RESULTS_DIR / f"live_eval_{ts_str}.json"
    with open(ts_json, "w") as f:
        json.dump(overall, f, indent=2)

    # -- Print summary --------------------------------------------------------
    logger.info("")
    logger.info("=" * 60)
    logger.info("  EVALUATION COMPLETE")
    logger.info("=" * 60)
    logger.info("  Overall Score: %.0f%%", overall_score * 100)
    for r in all_results:
        status = "[PASS]" if r.get("resolution_status") == "resolved" else "[FAIL]"
        accuracy = "[CORRECT]" if r.get("root_cause_correct") else "[WRONG]"
        logger.info(
            "  %s  %-16s  score=%.0f%%  detect=%ss  diagnose=%ss  resolve=%ss  root_cause=%s %s",
            status,
            r["scenario"],
            r["score"] * 100,
            r.get("detection_time_s", "N/A"),
            r.get("diagnosis_time_s", "N/A"),
            r.get("resolution_time_s", "N/A"),
            r.get("root_cause_found", "N/A"),
            accuracy,
        )
    logger.info("")
    logger.info("  Results:  %s", json_path)
    logger.info("  Report:   %s", report_path)
    logger.info("=" * 60)


if __name__ == "__main__":
    main()
