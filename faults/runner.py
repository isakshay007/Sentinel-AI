"""Inject and recover faults with kubectl. Commands run through ``Kubectl`` so tests can record them."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Sequence

from faults.catalog import NAMESPACE, Fault

Run = Callable[[Sequence[str], str | None], str]

FLAGD_CONFIGMAP = "flagd-config"
FLAGD_FILE = "demo.flagd.json"
FLAGD_OFREP = "/api/v1/namespaces/{ns}/services/flagd:ofrep/proxy/ofrep/v1/evaluate/flags/{flag}"
FLAG_TIMEOUT_S = 180


def _subprocess_run(args: Sequence[str], stdin: str | None) -> str:
    result = subprocess.run(  # noqa: S603 - fixed kubectl argv built from the catalog, never a shell
        list(args), input=stdin, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


class Kubectl:
    def __init__(self, context: str, run: Run = _subprocess_run, sleep: Callable[[float], None] = time.sleep) -> None:
        self.context = context
        self._run = run
        self.sleep = sleep

    def __call__(self, *args: str, stdin: str | None = None) -> str:
        return self._run(["kubectl", "--context", self.context, "-n", NAMESPACE, *args], stdin)


def inject(fault: Fault, kubectl: Kubectl) -> None:
    if fault.mechanism == "chaos":
        kubectl("apply", "-f", str(fault.manifest_path))
    elif fault.mechanism == "flag":
        _set_flag(kubectl, _require(fault.flag, fault), _require(fault.variant, fault))
    else:
        _rollout_env(kubectl, fault.target, fault.bad_env, cause=f"sentinel-fault {fault.id}")


def recover(fault: Fault, kubectl: Kubectl) -> None:
    if fault.mechanism == "chaos":
        # Bounded: Chaos Mesh holds the experiment (finalizer) until it has restored every pod it touched, and
        # waits forever if one was replaced meanwhile (e.g. Sentinel rolled the workload back)
        kubectl("delete", "-f", str(fault.manifest_path), "--ignore-not-found", "--timeout=120s")
    elif fault.mechanism == "flag":
        _set_flag(kubectl, _require(fault.flag, fault), "off")
    else:
        _rollout_env(kubectl, fault.target, fault.good_env, cause=f"recover {fault.id}")


def _require(value: str | None, fault: Fault) -> str:
    if value is None:
        raise ValueError(f"{fault.id}: catalog entry is missing a field for {fault.mechanism}")
    return value


def set_flag_variant(config: dict, flag: str, variant: str) -> dict:
    """Return a copy of the flagd config with ``flag`` switched to ``variant``."""
    flags = config.get("flags", {})
    if flag not in flags:
        raise KeyError(f"flag {flag!r} is not in the flagd config")
    if variant not in flags[flag].get("variants", {}):
        raise KeyError(f"flag {flag!r} has no variant {variant!r}")
    updated = json.loads(json.dumps(config))
    updated["flags"][flag]["defaultVariant"] = variant
    return updated


def _set_flag(kubectl: Kubectl, flag: str, variant: str) -> None:
    raw = kubectl("get", "configmap", FLAGD_CONFIGMAP, "-o", "jsonpath={.data.demo\\.flagd\\.json}")
    updated = set_flag_variant(json.loads(raw), flag, variant)
    patch = {"data": {FLAGD_FILE: json.dumps(updated, indent=2)}}
    kubectl("patch", "configmap", FLAGD_CONFIGMAP, "--type", "merge", "-p", json.dumps(patch))
    # flagd watches the mounted ConfigMap and reloads it, so it is never restarted (a restart breaks the
    # cart's flag connection for minutes). Touching the pod makes the kubelet refresh the volume now
    # instead of on its next sync, up to a minute later.
    kubectl(
        "annotate", "pods", "-l", "app.kubernetes.io/component=flagd", f"sentinel/flag={flag}:{variant}", "--overwrite"
    )
    _wait_for_variant(kubectl, flag, variant)


def _wait_for_variant(kubectl: Kubectl, flag: str, variant: str) -> None:
    """Poll flagd's OFREP endpoint through the API server until it serves ``variant``."""
    path = FLAGD_OFREP.format(ns=NAMESPACE, flag=flag)
    served = None
    for _ in range(FLAG_TIMEOUT_S // 5):
        served = json.loads(kubectl("create", "--raw", path, "-f", "-", stdin='{"context": {}}')).get("variant")
        if served == variant:
            return
        kubectl.sleep(5)
    raise TimeoutError(f"flagd still serves {flag}={served!r} after {FLAG_TIMEOUT_S} s, wanted {variant!r}")


def _rollout_env(kubectl: Kubectl, deployment: str, env: dict[str, str], cause: str) -> None:
    if not env:
        raise ValueError(f"no env change defined for {deployment}")
    kubectl("set", "env", f"deployment/{deployment}", *[f"{k}={v}" for k, v in env.items()])
    # Recorded on the Deployment so Triage can link an incident to the change (situation 3).
    kubectl("annotate", f"deployment/{deployment}", f"kubernetes.io/change-cause={cause}", "--overwrite")
    kubectl("rollout", "status", f"deployment/{deployment}", "--timeout=3m")


def active(kubectl: Kubectl) -> list[str]:
    """Names of Chaos Mesh experiments and non-default flags currently active."""
    found: list[str] = []
    out = kubectl("get", "podchaos,networkchaos,stresschaos", "-o", "name")
    found += [line.split("/", 1)[1] for line in out.splitlines() if "/" in line]
    raw = kubectl("get", "configmap", FLAGD_CONFIGMAP, "-o", "jsonpath={.data.demo\\.flagd\\.json}")
    for name, spec in json.loads(raw).get("flags", {}).items():
        if spec.get("defaultVariant") not in ("off", None):
            found.append(f"flag {name}={spec['defaultVariant']}")
    return found
