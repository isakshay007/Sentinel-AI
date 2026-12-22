import json
from collections.abc import Sequence

import pytest

from faults import catalog
from faults.runner import Kubectl, active, inject, recover, set_flag_variant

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
            return json.dumps({"key": flag, "variant": self.served["flags"][flag]["defaultVariant"]})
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


def test_bad_deploy_sets_env_and_records_the_change() -> None:
    rec = Recorder()
    inject(catalog.get("bad-deploy-checkout"), kubectl(rec))
    assert rec.calls[0][5:] == ["set", "env", "deployment/checkout", "PAYMENT_ADDR=payment:9999"]
    assert rec.calls[1][5:8] == [
        "annotate",
        "deployment/checkout",
        "kubernetes.io/change-cause=sentinel-fault bad-deploy-checkout",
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
