"""Watcher agent: metric/log collection, LLM analysis and its fallbacks, routing and the service-down shortcut."""

import json
import uuid

import pytest
from langchain_groq import ChatGroq
from mcp.types import ImageContent, TextContent

from agents import watcher
from tests.agents.fakes import FakeStdio, anomaly

pytestmark = pytest.mark.anyio

SERVICE = "user-service"


def base_state(**overrides) -> dict:
    state = {
        "service": SERVICE,
        "scenario": None,
        "detection_context": None,
        "metrics": None,
        "metric_history": None,
        "anomaly_check": None,
        "anomaly_results_all": None,
        "recent_errors": None,
        "analysis": None,
        "should_alert": False,
        "confidence": 0.0,
        "severity": None,
        "summary": None,
        "incident_id": None,
        "notification_result": None,
        "ticket_result": None,
        "tool_calls": [],
        "errors": [],
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    state.update(overrides)
    return state


def healthy_metric_replies(**detect: dict) -> dict:
    """MCP replies for a healthy service; ``detect`` overrides detect_anomaly per metric."""
    per_metric = {
        "memory_percent": anomaly(False),
        "cpu_percent": anomaly(False),
        "response_time_ms": anomaly(False),
        "error_rate": anomaly(False),
        **detect,
    }
    return {
        "get_current_metrics": {
            "health_status": "healthy",
            "metrics": {"cpu_percent": 12, "memory_percent": 40, "response_time_ms": 90, "error_rate": 0.0},
            "warnings": [],
        },
        "get_metric_history": {"data_points": 120, "statistics": {"trend": "stable", "change_percent": 1}},
        "detect_anomaly": lambda args: per_metric[args["metric"]],
        "get_recent_errors": {
            "summary": {"total_entries": 2},
            "results": [
                {"severity": "ERROR", "service": SERVICE, "message": "OOM killer invoked"},
                {"severity": "WARN", "service": SERVICE, "message": "GC pause 900ms"},
            ],
        },
        "send_notification": {"delivered_to": 3, "status": "sent"},
    }


INCIDENT_REPLY = {
    "is_incident": True,
    "confidence": 0.92,
    "severity": "critical",
    "summary": "Memory leak in user-service",
    "reasoning": "Memory climbing",
    "recommended_action": "restart",
}


# ── LLM factory ────────────────────────────────────────────────────────────────


def test_get_groq_llm_requires_api_key(monkeypatch):
    monkeypatch.setattr(watcher, "load_dotenv", lambda **_: None)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GROQ_API_KEY is not set"):
        watcher.get_groq_llm()


def test_get_groq_llm_builds_chatgroq_without_calling_it(monkeypatch):
    monkeypatch.setattr(watcher, "load_dotenv", lambda **_: None)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")
    llm = watcher.get_groq_llm(temperature=0.3)
    assert isinstance(llm, ChatGroq)
    assert llm.temperature == 0.3
    assert llm.model_name == "llama-3.1-8b-instant"


# ── Real MCPToolCaller with a fake transport ──────────────────────────────────


async def test_mcp_tool_caller_parses_json_text_block(monkeypatch):
    stdio = FakeStdio(content=[TextContent(type="text", text='{"health_status": "healthy"}')])
    monkeypatch.setattr(watcher, "stdio_client", stdio.stdio_client)
    monkeypatch.setattr(watcher, "ClientSession", stdio.client_session)

    result = await watcher.MCPToolCaller.call_tool(
        "mcp_servers.metrics_server", "get_current_metrics", {"service": "x"}
    )

    assert result == {"health_status": "healthy"}
    assert stdio.server_args == [["-m", "mcp_servers.metrics_server"]]
    assert stdio.tool_calls == [("get_current_metrics", {"service": "x"})]


async def test_mcp_tool_caller_turns_transport_failure_into_error_dict(monkeypatch):
    stdio = FakeStdio(fail=OSError("spawn failed"))
    monkeypatch.setattr(watcher, "stdio_client", stdio.stdio_client)

    result = await watcher.MCPToolCaller.call_tool("mcp_servers.metrics_server", "get_current_metrics", {})

    assert result == {"error": "spawn failed", "tool": "get_current_metrics"}


async def test_mcp_tool_caller_non_text_block_is_an_error(monkeypatch):
    stdio = FakeStdio(content=[ImageContent(type="image", data="AA==", mimeType="image/png")])
    monkeypatch.setattr(watcher, "stdio_client", stdio.stdio_client)
    monkeypatch.setattr(watcher, "ClientSession", stdio.client_session)

    result = await watcher.MCPToolCaller.call_tool("m", "t", {})

    assert result["tool"] == "t"
    assert "error" in result


# ── collect_metrics / collect_logs ─────────────────────────────────────────────


async def test_collect_metrics_picks_worst_anomalous_metric(fake_mcp):
    mcp = fake_mcp(
        watcher,
        healthy_metric_replies(
            memory_percent=anomaly(True, "warning", 85),
            cpu_percent=anomaly(True, "critical", 99),
            error_rate=anomaly(False, "critical"),  # not anomalous, so never "worst"
        ),
    )

    out = await watcher.collect_metrics(base_state())

    assert out["anomaly_check"]["severity"] == "critical"
    assert out["anomaly_check"]["evidence"]["current_value"] == 99
    assert set(out["anomaly_results_all"]) == {"memory_percent", "cpu_percent", "response_time_ms", "error_rate"}
    assert [c[2]["metric"] for c in mcp.calls_to("detect_anomaly")] == [
        "memory_percent",
        "cpu_percent",
        "response_time_ms",
        "error_rate",
    ]
    assert all(server == "mcp_servers.metrics_server" for server, _, _ in mcp.calls)
    assert [tc["tool"] for tc in out["tool_calls"]] == ["get_current_metrics", "get_metric_history"] + [
        "detect_anomaly"
    ] * 4
    assert out["tool_calls"][1]["result_summary"] == "120 points, trend=stable"


async def test_collect_metrics_without_anomaly_falls_back_to_memory_check(fake_mcp):
    fake_mcp(watcher, healthy_metric_replies())
    out = await watcher.collect_metrics(base_state(tool_calls=None, errors=None))
    assert out["anomaly_check"] == anomaly(False)
    assert out["errors"] == []


async def test_collect_metrics_survives_tool_errors(fake_mcp):
    fake_mcp(watcher, {"get_current_metrics": {"error": "boom"}, "detect_anomaly": {"error": "boom"}})
    out = await watcher.collect_metrics(base_state())
    assert out["tool_calls"][0]["result_summary"] == "unknown"
    assert out["anomaly_check"] == {"error": "boom"}


async def test_collect_logs_returns_entries_and_records_call(fake_mcp):
    mcp = fake_mcp(watcher, healthy_metric_replies())
    out = await watcher.collect_logs(base_state())
    assert [e["message"] for e in out["recent_errors"]] == ["OOM killer invoked", "GC pause 900ms"]
    assert out["tool_calls"][-1]["result_summary"] == "2 entries"
    (server, tool, args) = mcp.calls[0]
    assert (server, tool) == ("mcp_servers.logs_server", "get_recent_errors")
    assert args["service"] == SERVICE and args["include_warnings"] is True


# ── analyze ────────────────────────────────────────────────────────────────────


def analyzed_state(**overrides) -> dict:
    fields = {
        "metrics": {"health_status": "warning", "metrics": {"memory_percent": 91}, "warnings": ["mem high"]},
        "metric_history": {"statistics": {"trend": "increasing"}},
        "anomaly_check": anomaly(False),
        "anomaly_results_all": {"memory_percent": anomaly(False), "cpu_percent": anomaly(False)},
        "recent_errors": [{"severity": "ERROR", "service": SERVICE, "message": "OOM"}],
    }
    return base_state(**{**fields, **overrides})


async def test_analyze_parses_plain_json(fake_llm):
    llm = fake_llm(watcher, INCIDENT_REPLY)
    out = await watcher.analyze(analyzed_state())
    assert out["should_alert"] is True
    assert out["confidence"] == 0.92
    assert out["severity"] == "critical"
    assert out["summary"] == "Memory leak in user-service"
    assert json.loads(out["analysis"]) == INCIDENT_REPLY
    assert llm.temperatures == [0.1]
    assert "[ERROR] user-service: OOM" in llm.prompts[0]
    assert "Anomaly Detection Results (from Prometheus" not in llm.prompts[0]


@pytest.mark.parametrize(
    "wrapped",
    [
        "```json\n{body}\n```",
        "```\n{body}\n```",
        "  \n```json\n{body}```  \n",
        "```{body}```",
    ],
    ids=["json-fence", "bare-fence", "whitespace", "single-line-fence"],
)
async def test_analyze_strips_markdown_fences(fake_llm, wrapped):
    fake_llm(watcher, wrapped.replace("{body}", json.dumps(INCIDENT_REPLY)))
    out = await watcher.analyze(analyzed_state())
    assert "errors" not in out
    assert out["should_alert"] is True
    assert out["severity"] == "critical"


async def test_analyze_missing_fields_use_defaults(fake_llm):
    fake_llm(watcher, {})
    out = await watcher.analyze(analyzed_state())
    assert out["should_alert"] is False
    assert out["confidence"] == 0.0
    assert out["severity"] == "low"
    assert out["summary"] == "No summary available"


async def test_analyze_overrides_llm_when_mcp_flags_anomaly(fake_llm):
    fake_llm(watcher, {"is_incident": False, "confidence": 0.3, "severity": "low", "summary": "fine"})
    state = analyzed_state(anomaly_results_all={"cpu_percent": anomaly(True, "warning", 95)})
    out = await watcher.analyze(state)
    assert out["should_alert"] is True
    assert out["confidence"] == 0.80
    assert out["severity"] == "high"


async def test_analyze_override_keeps_higher_llm_confidence_and_severity(fake_llm):
    fake_llm(watcher, {"is_incident": False, "confidence": 0.95, "severity": "critical"})
    state = analyzed_state(detection_context={"worst_severity": "warning", "detection_metrics": {}})
    out = await watcher.analyze(state)
    assert (out["should_alert"], out["confidence"], out["severity"]) == (True, 0.95, "critical")


async def test_analyze_no_override_when_nothing_anomalous(fake_llm):
    fake_llm(watcher, {"is_incident": False, "confidence": 0.1, "severity": "low"})
    state = analyzed_state(detection_context={"worst_severity": "normal", "detection_metrics": {}})
    out = await watcher.analyze(state)
    assert out["should_alert"] is False
    assert out["severity"] == "low"


async def test_analyze_prompt_includes_detection_context(fake_llm):
    llm = fake_llm(watcher, INCIDENT_REPLY)
    ctx = {
        "detection_metrics": {"status": "degraded", "cpu_percent": 97.5, "up": 1},
        "anomalies": [{"metric": "cpu_percent", "value": 97.5}],
        "worst_severity": "critical",
    }
    await watcher.analyze(analyzed_state(detection_context=ctx))
    prompt = llm.prompts[0]
    assert "Anomaly Detection Results (from Google Cloud telemetry via watcher_loop)" in prompt
    assert "CPU: 97.5%" in prompt
    assert "Worst Severity: critical" in prompt
    assert "memory_percent: anomalous=False" in prompt


async def test_analyze_caps_logs_in_prompt_at_ten(fake_llm):
    llm = fake_llm(watcher, INCIDENT_REPLY)
    logs = [{"severity": "ERROR", "service": SERVICE, "message": f"err-{i}"} for i in range(15)]
    await watcher.analyze(analyzed_state(recent_errors=logs))
    assert "err-9" in llm.prompts[0]
    assert "err-10" not in llm.prompts[0]
    assert "Recent Error Logs (15 entries)" in llm.prompts[0]


@pytest.mark.parametrize(
    "reply",
    ["I think there is an incident.", "```json\n{not json}\n```", RuntimeError("groq 503")],
    ids=["prose", "broken-json", "llm-raises"],
)
async def test_analyze_falls_back_to_rules_on_bad_llm_output(fake_llm, reply):
    fake_llm(watcher, reply)
    state = analyzed_state(
        anomaly_results_all={"memory_percent": anomaly(True, "warning"), "cpu_percent": anomaly(False)},
        errors=["earlier"],
    )
    out = await watcher.analyze(state)
    assert out["should_alert"] is True
    assert out["confidence"] == 0.8
    assert out["severity"] == "high"  # warning-level MCP anomaly maps to high
    assert out["analysis"].startswith("LLM analysis failed")
    assert out["errors"][0] == "earlier"
    assert out["errors"][1].startswith("LLM error:")


async def test_analyze_fallback_critical_mcp_anomaly_wins(fake_llm):
    fake_llm(watcher, "nope")
    state = analyzed_state(
        anomaly_results_all={"memory_percent": anomaly(True, "warning"), "cpu_percent": anomaly(True, "critical")}
    )
    out = await watcher.analyze(state)
    assert out["severity"] == "critical"


async def test_analyze_fallback_alerts_on_health_status_alone(fake_llm):
    fake_llm(watcher, "nope")
    out = await watcher.analyze(analyzed_state())  # health_status=warning, no anomalies
    assert out["should_alert"] is True
    assert out["severity"] == "medium"


async def test_analyze_fallback_healthy_service_does_not_alert(fake_llm):
    fake_llm(watcher, "nope")
    state = analyzed_state(metrics={"health_status": "healthy", "metrics": {}})
    out = await watcher.analyze(state)
    assert out["should_alert"] is False
    assert out["confidence"] == 0.2
    assert out["severity"] == "low"


@pytest.mark.parametrize(
    "ctx",
    [
        {"worst_severity": "critical", "detection_metrics": {"status": "up"}},
        {"worst_severity": "warning", "detection_metrics": {"status": "down"}},
    ],
    ids=["worst-critical", "status-down"],
)
async def test_analyze_fallback_escalates_from_detection_context(fake_llm, ctx):
    fake_llm(watcher, RuntimeError("timeout"))
    state = analyzed_state(metrics={"health_status": "healthy"}, detection_context=ctx)
    out = await watcher.analyze(state)
    assert out["should_alert"] is True
    assert out["severity"] == "critical"
    assert out["confidence"] == 0.90
    assert "Rule-based critical escalation" in out["analysis"]


# ── decide / router / alert ────────────────────────────────────────────────────


async def test_decide_passes_through_decision():
    out = await watcher.decide(base_state(should_alert=True, confidence=0.75))
    assert out == {"should_alert": True, "confidence": 0.75}


@pytest.mark.parametrize(
    ("should_alert", "confidence", "route"),
    [(True, 0.7, "alert"), (True, 0.69, "done"), (False, 1.0, "done"), (True, 0.95, "alert")],
)
def test_should_alert_router_requires_alert_and_confidence(should_alert, confidence, route):
    state = base_state(should_alert=should_alert, confidence=confidence)
    assert watcher.should_alert_router(state) == route


@pytest.mark.parametrize(
    ("severity", "channel"), [("critical", "all"), ("high", "all"), ("medium", "slack"), ("low", "slack")]
)
async def test_alert_routes_channel_by_severity(fake_mcp, severity, channel):
    mcp = fake_mcp(watcher, {"send_notification": {"delivered_to": 2}})
    state = base_state(severity=severity, summary="Mem leak", confidence=0.9)

    out = await watcher.alert(state)

    uuid.UUID(out["incident_id"])
    ((server, tool, args),) = mcp.calls
    assert (server, tool) == ("mcp_servers.alert_server", "send_notification")
    assert args["channel"] == channel
    assert args["incident_id"] == out["incident_id"]
    assert args["message"] == f"[ALERT] Mem leak | Service: {SERVICE} | Severity: {severity} | Confidence: 90%"
    assert out["ticket_result"] == {}
    assert out["tool_calls"][-1]["result_summary"] == "delivered_to=2"


# ── run_watcher ────────────────────────────────────────────────────────────────


async def test_run_watcher_service_down_skips_llm(fake_llm, fake_mcp):
    llm = fake_llm(watcher, AssertionError("LLM must not be called for a down service"))
    mcp = fake_mcp(watcher, {"send_notification": {"delivered_to": 4}})
    ctx = {"detection_metrics": {"status": "down", "up": 0}, "worst_severity": "critical"}

    result = await watcher.run_watcher(SERVICE, "kill_service", detection_context=ctx)

    assert llm.calls == 0
    assert mcp.tools() == ["send_notification"]
    assert mcp.calls[0][2]["channel"] == "all"
    assert result["should_alert"] is True
    assert result["severity"] == "critical"
    assert result["confidence"] == 0.95
    assert result["metrics"] is None
    assert result["detection_context"] is ctx
    assert result["scenario"] == "kill_service"
    assert "is down" in result["summary"]
    uuid.UUID(result["incident_id"])


async def test_run_watcher_full_graph_alerts_on_incident(fake_llm, fake_mcp):
    fake_llm(watcher, f"```json\n{json.dumps(INCIDENT_REPLY)}\n```")
    mcp = fake_mcp(watcher, healthy_metric_replies(memory_percent=anomaly(True, "critical", 97)))

    result = await watcher.run_watcher(SERVICE)

    assert result["should_alert"] is True
    assert result["incident_id"] is not None
    assert result["notification_result"] == {"delivered_to": 3, "status": "sent"}
    assert mcp.tools() == [
        "get_current_metrics",
        "get_metric_history",
        *["detect_anomaly"] * 4,
        "get_recent_errors",
        "send_notification",
    ]
    assert len(result["tool_calls"]) == 8


async def test_run_watcher_full_graph_no_incident_ends_without_alert(fake_llm, fake_mcp):
    fake_llm(watcher, {"is_incident": False, "confidence": 0.9, "severity": "low", "summary": "all good"})
    mcp = fake_mcp(watcher, healthy_metric_replies())

    result = await watcher.run_watcher(SERVICE, detection_context={"detection_metrics": {"status": "up"}})

    assert result["should_alert"] is False
    assert result["incident_id"] is None
    assert "send_notification" not in mcp.tools()
    assert result["summary"] == "all good"


async def test_run_watcher_low_confidence_incident_is_not_alerted(fake_llm, fake_mcp):
    fake_llm(watcher, {**INCIDENT_REPLY, "confidence": 0.5})
    mcp = fake_mcp(watcher, healthy_metric_replies())
    result = await watcher.run_watcher(SERVICE)
    assert result["should_alert"] is True
    assert result["incident_id"] is None
    assert "send_notification" not in mcp.tools()
