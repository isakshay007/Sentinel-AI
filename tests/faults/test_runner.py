import json
from collections.abc import Sequence
from dataclasses import replace

import pytest

from faults import catalog
from faults.runner import Kubectl, RolloutUnfinished, active, inject, recover, set_flag_variant

CONFIG = {
    "flags": {
        "paymentFailure": {"defaultVariant": "off", "variants": {"off": 0, "50%": 0.5, "100%": 1}},
        "adHighCpu": {"defaultVariant": "off", "variants": {"off": False, "on": True}},
    }
}


class Recorder:
    def __init__(self, config: dict | None = None, chaos: str = "", reload_after: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.config = config or CONFIG
        self.chaos = chaos
        self.served = json.loads(json.dumps(self.config))  # what flagd serves; catches up after reload_after polls
        self.reload_after = reload_after
        self.polls = 0

    def __call__(self, args: Sequence[str], stdin: str | None) -> str:
        args = list(args)
        self.calls.append(args)
        if "configmap" in args and "get" in args:
            return json.dumps(self.config)
        if "podchaos,networkchaos,stresschaos" in args:
            return self.chaos
        if "patch" in args:
            self.config = json.loads(json.loads(args[-1])["data"]["demo.flagd.json"])
            self.polls = 0
        if "--raw" in args:
            assert stdin is not None
            self.polls += 1
            if self.polls > self.reload_after:
                self.served = self.config
            flag = args[args.index("--raw") + 1].rsplit("/", 1)[1]
            spec, asked = self.served["flags"][flag], json.loads(stdin)["context"]
            variant = spec["defaultVariant"]
            if "targeting" in spec:  # as flagd: the rule answers, never the default
                condition, then, other = spec["targeting"]["if"]
                attribute, value = condition["=="]
                variant = then if asked.get(attribute["var"]) == value else other
            return json.dumps({"key": flag, "variant": variant})
        return ""

    def verbs(self) -> list[str]:
        return [" ".join(c[5:7]) for c in self.calls]


def kubectl(rec: Recorder) -> Kubectl:
    return Kubectl("ctx", run=rec, sleep=lambda _: None)


def test_every_call_is_pinned_to_context_and_namespace() -> None:
    rec = Recorder()
    inject(catalog.get("payment-down"), kubectl(rec))
    assert rec.calls[0][:5] == ["kubectl", "--context", "ctx", "-n", "otel-demo"]


def test_chaos_inject_and_recover() -> None:
    rec = Recorder()
    fault = catalog.get("catalog-latency")
    inject(fault, kubectl(rec))
    recover(fault, kubectl(rec))
    assert rec.calls[0][5:] == ["apply", "-f", str(fault.manifest_path)]
    assert rec.calls[1][5:] == ["delete", "-f", str(fault.manifest_path), "--ignore-not-found", "--timeout=120s"]


def test_flag_inject_switches_variant_without_restarting_flagd() -> None:
    rec = Recorder()
    inject(catalog.get("payment-failure"), kubectl(rec))
    assert rec.config["flags"]["paymentFailure"]["defaultVariant"] == "50%"
    assert rec.verbs() == ["get configmap", "patch configmap", "annotate pods", "create --raw"]
    assert not any("restart" in c for c in rec.calls)
    assert rec.calls[3][7].endswith("/services/flagd:ofrep/proxy/ofrep/v1/evaluate/flags/paymentFailure")
    recover(catalog.get("payment-failure"), kubectl(rec))
    assert rec.config["flags"]["paymentFailure"]["defaultVariant"] == "off"


def test_flag_waits_until_flagd_serves_the_variant() -> None:
    rec = Recorder(reload_after=3)
    inject(catalog.get("ad-high-cpu"), kubectl(rec))
    assert rec.verbs().count("create --raw") == 4


def test_flag_times_out_if_flagd_never_reloads() -> None:
    rec = Recorder(reload_after=10_000)
    with pytest.raises(TimeoutError, match="adHighCpu"):
        inject(catalog.get("ad-high-cpu"), kubectl(rec))


def test_a_flag_with_a_rule_is_switched_in_its_rule() -> None:
    """On GKE productCatalogFailure stayed off with its default on (2026-12-26)."""
    rule = {"if": [{"==": [{"var": "product_id"}, "OLJCESPC7Z"]}, "off", "off"]}
    spec = {"defaultVariant": "off", "variants": {"off": False, "on": True}, "targeting": rule}
    rec = Recorder(config={"flags": {"productCatalogFailure": spec}})
    fault = replace(catalog.get("ad-high-cpu"), id="x", flag="productCatalogFailure", target="product-catalog")
    inject(fault, kubectl(rec))
    assert rec.config["flags"]["productCatalogFailure"]["targeting"]["if"][1:] == ["on", "off"]
    assert active(kubectl(rec)) == ["flag productCatalogFailure=on"]
    recover(fault, kubectl(rec))
    assert active(kubectl(rec)) == [] and rec.config["flags"]["productCatalogFailure"] == spec
    with pytest.raises(ValueError, match="cannot switch"):
        set_flag_variant({"flags": {"f": {**spec, "targeting": {"fractional": []}}}}, "f", "on")


def test_bad_deploy_sets_env_and_records_the_change() -> None:
    rec = Recorder()
    inject(catalog.get("bad-deploy-checkout"), kubectl(rec))
    assert rec.calls[0][5:] == ["set", "env", "deployment/checkout", "PAYMENT_ADDR=payment:9999"]
    assert rec.calls[1][5:8] == [
        "annotate",
        "deployment/checkout",
        "kubernetes.io/change-cause=update checkout configuration",
    ]
    recover(catalog.get("bad-deploy-checkout"), kubectl(rec))
    assert ["set", "env", "deployment/checkout", "PAYMENT_ADDR=payment:8080"] in [c[5:] for c in rec.calls]


def test_set_flag_variant_validates() -> None:
    with pytest.raises(KeyError):
        set_flag_variant(CONFIG, "noSuchFlag", "on")
    with pytest.raises(KeyError):
        set_flag_variant(CONFIG, "adHighCpu", "50%")
    updated = set_flag_variant(CONFIG, "adHighCpu", "on")
    assert updated["flags"]["adHighCpu"]["defaultVariant"] == "on"
    assert CONFIG["flags"]["adHighCpu"]["defaultVariant"] == "off"  # input untouched


def test_active_lists_experiments_and_flags() -> None:
    config = json.loads(json.dumps(CONFIG))
    config["flags"]["adHighCpu"]["defaultVariant"] = "on"
    rec = Recorder(config=config, chaos="podchaos.chaos-mesh.org/payment-down\n")
    assert active(kubectl(rec)) == ["payment-down", "flag adHighCpu=on"]


GENERATED = {"kind": "NetworkChaos", "metadata": {"name": "delay-cart-300ms"}}


def test_a_generated_manifest_goes_through_stdin() -> None:
    seen: list[tuple[list[str], str | None]] = []
    kube = Kubectl("ctx", run=lambda args, stdin: seen.append((list(args)[5:], stdin)) or "")
    fault = catalog.Fault("delay-cart-300ms", "chaos", "cart", (), "", "latency_spike", generated=GENERATED)
    inject(fault, kube)
    recover(fault, kube)
    assert seen[0] == (["apply", "-f", "-"], json.dumps(GENERATED))
    assert seen[1] == (["delete", "-f", "-", "--ignore-not-found", "--timeout=120s"], json.dumps(GENERATED))


def test_a_memory_limit_rollout_changes_only_the_service_container() -> None:
    rec = Recorder()
    fault = catalog.Fault(
        "bad-memory-cart", "rollout", "cart", (), "", "bad_deployment", bad_memory="30Mi", good_memory=("160Mi", "96Mi")
    )
    inject(fault, kubectl(rec))
    recover(fault, kubectl(rec))
    changes = [c[5:] for c in rec.calls if "set" in c]
    base = ["set", "resources", "deployment/cart", "-c", "cart"]
    assert changes == [
        [*base, "--limits=memory=30Mi", "--requests=memory=30Mi"],
        [*base, "--limits=memory=160Mi", "--requests=memory=96Mi"],
    ]


def test_an_empty_good_value_removes_the_variable() -> None:
    rec = Recorder()
    fault = catalog.Fault("x", "rollout", "ad", (), "", "bad_deployment", bad_env={"NOTE": "2"}, good_env={"NOTE": ""})
    recover(fault, kubectl(rec))
    assert rec.calls[0][5:] == ["set", "env", "deployment/ad", "NOTE-"]


def test_a_bad_revision_that_never_gets_ready_is_injected_but_recovery_must_finish() -> None:
    def run(args: Sequence[str], stdin: str | None) -> str:
        if "status" in args:
            raise RuntimeError("timed out waiting for the condition")
        return ""

    kube = Kubectl("ctx", run=run)
    inject(catalog.get("bad-deploy-checkout"), kube)
    with pytest.raises(RolloutUnfinished):
        recover(catalog.get("bad-deploy-checkout"), kube)


def test_in_the_cluster_kubectl_gets_no_context() -> None:
    rec = Recorder()
    Kubectl("", run=rec)("get", "pods")
    assert rec.calls == [["kubectl", "-n", "otel-demo", "get", "pods"]]


def test_an_unreachable_api_server_is_retried_and_a_refusal_is_not() -> None:
    waits: list[float] = []
    replies = iter(["Unable to connect to the server: net/http: TLS handshake timeout", "i/o timeout", None])

    def flaky(args: Sequence[str], stdin: str | None) -> str:
        if (error := next(replies)) is not None:
            raise RuntimeError(error)
        return "ok"

    assert Kubectl("ctx", run=flaky, sleep=waits.append)("get", "pods") == "ok"
    assert waits == [2.0, 5.0]

    calls: list[Sequence[str]] = []

    def forbidden(args: Sequence[str], stdin: str | None) -> str:
        calls.append(args)
        raise RuntimeError("pods is forbidden")

    with pytest.raises(RuntimeError, match="forbidden"):
        Kubectl("ctx", run=forbidden, sleep=waits.append)("get", "pods")
    assert len(calls) == 1


@pytest.mark.parametrize(("scenario", "restarted"), [("pod-failure-frontend-proxy", True), ("pod-failure-cart", False)])
def test_a_proxy_that_stays_silent_after_a_pod_failure_gets_a_new_pod(scenario: str, restarted: bool) -> None:
    from evaluation.scenarios import BY_ID

    fault = BY_ID[scenario].fault
    assert fault is not None
    rec = Recorder()
    recover(fault, kubectl(rec))
    verbs = ["rollout restart", "rollout status"] if restarted else []
    assert [" ".join(c[5:7]) for c in rec.calls] == ["delete -f", *verbs]
