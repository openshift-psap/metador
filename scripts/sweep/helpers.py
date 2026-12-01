"""Common experiment matrices and schedulable GPU capacity accounting."""

from decimal import Decimal
import re
import yaml

from . import ROOT
from .config import benchmark_duration


def quantity(value):
    match = re.fullmatch(r"([0-9.]+)([a-zA-Z]*)", str(value))
    if not match:
        raise ValueError(f"Unsupported resource quantity {value}")
    factors = {
        "": 1,
        "m": Decimal(".001"),
        "Ki": 1024,
        "Mi": 1024**2,
        "Gi": 1024**3,
        "Ti": 1024**4,
        "K": 1000,
        "M": 1000**2,
        "G": 1000**3,
        "T": 1000**4,
        "n": Decimal("1e-9"),
        "u": Decimal("1e-6"),
    }
    return Decimal(match[1]) * factors[match[2]]


def maximum_replicas(c, nodes, pods):
    """Count schedulable TP slots after other workloads' GPU/CPU/memory requests."""
    needed = {
        "nvidia.com/gpu": Decimal(c["tensor_parallelism"]),
        "cpu": quantity(c["model_cpu"]),
        "memory": quantity(c["model_memory"]),
    }
    slots = []
    for node in nodes:
        meta, spec, status = node["metadata"], node.get("spec", {}), node["status"]
        if any(
            meta.get("labels", {}).get(k) != v
            for k, v in c["gpu_node_selector"].items()
        ):
            continue
        if spec.get("unschedulable") or not any(
            x["type"] == "Ready" and x["status"] == "True"
            for x in status.get("conditions", [])
        ):
            continue

        # Respect the same taints/tolerations as the rendered backend.
        def tolerates(taint):
            return any(
                (not t.get("effect") or t["effect"] == taint.get("effect"))
                and (
                    t.get("operator", "Equal") == "Exists"
                    and (not t.get("key") or t["key"] == taint.get("key"))
                    or t.get("operator", "Equal") == "Equal"
                    and t.get("key") == taint.get("key")
                    and t.get("value", "") == taint.get("value", "")
                )
                for t in c.get("gpu_tolerations", [])
            )

        if any(
            t.get("effect") in ["NoSchedule", "NoExecute"] and not tolerates(t)
            for t in spec.get("taints", [])
        ):
            continue
        remaining = {r: quantity(status["allocatable"].get(r, 0)) for r in needed}
        for pod in pods:
            if pod.get("spec", {}).get("nodeName") != meta["name"] or pod.get(
                "status", {}
            ).get("phase") in ["Succeeded", "Failed"]:
                continue
            # Existing replicas of this exact deployment are replaced by this run.
            if (
                pod["metadata"].get("namespace") == c["namespace"]
                and pod["metadata"]
                .get("labels", {})
                .get("experiment.psap.redhat.com/run")
                == c["release"]
            ):
                continue
            for r in needed:
                containers = sum(
                    quantity(x.get("resources", {}).get("requests", {}).get(r, 0))
                    for x in pod["spec"].get("containers", [])
                )
                init = max(
                    [
                        quantity(x.get("resources", {}).get("requests", {}).get(r, 0))
                        for x in pod["spec"].get("initContainers", [])
                    ]
                    or [Decimal(0)]
                )
                remaining[r] -= max(containers, init) + quantity(
                    pod["spec"].get("overhead", {}).get(r, 0)
                )
        count = max(0, min(int(remaining[r] // needed[r]) for r in needed))
        slots.append(
            {
                "node": meta["name"],
                "replicas": count,
                "remaining": {r: str(v) for r, v in remaining.items()},
            }
        )
    count = sum(x["replicas"] for x in slots)
    if not count:
        raise ValueError("No schedulable GPU replicas fit the selected workers")
    return count, slots


def experiments(c):
    result = {}
    for name in c["profiles"]:
        p = yaml.safe_load(
            (ROOT / f"configs/benchmark-profiles/{name}.yaml").read_text()
        )["spec"]["params"]
        rows = []
        for r in c["replicas"]:
            for concurrency in c["concurrencies"]:
                instances = max(1, concurrency // 1024)
                if concurrency % instances:
                    raise ValueError(
                        "Concurrency must be divisible by load-generator instances"
                    )
                rows.append(
                    (
                        f"{r}r-{concurrency}c.yaml",
                        {
                            "apiVersion": "benchflow.io/v1alpha1",
                            "kind": "Experiment",
                            "metadata": {"name": f"{name}-{r}r-{concurrency}c"},
                            "spec": {
                                "benchmark_profile": name,
                                "execution": {
                                    "duration_seconds": benchmark_duration(c, name)
                                },
                                "overrides": {"scale": {"replicas": r}},
                                "load_generation": {
                                    "instances": instances,
                                    "total_concurrency": concurrency,
                                    "concurrency_per_instance": concurrency
                                    // instances,
                                },
                            },
                        },
                    )
                )
        result[name] = (p, rows)
    return result


def simulator_affinity(loadgen=False, coordinator=None):
    """Separate simulator workers from load, optionally sharing coordinator storage."""
    selector = (
        {"llm-d.ai/guide": "sim-inference"}
        if loadgen
        else {"experiment.psap.redhat.com/scheduling-role": "loadgen"}
    )
    result = {
        "podAntiAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": [
                {
                    "labelSelector": {"matchLabels": selector},
                    "namespaces": ["llm-d-sim"],
                    "topologyKey": "kubernetes.io/hostname",
                }
            ]
        }
    }
    if coordinator:
        result["podAffinity"] = {
            "requiredDuringSchedulingIgnoredDuringExecution": [
                {
                    "labelSelector": {
                        "matchLabels": {
                            "experiment.psap.redhat.com/coordinator": coordinator
                        }
                    },
                    "topologyKey": "kubernetes.io/hostname",
                }
            ]
        }
    return result
