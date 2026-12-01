#!/usr/bin/env python3
"""Dynamo simulator/GPU adapter for the common orchestrator; serving stack is prepared externally."""

import copy
import json
import re
from urllib.parse import urlsplit
import yaml
from .helpers import experiments, quantity, maximum_replicas


def checked_config(path):
    config = yaml.safe_load(path.read_text())
    from .config import apply_run_mode

    config = apply_run_mode(config)
    if "routing" in config:
        raise ValueError("routing is unsupported; configure epp_component instead")
    if "frontend_component" in config:
        raise ValueError(
            "frontend_component is unsupported; configure epp_component"
        )
    gpu = config.get("backend") == "dynamo-gpu"
    config.setdefault("namespace", "dynamo-gpu" if gpu else "dynamo-sim")
    config.setdefault("release", "dynamo-gpu" if gpu else "dynamo-sim")
    config.setdefault("model", "Qwen/Qwen3-0.6B")
    config.setdefault(
        "image",
        "nvcr.io/nvidia/ai-dynamo/vllm-runtime:1.5.1"
        if gpu
        else "nvcr.io/nvidia/ai-dynamo/dynamo-planner:1.5.1",
    )
    config.setdefault("replicas", [8, 16, 32])
    config.setdefault("concurrencies", [64, 256, 1024, 2048, 4096, 8192])
    config.setdefault(
        "profiles",
        ["sim-streaming", "sim-short-output", "sim-long-output", "sim-long-input"],
    )
    config.setdefault("variants", ["default", "no-limits"])
    config.setdefault("benchmark_duration_seconds", 300)
    config.setdefault("rollout_timeout_seconds", 3600 if gpu else 600)
    config.setdefault("epp_component", "epp")
    config.setdefault("router_node", None)
    if "loadgen_node" in config:
        raise ValueError(
            "loadgen_node is no longer supported; GuideLLM placement is automatic"
        )
    if gpu:
        config.setdefault("model_cache_pvc", "dynamo-model-cache")
    elif "node_selector" in config:
        raise ValueError("node_selector is unsupported")
    config.setdefault(
        "target",
        f"http://inference-gateway-istio.{config['namespace']}.svc.cluster.local:80",
    )
    config.setdefault("tokenizer_model", config["model"])
    for key in ("namespace", "release"):
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,40}[a-z0-9])?", config[key]):
            raise ValueError(f"Invalid {key}")
    if not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
        config["epp_component"],
    ):
        raise ValueError("Invalid epp_component")
    required = ["model", "image"]
    if gpu:
        required.append("model_cache_pvc")
    for key in required:
        if not config.get(key):
            raise ValueError(f"Configure {key}")
    for key in ("router_node",):
        if config[key] is not None and (
            not isinstance(config[key], str) or not config[key]
        ):
            raise ValueError(f"{key} must be null or a nonempty node name")
    target = urlsplit(config["target"])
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
            "Dynamo target must be an in-cluster HTTP origin without credentials or path"
        )
    config["target"] = config["target"].rstrip("/")
    for key in ("replicas", "concurrencies"):
        if key == "replicas" and gpu and config[key] == ["max"]:
            continue
        if not config[key] or any(type(v) is not int or v < 1 for v in config[key]):
            raise ValueError(f"Invalid {key}")
        config[key] = sorted(set(config[key]))
    for key in (
        "benchmark_duration_seconds",
        "rollout_timeout_seconds",
    ):
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(f"Invalid {key}")
    config["job_timeout_seconds"] = 2 * config["benchmark_duration_seconds"]
    supported = (
        "sim-streaming",
        "sim-short-output",
        "sim-long-output",
        "sim-long-input",
    )
    if (
        not config["profiles"]
        or len(set(config["profiles"])) != len(config["profiles"])
        or any(p not in supported for p in config["profiles"])
    ):
        raise ValueError("Invalid profiles")
    if (
        not config["variants"]
        or len(set(config["variants"])) != len(config["variants"])
        or any(v not in ("default", "no-limits") for v in config["variants"])
    ):
        raise ValueError("Invalid variants")
    if config["replicas"] != ["max"]:
        experiments(config)  # Validate sharding before any mutation.
    return config


def gateway_deployment_name(config):
    """Resolve the Istio Gateway Deployment from the configured service target."""
    return urlsplit(config["target"]).hostname.split(".", 1)[0]


def validate_model_cache(config, graph, pvc):
    """Verify every GPU worker mounts a PVC that supports its placement."""
    workers = [
        component
        for component in graph["spec"]["components"]
        if component["name"] in ("decode", "prefill")
    ]
    if not workers:
        raise ValueError("Prepared Dynamo GPU graph has no decode or prefill workers")
    claim = config["model_cache_pvc"]
    for component in workers:
        claims = {
            volume.get("persistentVolumeClaim", {}).get("claimName")
            for volume in component["podTemplate"]["spec"].get("volumes", [])
        }
        if claim not in claims:
            raise ValueError(
                f"Dynamo {component['name']} component does not mount model cache PVC "
                f"{claim}"
            )
    modes = pvc["spec"].get("accessModes", [])
    if "ReadWriteMany" in modes:
        return
    hostnames = {
        component["podTemplate"]["spec"].get("nodeSelector", {}).get(
            "kubernetes.io/hostname"
        )
        for component in workers
    }
    if "ReadWriteOnce" in modes and len(hostnames) == 1 and None not in hostnames:
        return
    raise ValueError(
        "Dynamo model cache requires RWX, or RWO with every GPU worker pinned "
        "to one hostname"
    )


def pinned_components(graph, image, gpu=False):
    records = []
    for component in graph["spec"]["components"]:
        containers = component["podTemplate"]["spec"]["containers"]
        if component["name"] in ("decode", "prefill") and any(
            container["image"] != image for container in containers
        ):
            raise RuntimeError(
                "Prepared Dynamo worker image differs from configuration"
            )
        if component["name"] in ("decode", "prefill"):
            backend = "dynamo.vllm" if gpu else "dynamo.mocker"
            if not any(
                backend in container.get("command", []) for container in containers
            ):
                raise RuntimeError(
                    f"Dynamo sweep requires {backend} backend components"
                )
            if gpu and not any(
                float(
                    container.get("resources", {})
                    .get("requests", {})
                    .get("nvidia.com/gpu", 0)
                )
                > 0
                for container in containers
            ):
                raise RuntimeError("Dynamo GPU workers require GPU requests")
        pinned = []
        for container in containers:
            record = {
                key: container.get(key)
                for key in ("image", "command", "args", "resources")
            }
            record = copy.deepcopy(record)
            if component["type"] == "epp" and record.get("resources"):
                record["resources"].pop("limits", None)
            pinned.append(record)
        records.append(
            {
                "name": component["name"],
                "type": component["type"],
                "replicas": None
                if component["name"] == "decode"
                else component.get("replicas"),
                "nodeSelector": component["podTemplate"]["spec"].get(
                    "nodeSelector", {}
                ),
                "tolerations": component["podTemplate"]["spec"].get("tolerations", []),
                "containers": pinned,
            }
        )
    return records


def epp_variant(components, variant, defaults):
    components = copy.deepcopy(components)
    for component in components:
        if component["name"] in defaults and component["type"] == "epp":
            for container in component["podTemplate"]["spec"]["containers"]:
                resource = container.setdefault("resources", {})
                resource["limits"] = (
                    defaults[component["name"]][container["name"]]
                    if variant == "default"
                    else {}
                )
    return components


def pin_epp_to_node(components, epp_component, router_node):
    """Pin the configured EPP component while preserving other node selectors."""
    for component in components:
        if component["name"] == epp_component and component["type"] == "epp":
            component["podTemplate"]["spec"].setdefault("nodeSelector", {})[
                "kubernetes.io/hostname"
            ] = router_node
            return components
    raise ValueError(f"Dynamo graph has no EPP component named {epp_component}")


def resolve_gpu_capacity(config, graph, kube, directory, resume):
    decode = next(c for c in graph["spec"]["components"] if c["name"] == "decode")
    template = decode["podTemplate"]["spec"]
    requests = {}
    for container in template["containers"]:
        for resource, value in (
            container.get("resources", {}).get("requests", {}).items()
        ):
            requests[resource] = requests.get(resource, 0) + quantity(value)
    gpus = int(requests.get("nvidia.com/gpu", 0))
    if not gpus:
        raise ValueError("Prepared decode component requests no GPUs")
    capacity_config = {
        "namespace": config["namespace"],
        "release": config["release"],
        "tensor_parallelism": gpus,
        "model_cpu": str(requests.get("cpu", 0)),
        "model_memory": str(requests.get("memory", 0)),
        "gpu_node_selector": template.get("nodeSelector", {}),
        "gpu_tolerations": template.get("tolerations", []),
    }
    if not requests.get("cpu") or not requests.get("memory"):
        raise ValueError("Dynamo decode capacity requires CPU and memory requests")
    nodes = json.loads(kube("get", "nodes", "-o", "json"))["items"]
    pods = json.loads(kube("get", "pods", "-A", "-o", "json"))["items"]
    for pod in pods:
        labels = pod["metadata"].get("labels", {})
        if (
            pod["metadata"].get("namespace") == config["namespace"]
            and labels.get("nvidia.com/dynamo-graph-deployment-name")
            == config["release"]
            and labels.get("nvidia.com/dynamo-component") == "decode"
        ):
            pod["metadata"].setdefault("labels", {})[
                "experiment.psap.redhat.com/run"
            ] = config["release"]
    maximum, slots = maximum_replicas(capacity_config, nodes, pods)
    (directory / "gpu-capacity.json").write_text(
        json.dumps({"maximum_replicas": maximum, "nodes": slots}, indent=2) + "\n"
    )
    resolved = directory / "resolved-replicas.json"
    if resume and not resolved.exists():
        raise ValueError("Resume requires the saved Dynamo GPU replica resolution")
    replicas = (
        json.loads(resolved.read_text())
        if resume and resolved.exists()
        else ([maximum] if config["replicas"] == ["max"] else config["replicas"])
    )
    if max(replicas) > maximum:
        raise ValueError("Requested Dynamo GPU replicas exceed feasible capacity")
    resolved.write_text(json.dumps(replicas) + "\n")
    return {**config, "replicas": replicas}
