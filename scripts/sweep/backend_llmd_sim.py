#!/usr/bin/env python3
"""Serving validation and resource helpers for the llm-d simulator backend."""

from __future__ import annotations

import json
import subprocess
import sys

import yaml

from . import ROOT

NS = "llm-d-sim"
GATEWAY = "llm-d-inference-gateway"
TARGET = f"http://{GATEWAY}-istio.{NS}.svc.cluster.local:80"
COMPONENT_VERSIONS = yaml.safe_load((ROOT / "llm-d/versions.yaml").read_text())


def run(command, *, input=None, capture=False, check=True):
    print("+", " ".join(map(str, command)), flush=True)
    result = subprocess.run(
        list(map(str, command)),
        input=input,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        check=check,
    )
    return result.stdout if capture else result.returncode


def kube(*command, **kw):
    return run(["oc", "-n", NS, *command], **kw)


def validation(
    command,
    profile,
    output,
    *,
    model="Qwen/Qwen3-0.6B",
    epp_deployment="sim-epp",
    local_probe=False,
):
    args = [
        sys.executable,
        "-m",
        "sweep.sim_validation",
        command,
        "--target",
        TARGET,
        "--model",
        model,
        "--input-tokens",
        profile["input_tokens"],
        "--output-tokens",
        profile["output_tokens"],
        "--epp-deployment",
        epp_deployment,
        "--output",
        output,
    ]
    if local_probe:
        # EPP metrics require authentication in current llm-d deployments.
        # FailClose control-plane validation plus a successful gateway request
        # proves the request was processed through EPP.
        args.append("--local-probe")
    run(args)


def set_resources(variant, epp_deployment="sim-epp"):
    resource = {
        "requests": {"cpu": "8", "memory": "16Gi"},
        "limits": {
            "cpu": "8" if variant == "default" else None,
            "memory": "16Gi" if variant == "default" else None,
        },
    }
    name = epp_deployment
    kube(
        "patch",
        "deployment",
        name,
        "--type=strategic",
        "-p",
        json.dumps(
            {
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "epp",
                                    "resources": resource,
                                }
                            ]
                        }
                    }
                }
            },
        ),
    )
    kube("rollout", "status", f"deployment/{name}", "--timeout=600s")
    actual = json.loads(kube("get", "deployment", name, "-o", "json", capture=True))
    for c in actual["spec"]["template"]["spec"]["containers"]:
        if c["name"] == "epp":
            limits = c.get("resources", {}).get("limits", {})
            if variant == "no-limits" and limits:
                raise RuntimeError(f"Limits were retained on {name}: {limits}")
            print(name, c["resources"], flush=True)
    selector = ",".join(
        f"{k}={v}" for k, v in actual["spec"]["selector"]["matchLabels"].items()
    )
    pods = json.loads(
        kube("get", "pods", "-l", selector, "-o", "json", capture=True)
    )["items"]
    live = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    if len(live) != 1:
        raise RuntimeError(f"Expected one live {name} pod, found {len(live)}")
    for c in live[0]["spec"]["containers"]:
        if c["name"] == "epp":
            if c["resources"].get("requests") != {"cpu": "8", "memory": "16Gi"}:
                raise RuntimeError(
                    f"Admission changed resource requests on {name}: {c['resources']}"
                )
            limits = c["resources"].get("limits", {})
            wanted = (
                {} if variant == "no-limits" else {"cpu": "8", "memory": "16Gi"}
            )
            if limits != wanted:
                raise RuntimeError(
                    f"Admission changed resource limits on {name}: {limits}, expected {wanted}"
                )
