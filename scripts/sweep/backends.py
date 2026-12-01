"""Backend hooks; execution, iteration and checkpoint ownership live in the engine."""

import json
import os
import sys
from . import backend_llmd_sim as sim
from . import backend_llmd_gpu as gpu
from . import backend_dynamo as dynamo
from .config import load_script
from .helpers import maximum_replicas
from .engine import atomic_json


class Hooks:
    def profile(self, ctx, name, profile):
        pass

    def monitoring(self, ctx):
        ns = ctx.config["namespace"]
        queries = {
            "cpu": f'container_cpu_usage_seconds_total{{namespace="{ns}"}}',
            "memory": f'container_memory_working_set_bytes{{namespace="{ns}"}}',
        }
        if ctx.config["backend"].endswith("-gpu"):
            prom = load_script("telemetry")
            queries.update(
                {
                    metric: prom.gpu_query(metric, ns)
                    for metric in (
                        "DCGM_FI_DEV_GPU_UTIL",
                        "DCGM_FI_DEV_FB_USED",
                        "DCGM_FI_DEV_FB_FREE",
                    )
                }
            )
        if ctx.config["backend"].startswith("llm-d-"):
            release = ctx.config["release"]
            epp = ctx.config["epp_component"]
            queries.update(
                epp=f'{{namespace="{ns}",pod=~"{release}-{epp}-.*",__name__=~"llm_d_epp_scheduler_.*"}}',
                envoy=f'{{namespace="{ns}",__name__=~"envoy_.*"}}',
                node="node_memory_MemAvailable_bytes",
            )
            if ctx.config["backend"] == "llm-d-gpu":
                queries["vllm"] = f'{{namespace="{ns}",__name__=~"vllm:.*"}}'
        ctx.monitoring(queries)


def pin_deployments_to_node(ctx, deployments, node, timeout_seconds):
    """Pin Deployments and verify their ready pods run on the requested node."""
    for deployment in deployments:
        ctx.kube(
            "patch",
            "deployment",
            deployment,
            "--type=strategic",
            "-p",
            json.dumps(
                {
                    "spec": {
                        "template": {
                            "spec": {
                                "nodeSelector": {"kubernetes.io/hostname": node}
                            }
                        }
                    }
                }
            ),
        )
        ctx.kube(
            "rollout",
            "status",
            f"deployment/{deployment}",
            f"--timeout={timeout_seconds}s",
        )
        actual = json.loads(
            ctx.kube("get", "deployment", deployment, "-o", "json", capture=True)
        )
        hostname = actual["spec"]["template"]["spec"].get(
            "nodeSelector", {}
        ).get("kubernetes.io/hostname")
        if hostname != node:
            raise RuntimeError(f"Deployment {deployment} was not placed on {node}")
        selector = ",".join(
            f"{key}={value}"
            for key, value in actual["spec"]["selector"]["matchLabels"].items()
        )
        pods = json.loads(
            ctx.kube("get", "pods", "-l", selector, "-o", "json", capture=True)
        )["items"]
        live = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
        replicas = actual["spec"].get("replicas", 1)
        if len(live) < replicas:
            raise RuntimeError(
                f"Deployment {deployment} has {len(live)} live pods; expected {replicas}"
            )
        misplaced = [
            pod["metadata"]["name"]
            for pod in live
            if pod["spec"].get("nodeName") != node
        ]
        if misplaced:
            raise RuntimeError(
                f"Deployment {deployment} has pods outside {node}: {misplaced}"
            )


class LlmdSim(Hooks):
    def prepare(self, ctx):
        # Existing implementation is pure serving validation/configuration, not a runner.
        sim.run = ctx.command
        sim.kube = ctx.kube
        ctx.checkpoint("component-versions.json", sim.COMPONENT_VERSIONS)
        epp_deployment = f"{ctx.config['release']}-{ctx.config['epp_component']}"
        for deployment, image in [
            ("sim-decode", sim.COMPONENT_VERSIONS["inference_sim_image"]),
            (epp_deployment, sim.COMPONENT_VERSIONS["router_epp_image"]),
        ]:
            actual = json.loads(
                ctx.kube("get", "deployment", deployment, "-o", "json", capture=True)
            )
            if image not in [
                c["image"] for c in actual["spec"]["template"]["spec"]["containers"]
            ]:
                raise RuntimeError(f"{deployment} must use prepared image {image}")
        if ctx.config.get("router_node"):
            pin_deployments_to_node(
                ctx,
                [epp_deployment, f"{sim.GATEWAY}-istio"],
                ctx.config["router_node"],
                ctx.config.get("rollout_timeout_seconds", 600),
            )
        os.environ.update(
            EPP_METRICS_PREFIX=epp_deployment,
            VALIDATE_EPP_DEPLOYMENT=epp_deployment,
            VALIDATE_LOCAL_PROBE="true",
            REAL_BACKEND="false",
            TOKENIZER_MODEL=ctx.config.get("tokenizer_model", ctx.config.get("model", "Qwen/Qwen3-0.6B")),
            HF_TOKEN_SECRET="",
        )

    def variant(self, ctx, variant):
        epp = f"{ctx.config['release']}-{ctx.config['epp_component']}"
        sim.set_resources(variant, epp)

    def validate(self, ctx, profile, output):
        epp = f"{ctx.config['release']}-{ctx.config['epp_component']}"
        sim.validation(
            "check", profile, output,
            model=ctx.config.get("model", "Qwen/Qwen3-0.6B"),
            epp_deployment=epp, local_probe=True
        )

    def job_arguments(self, ctx):
        arguments = [
            "--gateway-svc",
            sim.TARGET[7:],
            "--validate-gateway",
            sim.GATEWAY,
        ]
        return arguments


class LlmdGpu(Hooks):
    def prepare(self, ctx):
        c = ctx.config
        release = c["release"]
        epp_deployment = f"{release}-{c['epp_component']}"
        ctx.checkpoint("component-versions.json", gpu.COMPONENT_VERSIONS)
        model = json.loads(
            ctx.kube(
                "get", "deployment", f"{release}-decode", "-o", "json", capture=True
            )
        )
        capacity_config = gpu.deployment_capacity_config(c, model)
        nodes = json.loads(
            ctx.command(["kubectl", "get", "nodes", "-o", "json"], capture=True)
        )["items"]
        pods = json.loads(
            ctx.command(["kubectl", "get", "pods", "-A", "-o", "json"], capture=True)
        )["items"]
        maximum, slots = maximum_replicas(capacity_config, nodes, pods)
        atomic_json(
            ctx.directory / "gpu-capacity.json",
            {"maximum_replicas": maximum, "nodes": slots},
        )
        resolved = ctx.directory / "resolved-replicas.json"
        if ctx.resume and not resolved.exists():
            raise ValueError(
                "Current resolved GPU capacity checkpoint required for resume"
            )
        replicas = (
            json.loads(resolved.read_text())
            if ctx.resume
            else ([maximum] if c["replicas"] == ["max"] else c["replicas"])
        )
        if max(replicas) > maximum:
            raise ValueError("Requested GPU replicas exceed feasible capacity")
        atomic_json(resolved, replicas)
        ctx.config = {**c, "replicas": replicas}
        gpu.validate_model_cache(
            json.loads(
                ctx.kube("get", "pvc", c["model_cache_pvc"], "-o", "json", capture=True)
            ),
            capacity_config["gpu_node_selector"],
        )
        gpu.verify_prepared_images(c, ctx.kube)
        args = model["spec"]["template"]["spec"]["containers"][0].get("args", [])
        if c["model"] not in args:
            raise RuntimeError("Prepared GPU model differs from runtime config")
        for deployment in [
            f"{release}-decode",
            epp_deployment,
            f"{release}-inference-gateway-istio",
        ]:
            ctx.kube(
                "rollout",
                "status",
                f"deployment/{deployment}",
                f"--timeout={c['rollout_timeout_seconds']}s",
            )
        os.environ.update(
            TOKENIZER_MODEL=c.get("tokenizer_model", c["model"]),
            HF_TOKEN_SECRET=c.get("hf_secret") or "",
            REAL_BACKEND="true",
            REQUIRE_GPU_METRICS="true",
            VALIDATE_ROUTE=release,
            VALIDATE_POOL=release,
            VALIDATE_EPP_DEPLOYMENT=epp_deployment,
            VALIDATE_LOCAL_PROBE="true",
            EPP_METRICS_PREFIX=epp_deployment,
        )

    def variant(self, ctx, variant):
        c = ctx.config
        release = c["release"]
        epp_deployment = f"{release}-{c['epp_component']}"
        gateway_deployment = f"{release}-inference-gateway-istio"
        epp = gpu.resources(variant)
        _, objects = gpu.render(c, variant)
        ctx.apply(objects)
        for deployment, container, resources in [(epp_deployment, "epp", epp)]:
            wanted = {
                **resources,
                "limits": {
                    key: resources.get("limits", {}).get(key)
                    for key in ["cpu", "memory"]
                },
            }
            ctx.kube(
                "patch",
                "deployment",
                deployment,
                "--type=strategic",
                "-p",
                json.dumps(
                    {
                        "spec": {
                            "template": {
                                "spec": {
                                    "containers": [
                                        {"name": container, "resources": wanted}
                                    ]
                                }
                            }
                        }
                    }
                ),
            )
            ctx.kube("rollout", "status", f"deployment/{deployment}", "--timeout=600s")
            actual = json.loads(
                ctx.kube("get", "deployment", deployment, "-o", "json", capture=True)
            )
            selector = ",".join(
                f"{k}={v}" for k, v in actual["spec"]["selector"]["matchLabels"].items()
            )
            live = [
                p
                for p in json.loads(
                    ctx.kube("get", "pods", "-l", selector, "-o", "json", capture=True)
                )["items"]
                if not p["metadata"].get("deletionTimestamp")
            ]
            if len(live) != 1:
                raise RuntimeError(f"Expected one live {deployment} pod")
            observed = next(
                x["resources"]
                for x in live[0]["spec"]["containers"]
                if x["name"] == container
            )
            if observed.get("requests") != resources["requests"] or observed.get(
                "limits", {}
            ) != resources.get("limits", {}):
                raise RuntimeError(f"Admission changed {deployment} resources")
        if c.get("router_node"):
            pin_deployments_to_node(
                ctx,
                [epp_deployment, gateway_deployment],
                c["router_node"],
                c["rollout_timeout_seconds"],
            )

    def validate(self, ctx, profile, output):
        c = ctx.config
        release = c["release"]
        gateway = f"{release}-inference-gateway"
        ctx.command(
            [
                sys.executable,
                "-m",
                "sweep.sim_validation",
                "check",
                "--namespace",
                c["namespace"],
                "--gateway",
                gateway,
                "--route",
                release,
                "--pool",
                release,
                "--decode-deployment",
                f"{release}-decode",
                "--epp-deployment",
                f"{release}-{c['epp_component']}",
                "--local-probe",
                "--target",
                c["target"],
                "--model",
                c["model"],
                "--real-backend",
                "--input-tokens",
                profile["input_tokens"],
                "--output-tokens",
                profile["output_tokens"],
                "--output",
                output,
            ]
        )

    def job_arguments(self, ctx):
        c = ctx.config
        gateway = f"{c['release']}-inference-gateway"
        arguments = [
            "--gateway-svc",
            gpu.target_service(c),
            "--validate-gateway",
            gateway,
        ]
        return arguments


class Dynamo(Hooks):
    def prepare(self, ctx):
        c = ctx.config
        self.gpu = c["backend"] == "dynamo-gpu"
        graph = json.loads(
            ctx.kube(
                "get", "dynamographdeployment", c["release"], "-o", "json", capture=True
            )
        )
        if self.gpu:
            pvc = json.loads(
                ctx.kube(
                    "get",
                    "pvc",
                    c["model_cache_pvc"],
                    "-o",
                    "json",
                    capture=True,
                )
            )
            dynamo.validate_model_cache(c, graph, pvc)
        checkpoint_graph = json.loads(json.dumps(graph))
        if c.get("router_node"):
            dynamo.pin_epp_to_node(
                checkpoint_graph["spec"]["components"],
                c["epp_component"],
                c["router_node"],
            )
        pins = dynamo.pinned_components(checkpoint_graph, c["image"], self.gpu)
        for component in graph["spec"]["components"]:
            if component["name"] in ("decode", "prefill"):
                args = [
                    arg
                    for container in component["podTemplate"]["spec"]["containers"]
                    for arg in container.get("args", [])
                ]
                if c["model"] not in args:
                    raise RuntimeError(
                        "Prepared Dynamo model differs from runtime config"
                    )
        if self.gpu:
            ctx.config = dynamo.resolve_gpu_capacity(
                c,
                graph,
                lambda *args: ctx.kube(*args, capture=True),
                ctx.directory,
                ctx.resume,
            )
        checkpoint = ctx.directory / "dynamo-checkpoint.json"
        if ctx.resume and not checkpoint.exists():
            raise ValueError("Current Dynamo backend checkpoint required for resume")
        if ctx.resume:
            saved = json.loads(checkpoint.read_text())
            if saved["components"] != pins:
                raise ValueError("Prepared Dynamo graph changed since checkpoint")
            self.defaults = saved["epp_limits"]
        else:
            routing_components = [
                x
                for x in graph["spec"]["components"]
                if x["name"] == c["epp_component"] and x["type"] == "epp"
            ]
            if len(routing_components) != 1:
                raise ValueError(
                    "Prepared Dynamo graph must contain the configured epp_component "
                    "with type epp"
                )
            self.defaults = {
                x["name"]: {
                    y["name"]: y.get("resources", {}).get("limits", {})
                    for y in x["podTemplate"]["spec"]["containers"]
                }
                for x in routing_components
            }
            atomic_json(
                checkpoint, {"components": pins, "epp_limits": self.defaults}
            )
        os.environ.update(
            VALIDATE_DYNAMO="true",
            REAL_BACKEND=str(self.gpu).lower(),
            TOKENIZER_MODEL=c["tokenizer_model"],
            HF_TOKEN_SECRET=c.get("hf_secret") or "",
            EPP_METRICS_PREFIX=f"{c['release']}-{c['epp_component']}",
            REQUIRE_DYNAMO_GPU_METRICS=str(self.gpu).lower(),
            DYNAMO_GRAPH_PREFIX=c["release"],
            DYNAMO_EPP_COMPONENT=c["epp_component"],
        )

    def variant(self, ctx, variant):
        c = ctx.config
        graph = json.loads(
            ctx.kube(
                "get", "dynamographdeployment", c["release"], "-o", "json", capture=True
            )
        )
        wanted = (
            self.defaults
            if variant == "default"
            else {n: {k: {} for k in v} for n, v in self.defaults.items()}
        )
        os.environ["DYNAMO_EPP_LIMITS"] = json.dumps(wanted)
        components = dynamo.epp_variant(
            graph["spec"]["components"], variant, self.defaults
        )
        if c.get("router_node"):
            components = dynamo.pin_epp_to_node(
                components, c["epp_component"], c["router_node"]
            )
        ctx.kube(
            "patch",
            "dynamographdeployment",
            c["release"],
            "--type=merge",
            "-p",
            json.dumps({"spec": {"components": components}}),
        )
        if c.get("router_node"):
            gateway = dynamo.gateway_deployment_name(c)
            epp_deployment = f"{c['release']}-{c['epp_component']}"
            pin_deployments_to_node(
                ctx,
                [epp_deployment, gateway],
                c["router_node"],
                c["rollout_timeout_seconds"],
            )

    def validate(self, ctx, profile, output):
        c = ctx.config
        ctx.command(
            [
                sys.executable,
                "-m",
                "sweep.dynamo_validation",
                "--namespace",
                c["namespace"],
                "--graph-deployment",
                c["release"],
                "--target",
                c["target"],
                "--model",
                c["model"],
                "--input-tokens",
                profile["input_tokens"],
                "--output-tokens",
                profile["output_tokens"],
                "--output",
                output,
            ]
        )

    def job_arguments(self, ctx):
        c = ctx.config
        arguments = ["--gateway-svc", c["target"][7:]]
        return arguments


def backend_hooks(config):
    return {
        "llm-d-sim": LlmdSim,
        "llm-d-gpu": LlmdGpu,
        "dynamo-sim": Dynamo,
        "dynamo-gpu": Dynamo,
    }[config["backend"]]()
