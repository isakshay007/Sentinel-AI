"""Strategist: two or three ways to fix the diagnosed cause, each one the system can actually carry out.

Every plan has a risk tier, the services it can hurt (blast radius), the step that undoes it and the check that
proves it worked. Plans come from the rule catalog (agents/rules.py), fitted to the cluster: no rollback
without an earlier revision (the Phase 2 cache_failure run rolled back a one-revision Deployment and changed
nothing), no single-pod delete on a one-replica service, replicas within the limit. A model ranks them and may
propose one more, which must pass the same checks; the tier is always computed from the tool registry, never
taken from the model. With no model the catalog's order stands.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from agents import rules
from agents import tools as registry
from agents.diagnostician import parse_json
from agents.ports import LLMFactory, Ports
from agents.schemas import Action, Diagnosis, Plan, TriageResult
from agents.untrusted import without_links

logger = logging.getLogger(__name__)

MAX_PLANS = 3
ACTION_TOOLS = registry.ACTIONS

SYSTEM = """You are the Strategist of Sentinel, an SRE agent for a Kubernetes microservice demo.
Given the diagnosis and candidate plans, rank the candidates best first, and optionally propose at most one
other plan using only these tools: %s (args: service, and replicas for scale_workload). Prefer the least risky
plan that addresses the most likely cause. The candidates come in the order the runbook gives, each with its reason:
change that order only for a fact in the diagnosis that speaks against it. More replicas help a service that is short of
CPU, not one that is slow or failing for another reason. Answer with one JSON object and nothing else:
{"ranking": [candidate indexes, best first], "rationales": {"<index>": one sentence},
 "proposed": null or {"title": str, "actions": [{"tool": str, "args": {...}}], "rationale": str}}"""


class _Proposed(BaseModel):
    title: str
    actions: list[Action]
    rationale: str = ""


class ModelAnswer(BaseModel):
    ranking: list[int] = Field(default_factory=list)
    rationales: dict[str, str] = Field(default_factory=dict)
    proposed: _Proposed | None = None


def validate(plan: Plan, root: str, context: dict[str, Any]) -> list[str]:
    """Why the plan cannot run on this cluster now; empty when it can."""
    problems = []
    replicas = rules.replicas_of(context)
    revisions = rules.revisions_of(context)
    if not plan.actions:
        problems.append("no action")
    for a in plan.actions:
        if a.tool not in ACTION_TOOLS:
            problems.append(f"{a.tool} is not an action Sentinel may take")
            continue
        if a.args.get("service") != root:
            problems.append(f"{a.tool} targets {a.args.get('service')!r}, not the root service {root}")
        if a.tool == "rollback_workload" and revisions < 2:
            problems.append(f"{root} has {revisions} revision(s): nothing earlier to roll back to")
        if a.tool == "delete_pod" and (replicas or 0) < 2:
            problems.append(f"{root} has {replicas or 0} replica(s): deleting its pod takes it down")
        if a.tool == "scale_workload":
            n = a.args.get("replicas")
            if not isinstance(n, int) or not 1 <= n <= registry.MAX_REPLICAS:
                problems.append(f"replicas must be 1..{registry.MAX_REPLICAS}, got {n!r}")
            elif replicas is not None and n == replicas:
                problems.append(f"{root} already has {n} replica(s)")
    return problems


def _signature(plan: Plan) -> tuple[tuple[str, str], ...]:
    """What the plan does to the cluster: tools and targets, not the reason text or the PR that records it."""
    return tuple(
        (a.tool, str(sorted((k, v) for k, v in a.args.items() if k != "reason")))
        for a in plan.actions
        if a.tool != "open_rollback_pr"
    )


def candidates(
    diagnosis: Diagnosis,
    root: str,
    triage: TriageResult | None,
    context: dict[str, Any],
    tried: list[Plan] | None = None,
    min_confidence: float = 0.0,
) -> list[Plan]:
    """Catalog plans for the top hypothesis, topped up from the next ones: valid, distinct, and not one that
    already failed in this incident (``tried``). A hypothesis below ``min_confidence`` gets no plan: too doubtful to
    act on when it leads, it is no better behind a cause that has no plan of its own (found by replay, P5-T3: a
    service restarted because the one it calls was down)."""
    radius = list(triage.blast_radius) if triage else []
    out: list[Plan] = []
    seen = [*(tried or [])]
    for i, h in enumerate(diagnosis.hypotheses):
        if h.confidence < min_confidence:
            continue
        for p in rules.plans_for(h, i, root, context):
            if not validate(p, root, context) and all(_signature(p) != _signature(q) for q in [*seen, *out]):
                out.append(p.model_copy(update={"blast_radius": radius}))
        if len(out) >= 2:
            break
    return out[:MAX_PLANS]


async def _ask(
    factory: LLMFactory, diagnosis: Diagnosis, plans: list[Plan], root: str, context: dict[str, Any]
) -> ModelAnswer:
    llm = factory(temperature=0.1, json_only=True)
    brief = {
        "root_service": root,
        "short_of_cpu": bool(context.get("cpu_busy")),
        "hypotheses": [
            {"cause": h.cause, "category": h.category, "confidence": h.confidence} for h in diagnosis.hypotheses[:3]
        ],
        "candidates": [
            {
                "index": i,
                "title": p.title,
                "tier": p.tier,
                "why": p.rationale,
                "actions": [a.model_dump() for a in p.actions],
            }
            for i, p in enumerate(plans)
        ],
    }
    messages: list[Any] = [
        SystemMessage(content=SYSTEM % sorted(ACTION_TOOLS)),
        HumanMessage(content=json.dumps(brief, default=str)),
    ]
    reply = await llm.ainvoke(messages)
    return ModelAnswer.model_validate(parse_json(str(reply.text)))


def _proposed(answer: ModelAnswer, diagnosis: Diagnosis, root: str, triage: TriageResult | None) -> Plan | None:
    if answer.proposed is None:
        return None
    actions = [
        a.model_copy(update={"args": {k: without_links(v) if isinstance(v, str) else v for k, v in a.args.items()}})
        for a in answer.proposed.actions[:3]
    ]
    top = diagnosis.top
    return Plan(
        title=without_links(answer.proposed.title)[:120],
        hypothesis=0,
        actions=actions,
        tier=rules.plan_tier(actions),
        blast_radius=list(triage.blast_radius) if triage else [],
        verification=rules.check_for(root, top.category if top else "unknown"),
        rationale=without_links(answer.proposed.rationale)[:300],
    )


async def plan(
    diagnosis: Diagnosis,
    root: str,
    ports: Ports,
    triage: TriageResult | None = None,
    context: dict[str, Any] | None = None,
    tried: list[Plan] | None = None,
    min_confidence: float = 0.0,
) -> list[Plan]:
    """Up to three valid plans for the root service, best first, none of them one already ``tried``."""
    context = context or {}
    tried = tried or []
    plans = candidates(diagnosis, root, triage, context, tried, min_confidence)
    if ports.llm is None or not plans:
        return plans
    try:
        answer = await _ask(ports.llm, diagnosis, plans, root, context)
    except Exception as exc:  # no model, or no usable answer: the catalog's order stands
        logger.warning("[STRATEGIST] no model answer (%s); catalog order", str(exc)[:160])
        return plans
    order = [i for i in dict.fromkeys(answer.ranking) if 0 <= i < len(plans)]
    ranked = [plans[i] for i in order] + [p for i, p in enumerate(plans) if i not in order]
    busy = context.get("cpu_busy") or any(h.category == "cpu_overload" for h in diagnosis.hypotheses[:1])
    if not busy:  # the model likes to scale because it is gentle, not because it helps
        ranked.sort(key=lambda p: any(a.tool == "scale_workload" for a in p.actions))
    for i, p in enumerate(plans):
        if why := answer.rationales.get(str(i)):
            p.rationale = without_links(why)[:300]
    extra = _proposed(answer, diagnosis, root, triage)
    if extra is not None:
        problems = validate(extra, root, context)
        if problems:
            logger.info("[STRATEGIST] the model's plan was refused: %s", "; ".join(problems))
        elif all(_signature(extra) != _signature(q) for q in [*ranked, *tried]):
            ranked.append(extra)
    return ranked[:MAX_PLANS]
