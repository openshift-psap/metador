#!/usr/bin/env python3
"""Configuration and serving helpers for the llm-d GPU backend."""

from __future__ import annotations
import copy
import json
import re
from urllib.parse import urlsplit
import yaml

from . import ROOT
from .helpers import quantity
from .config import benchmark_duration

CHART = "oci://ghcr.io/llm-d/charts/llm-d-router-gateway"
COMPONENT_VERSIONS = yaml.safe_load((ROOT / "llm-d/versions.yaml").read_text())
VERSION = COMPONENT_VERSIONS["router_chart"]


def checked_config(path):
    c = yaml.safe_load(path.read_text())
    from .config import apply_run_mode

    c = apply_run_mode(c)
    c.setdefault("namespace", "llm-d-gpu")
    c.setdefault("release", "gpu")
    c.setdefault("model", "Qwen/Qwen3-0.6B")
    c.setdefault("image", COMPONENT_VERSIONS["vllm_cuda_image"])
    c.setdefault("model_cache_pvc", "llm-d-model-cache")
    c.setdefault("replicas", [8, 16, 32])
    c.setdefault("concurrencies", [64, 256, 1024, 2048, 4096, 8192])
    c.setdefault(
        "profiles",
        ["sim-streaming", "sim-short-output", "sim-long-output", "sim-long-input"],
    )
    c.setdefault("variants", ["default", "no-limits"])
    c.setdefault("benchmark_duration_seconds", 300)
    c.setdefault("rollout_timeout_seconds", 3600)
    c.setdefault("epp_component", "epp")
    c.setdefault("router_node", None)
    if "loadgen_node" in c:
        raise ValueError(
            "loadgen_node is no longer supported; GuideLLM placement is automatic"
        )
    removed = {
        "routing",
        "gpu_tolerations",
        "gpu_node_selector",
        "tensor_parallelism",
        "model_cpu",
        "model_memory",
        "model_memory_limit",
        "model_ephemeral_storage_request",
        "model_ephemeral_storage_limit",
    }
    configured = sorted(removed.intersection(c))
    if configured:
        raise ValueError(
            "Remove unsupported llm-d GPU deployment settings: "
            + ", ".join(configured)
            + "; the sweep reads them from the existing decode Deployment"
        )
    if (
        not c["variants"]
        or len(set(c["variants"])) != len(c["variants"])
        or any(v not in ("default", "no-limits") for v in c["variants"])
    ):
        raise ValueError("variants must select default and/or no-limits")
    for key in [
        "namespace",
        "release",
        "model",
        "image",
        "model_cache_pvc",
    ]:
        if not c.get(key):
            raise ValueError(f"Configure {key} explicitly in {path}")
    for key in ["namespace", "release"]:
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,40}[a-z0-9])?", c[key]):
            raise ValueError(f"Invalid {key}")
    c.setdefault(
        "target",
        f"http://{c['release']}-inference-gateway-istio."
        f"{c['namespace']}.svc.cluster.local:80",
    )
    target = urlsplit(c["target"])
    if (
        target.scheme != "http"
        or not target.hostname
        or target.username
        or target.password
        or target.path not in ("", "/")
        or target.query
        or target.fragment
    ):
        raise ValueError(
            "llm-d target must be an in-cluster HTTP origin without credentials or path"
        )
    c["target"] = c["target"].rstrip("/")
    if not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", c["epp_component"]
    ):
        raise ValueError("Invalid epp_component")
    for key in ["benchmark_duration_seconds", "rollout_timeout_seconds"]:
        if not isinstance(c.get(key), int) or c[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    c["job_timeout_seconds"] = 2 * c["benchmark_duration_seconds"]
    for key in ["replicas", "concurrencies"]:
        if key == "replicas" and c.get(key) == ["max"]:
            continue
        if not c.get(key) or any(not isinstance(x, int) or x < 1 for x in c[key]):
            raise ValueError(f"{key} must contain positive integers")
        c[key] = sorted(set(c[key]))
    if not c.get("profiles") or len(set(c["profiles"])) != len(c["profiles"]):
        raise ValueError("profiles must be nonempty and unique")
    for profile in c["profiles"]:
        if profile not in [
            "sim-streaming",
            "sim-short-output",
            "sim-long-output",
            "sim-long-input",
        ]:
            raise ValueError(
                f"Unsupported synthetic profile {profile}; trace/multi-turn workloads need their own executor"
            )
    return c


def target_service(config):
    """Return the configured GuideLLM service authority."""
    return urlsplit(config["target"]).netloc


def deployment_capacity_config(c, deployment):
    """Read schedulability inputs from the existing decode Deployment."""
    template = deployment["spec"]["template"]["spec"]
    requests = {}
    for container in template.get("containers", []):
        for resource, value in container.get("resources", {}).get(
            "requests", {}
        ).items():
            requests[resource] = requests.get(resource, 0) + quantity(value)
    gpus = requests.get("nvidia.com/gpu", 0)
    if not gpus or gpus != int(gpus):
        raise ValueError(
            "Prepared llm-d decode Deployment must request a positive whole GPU count"
        )
    if not requests.get("cpu") or not requests.get("memory"):
        raise ValueError(
            "Prepared llm-d decode Deployment must define CPU and memory requests"
        )
    return {
        "namespace": c["namespace"],
        "release": c["release"],
        "tensor_parallelism": int(gpus),
        "model_cpu": str(requests["cpu"]),
        "model_memory": str(requests["memory"]),
        "gpu_node_selector": template.get("nodeSelector", {}),
        "gpu_tolerations": template.get("tolerations", []),
    }


def validate_model_cache(pvc, node_selector):
    modes = pvc["spec"].get("accessModes", [])
    if "ReadWriteMany" in modes:
        return
    if "ReadWriteOnce" in modes and node_selector.get("kubernetes.io/hostname"):
        return
    raise ValueError(
        "Model cache requires RWX, or RWO with all GPU replicas pinned to one hostname"
    )


def resources(variant):
    epp = {"requests": {"cpu": "8", "memory": "16Gi"}}
    if variant == "default":
        epp["limits"] = {"cpu": "8", "memory": "16Gi"}
    return epp


def render(c, variant="default"):
    ns, release = c["namespace"], c["release"]
    gateway = f"{release}-inference-gateway"
    labels = {"experiment.psap.redhat.com/run": release, "llm-d.ai/role": "decode"}
    epp_resources = resources(variant)
    values = yaml.safe_load(
        (ROOT / "llm-d/deploy/gpu/router-values.yaml").read_text()
    )
    if c["router_node"]:
        values["router"]["epp"]["affinity"] = {
            "nodeAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": {
                    "nodeSelectorTerms": [
                        {
                            "matchExpressions": [
                                {
                                    "key": "kubernetes.io/hostname",
                                    "operator": "In",
                                    "values": [c["router_node"]],
                                }
                            ]
                        }
                    ]
                }
            }
        }
    else:
        values["router"]["epp"].pop("affinity", None)
    values["router"]["epp"]["resources"] = copy.deepcopy(epp_resources)
    if variant == "no-limits":
        # Remove chart defaults during Helm's values merge, too.
        values["router"]["epp"]["resources"]["limits"] = {
            "cpu": None,
            "memory": None,
        }
    values["router"]["modelServers"]["matchLabels"] = labels
    values["httpRoute"]["inferenceGatewayName"] = gateway
    longest_duration = max(benchmark_duration(c, profile) for profile in c["profiles"])
    values["httpRoute"]["requestTimeout"] = f"{4 * longest_duration}s"
    objects = list(
        yaml.safe_load_all(
            (ROOT / "llm-d/deploy/gpu/base/gateway.yaml").read_text()
        )
    )
    objects.append(
        {
            "apiVersion": "monitoring.coreos.com/v1",
            "kind": "PodMonitor",
            "metadata": {"name": f"{release}-gateway", "namespace": ns},
            "spec": {
                "selector": {
                    "matchLabels": {
                        "gateway.networking.k8s.io/gateway-name": gateway
                    }
                },
                "podMetricsEndpoints": [
                    {
                        "port": "http-envoy-prom",
                        "path": "/stats/prometheus",
                        "interval": "10s",
                    }
                ],
            },
        }
    )
    for obj in objects:
        obj["metadata"]["namespace"] = ns
        obj["metadata"]["name"] = (
            gateway if obj["kind"] != "PodMonitor" else f"{release}-gateway"
        )
    monitor = next(obj for obj in objects if obj["kind"] == "PodMonitor")
    monitor["spec"]["selector"]["matchLabels"][
        "gateway.networking.k8s.io/gateway-name"
    ] = gateway
    return values, objects


def verify_prepared_images(c, kube):
    for deployment, expected in [
        (f"{c['release']}-decode", c["image"]),
        (
            f"{c['release']}-{c['epp_component']}",
            COMPONENT_VERSIONS["router_epp_image"],
        ),
    ]:
        obj = json.loads(
            kube("get", "deployment", deployment, "-o", "json", capture=True)
        )
        images = [
            container["image"]
            for container in obj["spec"]["template"]["spec"]["containers"]
        ]
        if expected not in images:
            raise RuntimeError(
                f"{deployment} must use prepared image {expected}; found {images}"
            )
