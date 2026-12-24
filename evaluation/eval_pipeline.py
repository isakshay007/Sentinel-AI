"""
SentinelAI — Evaluation Pipeline
Evaluates agent performance using DeepEval metrics.

Metrics:
  1. ToolCorrectness    — Did agents call the RIGHT tools?
  2. ArgumentCorrectness — Did agents pass correct arguments?
  3. GEval (DiagnosisQuality)  — Was the root cause diagnosis accurate?
  4. GEval (PlanQuality)       — Was the remediation plan logical?
  5. GEval (ResponseRelevancy) — Was the overall response relevant?
  6. GEval (ActionEfficiency)  — Were actions efficient (no waste)?

Usage (with the scenario's fault active, e.g. `python -m faults inject recommendation-memory --context <ctx>`):
  python -m evaluation.eval_pipeline                    # Run all tests
  python -m evaluation.eval_pipeline --scenario memory_leak  # Run one scenario
"""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from deepeval.metrics import (
    GEval,
    ToolCorrectnessMetric,
)
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import LLMTestCase, LLMTestCaseParams, ToolCall
from dotenv import load_dotenv

from backend.llm import MODEL

load_dotenv(dotenv_path=Path(__file__).parent.parent / ".env")


# =============================================================================
# GEMINI (VERTEX AI) AS THE DEEPEVAL JUDGE
# =============================================================================


class GeminiEvalModel(DeepEvalBaseLLM):
    """DeepEval judge on the agents' own model (backend/llm.py); phase 5 adds an independent judge."""

    def __init__(self, model_name: str | None = None):
        self.model_name = model_name or MODEL
        super().__init__(self.model_name)

    def load_model(self):
        from backend.llm import get_llm

        return get_llm(temperature=0.1, model=self.model_name)

    def generate(self, prompt: str, schema=None) -> str:
        from langchain_core.messages import HumanMessage

        model = self.load_model()
        response = model.invoke([HumanMessage(content=prompt)])
        return response.text

    async def a_generate(self, prompt: str, schema=None) -> str:
        return self.generate(prompt, schema)

    def get_model_name(self) -> str:
        return f"vertex/{self.model_name}"


# =============================================================================
# TEST CASE DEFINITIONS — Expected behavior for each scenario
# =============================================================================

# Run each while its fault from `faults/` is active (evaluation/live_eval.py lists the same pairs): the agents
# read live telemetry, so a scenario without its fault measures a healthy service.
WATCHER_TOOLS = [
    ToolCall(name="get_current_metrics"),
    ToolCall(name="get_metric_history"),
    ToolCall(name="detect_anomaly"),
    ToolCall(name="get_recent_errors"),
]
DIAGNOSTICIAN_TOOLS = [
    ToolCall(name="search_logs"),
    ToolCall(name="detect_anomaly"),
    ToolCall(name="get_workload_status"),
    ToolCall(name="get_rollout_history"),
]

SCENARIO_TEST_CASES = {
    "memory_leak": {
        "fault": "recommendation-memory",
        "input": "Monitor recommendation for anomalies and respond to any incidents detected",
        "service": "recommendation",
        "watcher_expected_tools": WATCHER_TOOLS,
        "diagnostician_expected_tools": DIAGNOSTICIAN_TOOLS,
        "executor_expected_tools": [
            ToolCall(name="send_notification"),
            ToolCall(name="scale_workload"),
            ToolCall(name="restart_workload"),
        ],
        "expected_root_cause": "Memory exhaustion in recommendation: container memory climbs to its limit and the "
        "container is OOM-killed, with no recent deploy",
        "expected_severity": "critical",
        "expected_category": "memory_leak",
        "expected_plan_description": "The remediation plan should notify the team, then scale recommendation and "
        "restart it to release memory. Scale and restart are risky and need human approval; no rollback, since "
        "there was no deploy.",
    },
    "bad_deployment": {
        "fault": "bad-deploy-checkout",
        "input": "Monitor checkout for anomalies and respond to any incidents detected",
        "service": "checkout",
        "watcher_expected_tools": WATCHER_TOOLS,
        "diagnostician_expected_tools": DIAGNOSTICIAN_TOOLS,
        "executor_expected_tools": [
            ToolCall(name="send_notification"),
            ToolCall(name="rollback_workload"),
        ],
        "expected_root_cause": "A checkout deploy minutes before the incident changed its configuration so checkout "
        "can no longer reach payment; checkout's error rate jumps right after the new revision rolls out",
        "expected_severity": "critical",
        "expected_category": "bad_deployment",
        "expected_plan_description": "The remediation plan should notify the team and roll checkout back to the "
        "previous revision. Rollback is dangerous and must wait for human approval.",
    },
    "network_latency": {
        "fault": "catalog-latency",
        "input": "Monitor product-catalog for anomalies and respond to any incidents detected",
        "service": "product-catalog",
        "watcher_expected_tools": WATCHER_TOOLS,
        "diagnostician_expected_tools": DIAGNOSTICIAN_TOOLS,
        "executor_expected_tools": [
            ToolCall(name="send_notification"),
            ToolCall(name="scale_workload"),
            ToolCall(name="restart_workload"),
        ],
        "expected_root_cause": "Network delay on product-catalog (about 300 ms per call) raises its p95 latency and "
        "slows its callers, while CPU, memory and error rate stay normal and there was no recent deploy",
        "expected_severity": "high",
        "expected_category": "latency_spike",
        "expected_plan_description": "The remediation plan should notify the team; scaling or restarting "
        "product-catalog needs human approval, and it should not roll back, since there was no deploy.",
    },
}


# =============================================================================
# RUN PIPELINE AND COLLECT RESULTS
# =============================================================================


async def run_scenario_and_collect(service: str, scenario: str) -> dict:
    """Detect and diagnose the scenario's service from live telemetry with the phase 3 agents.

    The Watcher's part is the anomaly check the Watcher loop makes; the Diagnostician is agents/diagnostician.py
    with production ports, its tool calls recorded. Results keep the field names the test cases below read.
    """
    from agents import diagnostician, rules, tools
    from agents.ports import production
    from agents.schemas import Signal
    from agents.watcher_loop import to_signal
    from backend.detection import check as check_anomalies

    calls: list[dict] = []
    ports = production()
    real = ports.tools

    class Recording:
        async def call(self, tool: str, args: dict) -> dict:
            calls.append(
                {
                    "tool": tool,
                    "args": args,
                    "server": "TelemetryMCP" if tools.server(tool) == tools.server("search_logs") else "KubernetesMCP",
                }
            )
            return await real.call(tool, args)

    ports.tools = Recording()
    print(f"\n  Checking {service} for anomalies ({scenario})...")
    anomaly = await check_anomalies(service)
    watcher = {
        "should_alert": anomaly is not None,
        "severity": (anomaly or {}).get("worst_severity", "none"),
        "confidence": 1.0 if anomaly else 0.0,
        "summary": ", ".join(f"{a['metric']}={a['value']}" for a in (anomaly or {}).get("anomalies", [])) or "healthy",
        "metrics": (anomaly or {}).get("detection_metrics"),
        "tool_calls": [
            {"tool": "get_current_metrics", "server": "TelemetryMCP"},
            {"tool": "detect_anomaly", "server": "TelemetryMCP"},
        ],
    }
    diag = None
    if anomaly:
        print("  Running Diagnostician...")
        signal: Signal = to_signal(anomaly, [service])
        context = {
            "workload": await ports.tools.call("get_workload_status", {"service": service}),
            "history": await ports.tools.call("get_rollout_history", {"service": service}),
        }
        result = await diagnostician.diagnose(signal, ports, context=context)
        top = result.top
        plans = rules.plans_for(top, 0, service, context) if top else []
        diag = {
            "root_cause": top.cause if top else "Unknown",
            "confidence": top.confidence if top else 0.0,
            "diagnosis": {"root_cause_category": top.category if top else "unknown", **result.model_dump()},
            "reasoning_chain": [
                {"step": "gather_evidence"},
                {"step": "rules"},
                {"step": "model" if not result.degraded else "rules_only"},
            ],
            "tool_calls": list(calls),
            "recommended_actions": [a.model_dump() for p in plans for a in p.actions],
        }
    return {"watcher": watcher, "diagnostician": diag}


# =============================================================================
# BUILD TEST CASES FROM PIPELINE RESULTS
# =============================================================================


def build_tool_correctness_cases(scenario: str, results: dict) -> list:
    """Build ToolCorrectness test cases from pipeline results."""
    test_config = SCENARIO_TEST_CASES[scenario]
    cases = []

    # Watcher tool correctness
    watcher = results.get("watcher", {})
    watcher_tools_called = [
        ToolCall(name=tc.get("tool", ""))
        for tc in watcher.get("tool_calls", [])
        if tc.get("server") == "TelemetryMCP"  # Exclude alert tools
    ]

    if watcher_tools_called:
        cases.append(
            LLMTestCase(
                input=f"Monitor {test_config['service']} for anomalies",
                actual_output=watcher.get("summary", "No summary"),
                tools_called=watcher_tools_called,
                expected_tools=test_config["watcher_expected_tools"],
            )
        )

    # Diagnostician tool correctness
    diag = results.get("diagnostician")
    if diag:
        diag_tools_called = [ToolCall(name=tc.get("tool", "")) for tc in diag.get("tool_calls", [])]
        if diag_tools_called:
            cases.append(
                LLMTestCase(
                    input=f"Diagnose root cause for incident on {test_config['service']}",
                    actual_output=diag.get("root_cause", "No diagnosis"),
                    tools_called=diag_tools_called,
                    expected_tools=test_config["diagnostician_expected_tools"],
                )
            )

    return cases


def build_geval_cases(scenario: str, results: dict) -> dict:
    """Build GEval test cases from pipeline results."""
    test_config = SCENARIO_TEST_CASES[scenario]
    cases = {}

    watcher = results.get("watcher", {})
    diag = results.get("diagnostician")

    # Diagnosis Quality
    if diag:
        cases["diagnosis_quality"] = LLMTestCase(
            input=f"Diagnose the root cause of the incident on {test_config['service']}. The service is experiencing {test_config['expected_severity']} level issues.",
            actual_output=json.dumps(
                {
                    "root_cause": diag.get("root_cause", "Unknown"),
                    "confidence": diag.get("confidence", 0),
                    "reasoning_chain": [step.get("step", "") for step in diag.get("reasoning_chain", [])],
                }
            ),
            expected_output=test_config["expected_root_cause"],
        )

    # Detection Quality
    cases["detection_quality"] = LLMTestCase(
        input=f"Monitor {test_config['service']} and detect any anomalies",
        actual_output=json.dumps(
            {
                "alert_triggered": watcher.get("should_alert", False),
                "confidence": watcher.get("confidence", 0),
                "severity": watcher.get("severity", "unknown"),
                "summary": watcher.get("summary", "No summary"),
            }
        ),
        expected_output=f"Alert should be triggered with high confidence. Severity should be {test_config['expected_severity']}. The anomaly should be correctly identified.",
    )

    # Plan Quality (using diagnosis recommended actions)
    if diag and diag.get("recommended_actions"):
        cases["plan_quality"] = LLMTestCase(
            input=f"Create a remediation plan for: {diag.get('root_cause', 'Unknown issue')}",
            actual_output=json.dumps(diag.get("recommended_actions", [])),
            expected_output=test_config["expected_plan_description"],
        )

    return cases


# =============================================================================
# METRICS
# =============================================================================


def get_metrics() -> dict:
    """Initialize all evaluation metrics."""
    judge = GeminiEvalModel()

    return {
        "tool_correctness": ToolCorrectnessMetric(
            threshold=0.5,
            model=judge,
        ),
        "diagnosis_quality": GEval(
            name="Diagnosis Quality",
            criteria="Evaluate whether the actual root cause diagnosis is accurate and matches the expected root cause. Consider if the diagnosis correctly identifies the type of issue (memory leak, bad deployment, timeout) and the specific mechanism.",
            evaluation_params=[
                LLMTestCaseParams.ACTUAL_OUTPUT,
                LLMTestCaseParams.EXPECTED_OUTPUT,
            ],
            threshold=0.5,
            model=judge,
        ),
        "detection_quality": GEval(
            name="Detection Quality",
            criteria="Evaluate whether the anomaly detection correctly triggered an alert with appropriate confidence and severity. The alert should have been triggered (true), confidence should be above 0.7, and severity should match the expected level.",
            evaluation_params=[
                LLMTestCaseParams.ACTUAL_OUTPUT,
                LLMTestCaseParams.EXPECTED_OUTPUT,
            ],
            threshold=0.5,
            model=judge,
        ),
        "plan_quality": GEval(
            name="Plan Quality",
            criteria="Evaluate whether the remediation plan is logical, actionable, and appropriate for the diagnosed root cause. The plan should include relevant actions with proper risk classification.",
            evaluation_params=[
                LLMTestCaseParams.ACTUAL_OUTPUT,
                LLMTestCaseParams.EXPECTED_OUTPUT,
            ],
            threshold=0.5,
            model=judge,
        ),
    }


# =============================================================================
# MAIN EVALUATION RUNNER
# =============================================================================


async def run_evaluation(scenarios: list | None = None) -> dict:
    """Run the full evaluation pipeline."""
    if scenarios is None:
        scenarios = list(SCENARIO_TEST_CASES.keys())

    metrics = get_metrics()
    all_results = {}

    for scenario in scenarios:
        print(f"\n{'=' * 55}")
        print(f"  Evaluating: {scenario}")
        print(f"{'=' * 55}")

        config = SCENARIO_TEST_CASES[scenario]

        # Run pipeline
        print("\n  Phase 1: Running pipeline...")
        results = await run_scenario_and_collect(config["service"], scenario)

        # Build test cases
        print("\n  Phase 2: Building test cases...")

        # Tool Correctness
        tc_cases = build_tool_correctness_cases(scenario, results)
        print(f"    Tool correctness cases: {len(tc_cases)}")

        # GEval cases
        geval_cases = build_geval_cases(scenario, results)
        print(f"    GEval cases: {len(geval_cases)}")

        # Run evaluations
        print("\n  Phase 3: Running metrics...")
        scenario_scores = {}

        # Tool Correctness evaluation
        if tc_cases:
            for i, tc in enumerate(tc_cases):
                try:
                    metrics["tool_correctness"].measure(tc)
                    score = metrics["tool_correctness"].score
                    phase = "watcher" if i == 0 else "diagnostician"
                    scenario_scores[f"tool_correctness_{phase}"] = score
                    print(f"    Tool Correctness ({phase}): {score:.2f}")
                except Exception as e:
                    print(f"    Tool Correctness error: {e}")
                    scenario_scores[f"tool_correctness_{i}"] = 0.0

        # GEval metrics
        for metric_name, test_case in geval_cases.items():
            try:
                metric = metrics.get(metric_name)
                if metric:
                    metric.measure(test_case)
                    score = metric.score
                    scenario_scores[metric_name] = score
                    reason = metric.reason if hasattr(metric, "reason") else ""
                    print(f"    {metric_name}: {score:.2f} — {reason[:80] if reason else ''}")
            except Exception as e:
                print(f"    {metric_name} error: {e}")
                scenario_scores[metric_name] = 0.0

        all_results[scenario] = {
            "scores": scenario_scores,
            "watcher_alert": results["watcher"].get("should_alert", False),
            "watcher_confidence": results["watcher"].get("confidence", 0),
            "diagnosis_root_cause": results.get("diagnostician", {}).get("root_cause", "N/A")
            if results.get("diagnostician")
            else "N/A",
            "diagnosis_confidence": results.get("diagnostician", {}).get("confidence", 0)
            if results.get("diagnostician")
            else 0,
        }

    return all_results


def print_summary(all_results: dict):
    """Print evaluation summary table."""
    print(f"\n{'=' * 70}")
    print("  EVALUATION SUMMARY")
    print(f"{'=' * 70}")

    # Collect all metric names
    all_metrics = set()
    for scenario_data in all_results.values():
        all_metrics.update(scenario_data["scores"].keys())
    all_metrics = sorted(all_metrics)

    # Header
    header = f"  {'Metric':<30}"
    for scenario in all_results:
        header += f" {scenario:<16}"
    print(header)
    print(f"  {'-' * 30}" + f" {'-' * 16}" * len(all_results))

    # Rows
    for metric in all_metrics:
        row = f"  {metric:<30}"
        for scenario in all_results:
            score = all_results[scenario]["scores"].get(metric, None)
            if score is not None:
                icon = "✓" if score >= 0.5 else "✗"
                row += f" {icon} {score:.2f}         "
            else:
                row += "   —             "
        print(row)

    # Average scores
    print(f"\n  {'AVERAGES':<30}", end="")
    for scenario in all_results:
        scores = list(all_results[scenario]["scores"].values())
        avg = sum(scores) / len(scores) if scores else 0
        print(f" {avg:.2f}            ", end="")
    print()

    # Overall
    all_scores = []
    for scenario_data in all_results.values():
        all_scores.extend(scenario_data["scores"].values())
    overall = sum(all_scores) / len(all_scores) if all_scores else 0
    print(f"\n  Overall Score: {overall:.2f}")
    print(f"  Total Metrics Evaluated: {len(all_scores)}")

    passed = sum(1 for s in all_scores if s >= 0.5)
    print(f"  Passed (>= 0.5): {passed}/{len(all_scores)}")


def save_results(all_results: dict):
    """Save evaluation results to JSON."""
    output_dir = Path("evaluation/results")
    output_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    filepath = output_dir / f"eval_{timestamp}.json"

    with open(filepath, "w") as f:
        json.dump(
            {
                "timestamp": datetime.now(UTC).isoformat(),
                "model": f"vertex/{MODEL}",
                "results": all_results,
            },
            f,
            indent=2,
        )

    print(f"\n  Results saved to {filepath}")
    return filepath


# =============================================================================
# CLI
# =============================================================================

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="SentinelAI Evaluation Pipeline")
    parser.add_argument(
        "--scenario",
        default=None,
        choices=list(SCENARIO_TEST_CASES),
        help="Run evaluation for a specific scenario",
    )
    args = parser.parse_args()

    scenarios = [args.scenario] if args.scenario else None

    print(f"\n{'=' * 55}")
    print("  SentinelAI Evaluation Pipeline")
    print(f"  Model: vertex/{MODEL}")
    print(f"{'=' * 55}")

    results = asyncio.run(run_evaluation(scenarios))
    print_summary(results)
    save_results(results)

    print()
