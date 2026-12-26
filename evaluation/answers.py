"""What the Diagnostician was shown and what it answered, kept from a replay for the judge (P5-T4).

``captured`` listens at the Commander's calls to the Diagnostician and the Strategist, so keeping answers costs no model
call. ``render`` writes one as text: the judge and the person who checks the judge read the same.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

Answer = dict[str, Any]


@contextmanager
def captured() -> Iterator[list[Answer]]:
    """Every first diagnosis made inside the block: its service, the evidence shown to the model, the diagnosis and the
    first plan. A second try after a failed fix is left out, and so is an answer the rules gave."""
    from agents import diagnostician, strategist

    out: list[Answer] = []
    shown: dict[str, str] = {}
    real_brief, real_diagnose, real_plan = diagnostician.brief, diagnostician.diagnose, strategist.plan

    def brief(signal: Any, *args: Any, **kwargs: Any) -> str:
        shown[signal.service] = real_brief(signal, *args, **kwargs)
        return shown[signal.service]

    async def diagnose(signal: Any, *args: Any, **kwargs: Any) -> Any:
        d = await real_diagnose(signal, *args, **kwargs)
        if not kwargs.get("ruled_out") and not d.degraded and signal.service in shown:
            answer = {"service": signal.service, "evidence": shown[signal.service]}
            out.append({**answer, "diagnosis": d.model_dump(mode="json"), "plan": None})
        return d

    async def plan(diagnosis: Any, root: str, *args: Any, **kwargs: Any) -> Any:
        plans = await real_plan(diagnosis, root, *args, **kwargs)
        said = diagnosis.model_dump(mode="json")
        for a in out:
            if a["plan"] is None and a["service"] == root and a["diagnosis"] == said and plans:
                a["plan"] = plans[0].model_dump(mode="json")
        return plans

    with (
        patch.object(diagnostician, "brief", brief),
        patch.object(diagnostician, "diagnose", diagnose),
        patch.object(strategist, "plan", plan),
    ):
        yield out


# --- as text ---------------------------------------------------------------------------------------------


def _short(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.4g}"
    if isinstance(value, dict):
        return ", ".join(f"{k} {_short(v)}" for k, v in value.items() if v is not None)
    if isinstance(value, list):
        return "; ".join(_short(v) for v in value) or "none"
    return str(value)


def evidence_text(evidence: str) -> str:
    """The evidence in sections. When it was cut to fit the prompt it is no JSON any more and is shown as it is."""
    try:
        e = json.loads(evidence)
    except ValueError:
        return evidence
    triage, rollout = e.get("triage") or {}, e.get("rollout") or {}
    prior = (triage.get("type_prior") or {}).get("probabilities")
    lines = [
        f"Service: {e.get('root_service')}. Also showing symptoms: "
        + (", ".join(s for s in triage.get("affected") or [] if s != e.get("root_service")) or "none"),
        "",
        "Alert:",
        *(
            f"- {a.get('metric')} is {_short(a.get('value'))}, alert level {_short(a.get('threshold'))}"
            for a in e.get("anomalies") or []
        ),
        "",
        f"Metrics now: {_short(e.get('metrics_now'))}",
        *(f"Last 30 min, {m}: {_short(h)}" for m, h in (e.get("metric_history_30m") or {}).items()),
        "",
        f"Workload: {_short(e.get('workload'))}",
        f"Recent deploy: {'yes' if rollout.get('recent_deploy') else 'no'}. Revisions: {_short(rollout.get('revisions'))}",
    ]
    if prior:
        likely = sorted(prior.items(), key=lambda kv: -kv[1])[:3]
        lines.append("Classifier's guess: " + ", ".join(f"{k} {v:.0%}" for k, v in likely))
    lines += ["", "Log lines and events:", *(f"- {x}" for x in e.get("evidence_lines") or ["none"])]
    return "\n".join(lines)


def answer_text(answer: Answer) -> str:
    """The top hypothesis and the first plan."""
    top = (answer["diagnosis"].get("hypotheses") or [{}])[0]
    plan = answer.get("plan")
    lines = [
        f"Cause: {top.get('cause')}",
        f"Type: {top.get('category')} (confidence {float(top.get('confidence') or 0):.0%})",
        "Because:",
        *(f"- {x}" for x in top.get("evidence") or ["no evidence given"]),
        "",
    ]
    if plan:
        steps = [
            _short({"": a["tool"], **{k: v for k, v in a["args"].items() if k in ("service", "replicas")}}).strip()
            for a in plan["actions"]
        ]
        lines += [f"Plan: {plan['title']}", *(f"- {s}" for s in steps), f"Why: {plan.get('rationale') or 'not said'}"]
    else:
        lines.append("Plan: none; handed over to a person with the ranked causes.")
    return "\n".join(lines)


def render(answer: Answer) -> str:
    return f"EVIDENCE\n{evidence_text(answer['evidence'])}\n\nANSWER\n{answer_text(answer)}"
