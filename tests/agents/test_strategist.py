"""Strategist agent: plan generation and fallback, plan selection, the remediation guardrail, risk tagging,
the approval gate (safe vs risky) and what gets executed versus parked for a human."""

import json
import uuid

import pytest
from langchain_groq import ChatGroq
from mcp.types import TextContent

from agents import strategist
from tests.agents.fakes import FakeStdio

pytestmark = pytest.mark.anyio

SERVICE = "user-service"


def base_state(**overrides) -> dict:
    state = {
        "incident_id": "inc-1",
        "service": SERVICE,
        "scenario": None,
        "root_cause": "Memory leak in session handler",
        "diagnosis": {"root_cause_category": "memory_leak"},
        "diagnostician_confidence": 0.7,
        "watcher_severity": "high",
        "detection_context": None,
        "plans": [],
        "selected_plan": None,
        "actions": [],
        "approved_actions": [],
        "pending_actions": [],
        "rejected_actions": [],
        "delegated_tasks": [],
        "execution_results": [],
        "tool_calls": [],
        "errors": [],
        "timestamp": "2026-01-01T00:00:00+00:00",
    }
    state.update(overrides)
    return state


def action(tool: str, requires_approval: bool = False, risk: str = "safe", **tool_args) -> dict:
    return {
        "step": 1,
        "action": f"do {tool}",
        "tool": tool,
        "tool_args": tool_args,
        "risk_level": risk,
        "requires_approval": requires_approval,
    }


def plan(name: str, *actions: dict) -> dict:
    return {"name": name, "description": name, "risk_level": "low", "actions": list(actions)}


LLM_PLANS = {
    "plans": [
        plan("Plan A", action("send_notification", channel="slack", message="hi")),
        plan(
            "Plan B", action("scale_service", service=SERVICE, replicas=4), action("restart_service", service=SERVICE)
        ),
        plan("Plan C", action("restart_service", service=SERVICE)),
    ],
    "recommended_plan": "B",
    "reasoning": "balanced",
}


def test_get_groq_llm_requires_api_key(monkeypatch):
    monkeypatch.setattr(strategist, "load_dotenv", lambda **_: None)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        strategist.get_groq_llm()


def test_get_groq_llm_returns_chatgroq(monkeypatch):
    monkeypatch.setattr(strategist, "load_dotenv", lambda **_: None)
    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")
    assert isinstance(strategist.get_groq_llm(), ChatGroq)


async def test_mcp_tool_caller_success_and_failure(monkeypatch):
    ok = FakeStdio(content=[TextContent(type="text", text='{"status": "sent"}')])
    monkeypatch.setattr(strategist, "stdio_client", ok.stdio_client)
    monkeypatch.setattr(strategist, "ClientSession", ok.client_session)
    assert await strategist.MCPToolCaller.call_tool("mcp_servers.alert_server", "send_notification", {}) == {
        "status": "sent"
    }

    bad = FakeStdio(fail=ConnectionError("pipe closed"))
    monkeypatch.setattr(strategist, "stdio_client", bad.stdio_client)
    assert await strategist.MCPToolCaller.call_tool("m", "scale_service", {}) == {
        "error": "pipe closed",
        "tool": "scale_service",
    }


# ── generate_plans ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("fmt", ["{}", "```json\n{}\n```", "```\n{}```"], ids=["plain", "json-fence", "bare-fence"])
async def test_generate_plans_parses_llm_plans(fake_llm, fmt):
    llm = fake_llm(strategist, fmt.replace("{}", json.dumps(LLM_PLANS), 1))
    out = await strategist.generate_plans(base_state(diagnosis={"root_cause_category": "memory_leak", "x": 1}))
    assert out == {"plans": LLM_PLANS["plans"]}
    assert llm.temperatures == [0.2]
    assert "Root Cause: Memory leak in session handler" in llm.prompts[0]
    assert '"root_cause_category": "memory_leak"' in llm.prompts[0]


async def test_generate_plans_without_diagnosis_says_na(fake_llm):
    llm = fake_llm(strategist, LLM_PLANS)
    await strategist.generate_plans(base_state(diagnosis=None))
    assert "Diagnosis Details: N/A" in llm.prompts[0]


@pytest.mark.parametrize(
    "reply", ["Here are three plans: ...", RuntimeError("429"), "[]"], ids=["prose", "raises", "json-list"]
)
async def test_generate_plans_falls_back_to_three_safe_tiers(fake_llm, reply):
    fake_llm(strategist, reply)
    out = await strategist.generate_plans(base_state(errors=["earlier"], watcher_severity="critical"))

    plans = out["plans"]
    assert [p["risk_level"] for p in plans] == ["low", "medium", "high"]
    tools = {a["tool"] for p in plans for a in p["actions"]}
    assert tools == {"send_notification", "scale_service", "restart_service"}  # no rollback in live mode
    for p in plans:
        for a in p["actions"]:
            assert a["requires_approval"] is (a["tool"] == "restart_service")
            assert a["tool_args"]["service"] == SERVICE
    assert plans[0]["actions"][0]["tool_args"]["severity"] == "critical"
    assert out["errors"][0] == "earlier"
    assert out["errors"][1].startswith("Plan generation error:")


async def test_generate_plans_empty_plan_list_is_accepted_as_is(fake_llm):
    fake_llm(strategist, {"plans": []})
    out = await strategist.generate_plans(base_state())
    assert out == {"plans": []}


# ── rank_and_select ────────────────────────────────────────────────────────────


async def test_rank_and_select_no_plans():
    assert await strategist.rank_and_select(base_state(plans=[])) == {"selected_plan": None, "actions": []}


@pytest.mark.parametrize(
    ("severity", "confidence", "selected"),
    [
        ("critical", 0.8, "Plan B"),
        ("critical", 0.79, "Plan A"),
        ("high", 0.99, "Plan A"),
        ("medium", 0.9, "Plan A"),
        ("low", 0.9, "Plan A"),
    ],
)
async def test_rank_and_select_picks_plan_by_severity_and_confidence(severity, confidence, selected):
    plans = json.loads(json.dumps(LLM_PLANS["plans"]))
    out = await strategist.rank_and_select(
        base_state(plans=plans, watcher_severity=severity, diagnostician_confidence=confidence)
    )
    assert out["selected_plan"]["name"] == selected


async def test_rank_and_select_critical_with_single_plan_picks_it():
    only = plan("Only", action("restart_service", service=SERVICE))
    out = await strategist.rank_and_select(
        base_state(plans=[only], watcher_severity="critical", diagnostician_confidence=0.95)
    )
    assert out["selected_plan"]["name"] == "Only"


async def test_guardrail_injects_scale_and_restart_when_plan_only_notifies():
    plans = [plan("Plan A", action("send_notification", channel="all", message="m"))]
    out = await strategist.rank_and_select(base_state(plans=plans))

    actions = out["actions"]
    assert [a["tool"] for a in actions] == ["send_notification", "scale_service", "restart_service"]
    scale, restart = actions[1], actions[2]
    assert scale["tool_args"] == {
        "service": SERVICE,
        "replicas": 3,
        "reason": f"Auto-scale due to memory_leak on {SERVICE}",
    }
    assert (scale["risk_level"], scale["requires_approval"]) == ("safe", False)
    assert (restart["risk_level"], restart["requires_approval"]) == ("risky", True)
    assert restart["step"] == 3
    assert "memory_leak" in restart["tool_args"]["reason"]


async def test_guardrail_for_down_service_only_restarts():
    plans = [plan("Plan A", action("send_notification"))]
    state = base_state(
        plans=plans, diagnosis=None, detection_context={"detection_metrics": {"status": "down", "up": 0}}
    )
    out = await strategist.rank_and_select(state)
    assert [a["tool"] for a in out["actions"]] == ["send_notification", "restart_service"]
    assert out["actions"][-1]["action"] == f"Restart {SERVICE} to clear the issue"


async def test_guardrail_not_applied_when_plan_already_remediates():
    plans = [plan("Plan A", action("restart_service", service=SERVICE))]
    out = await strategist.rank_and_select(base_state(plans=plans))
    assert [a["tool"] for a in out["actions"]] == ["restart_service"]


async def test_guardrail_skipped_without_service():
    plans = [plan("Plan A", action("send_notification"))]
    out = await strategist.rank_and_select(base_state(plans=plans, service=""))
    assert [a["tool"] for a in out["actions"]] == ["send_notification"]


async def test_risk_tags_are_enforced_regardless_of_llm_labels():
    plans = [
        plan(
            "Plan A",
            action("restart_service", requires_approval=False, risk="safe", service=SERVICE),
            action("send_notification", requires_approval=True, risk="dangerous"),
            action("create_incident_ticket", requires_approval=True, risk="risky"),
            action("get_on_call_engineer", requires_approval=True, risk="risky"),
        )
    ]
    out = await strategist.rank_and_select(base_state(plans=plans))
    tags = {a["tool"]: (a["risk_level"], a["requires_approval"]) for a in out["actions"]}
    assert tags == {
        "restart_service": ("risky", True),
        "send_notification": ("safe", False),
        "create_incident_ticket": ("safe", False),
        "get_on_call_engineer": ("safe", False),
    }


@pytest.mark.parametrize(
    ("replicas", "clamped", "risk", "needs_approval"),
    [
        (10, 5, "safe", False),
        (3, 3, "safe", False),
        (2, 2, "risky", True),
        (0, 1, "risky", True),
        ("4", 4, "safe", False),
    ],
)
async def test_scale_service_replicas_clamped_and_scale_down_needs_approval(replicas, clamped, risk, needs_approval):
    plans = [plan("Plan A", action("scale_service", service=SERVICE, replicas=replicas))]
    out = await strategist.rank_and_select(base_state(plans=plans))
    (scale,) = out["actions"]
    assert scale["tool_args"]["replicas"] == clamped
    assert (scale["risk_level"], scale["requires_approval"]) == (risk, needs_approval)


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="strategist.py:394 int(replicas) is unguarded: a non-numeric LLM value crashes the whole strategist graph",
)
async def test_non_numeric_replicas_does_not_crash_planning():
    plans = [plan("Plan A", action("scale_service", service=SERVICE, replicas="three"))]
    out = await strategist.rank_and_select(base_state(plans=plans))
    assert out["actions"][0]["requires_approval"] is True


@pytest.mark.xfail(
    strict=True,
    reason="strategist.py:393 clamps replicas into a detached dict when the action has no tool_args, "
    "so the action is executed with {} instead of the clamped replica count",
)
async def test_scale_without_tool_args_gets_clamped_args_attached():
    scale = action("scale_service")
    del scale["tool_args"]
    out = await strategist.rank_and_select(base_state(plans=[plan("Plan A", scale)]))
    assert out["actions"][0].get("tool_args", {}).get("replicas") == 2


async def test_unknown_tool_keeps_llm_risk_labels():
    """Tools outside the known list are not re-tagged: the LLM's requires_approval decides the gate."""
    plans = [plan("Plan A", action("flush_cache", requires_approval=False), action("rollback", requires_approval=True))]
    out = await strategist.rank_and_select(base_state(plans=plans))
    assert [(a["tool"], a["requires_approval"]) for a in out["actions"]] == [
        ("flush_cache", False),
        ("rollback", True),
    ]


# ── approval_gate ──────────────────────────────────────────────────────────────


async def test_approval_gate_splits_safe_and_risky():
    actions = [
        action("send_notification"),
        action("restart_service", requires_approval=True, risk="risky"),
        action("scale_service", requires_approval=False),
        {"tool": "mystery", "action": "no approval flag"},
    ]
    out = await strategist.approval_gate(base_state(actions=actions))

    assert [a["tool"] for a in out["approved_actions"]] == ["send_notification", "scale_service", "mystery"]
    assert [a["tool"] for a in out["pending_actions"]] == ["restart_service"]
    assert out["rejected_actions"] == []
    for a in out["approved_actions"]:
        assert a["approval_status"] == "auto_approved"
        assert "approved_at" in a
        assert "approval_id" not in a
    (pending,) = out["pending_actions"]
    assert pending["approval_status"] == "pending"
    uuid.UUID(pending["approval_id"])
    assert "requested_at" in pending
    assert pending["tool_args"] == actions[1]["tool_args"]


async def test_approval_gate_gives_each_pending_action_its_own_id():
    actions = [action("restart_service", requires_approval=True)] * 3
    out = await strategist.approval_gate(base_state(actions=actions))
    ids = {a["approval_id"] for a in out["pending_actions"]}
    assert len(ids) == 3


# ── execute_safe_actions / create_pending_tasks ───────────────────────────────


async def test_execute_safe_actions_calls_mcp_and_records_results(fake_mcp):
    mcp = fake_mcp(
        strategist,
        {
            "send_notification": {"status": "sent", "notification_id": "n-1", "delivered_to": 3, "noise": "x"},
            "scale_service": {"status": "scaled", "result": {"replicas": 3}},
        },
    )
    approved = [
        action("send_notification", channel="all"),
        action("send_notification", channel="slack"),  # duplicate tool -> deduped
        action("scale_service", service=SERVICE, replicas=3),
        action("rollback_deployment"),  # not mapped -> skipped
    ]
    out = await strategist.execute_safe_actions(base_state(approved_actions=approved))

    assert mcp.calls == [
        ("mcp_servers.alert_server", "send_notification", {"channel": "all"}),
        ("mcp_servers.infra_server", "scale_service", {"service": SERVICE, "replicas": 3}),
    ]
    results = out["execution_results"]
    assert [r["status"] for r in results] == ["executed", "executed", "skipped"]
    assert results[0]["result"] == {
        "status": "sent",
        "details": {"notification_id": "n-1", "delivered_to": 3},
    }
    assert results[2]["reason"] == "Unknown tool: rollback_deployment"
    assert [t["tool"] for t in out["delegated_tasks"]] == ["send_notification", "scale_service"]
    assert all(t["status"] == "completed" for t in out["delegated_tasks"])
    assert [tc["server"] for tc in out["tool_calls"]] == ["alert_server", "infra_server"]


async def test_execute_safe_actions_records_mcp_errors_as_unknown_status(fake_mcp):
    fake_mcp(strategist, {"send_notification": {"error": "spawn failed", "tool": "send_notification"}})
    out = await strategist.execute_safe_actions(base_state(approved_actions=[action("send_notification")]))
    assert out["tool_calls"][0]["result_summary"] == "unknown"
    assert out["execution_results"][0]["result"]["status"] == "unknown"


async def test_create_pending_tasks_parks_risky_actions_for_approval():
    pending = [
        {**action("restart_service", requires_approval=True, risk="risky", service=SERVICE), "approval_id": "ap-1"},
        {"action": "bare"},
    ]
    out = await strategist.create_pending_tasks(base_state(pending_actions=pending, delegated_tasks=[{"x": 1}]))
    tasks = out["delegated_tasks"]
    assert tasks[0] == {"x": 1}
    assert tasks[1]["task_id"] == "ap-1"
    assert tasks[1]["status"] == "awaiting_approval"
    assert tasks[1]["tool_args"] == {"service": SERVICE}
    assert tasks[1]["requires_approval"] is True
    assert tasks[2]["tool"] == "?"
    assert tasks[2]["risk_level"] == "risky"
    uuid.UUID(tasks[2]["task_id"])


# ── run_strategist (whole graph) ───────────────────────────────────────────────


async def test_run_strategist_never_executes_risky_actions(fake_llm, fake_mcp):
    fake_llm(strategist, RuntimeError("groq down"))  # fallback plans
    mcp = fake_mcp(strategist, {"scale_service": {"status": "scaled"}})

    result = await strategist.run_strategist(
        "inc-7", SERVICE, "Leak", diagnostician_confidence=0.9, watcher_severity="critical"
    )

    assert result["selected_plan"]["name"].startswith("Plan B")
    assert mcp.tools() == ["scale_service"]
    assert mcp.calls[0][2]["replicas"] == 5
    assert [a["tool"] for a in result["approved_actions"]] == ["scale_service"]
    assert [a["tool"] for a in result["pending_actions"]] == ["restart_service"]
    statuses = {t["tool"]: t["status"] for t in result["delegated_tasks"]}
    assert statuses == {"scale_service": "completed", "restart_service": "awaiting_approval"}
    assert result["pending_actions"][0]["approval_id"] == result["delegated_tasks"][-1]["task_id"]
    assert len(result["errors"]) == 1


async def test_run_strategist_with_llm_plan_and_guardrail(fake_llm, fake_mcp):
    fake_llm(strategist, LLM_PLANS)
    mcp = fake_mcp(strategist, {"send_notification": {"status": "sent"}, "scale_service": {"status": "ok"}})

    result = await strategist.run_strategist("inc-8", SERVICE, "Leak", watcher_severity="high")

    assert result["selected_plan"]["name"] == "Plan A"
    assert mcp.tools() == ["send_notification", "scale_service"]
    assert [a["tool"] for a in result["pending_actions"]] == ["restart_service"]
    assert result["errors"] == []


async def test_run_strategist_with_empty_plans_does_nothing(fake_llm, fake_mcp):
    fake_llm(strategist, {"plans": []})
    mcp = fake_mcp(strategist)
    result = await strategist.run_strategist("inc-8", SERVICE, "Leak")
    assert result["selected_plan"] is None
    assert result["approved_actions"] == result["pending_actions"] == []
    assert mcp.calls == []


# ── full_pipeline ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("diag", [None, {"root_cause": ""}])
async def test_full_pipeline_stops_without_diagnosis(monkeypatch, diag):
    from agents import diagnostician

    async def fake_w2d(service, scenario, detection_context=None):
        return {"watcher": {"should_alert": True}, "diagnostician": diag}

    async def must_not_run(**_):
        raise AssertionError("strategist must not run")

    monkeypatch.setattr(diagnostician, "watcher_to_diagnostician", fake_w2d)
    monkeypatch.setattr(strategist, "run_strategist", must_not_run)

    result = await strategist.full_pipeline(SERVICE)
    assert result == {"watcher": {"should_alert": True}, "diagnostician": diag, "strategist": None}


async def test_full_pipeline_passes_diagnosis_and_detection_context(monkeypatch):
    from agents import diagnostician

    watcher_out = {"incident_id": "inc-3", "severity": "critical"}
    diag_out = {"root_cause": "Leak", "diagnosis": {"root_cause_category": "memory_leak"}, "confidence": 0.85}
    seen: dict = {}

    async def fake_w2d(service, scenario, detection_context=None):
        seen["w2d_ctx"] = detection_context
        return {"watcher": watcher_out, "diagnostician": diag_out}

    async def fake_run_strategist(**kwargs):
        seen["kwargs"] = kwargs
        return {"approved_actions": []}

    monkeypatch.setattr(diagnostician, "watcher_to_diagnostician", fake_w2d)
    monkeypatch.setattr(strategist, "run_strategist", fake_run_strategist)

    ctx = {"detection_metrics": {"status": "up"}}
    result = await strategist.full_pipeline(SERVICE, "mem", detection_context=ctx)

    assert result["strategist"] == {"approved_actions": []}
    assert seen["w2d_ctx"] is ctx
    assert seen["kwargs"] == {
        "incident_id": "inc-3",
        "service": SERVICE,
        "root_cause": "Leak",
        "diagnosis": {"root_cause_category": "memory_leak"},
        "diagnostician_confidence": 0.85,
        "watcher_severity": "critical",
        "scenario": "mem",
        "detection_context": ctx,
    }
