"""Diagnostician agent: RAG retrieval, the hypothesis/evidence ReAct loop, LLM parsing, fallbacks and categorisation."""

import json

import pytest
from langchain_groq import ChatGroq
from mcp.types import TextContent

from agents import diagnostician
from tests.agents.fakes import FakeStdio, anomaly

pytestmark = pytest.mark.anyio

SERVICE = "payment"


def similar(title: str, sim: float = 0.8, resolution: str | None = None) -> dict:
    doc = f"Title: {title}\nSymptoms: memory climbing"
    if resolution:
        doc += f"\nResolution: {resolution}"
    return {"document": doc, "similarity": sim, "metadata": {"title": title, "type": "memory_leak"}}


def base_state(**overrides) -> dict:
    state = {
        "incident_id": "inc-1",
        "service": SERVICE,
        "scenario": None,
        "watcher_summary": "Memory at 97% on payment",
        "watcher_metrics": {"health_status": "critical", "metrics": {"memory_percent": 97}},
        "watcher_severity": "critical",
        "similar_incidents": [],
        "hypothesis": None,
        "evidence": [],
        "evidence_summary": None,
        "hypothesis_supported": None,
        "iteration": 0,
        "max_iterations": 3,
        "reasoning_chain": [],
        "diagnosis": None,
        "confidence": 0.0,
        "root_cause": None,
        "recommended_actions": [],
        "tool_calls": [],
        "errors": [],
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    state.update(overrides)
    return state


class FakeKB:
    """IncidentKnowledgeBase stand-in: returns ``filtered`` when a service filter is given, else ``broad``."""

    queries: list[dict]

    def __init__(self, filtered: list[dict], broad: list[dict]) -> None:
        self.filtered = filtered
        self.broad = broad
        self.queries = []

    def __call__(self) -> "FakeKB":
        return self

    def query(self, symptoms: str, n_results: int = 3, service_filter: str | None = None) -> list[dict]:
        self.queries.append({"symptoms": symptoms, "n_results": n_results, "service_filter": service_filter})
        return self.filtered if service_filter else self.broad


def evidence_mcp_replies(
    anomalous: dict[str, str] | None = None, available: int = 2, recent_deploy: bool = False
) -> dict:
    anomalous = anomalous or {}

    def detect(args: dict) -> dict:
        sev = anomalous.get(args["metric"])
        return anomaly(True, sev, 99) if sev else anomaly(False, "normal", 10)

    return {
        "search_logs": {
            "total_matches": 2,
            "results": [{"message": "x" * 300}, {"message": "OutOfMemoryError"}],
        },
        "detect_anomaly": detect,
        "get_workload_status": {
            "replicas": {"desired": 2, "ready": available, "available": available},
            "pods": [
                {"name": "payment-a", "restarts": 2, "last_termination_reason": "OOMKilled"},
                {"name": "payment-b", "restarts": 0, "last_termination_reason": None},
            ],
        },
        "get_rollout_history": {
            "current_revision": 4,
            "recent_deploy": recent_deploy,
            "revisions": [
                {"revision": 4, "current": True, "images": ["pay:1.2"], "change_cause": "bump"},
                {"revision": 3, "current": False, "images": ["pay:1.1"]},
            ],
        },
    }


HYPOTHESIS = {
    "hypothesis": "Memory leak in connection pool",
    "reasoning": "Memory is climbing",
    "evidence_needed": ["heap"],
    "tools_to_use": ["detect_anomaly"],
}
SUPPORTED = {"hypothesis_supported": True, "confidence": 0.85, "evidence_summary": "Memory anomalous"}
UNSUPPORTED = {"hypothesis_supported": False, "confidence": 0.3, "evidence_summary": "No support"}
DIAGNOSIS = {
    "root_cause": "Leaked DB connections",
    "root_cause_category": "configuration",
    "confidence": 0.9,
    "severity": "critical",
    "impact": "Payments failing",
    "recommended_actions": [{"action": "Restart", "risk_level": "risky", "priority": 1}],
    "prevention": "Pool max-age",
}


def test_get_groq_llm_requires_api_key(monkeypatch):
    monkeypatch.setattr(diagnostician, "load_dotenv", lambda **_: None)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        diagnostician.get_groq_llm()


def test_get_groq_llm_returns_chatgroq(monkeypatch):
    monkeypatch.setattr(diagnostician, "load_dotenv", lambda **_: None)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")
    assert isinstance(diagnostician.get_groq_llm(0.2), ChatGroq)


async def test_mcp_tool_caller_success_and_failure(monkeypatch):
    ok = FakeStdio(content=[TextContent(type="text", text='{"total_matches": 3}')])
    monkeypatch.setattr(diagnostician, "stdio_client", ok.stdio_client)
    monkeypatch.setattr(diagnostician, "ClientSession", ok.client_session)
    assert await diagnostician.MCPToolCaller.call_tool("mcp_servers.logs_server", "search_logs", {}) == {
        "total_matches": 3
    }

    bad = FakeStdio(fail=RuntimeError("no server"))
    monkeypatch.setattr(diagnostician, "stdio_client", bad.stdio_client)
    assert await diagnostician.MCPToolCaller.call_tool("m", "search_logs", {}) == {
        "error": "no server",
        "tool": "search_logs",
    }


# ── retrieve_similar ───────────────────────────────────────────────────────────


async def test_retrieve_similar_uses_service_filter_when_enough_results(monkeypatch):
    kb = FakeKB(filtered=[similar("A"), similar("B")], broad=[similar("C")])
    monkeypatch.setattr(diagnostician, "IncidentKnowledgeBase", kb)

    out = await diagnostician.retrieve_similar(base_state())

    assert [s["metadata"]["title"] for s in out["similar_incidents"]] == ["A", "B"]
    assert kb.queries == [{"symptoms": "Memory at 97% on payment", "n_results": 3, "service_filter": SERVICE}]
    step = out["reasoning_chain"][-1]
    assert step["step"] == "retrieve_similar"
    assert [r["title"] for r in step["results"]] == ["A", "B"]


async def test_retrieve_similar_broadens_search_when_too_few(monkeypatch):
    kb = FakeKB(filtered=[similar("A")], broad=[similar("C"), similar("D"), similar("E")])
    monkeypatch.setattr(diagnostician, "IncidentKnowledgeBase", kb)

    out = await diagnostician.retrieve_similar(base_state())

    assert [s["metadata"]["title"] for s in out["similar_incidents"]] == ["C", "D", "E"]
    assert [q["service_filter"] for q in kb.queries] == [SERVICE, None]


# ── form_hypothesis ────────────────────────────────────────────────────────────


async def test_form_hypothesis_first_iteration(fake_llm):
    llm = fake_llm(diagnostician, HYPOTHESIS)
    out = await diagnostician.form_hypothesis(base_state(similar_incidents=[similar("Pool leak", 0.91)]))

    assert out["hypothesis"] == "Memory leak in connection pool"
    assert out["iteration"] == 1
    assert out["reasoning_chain"][-1]["step"] == "form_hypothesis (iteration 1)"
    assert out["reasoning_chain"][-1]["evidence_needed"] == ["heap"]
    assert "Similar Incident 1 (similarity: 91.0%)" in llm.prompts[0]
    assert "Previous Hypothesis" not in llm.prompts[0]
    assert llm.temperatures == [0.2]


async def test_form_hypothesis_revision_includes_previous_hypothesis_and_evidence(fake_llm):
    llm = fake_llm(diagnostician, f"```json\n{json.dumps(HYPOTHESIS)}\n```")
    state = base_state(
        iteration=1,
        hypothesis="Bad deploy",
        evidence=[{"type": "log_search", "query": "deploy", "matches": 0}],
        watcher_metrics=None,
    )
    out = await diagnostician.form_hypothesis(state)

    assert out["iteration"] == 2
    prompt = llm.prompts[0]
    assert "Previous Hypothesis (Iteration 1)\nBad deploy" in prompt
    assert '"query": "deploy"' in prompt
    assert "No metrics available" in prompt
    assert "No similar incidents found." in prompt


async def test_form_hypothesis_missing_key_defaults_to_unknown(fake_llm):
    fake_llm(diagnostician, {"reasoning": "?"})
    out = await diagnostician.form_hypothesis(base_state())
    assert out["hypothesis"] == "Unknown"


@pytest.mark.parametrize(
    ("similar_incidents", "expected"),
    [
        ([similar("Pool leak in payments")], "Based on similar incident: Pool leak in payments"),
        ([], "Unknown root cause"),
    ],
)
async def test_form_hypothesis_fallback_on_malformed_json(fake_llm, similar_incidents, expected):
    fake_llm(diagnostician, "Hypothesis: it's the database")
    state = base_state(similar_incidents=similar_incidents, iteration=2, errors=["prior"])

    out = await diagnostician.form_hypothesis(state)

    assert out["hypothesis"] == expected
    assert out["iteration"] == 3
    assert out["errors"][0] == "prior"
    assert out["errors"][1].startswith("Hypothesis LLM error:")
    assert "Fallback due to error" in out["reasoning_chain"][-1]["note"]


# ── gather_evidence ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("hypothesis", "term"),
    [
        ("Memory leak in cache", "memory"),
        ("OOM kill", "memory"),
        ("Bad deploy of v2", "deploy"),
        ("Needs rollback", "deploy"),
        ("Redis timeout", "timeout"),
        ("Connection refused", "timeout"),
        ("Thread pool exhausted", "connection"),
        ("CPU saturation", "error"),
        (None, "error"),
    ],
)
async def test_gather_evidence_picks_log_search_term_from_hypothesis(fake_mcp, hypothesis, term):
    mcp = fake_mcp(diagnostician, evidence_mcp_replies())
    await diagnostician.gather_evidence(base_state(hypothesis=hypothesis))
    ((server, _tool, args),) = mcp.calls_to("search_logs")
    assert server == "mcp_servers.logs_server"
    assert args["query"] == term
    assert args["service"] == SERVICE


async def test_gather_evidence_collects_logs_metrics_and_deploy_history(fake_mcp):
    mcp = fake_mcp(diagnostician, evidence_mcp_replies({"memory_percent": "critical"}, available=0, recent_deploy=True))
    prior = [{"type": "log_search", "query": "x", "matches": 0}]

    out = await diagnostician.gather_evidence(base_state(hypothesis="memory leak", evidence=prior, iteration=1))

    assert mcp.tools() == ["search_logs", *["detect_anomaly"] * 4, "get_workload_status", "get_rollout_history"]
    assert {server for server, tool, _ in mcp.calls if tool.startswith("get_")} == {"mcp_servers.k8s_server"}
    evidence = out["evidence"]
    assert len(evidence) == 1 + 7  # accumulates on top of earlier iterations
    log_ev = evidence[1]
    assert log_ev["matches"] == 2
    assert len(log_ev["sample_logs"][0]) == 100  # truncated
    checks = {e["metric"]: e for e in evidence if e["type"] == "anomaly_check"}
    assert checks["memory_percent"]["is_anomalous"] is True
    assert checks["memory_percent"]["value"] == 99
    assert checks["cpu_percent"]["is_anomalous"] is False
    workload, deploy = evidence[-2], evidence[-1]
    assert workload == {
        "type": "workload_status",
        "status": "down",
        "ready": 0,
        "desired": 2,
        "restart_count": 2,
        "termination_reasons": ["OOMKilled"],
    }
    assert deploy == {
        "type": "deployment_history",
        "recent_deploys": 1,
        "current_revision": 4,
        "current_image": "pay:1.2",
        "change_cause": "bump",
    }
    assert len(out["tool_calls"]) == 7
    assert out["tool_calls"][-2]["result_summary"] == "status=down, ready=0/2, restarts=2, terminations=['OOMKilled']"
    assert out["tool_calls"][-1]["result_summary"] == "revision=4, recent_deploy=True"
    assert out["reasoning_chain"][-1] == {
        "step": "gather_evidence (iteration 1)",
        "evidence_count": 8,
        "tools_called": 7,
    }


async def test_gather_evidence_tolerates_tool_errors(fake_mcp):
    fake_mcp(diagnostician, {})  # every tool replies {}
    out = await diagnostician.gather_evidence(base_state(hypothesis="x"))
    assert out["evidence"][0]["matches"] == 0
    assert out["evidence"][-2]["status"] == "down"  # no replicas reported
    assert out["evidence"][-1]["recent_deploys"] == 0
    assert all(e["is_anomalous"] is False for e in out["evidence"] if e["type"] == "anomaly_check")


async def test_gather_evidence_unknown_workload_is_not_down(fake_mcp):
    fake_mcp(diagnostician, {"get_workload_status": {"status": "failed", "error": "Kubernetes API 403"}})
    out = await diagnostician.gather_evidence(base_state(hypothesis="x"))
    assert out["evidence"][-2]["status"] == "unknown"


# ── evaluate_evidence ──────────────────────────────────────────────────────────


async def test_evaluate_evidence_parses_llm_verdict(fake_llm):
    llm = fake_llm(diagnostician, SUPPORTED)
    state = base_state(hypothesis="leak", iteration=2, similar_incidents=[similar("Old leak")])
    out = await diagnostician.evaluate_evidence(state)
    assert out["hypothesis_supported"] is True
    assert out["confidence"] == 0.85
    assert out["evidence_summary"] == "Memory anomalous"
    assert out["reasoning_chain"][-1]["step"] == "evaluate_evidence (iteration 2)"
    assert '"title": "Old leak"' in llm.prompts[0]


async def test_evaluate_evidence_fenced_json(fake_llm):
    fake_llm(diagnostician, f"```\n{json.dumps(UNSUPPORTED)}\n```")
    out = await diagnostician.evaluate_evidence(base_state(hypothesis="leak"))
    assert out["hypothesis_supported"] is False
    assert out["confidence"] == 0.3


@pytest.mark.parametrize(("n_anomalous", "supported", "confidence"), [(2, True, 0.7), (1, False, 0.4), (0, False, 0.4)])
async def test_evaluate_evidence_fallback_counts_anomalies(fake_llm, n_anomalous, supported, confidence):
    fake_llm(diagnostician, RuntimeError("rate limited"))
    metrics = ["memory_percent", "cpu_percent", "error_rate"]
    evidence = [{"type": "anomaly_check", "metric": m, "is_anomalous": i < n_anomalous} for i, m in enumerate(metrics)]
    out = await diagnostician.evaluate_evidence(base_state(hypothesis="leak", evidence=evidence))
    assert out["hypothesis_supported"] is supported
    assert out["confidence"] == confidence
    assert out["evidence_summary"] == f"Rule-based: {n_anomalous} anomalous metrics found"
    assert out["errors"] == ["Evidence eval error: rate limited"]


async def test_evaluate_evidence_non_numeric_confidence_falls_back(fake_llm):
    fake_llm(diagnostician, {"hypothesis_supported": True, "confidence": "high"})
    out = await diagnostician.evaluate_evidence(base_state(hypothesis="leak"))
    assert out["evidence_summary"].startswith("Rule-based")


# ── should_revise_or_diagnose ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("supported", "confidence", "iteration", "route"),
    [
        (True, 0.6, 1, "produce_diagnosis"),
        (True, 0.59, 1, "revise"),
        (False, 0.99, 1, "revise"),
        (False, 0.1, 3, "produce_diagnosis"),
        (None, 0.0, 2, "revise"),
    ],
)
def test_should_revise_or_diagnose(supported, confidence, iteration, route):
    state = base_state(hypothesis_supported=supported, confidence=confidence, iteration=iteration)
    assert diagnostician.should_revise_or_diagnose(state) == route


# ── produce_diagnosis ──────────────────────────────────────────────────────────


def check(metric: str, anomalous: bool = True, value: float = 99) -> dict:
    return {"type": "anomaly_check", "metric": metric, "is_anomalous": anomalous, "value": value}


@pytest.mark.parametrize(
    ("evidence", "watcher_metrics", "category"),
    [
        ([check("memory_percent"), check("cpu_percent")], None, "memory_leak"),
        ([check("response_time_ms"), check("cpu_percent")], None, "latency_spike"),
        ([check("cpu_percent"), check("error_rate")], None, "cpu_overload"),
        ([check("error_rate")], None, "error_rate_spike"),
        ([check("memory_percent"), {"type": "workload_status", "status": "down"}], None, "service_down"),
        ([check("error_rate"), {"type": "deployment_history", "recent_deploys": 1}], None, "bad_deployment"),
        ([check("response_time_ms"), {"type": "deployment_history", "recent_deploys": 1}], None, "bad_deployment"),
        ([check("cpu_percent"), {"type": "deployment_history", "recent_deploys": 1}], None, "cpu_overload"),
        ([check("error_rate"), {"type": "deployment_history", "recent_deploys": 0}], None, "error_rate_spike"),
        ([{"type": "workload_status", "status": "running", "termination_reasons": ["OOMKilled"]}], None, "memory_leak"),
        ([{"type": "container_status", "status": "dead"}], None, "service_down"),
        ([check("up", value=0)], None, "service_down"),
        ([check("memory_percent")], {"detection_metrics": {"up": 0}}, "service_down"),
        ([], {"detection_metrics": {"status": "down"}}, "service_down"),
        ([check("memory_percent", anomalous=False)], None, "configuration"),  # LLM label kept
        ([{"type": "workload_status", "status": "running"}], None, "configuration"),
    ],
)
async def test_produce_diagnosis_overrides_category_from_evidence(fake_llm, evidence, watcher_metrics, category):
    fake_llm(diagnostician, DIAGNOSIS)
    out = await diagnostician.produce_diagnosis(
        base_state(hypothesis="leak", evidence=evidence, watcher_metrics=watcher_metrics)
    )
    assert out["diagnosis"]["root_cause_category"] == category


async def test_produce_diagnosis_returns_llm_fields_and_passes_resolutions(fake_llm):
    llm = fake_llm(diagnostician, f"```json\n{json.dumps(DIAGNOSIS)}\n```")
    state = base_state(
        hypothesis="leak",
        confidence=0.5,
        similar_incidents=[similar("Old", resolution="Restart the pool"), similar("Older")],
        reasoning_chain=[{"step": "earlier"}],
    )
    out = await diagnostician.produce_diagnosis(state)
    assert out["root_cause"] == "Leaked DB connections"
    assert out["confidence"] == 0.9
    assert out["recommended_actions"] == DIAGNOSIS["recommended_actions"]
    assert out["reasoning_chain"][-1] == {
        "step": "produce_diagnosis",
        "root_cause": "Leaked DB connections",
        "confidence": 0.9,
    }
    assert '"Restart the pool"' in llm.prompts[0]


async def test_produce_diagnosis_missing_fields_fall_back_to_state(fake_llm):
    fake_llm(diagnostician, {})
    out = await diagnostician.produce_diagnosis(base_state(hypothesis="leak", confidence=0.65))
    assert out["root_cause"] == "leak"
    assert out["confidence"] == 0.65
    assert out["recommended_actions"] == []


@pytest.mark.parametrize("reply", ["not json at all", RuntimeError("groq down"), "[1, 2]"])
async def test_produce_diagnosis_fallback_recommends_restart_and_logs(fake_llm, reply):
    fake_llm(diagnostician, reply)
    state = base_state(hypothesis="leak", confidence=0.55, watcher_severity="high")
    out = await diagnostician.produce_diagnosis(state)
    assert out["root_cause"] == "leak"
    assert out["confidence"] == 0.55
    assert out["diagnosis"]["severity"] == "high"
    assert [(a["action"], a["risk_level"]) for a in out["recommended_actions"]] == [
        ("Restart affected service", "risky"),
        ("Investigate logs for root cause", "safe"),
    ]
    assert out["errors"][0].startswith("Diagnosis error:")


# ── run_diagnostician (whole graph) ────────────────────────────────────────────


async def test_run_diagnostician_supported_first_time(fake_llm, fake_mcp, monkeypatch):
    monkeypatch.setattr(diagnostician, "IncidentKnowledgeBase", FakeKB([similar("A"), similar("B")], []))
    llm = fake_llm(diagnostician, HYPOTHESIS, SUPPORTED, DIAGNOSIS)
    mcp = fake_mcp(diagnostician, evidence_mcp_replies({"memory_percent": "critical"}))

    result = await diagnostician.run_diagnostician("inc-9", SERVICE, "Memory high", watcher_severity="critical")

    assert llm.calls == 3
    assert result["iteration"] == 1
    assert result["root_cause"] == "Leaked DB connections"
    assert result["diagnosis"]["root_cause_category"] == "memory_leak"
    assert result["incident_id"] == "inc-9"
    assert len(mcp.calls) == 7
    assert [s["step"].split(" ")[0] for s in result["reasoning_chain"]] == [
        "retrieve_similar",
        "form_hypothesis",
        "gather_evidence",
        "evaluate_evidence",
        "produce_diagnosis",
    ]


async def test_run_diagnostician_revises_until_max_iterations(fake_llm, fake_mcp, monkeypatch):
    monkeypatch.setattr(diagnostician, "IncidentKnowledgeBase", FakeKB([], []))
    llm = fake_llm(
        diagnostician,
        HYPOTHESIS,
        UNSUPPORTED,
        {**HYPOTHESIS, "hypothesis": "Second guess"},
        UNSUPPORTED,
        {**HYPOTHESIS, "hypothesis": "Third guess"},
        UNSUPPORTED,
        DIAGNOSIS,
    )
    mcp = fake_mcp(diagnostician, evidence_mcp_replies())

    result = await diagnostician.run_diagnostician("inc-1", SERVICE, "Memory high")

    assert result["iteration"] == 3
    assert result["hypothesis"] == "Third guess"
    assert llm.calls == 7
    assert len(mcp.calls) == 21  # 7 tool calls per iteration
    assert len(result["evidence"]) == 21
    assert "Previous Hypothesis (Iteration 2)\nSecond guess" in llm.prompts[4]


async def test_run_diagnostician_all_llm_calls_fail_still_produces_diagnosis(fake_llm, fake_mcp, monkeypatch):
    monkeypatch.setattr(diagnostician, "IncidentKnowledgeBase", FakeKB([similar("Pool leak")], [similar("Pool leak")]))
    fake_llm(diagnostician, RuntimeError("groq unavailable"))
    fake_mcp(diagnostician, evidence_mcp_replies({"memory_percent": "critical", "error_rate": "warning"}))

    result = await diagnostician.run_diagnostician("inc-1", SERVICE, "Memory high")

    # Two anomalous metrics -> rule-based evaluation supports the hypothesis on the first pass.
    assert result["iteration"] == 1
    assert result["root_cause"] == "Based on similar incident: Pool leak"
    assert result["confidence"] == 0.7
    assert result["recommended_actions"][0]["action"] == "Restart affected service"
    assert len(result["errors"]) == 3


# ── watcher_to_diagnostician ───────────────────────────────────────────────────


async def test_watcher_to_diagnostician_skips_when_no_alert(monkeypatch):
    from agents import watcher

    async def fake_run_watcher(service, scenario, detection_context=None):
        return {"should_alert": False, "service": service}

    async def must_not_run(**_):
        raise AssertionError("diagnostician must not run without an alert")

    monkeypatch.setattr(watcher, "run_watcher", fake_run_watcher)
    monkeypatch.setattr(diagnostician, "run_diagnostician", must_not_run)

    result = await diagnostician.watcher_to_diagnostician(SERVICE)
    assert result == {"watcher": {"should_alert": False, "service": SERVICE}, "diagnostician": None}


async def test_watcher_to_diagnostician_feeds_watcher_output(monkeypatch):
    from agents import watcher

    watcher_out = {
        "should_alert": True,
        "incident_id": "inc-42",
        "summary": "CPU pegged",
        "metrics": {"health_status": "critical"},
        "severity": "critical",
    }
    seen: dict = {}

    async def fake_run_watcher(service, scenario, detection_context=None):
        seen["detection_context"] = detection_context
        return watcher_out

    async def fake_run_diagnostician(**kwargs):
        seen["diag_kwargs"] = kwargs
        return {"root_cause": "x"}

    monkeypatch.setattr(watcher, "run_watcher", fake_run_watcher)
    monkeypatch.setattr(diagnostician, "run_diagnostician", fake_run_diagnostician)

    ctx = {"worst_severity": "critical"}
    result = await diagnostician.watcher_to_diagnostician(SERVICE, "cpu_spike", detection_context=ctx)

    assert result == {"watcher": watcher_out, "diagnostician": {"root_cause": "x"}}
    assert seen["detection_context"] is ctx
    assert seen["diag_kwargs"] == {
        "incident_id": "inc-42",
        "service": SERVICE,
        "watcher_summary": "CPU pegged",
        "watcher_metrics": {"health_status": "critical"},
        "watcher_severity": "critical",
        "scenario": "cpu_spike",
    }
