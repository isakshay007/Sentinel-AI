"""Inject and recover faults with kubectl. Commands run through ``Kubectl`` so tests can record them."""

from __future__ import annotations

import contextlib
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
# The API server could not be reached, so nothing is known to have happened. Every command here can run twice.
UNREACHABLE = (
    "Unable to connect to the server",
    "TLS handshake timeout",
    "connection refused",
    "connection reset",
    "i/o timeout",
    "bad record MAC",
    "unexpected EOF",
)
RETRY_S = (2.0, 5.0, 15.0)


def _subprocess_run(args: Sequence[str], stdin: str | None) -> str:
    result = subprocess.run(  # noqa: S603 - fixed kubectl argv built from the catalog, never a shell
        list(args), input=stdin, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


# Serves again once the fault is gone, but sends no telemetry until it gets a new pod (Envoy, seen on 2026-12-26). Every
# later run would be blind to it, and no fix would ever look like one.
SILENT_AFTER_POD_FAILURE = ("frontend-proxy",)


class Kubectl:
    """``context`` empty: inside the cluster, kubectl uses the pod's ServiceAccount (the recorder's Job)."""

    def __init__(self, context: str, run: Run = _subprocess_run, sleep: Callable[[float], None] = time.sleep) -> None:
        self.context = context
        self._run = run
        self.sleep = sleep

    def __call__(self, *args: str, stdin: str | None = None) -> str:
        context = ["--context", self.context] if self.context else []
        argv = ["kubectl", *context, "-n", NAMESPACE, *args]
        for delay in RETRY_S:
            try:
                return self._run(argv, stdin)
            except RuntimeError as exc:
                if not any(sign in str(exc) for sign in UNREACHABLE):
                    raise
            self.sleep(delay)
        return self._run(argv, stdin)


def inject(fault: Fault, kubectl: Kubectl) -> None:
    if fault.mechanism == "chaos":
        if fault.generated:
            kubectl("apply", "-f", "-", stdin=json.dumps(fault.generated))
        else:
            kubectl("apply", "-f", str(fault.manifest_path))
    elif fault.mechanism == "flag":
        _set_flag(kubectl, _require(fault.flag, fault), _require(fault.variant, fault))
    else:
        # A bad revision may never become ready; it is injected all the same
        with contextlib.suppress(RolloutUnfinished):
            _rollout(kubectl, fault, bad=True)


def recover(fault: Fault, kubectl: Kubectl) -> None:
    if fault.mechanism == "chaos":
        # Bounded: Chaos Mesh holds the experiment (finalizer) until it has restored every pod it touched, and
        # waits forever if one was replaced meanwhile (e.g. Sentinel rolled the workload back)
        what = ("-f", "-") if fault.generated else ("-f", str(fault.manifest_path))
        stdin = json.dumps(fault.generated) if fault.generated else None
        kubectl("delete", *what, "--ignore-not-found", "--timeout=120s", stdin=stdin)
        if fault.generated.get("kind") == "PodChaos" and fault.target in SILENT_AFTER_POD_FAILURE:
            kubectl("rollout", "restart", f"deployment/{fault.target}")
            kubectl("rollout", "status", f"deployment/{fault.target}", "--timeout=3m")
    elif fault.mechanism == "flag":
        _set_flag(kubectl, _require(fault.flag, fault), "off")
    else:
        _rollout(kubectl, fault, bad=False)


def _require(value: str | None, fault: Fault) -> str:
    if value is None:
        raise ValueError(f"{fault.id}: catalog entry is missing a field for {fault.mechanism}")
    return value


def _rule(spec: dict) -> tuple[str, str] | None:
    """The attribute and the value of a flag's rule ``{"if": [{"==": [{"var": attribute}, value]}, variant, other]}``,
    or None when the flag has no rule. The rule answers before the default does: productCatalogFailure fails one product
    only, and its default is never served."""
    if not (targeting := spec.get("targeting")):
        return None
    try:
        condition, _, _ = targeting["if"]
        attribute, value = condition["=="]
        return str(attribute["var"]), str(value)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"a rule of a kind this runner cannot switch: {json.dumps(targeting)}") from exc


def _variant(spec: dict) -> str | None:
    """What the flag is switched to."""
    return spec["targeting"]["if"][1] if _rule(spec) else spec.get("defaultVariant")


def set_flag_variant(config: dict, flag: str, variant: str) -> dict:
    """Return a copy of the flagd config with ``flag`` switched to ``variant``: in its rule if it has one."""
    flags = config.get("flags", {})
    if flag not in flags:
        raise KeyError(f"flag {flag!r} is not in the flagd config")
    if variant not in flags[flag].get("variants", {}):
        raise KeyError(f"flag {flag!r} has no variant {variant!r}")
    updated = json.loads(json.dumps(config))
    spec = updated["flags"][flag]
    if _rule(spec):
        spec["targeting"]["if"][1] = variant
    else:
        spec["defaultVariant"] = variant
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
    rule = _rule(updated["flags"][flag])
    _wait_for_variant(kubectl, flag, variant, dict([rule]) if rule else {})


def _wait_for_variant(kubectl: Kubectl, flag: str, variant: str, context: dict[str, str]) -> None:
    """Poll flagd's OFREP endpoint through the API server until it serves ``variant`` to ``context``."""
    path = FLAGD_OFREP.format(ns=NAMESPACE, flag=flag)
    served, body = None, json.dumps({"context": context})
    for _ in range(FLAG_TIMEOUT_S // 5):
        served = json.loads(kubectl("create", "--raw", path, "-f", "-", stdin=body)).get("variant")
        if served == variant:
            return
        kubectl.sleep(5)
    raise TimeoutError(f"flagd still serves {flag}={served!r} after {FLAG_TIMEOUT_S} s, wanted {variant!r}")


class RolloutUnfinished(RuntimeError):
    """The Deployment was changed, but the new revision is not available in time."""


def _rollout(kubectl: Kubectl, fault: Fault, bad: bool) -> None:
    deployment = f"deployment/{fault.target}"
    env = fault.bad_env if bad else fault.good_env
    if env:
        kubectl("set", "env", deployment, *[f"{k}={v}" if v else f"{k}-" for k, v in env.items()])
    elif fault.bad_memory and fault.good_memory:
        limit, request = (fault.bad_memory, fault.bad_memory) if bad else fault.good_memory
        # -c: only the service's own container, named like its Deployment; init containers keep theirs
        kubectl(
            "set",
            "resources",
            deployment,
            "-c",
            fault.target,
            f"--limits=memory={limit}",
            f"--requests=memory={request}",
        )
    else:
        raise ValueError(f"no change defined for {fault.target}")
    # What a real deploy would say: get_rollout_history shows it to the agents, so it must not name the fault.
    kubectl("annotate", deployment, f"kubernetes.io/change-cause=update {fault.target} configuration", "--overwrite")
    try:
        kubectl("rollout", "status", deployment, f"--timeout={'1m' if bad else '3m'}")
    except RuntimeError as exc:
        raise RolloutUnfinished(str(exc)) from exc


def active(kubectl: Kubectl) -> list[str]:
    """Names of Chaos Mesh experiments and non-default flags currently active."""
    found: list[str] = []
    out = kubectl("get", "podchaos,networkchaos,stresschaos", "-o", "name")
    found += [line.split("/", 1)[1] for line in out.splitlines() if "/" in line]
    raw = kubectl("get", "configmap", FLAGD_CONFIGMAP, "-o", "jsonpath={.data.demo\\.flagd\\.json}")
    for name, spec in json.loads(raw).get("flags", {}).items():
        if spec.get("targeting") and "if" not in spec["targeting"]:
            continue  # not one this runner can have switched
        if (variant := _variant(spec)) not in ("off", None):
            found.append(f"flag {name}={variant}")
    return found


def clear(kubectl: Kubectl) -> None:
    """Remove every experiment and switch every flag off, whoever left them (a recorder that was killed)."""
    kubectl("delete", "podchaos,networkchaos,stresschaos", "--all", "--timeout=120s")
    for item in active(kubectl):
        if item.startswith("flag "):
            _set_flag(kubectl, item.removeprefix("flag ").split("=", 1)[0], "off")
