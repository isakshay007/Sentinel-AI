"""The evaluation's scenarios: fault templates crossed with services and intensities, each with its ground truth
(P5-T1, docs/evals/scenarios.md).

    uv run python -m evaluation.scenarios            # every scenario, with its truth and split
    uv run python -m evaluation.scenarios --summary  # counts

Everything here is decided before any system runs: what is broken, which diagnoses are right, which incidents
count as noticing it, and which actions fix it. The recorder (evaluation/recorder.py) injects ``fault``; the
systems under test never see this file's answers.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from backend.telemetry import DEPENDENCIES, SERVICES
from faults import catalog
from faults.catalog import NAMESPACE, Fault

DEV_SHARE = 0.25  # of the scenarios that are not dev already
ORDER_SEED = 5
SPACING = 3  # scenarios between two on the same target: a "recent deploy" must not be the previous scenario's
CHAOS_CAP = "10m"  # Chaos Mesh ends an experiment on its own after this

# Generated but not recorded: 107 did not fit the phase's budget. Chosen from this list alone, before any test
# scenario was replayed: each is the same kind of fault on the same service as one that stays, at another
# intensity, on another dependency or by another network fault. No service and no template is lost.
CUT = frozenset(
    {
        *(f"delay-{s}-100ms" for s in ("checkout", "product-catalog")),
        *(f"delay-{s}-300ms" for s in ("ad", "currency", "frontend", "payment", "quote", "valkey-cart")),
        *(f"delay-{s}-1000ms" for s in ("cart", "checkout", "email", "product-catalog", "recommendation", "shipping")),
        "loss-product-catalog-25pct",
        "cpu-frontend-2w",
        *(f"memory-{s}-near-limit" for s in ("ad", "cart", "email", "recommendation")),
        *(f"memory-{s}-over-limit" for s in ("frontend", "frontend-proxy", "payment")),
        "flag-cart-cartfailure-50pct",
        "flag-payment-paymentfailure-50pct",
        "flag-shipping-intlshippingslowdown-10sec",
        "flag-email-emailmemoryleak-1000x",
        *(f"bad-address-checkout-{d}" for d in ("currency", "product-catalog", "shipping")),
        *(f"bad-address-frontend-{d}" for d in ("cart", "currency")),
    }
)

RESTART, SCALE, ROLLBACK = "restart_workload", "scale_workload", "rollback_workload"

# Memory limit (Mi) and request of each service, and the share of the limit it uses at rest (median of 23 hours
# in sentinel_ml.metrics). The recorder checks the limits against the cluster before it starts.
MEMORY_MI: dict[str, tuple[int, int, float]] = {
    "frontend-proxy": (90, 64, 0.19),
    "frontend": (250, 160, 0.37),
    "ad": (300, 256, 0.62),
    "cart": (160, 96, 0.39),
    "email": (100, 80, 0.54),
    "payment": (140, 96, 0.61),
    "recommendation": (500, 128, 0.39),
}

# The dependency addresses each service reads from its environment (chart 0.43.1).
ADDRESSES: dict[str, dict[str, str]] = {
    "checkout": {
        "CART_ADDR": "cart:8080",
        "CURRENCY_ADDR": "currency:8080",
        "EMAIL_ADDR": "http://email:8080",
        "PAYMENT_ADDR": "payment:8080",
        "PRODUCT_CATALOG_ADDR": "product-catalog:8080",
        "SHIPPING_ADDR": "http://shipping:8080",
    },
    "frontend": {
        "CART_ADDR": "cart:8080",
        "CHECKOUT_ADDR": "checkout:8080",
        "CURRENCY_ADDR": "currency:8080",
        "PRODUCT_CATALOG_ADDR": "product-catalog:8080",
        "RECOMMENDATION_ADDR": "recommendation:8080",
    },
    "cart": {"VALKEY_ADDR": "valkey-cart:6379"},
    "recommendation": {"PRODUCT_CATALOG_ADDR": "product-catalog:8080"},
    "shipping": {"QUOTE_ADDR": "http://quote:8080"},
}


@dataclass(frozen=True)
class Scenario:
    id: str
    template: str
    fault: Fault | None  # None: nothing is injected
    target: str | None  # the service at fault; None when healthy
    category: str  # a faults.catalog category, or "none"
    accepts: frozenset[str] = frozenset()  # Diagnostician categories that are right
    fixes: frozenset[str] = frozenset()  # actions on the target that end or relieve the fault; empty: escalate
    intensity: str = ""
    split: str = field(default="test", compare=False)

    @property
    def healthy(self) -> bool:
        return self.category == "none"

    @property
    def detects(self) -> frozenset[str]:
        """Services where an incident counts as noticing the fault: the target and everything that depends on it."""
        return frozenset() if self.target is None or self.healthy else upstream(self.target) | {self.target}


def upstream(service: str) -> frozenset[str]:
    """Every service that calls ``service``, directly or through others."""
    found: set[str] = set()
    todo = [service]
    while todo:
        callee = todo.pop()
        for caller, callees in DEPENDENCIES.items():
            if callee in callees and caller not in found:
                found.add(caller)
                todo.append(caller)
    return frozenset(found)


# --- templates -------------------------------------------------------------------------------------------


def _chaos(kind: str, name: str, target: str, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": kind,
        "metadata": {"name": name, "namespace": NAMESPACE},
        "spec": {
            "mode": "all",
            "selector": {"labelSelectors": {"app.kubernetes.io/component": target}},
            "duration": CHAOS_CAP,
            **spec,
        },
    }


def _scenario(
    template: str,
    target: str,
    category: str,
    accepts: Sequence[str],
    fixes: Sequence[str],
    intensity: str = "",
    description: str = "",
    **fault: Any,
) -> Scenario:
    sid = "-".join(p for p in (template, target, intensity) if p).lower().replace("%", "pct").replace("_", "-")
    if "kind" in fault:
        fault = {"mechanism": "chaos", "generated": _chaos(fault["kind"], sid, target, fault["spec"])}
    f = Fault(id=sid, target=target, slos=(), description=description, category=category, **fault)  # type: ignore[arg-type]
    return Scenario(sid, template, f, target, category, frozenset(accepts), frozenset(fixes), intensity)


def _pod_failure() -> list[Scenario]:
    spec = {"action": "pod-failure"}
    # New pods are not part of a running experiment, so a restart does end it (seen live in phase 3)
    return [
        _scenario(
            "pod-failure", s, "service_down", ("service_down", "crash_loop"), (RESTART,), kind="PodChaos", spec=spec
        )
        for s in SERVICES
    ]


def _network() -> list[Scenario]:
    behind = [s for s in SERVICES if s != "frontend-proxy"]  # the proxy's own delay reaches only the load generator
    pairs = [(s, ms) for ms in (300, 1000) for s in behind]
    pairs += [(s, 100) for s in ("checkout", "product-catalog", "valkey-cart")]
    out = [
        _scenario(
            "delay",
            s,
            "latency_spike",
            ("latency_spike",),
            (RESTART,),
            f"{ms}ms",
            kind="NetworkChaos",
            spec={"action": "delay", "delay": {"latency": f"{ms}ms", "jitter": f"{ms // 6}ms", "correlation": "0"}},
        )
        for s, ms in pairs
    ]
    return out + [
        _scenario(
            "loss",
            s,
            "latency_spike",
            ("latency_spike", "error_spike"),
            (RESTART,),
            "25%",
            kind="NetworkChaos",
            spec={"action": "loss", "loss": {"loss": "25", "correlation": "0"}},
        )
        for s in ("cart", "checkout", "frontend", "payment", "product-catalog")
    ]


def _cpu() -> list[Scenario]:
    # Only frontend has a CPU limit; without one the stress borrows idle cores and nothing degrades
    return [
        _scenario(
            "cpu",
            "frontend",
            "cpu_overload",
            ("cpu_overload",),
            (RESTART, SCALE),
            f"{n}w",
            kind="StressChaos",
            spec={"stressors": {"cpu": {"workers": n, "load": 100}}},
        )
        for n in (2, 4, 8)
    ]


def _memory() -> list[Scenario]:
    out = []
    for s, (limit, _, used) in MEMORY_MI.items():
        for name, share, accepts in (
            ("near-limit", 0.92, ("memory_leak",)),
            ("over-limit", 1.2, ("memory_leak", "crash_loop")),
        ):
            size = math.floor(limit * (share - used) * 1.048576)  # Mi to MB
            out.append(
                _scenario(
                    "memory",
                    s,
                    "memory_leak",
                    accepts,
                    (RESTART,),
                    name,
                    kind="StressChaos",
                    spec={"stressors": {"memory": {"workers": 1, "size": f"{size}MB"}}},
                )
            )
    return out


def _flags() -> list[Scenario]:
    """The demo's own bugs. Most have no remedy Sentinel may apply (the flag is the fix): escalate."""
    error, slow = ("error_spike",), ("latency_spike",)
    table: list[tuple[str, str, str, str, tuple[str, ...], tuple[str, ...]]] = [
        ("adFailure", "on", "ad", "error_rate_spike", error, ()),
        ("adHighCpu", "on", "ad", "cpu_overload", ("cpu_overload",), ()),
        ("adManualGc", "on", "ad", "cpu_overload", ("cpu_overload", "latency_spike"), ()),
        ("cartFailure", "50%", "cart", "error_rate_spike", error, ()),
        ("cartFailure", "100%", "cart", "error_rate_spike", error, ()),
        ("paymentFailure", "10%", "payment", "error_rate_spike", error, ()),
        ("paymentFailure", "50%", "payment", "error_rate_spike", error, ()),
        ("paymentFailure", "100%", "payment", "error_rate_spike", error, ()),
        ("productCatalogFailure", "on", "product-catalog", "error_rate_spike", error, ()),
        ("productCatalogLockContention", "on", "product-catalog", "latency_spike", slow, ()),
        ("intlShippingSlowdown", "5sec", "shipping", "latency_spike", slow, ()),
        ("intlShippingSlowdown", "10sec", "shipping", "latency_spike", slow, ()),
        # A restart frees what leaked: the accepted relief until the code is fixed
        ("emailMemoryLeak", "100x", "email", "memory_leak", ("memory_leak", "crash_loop"), (RESTART,)),
        ("emailMemoryLeak", "1000x", "email", "memory_leak", ("memory_leak", "crash_loop"), (RESTART,)),
        ("recommendationCacheFailure", "on", "recommendation", "memory_leak", ("memory_leak",), (RESTART,)),
        ("loadGeneratorFloodHomepage", "on", "frontend", "cpu_overload", ("cpu_overload", "latency_spike"), (SCALE,)),
    ]
    return [
        _scenario("flag", target, category, accepts, fixes, f"{flag}-{v}", mechanism="flag", flag=flag, variant=v)
        for flag, v, target, category, accepts, fixes in table
    ]


def _bad_rollouts() -> list[Scenario]:
    out = []
    for service, addresses in ADDRESSES.items():
        for var, good in addresses.items():
            bad = f"{good.rsplit(':', 1)[0]}:9999"
            out.append(
                _scenario(
                    "bad-address",
                    service,
                    "bad_deployment",
                    ("bad_deployment",),
                    (ROLLBACK,),
                    var.removesuffix("_ADDR"),
                    mechanism="rollout",
                    bad_env={var: bad},
                    good_env={var: good},
                )
            )
    for service in ("ad", "cart", "email", "frontend", "recommendation"):
        limit, request, used = MEMORY_MI[service]
        out.append(
            _scenario(
                "bad-memory",
                service,
                "bad_deployment",
                ("bad_deployment",),
                (ROLLBACK,),
                mechanism="rollout",
                bad_memory=f"{math.floor(limit * used * 0.35)}Mi",  # of what it uses at rest; at half, email got by
                good_memory=(f"{limit}Mi", f"{request}Mi"),
            )
        )
    return out


def _healthy() -> list[Scenario]:
    quiet = [Scenario(f"healthy-{i}", "healthy", None, None, "none") for i in range(1, 7)]
    out = []
    for s in ("ad", "checkout", "frontend", "recommendation"):
        # Fault.category is what a journal would say; this one is never journalled, since nothing breaks
        f = Fault(
            f"harmless-deploy-{s}",
            "rollout",
            s,
            (),
            "a rollout that changes nothing the service reads",
            "bad_deployment",
            bad_env={"BUILD_NOTE": "2"},
            good_env={"BUILD_NOTE": ""},
        )
        out.append(Scenario(f.id, "harmless-deploy", f, s, "none"))
    return quiet + out


# --- split and order -------------------------------------------------------------------------------------


def _known(s: Scenario) -> bool:
    """Whether a catalog fault, which the models were trained on and the prompts tuned with, is the same thing: the
    same flag, or the same kind of chaos or rollout on the same target. A new intensity does not make it new."""
    if s.fault is None or s.healthy:
        return False
    for f in catalog.FAULTS:
        if f.target != s.target or f.mechanism != s.fault.mechanism:
            continue
        if f.mechanism == "flag" and f.flag != s.fault.flag:
            continue
        if f.mechanism == "rollout" and f.bad_env.keys() != s.fault.bad_env.keys():
            continue
        if f.mechanism == "chaos" and f.category != s.category:
            continue
        return True
    return False


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _split(scenarios: Sequence[Scenario]) -> list[Scenario]:
    dev = {s.id for s in scenarios if _known(s)}
    for template in {s.template for s in scenarios}:
        rest = sorted((s.id for s in scenarios if s.template == template and s.id not in dev), key=_hash)
        dev |= set(rest[: round(len(rest) * DEV_SHARE)])
    return [replace(s, split="dev" if s.id in dev else "test") for s in scenarios]


def build() -> list[Scenario]:
    every = [*_pod_failure(), *_network(), *_cpu(), *_memory(), *_flags(), *_bad_rollouts(), *_healthy()]
    # Split first: cutting must not move a scenario between dev and test
    return [s for s in _split(every) if s.id not in CUT]


SCENARIOS: tuple[Scenario, ...] = tuple(build())
BY_ID: dict[str, Scenario] = {s.id: s for s in SCENARIOS}


def recording_order(scenarios: Sequence[Scenario] = SCENARIOS, seed: int = ORDER_SEED) -> list[Scenario]:
    """Shuffled, so a slow change of the cluster does not fall on one template, with SPACING scenarios between two
    on the same target. The targets with most scenarios left go first, or they would end up side by side."""
    left = list(scenarios)
    random.Random(seed).shuffle(left)  # noqa: S311 - a repeatable order, not a secret
    out: list[Scenario] = []
    while left:
        recent = {s.target for s in out[-SPACING:] if s.target}
        count = Counter(s.target for s in left)
        free = [s for s in left if s.target not in recent] or left
        urgent = max(count[s.target] for s in free)
        # Only when a target could no longer be spread over what is left; otherwise the shuffled order stands
        pick = (
            next((s for s in free if count[s.target] == urgent), free[0])
            if urgent * (SPACING + 1) >= len(left)
            else free[0]
        )
        out.append(pick)
        left.remove(pick)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.scenarios", description=__doc__.split("\n")[0])
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args(argv)
    if not args.summary:
        for s in SCENARIOS:
            fix = "/".join(sorted(s.fixes)) or ("silence" if s.healthy else "escalate")
            print(f"{s.split:4} {s.id:48} {s.category:17} {fix}")
    for name in ("split", "template", "category"):
        print(f"{name}: {dict(Counter(getattr(s, name) for s in SCENARIOS))}")
    print(f"{len(SCENARIOS)} scenarios")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
