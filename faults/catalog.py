"""The fault catalog: every fault Sentinel is tested against in the OpenTelemetry Demo (P2-T3).

Three mechanisms:
- ``chaos``: a Chaos Mesh experiment in ``deploy/chaos/`` (infrastructure-level: pods, network, CPU, memory).
- ``flag``: one of the demo's flagd feature flags (application-level bugs built into the demo).
- ``rollout``: a bad configuration rolled out to a Deployment (a "bad deploy" with a revision to roll back to).

The SLO ids refer to ``docs/v2/slo.md``. ``v1`` names the docker-compose fault this replaces, if any.
The scenario generator (P5-T1) and the console's fault dialog (P2-T5) build on this catalog.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, get_args

NAMESPACE = "otel-demo"
CHAOS_DIR = Path(__file__).resolve().parent.parent / "deploy" / "chaos"

Mechanism = Literal["chaos", "flag", "rollout"]
Category = Literal["service_down", "latency_spike", "cpu_overload", "memory_leak", "error_rate_spike", "bad_deployment"]
CATEGORIES: tuple[str, ...] = get_args(Category)


@dataclass(frozen=True)
class Fault:
    id: str
    mechanism: Mechanism
    target: str  # Deployment (app.kubernetes.io/component) the fault hits
    slos: tuple[str, ...]  # SLOs expected to degrade
    description: str
    category: Category  # the incident type it should produce: the label phase 4's models learn
    v1: str | None = None
    manifest: str | None = None  # chaos: file name in deploy/chaos/
    flag: str | None = None  # flag: flagd flag name
    variant: str | None = None  # flag: variant to switch on
    bad_env: dict[str, str] = field(default_factory=dict)  # rollout: env that breaks the service
    good_env: dict[str, str] = field(default_factory=dict)  # rollout: env that restores it ("" removes it)
    generated: dict[str, Any] = field(default_factory=dict)  # chaos: the manifest itself (evaluation/scenarios.py)
    bad_memory: str | None = None  # rollout: a memory limit the service cannot live with
    good_memory: tuple[str, str] | None = None  # rollout: the (limit, request) that restores it

    @property
    def manifest_path(self) -> Path:
        if self.manifest is None:
            raise ValueError(f"{self.id} is not a Chaos Mesh fault")
        return CHAOS_DIR / self.manifest


FAULTS: tuple[Fault, ...] = (
    # --- the 5 v1 fault types, now at the infrastructure level --------------------------------------
    Fault(
        id="payment-down",
        mechanism="chaos",
        target="payment",
        slos=("S4", "S3"),
        description="Payment pods held in a failed state",
        category="service_down",
        v1="kill_service",
        manifest="payment-down.yaml",
    ),
    Fault(
        id="cache-down",
        mechanism="chaos",
        target="valkey-cart",
        slos=("S5", "S1"),
        description="The cart's Valkey cache is unavailable",
        category="service_down",
        v1="cache_failure",
        manifest="valkey-down.yaml",
    ),
    Fault(
        id="catalog-latency",
        mechanism="chaos",
        target="product-catalog",
        slos=("S2",),
        description="300 ms (±50 ms) network delay on product-catalog",
        category="latency_spike",
        v1="network_latency",
        manifest="product-catalog-latency.yaml",
    ),
    Fault(
        id="frontend-cpu",
        mechanism="chaos",
        target="frontend",
        slos=("S2",),
        description="Two busy CPU workers inside the frontend container",
        category="cpu_overload",
        v1="cpu_spike",
        manifest="frontend-cpu-stress.yaml",
    ),
    Fault(
        id="recommendation-memory",
        mechanism="chaos",
        target="recommendation",
        slos=("S2",),
        description="420 MB allocated inside recommendation (limit 500 Mi): OOM kills",
        category="memory_leak",
        v1="memory_leak",
        manifest="recommendation-memory.yaml",
    ),
    # --- bad deploy -----------------------------------------------------------------------------------
    Fault(
        id="bad-deploy-checkout",
        mechanism="rollout",
        target="checkout",
        slos=("S3",),
        description="New checkout revision points at the wrong payment port",
        category="bad_deployment",
        bad_env={"PAYMENT_ADDR": "payment:9999"},
        good_env={"PAYMENT_ADDR": "payment:8080"},
    ),
    # --- application bugs built into the demo ---------------------------------------------------------
    Fault(
        id="payment-failure",
        mechanism="flag",
        target="payment",
        slos=("S4", "S3"),
        description="Half of payment charges fail, so about half of checkouts fail",
        category="error_rate_spike",
        flag="paymentFailure",
        variant="50%",
    ),
    Fault(
        id="cart-failure",
        mechanism="flag",
        target="cart",
        slos=("S5",),
        description="Half of the cart emptyings after checkout go to a broken store; users see no error",
        category="error_rate_spike",
        flag="cartFailure",
        variant="50%",
    ),
    Fault(
        id="email-memory-leak",
        mechanism="flag",
        target="email",
        slos=("S3",),
        description="Each order confirmation leaks 100x its size in the email service; slow growth to an OOM kill",
        category="memory_leak",
        flag="emailMemoryLeak",
        variant="100x",
    ),
    Fault(
        id="ad-high-cpu",
        mechanism="flag",
        target="ad",
        slos=("S2",),
        description="The ad service burns CPU on every ad request; ads are best-effort, so the shop stays up",
        category="cpu_overload",
        flag="adHighCpu",
        variant="on",
    ),
    Fault(
        id="recommendation-cache-failure",
        mechanism="flag",
        target="recommendation",
        slos=("S2",),
        description="Recommendation's cache fails; it recomputes and its memory grows",
        category="memory_leak",
        flag="recommendationCacheFailure",
        variant="on",
    ),
)

BY_ID: dict[str, Fault] = {f.id: f for f in FAULTS}


def get(fault_id: str) -> Fault:
    try:
        return BY_ID[fault_id]
    except KeyError:
        raise KeyError(f"unknown fault {fault_id!r}; known: {', '.join(sorted(BY_ID))}") from None
