import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import Mock, patch
import yaml
from test_gpu_runs import config as gpu_config
from test_sim_validation import ROOT, load, write_experiments
import sweep.backends as backend_hooks
from sweep.backends import Dynamo, LlmdGpu, LlmdSim, pin_deployments_to_node
from sweep.config import checked_config

sweep = load("common_sweep", "scripts/run-sweep.py")
prepare = load("common_prepare", "scripts/sweep-orchestrator.py")
dynamo = load("dynamo_adapter", "scripts/sweep/backend_dynamo.py")
gpu = load("gpu_adapter", "scripts/sweep/backend_llmd_gpu.py")
validation = load("dynamo_validation", "scripts/sweep/dynamo_validation.py")


def configurations():
    sim = yaml.safe_load((ROOT / "configs/sweeps/llm-d-sim.sweep.example.yaml").read_text())
    sim.update(
        replicas=[8],
        concurrencies=[64],
        profiles=["sim-streaming"],
        variants=["default"],
    )
    gpu = {**gpu_config(), "backend": "llm-d-gpu", "variants": ["default"]}
    dyn = yaml.safe_load((ROOT / "configs/sweeps/dynamo-sim.sweep.example.yaml").read_text())
    dyn_gpu = yaml.safe_load(
        (ROOT / "configs/sweeps/dynamo-gpu.sweep.example.yaml").read_text()
    )
    dyn_gpu["router_node"] = "cpu-router"
    return [sim, gpu, dyn, dyn_gpu]


class UnifiedSweepTests(unittest.TestCase):
    def test_smoke_mode_defaults_and_runtime_config_for_all_backends(self):
        from sweep.config import execution_plan
        with tempfile.TemporaryDirectory() as tmp:
            for config in configurations():
                config['mode'] = 'smoke'
                config['model'] = 'Qwen/Qwen3-0.6B'
                for key in ('replicas','concurrencies','profiles','variants','benchmark_duration_seconds'):
                    config.pop(key, None)
                path = Path(tmp)/'runtime.yaml'
                path.write_text(yaml.safe_dump(config))
                parsed = checked_config(path)
                self.assertEqual(execution_plan(parsed)['scenarios'], 1)
                self.assertEqual(parsed['benchmark_duration_seconds'], 30)
                objects = prepare.render(
                    parsed, 'registry/image:test', 'smoke-check', 1000,
                    run_as_user=1000,
                )
                embedded = next(o for o in objects if o['kind']=='ConfigMap' and 'run.yaml' in o.get('data',{}))
                self.assertEqual(yaml.safe_load(embedded['data']['run.yaml'])['mode'], 'smoke')
                if parsed['backend'] != 'llm-d-sim':
                    child = (load('gpu_smoke_adapter','scripts/sweep/backend_llmd_gpu.py') if parsed['backend']=='llm-d-gpu' else dynamo)
                    self.assertEqual(child.checked_config(path)['benchmark_duration_seconds'],30)

    def test_smoke_rejects_broad_workloads(self):
        from sweep.config import apply_run_mode
        for changes in ({'replicas':['max']}, {'concurrencies':[4,16]},
                        {'concurrencies':[8192]}, {'variants':['default','no-limits']},
                        {'benchmark_duration_seconds':8000}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                apply_run_mode({'backend':'dynamo-gpu','mode':'smoke',**changes})

    def test_smoke_accepts_any_model(self):
        from sweep.config import apply_run_mode

        config = apply_run_mode(
            {
                "backend": "dynamo-gpu",
                "mode": "smoke",
                "model": "Qwen/Qwen3-32B",
            }
        )

        self.assertEqual(config["model"], "Qwen/Qwen3-32B")

    def test_smoke_accepts_no_limits_variant(self):
        from sweep.config import apply_run_mode

        config = apply_run_mode(
            {
                "backend": "dynamo-gpu",
                "mode": "smoke",
                "variants": ["no-limits"],
            }
        )

        self.assertEqual(config["variants"], ["no-limits"])

    def test_llmd_sim_smoke_defaults_to_one_replica(self):
        from sweep.config import apply_run_mode

        config = apply_run_mode({"backend": "llm-d-sim", "mode": "smoke"})

        self.assertEqual(config["replicas"], [1])

    def test_gpu_templates_have_matching_optional_parameters(self):
        def required_parameters(path):
            raw = yaml.safe_load(path.read_text())
            required = set()
            for key in raw:
                candidate = {name: value for name, value in raw.items() if name != key}
                with tempfile.TemporaryDirectory() as tmp:
                    candidate_path = Path(tmp) / path.name
                    candidate_path.write_text(yaml.safe_dump(candidate))
                    try:
                        checked_config(candidate_path)
                    except Exception:
                        required.add(key)
            return required

        for mode in ("smoke", "sweep"):
            dynamo_path = ROOT / f"configs/sweeps/dynamo-gpu.{mode}.example.yaml"
            llmd_path = ROOT / f"configs/sweeps/llm-d-gpu.{mode}.example.yaml"
            self.assertEqual(required_parameters(dynamo_path), {"backend"})
            self.assertEqual(
                required_parameters(llmd_path), required_parameters(dynamo_path)
            )

    def test_sim_templates_have_matching_optional_parameters(self):
        def required_parameters(path):
            raw = yaml.safe_load(path.read_text())
            required = set()
            for key in raw:
                candidate = {name: value for name, value in raw.items() if name != key}
                with tempfile.TemporaryDirectory() as tmp:
                    candidate_path = Path(tmp) / path.name
                    candidate_path.write_text(yaml.safe_dump(candidate))
                    try:
                        checked_config(candidate_path)
                    except Exception:
                        required.add(key)
            return required

        for mode in ("smoke", "sweep"):
            dynamo_path = ROOT / f"configs/sweeps/dynamo-sim.{mode}.example.yaml"
            llmd_path = ROOT / f"configs/sweeps/llm-d-sim.{mode}.example.yaml"
            self.assertEqual(required_parameters(dynamo_path), {"backend"})
            self.assertEqual(
                required_parameters(llmd_path), required_parameters(dynamo_path)
            )

    def test_dynamo_gaie_defaults_use_gateway_and_epp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            path.write_text(
                yaml.safe_dump(
                    {
                        "backend": "dynamo-gpu",
                        "mode": "smoke",
                        "router_node": "cpu-router",
                    }
                )
            )
            parsed = dynamo.checked_config(path)
        self.assertEqual(parsed["epp_component"], "epp")
        self.assertEqual(parsed["model_cache_pvc"], "dynamo-model-cache")
        self.assertEqual(parsed["router_node"], "cpu-router")
        self.assertEqual(
            dynamo.gateway_deployment_name(parsed), "inference-gateway-istio"
        )
        self.assertEqual(
            parsed["target"],
            "http://inference-gateway-istio.dynamo-gpu.svc.cluster.local:80",
        )

    def test_router_node_is_optional_and_loadgen_node_is_rejected(self):
        llmd_config = gpu_config()
        dynamo_config = {
            "backend": "dynamo-gpu",
            "mode": "smoke",
        }
        parsed_configs = {}
        for config, adapter in ((llmd_config, gpu), (dynamo_config, dynamo)):
            config.pop("router_node", None)
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.yaml"
                path.write_text(yaml.safe_dump(config))
                parsed = adapter.checked_config(path)
            parsed_configs[config["backend"]] = parsed
            self.assertIsNone(parsed["router_node"])
            self.assertNotIn("loadgen_node", parsed)

        values, objects = gpu.render(
            {**llmd_config, "router_node": None}
        )
        self.assertNotIn("affinity", values["router"]["epp"])
        self.assertTrue(any(obj["kind"] == "Gateway" for obj in objects))

        llmd_args = LlmdGpu().job_arguments(
            types.SimpleNamespace(
                config={**llmd_config, "router_node": None}
            )
        )
        dynamo_args = Dynamo().job_arguments(
            types.SimpleNamespace(config=parsed_configs["dynamo-gpu"])
        )
        self.assertNotIn("--load-gen-node", llmd_args)
        self.assertNotIn("--load-gen-node", dynamo_args)

        resources = prepare.render(
            parsed_configs["llm-d-gpu"],
            "registry.example/orchestrator:test",
            "optional-nodes",
            1000,
            run_as_user=1000,
        )
        job = next(resource for resource in resources if resource["kind"] == "Job")
        self.assertNotIn("nodeSelector", job["spec"]["template"]["spec"])

        for config in (llmd_config, dynamo_config):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.yaml"
                path.write_text(yaml.safe_dump({**config, "loadgen_node": "cpu-load"}))
                with self.assertRaisesRegex(ValueError, "no longer supported"):
                    checked_config(path)

    def test_simulator_router_node_is_supported_and_loadgen_node_is_rejected(self):
        for backend in ("llm-d-sim", "dynamo-sim"):
            config = {
                "backend": backend,
                "mode": "smoke",
                "router_node": "cpu-router",
            }
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.yaml"
                path.write_text(yaml.safe_dump(config))
                parsed = checked_config(path)
                self.assertEqual(parsed["router_node"], "cpu-router")
                path.write_text(
                    yaml.safe_dump({**config, "loadgen_node": "cpu-load"})
                )
                with self.assertRaisesRegex(ValueError, "no longer supported"):
                    checked_config(path)

    def test_router_deployments_are_pinned_and_verified(self):
        deployment = {
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app": "router"}},
                "template": {
                    "spec": {
                        "nodeSelector": {"kubernetes.io/hostname": "cpu-router"}
                    }
                }
            }
        }
        ctx = types.SimpleNamespace(
            kube=Mock(
                side_effect=[
                    0,
                    0,
                    json.dumps(deployment),
                    json.dumps(
                        {
                            "items": [
                                {
                                    "metadata": {"name": "router-a"},
                                    "spec": {"nodeName": "cpu-router"},
                                }
                            ]
                        }
                    ),
                    0,
                    0,
                    json.dumps(deployment),
                    json.dumps(
                        {
                            "items": [
                                {
                                    "metadata": {"name": "router-b"},
                                    "spec": {"nodeName": "cpu-router"},
                                }
                            ]
                        }
                    ),
                ]
            )
        )

        pin_deployments_to_node(
            ctx, ["sim-epp", "llm-d-inference-gateway-istio"], "cpu-router", 600
        )

        patches = [call for call in ctx.kube.call_args_list if call.args[0] == "patch"]
        self.assertEqual(
            [call.args[2] for call in patches],
            ["sim-epp", "llm-d-inference-gateway-istio"],
        )
        for call in patches:
            payload = json.loads(call.args[call.args.index("-p") + 1])
            self.assertEqual(
                payload["spec"]["template"]["spec"]["nodeSelector"][
                    "kubernetes.io/hostname"
                ],
                "cpu-router",
            )

    def test_llmd_sim_prepare_pins_epp_and_operator_gateway(self):
        versions = backend_hooks.sim.COMPONENT_VERSIONS
        ctx = types.SimpleNamespace(
            config={
                "profiles": ["sim-short-output"],
                "release": "sim",
                "epp_component": "epp",
                "router_node": "cpu-router",
                "rollout_timeout_seconds": 600,
            },
            command=Mock(),
            checkpoint=Mock(),
            kube=Mock(
                side_effect=[
                    json.dumps(
                        {
                            "spec": {
                                "template": {
                                    "spec": {
                                        "containers": [
                                            {
                                                "image": versions[
                                                    "inference_sim_image"
                                                ]
                                            }
                                        ]
                                    }
                                }
                            }
                        }
                    ),
                    json.dumps(
                        {
                            "spec": {
                                "template": {
                                    "spec": {
                                        "containers": [
                                            {"image": versions["router_epp_image"]}
                                        ]
                                    }
                                }
                            }
                        }
                    ),
                ]
            ),
        )
        with patch(
            "sweep.backends.pin_deployments_to_node"
        ) as pin:
            LlmdSim().prepare(ctx)

        pin.assert_called_once_with(
            ctx,
            ["sim-epp", "llm-d-inference-gateway-istio"],
            "cpu-router",
            600,
        )

    def test_simulators_reject_loadgen_node_and_node_selector(self):
        configs = [
            {"backend": "dynamo-sim", "mode": "smoke"},
            {"backend": "llm-d-sim", "mode": "sweep"},
        ]
        for config in configs:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.yaml"
                path.write_text(yaml.safe_dump(config))
                unpinned = checked_config(path)
            self.assertNotIn("loadgen_node", unpinned)
            resources = prepare.render(
                unpinned,
                "registry.example/orchestrator:test",
                f"{config['backend']}-unpinned",
                1000,
                run_as_user=1000,
            )
            job = next(
                resource for resource in resources if resource["kind"] == "Job"
            )
            self.assertNotIn("nodeSelector", job["spec"]["template"]["spec"])
            arguments = (
                Dynamo().job_arguments(types.SimpleNamespace(config=unpinned))
                if config["backend"] == "dynamo-sim"
                else LlmdSim().job_arguments(types.SimpleNamespace(config=unpinned))
            )
            self.assertNotIn("--load-gen-node", arguments)

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.yaml"
                path.write_text(yaml.safe_dump({**config, "loadgen_node": "cpu-worker"}))
                with self.assertRaisesRegex(ValueError, "no longer supported"):
                    checked_config(path)

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "run.yaml"
                path.write_text(yaml.safe_dump({**config, "node_selector": {"pool": "sim"}}))
                with self.assertRaisesRegex(ValueError, "node_selector is unsupported"):
                    checked_config(path)

    def test_epp_component_is_shared_and_routing_is_rejected(self):
        llmd_gpu = gpu_config()
        llmd_gpu.update(
            mode="smoke",
            model="Qwen/Qwen3-0.6B",
            epp_component="scheduler",
        )
        for key in (
            "replicas",
            "concurrencies",
            "profiles",
            "variants",
            "benchmark_duration_seconds",
        ):
            llmd_gpu.pop(key, None)
        configs = [
            {
                "backend": "llm-d-sim",
                "mode": "smoke",
                "epp_component": "scheduler",
            },
            llmd_gpu,
            {
                "backend": "dynamo-gpu",
                "mode": "smoke",
                "router_node": "cpu-router",
                "epp_component": "scheduler",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for config in configs:
                with self.subTest(backend=config["backend"]):
                    path.write_text(yaml.safe_dump(config))
                    self.assertEqual(checked_config(path)["epp_component"], "scheduler")
                    path.write_text(yaml.safe_dump({**config, "routing": "epp"}))
                    with self.assertRaisesRegex(ValueError, "routing is unsupported"):
                        checked_config(path)

    def test_dynamo_rejects_legacy_frontend_configuration_and_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            path.write_text(
                yaml.safe_dump(
                    {
                        "backend": "dynamo-gpu",
                        "mode": "smoke",
                        "frontend_component": "frontend",
                    }
                )
            )
            with self.assertRaisesRegex(ValueError, "unsupported"):
                dynamo.checked_config(path)

        graph = {
            "spec": {
                "components": [
                    {"name": "frontend", "type": "frontend"},
                    {"name": "decode", "type": "decode"},
                ]
            }
        }
        args = types.SimpleNamespace(
            namespace="dynamo-gpu",
            graph_deployment="dynamo-gpu",
            target="http://inference-gateway-istio:80",
            model="m",
        )
        with patch.object(
            validation.subprocess,
            "check_output",
            return_value=json.dumps(graph),
        ):
            with self.assertRaisesRegex(RuntimeError, "configured EPP"):
                validation.validate(args)

    def test_numeric_job_run_id_is_a_string_label(self):
        import re
        source = (ROOT/'scripts/sweep/benchmark_jobs.sh').read_text()
        source = re.sub(r'^RUN_ID=.*$', 'RUN_ID="1234567890"', source, flags=re.M)
        # Keep the temporary script in scripts/sweep/ so its relative repository lookup works.
        with tempfile.TemporaryDirectory() as tmp, tempfile.NamedTemporaryFile(mode='w', suffix='.sh', dir=ROOT/'scripts/sweep') as script:
            script.write(source); script.flush()
            experiments_dir = write_experiments(
                Path(tmp) / "experiments", "sim-short-output", [8], [64]
            )
            result = subprocess.run(['bash', script.name, '--experiments-dir',
                str(experiments_dir), '--name', 'numeric-label',
                '--replicas', '8', '--concurrencies', '64', '--dry-run'],
                check=True, capture_output=True, text=True)
        start = result.stdout.index('apiVersion: batch/v1')
        end = result.stdout.index('\n---', start)
        job = yaml.safe_load(result.stdout[start:end])
        self.assertEqual(job['metadata']['labels']['run-id'], '1234567890')
        self.assertEqual(job['spec']['template']['metadata']['labels']['run-id'], '1234567890')
        self.assertEqual(
            job['metadata']['labels'][
                'experiment.psap.redhat.com/orchestrator-run-id'
            ],
            'standalone-1234567890',
        )
        self.assertEqual(
            job['spec']['template']['metadata']['labels'][
                'app.kubernetes.io/managed-by'
            ],
            'sweep-orchestrator',
        )

    def test_orchestrator_does_not_pin_load_generation(self):
        config = configurations()[0]
        objects = prepare.render(
            config, 'registry/image:test', 'placement-test', 1000,
            run_as_user=1000,
        )
        job = next(obj for obj in objects if obj['kind'] == 'Job')
        pod = job['spec']['template']['spec']
        self.assertNotIn('nodeSelector', pod)
        self.assertNotIn('affinity', pod)
        env = {entry['name']:entry['value'] for entry in pod['containers'][0]['env']}
        self.assertNotIn('SWEEP_LOADGEN_AFFINITY', env)

    def test_all_backends_share_preview_and_manifest_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            for config in configurations():
                path = Path(tmp) / "run.yaml"
                path.write_text(yaml.safe_dump(config))
                parsed = checked_config(path)
                result = subprocess.run(
                    [
                        "python3",
                        str(ROOT / "scripts/run-sweep.py"),
                        "--config",
                        str(path),
                        "--run-dir",
                        str(Path(tmp) / "checkpoint"),
                        "--dry-run",
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((Path(tmp) / "checkpoint").exists())
                objects = prepare.render(
                    parsed, "registry.example/orchestrator:test", "run-001", 1000,
                    run_as_user=1000,
                )
                job = next(o for o in objects if o["kind"] == "Job")
                env = {
                    x["name"]: x["value"]
                    for x in job["spec"]["template"]["spec"]["containers"][0]["env"]
                }
                self.assertEqual(env["SWEEP_CONFIG"], "/var/run/sweep-config/run.yaml")
                self.assertNotIn("SWEEP_KIND", env)
                cfg = next(
                    o
                    for o in objects
                    if o["kind"] == "ConfigMap" and "run.yaml" in o.get("data", {})
                )
                self.assertEqual(
                    yaml.safe_load(cfg["data"]["run.yaml"])["backend"],
                    config["backend"],
                )
                self.assertTrue(job["spec"]["suspend"])
                if config["backend"] in ("dynamo-sim", "dynamo-gpu"):
                    role = next(o for o in objects if o["kind"] == "Role")
                    self.assertTrue(
                        any(
                            "dynamographdeployments" in r["resources"]
                            for r in role["rules"]
                        )
                    )




    def test_dynamo_limit_variants_preserve_decode(self):
        objects = list(
            yaml.safe_load_all((ROOT / "dynamo/deploy/sim/sim-agg.yaml").read_text())
        )
        graph = objects[0]
        before = copy.deepcopy(graph["spec"]["components"])
        defaults = {"epp": {"main": {"cpu": "8", "memory": "16Gi"}}}
        modified = dynamo.epp_variant(before, "no-limits", defaults)
        self.assertEqual(
            modified[0]["podTemplate"]["spec"]["containers"][0]["resources"]["limits"],
            {},
        )
        self.assertEqual(modified[1:], before[1:])
        self.assertEqual(dynamo.epp_variant(modified, "default", defaults), before)
        for component in graph["spec"]["components"]:
            for container in component["podTemplate"]["spec"]["containers"]:
                container["image"] = (
                    "epp-image" if component["name"] == "epp" else "pinned"
                )
        pins = dynamo.pinned_components(graph, "pinned")
        self.assertEqual(len(pins), 2)
        graph["spec"]["components"][1]["podTemplate"]["spec"]["containers"][0][
            "image"
        ] = "other"
        with self.assertRaisesRegex(RuntimeError, "image differs"):
            dynamo.pinned_components(graph, "pinned")

    def test_dynamo_validation_requires_ready_deployments_before_http(self):
        graph = {
            "spec": {
                "components": [
                    {"name": "epp", "type": "epp"},
                    {"name": "decode", "type": "decode"},
                ]
            }
        }
        deployment = {
            "metadata": {"name": "sim-decode", "generation": 1},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 1, "readyReplicas": 0},
        }
        args = types.SimpleNamespace(
            namespace="dynamo-sim",
            graph_deployment="sim",
            target="http://inference-gateway-istio:80",
            model="m",
        )
        with (
            patch.object(
                validation.subprocess,
                "check_output",
                side_effect=[json.dumps(graph), json.dumps({"items": [deployment]})],
            ),
            patch.object(validation, "load_script") as loader,
        ):
            with self.assertRaisesRegex(RuntimeError, "not ready"):
                validation.validate(args)
            loader.assert_not_called()

    def test_dynamo_validation_rejects_admission_reintroduced_limits(self):
        graph = {
            "spec": {
                "components": [
                    {"name": "epp", "type": "epp"},
                    {"name": "decode", "type": "decode"},
                ]
            }
        }
        deployment = {
            "metadata": {
                "name": "sim-epp",
                "generation": 1,
                "labels": {"nvidia.com/dynamo-component": "epp"},
            },
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "frontend"}}},
            "status": {"observedGeneration": 1, "readyReplicas": 1},
        }
        pod = {
            "metadata": {},
            "spec": {
                "containers": [{"name": "main", "resources": {"limits": {"cpu": "1"}}}]
            },
        }
        args = types.SimpleNamespace(
            namespace="dynamo-sim",
            graph_deployment="sim",
            target="http://inference-gateway-istio:80",
            model="m",
        )
        with (
            patch.dict(
                os.environ,
                {"DYNAMO_EPP_LIMITS": json.dumps({"epp": {"main": {}}})},
            ),
            patch.object(
                validation.subprocess,
                "check_output",
                side_effect=[
                    json.dumps(graph),
                    json.dumps({"items": [deployment]}),
                    json.dumps({"items": [pod]}),
                ],
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "Admission changed"):
                validation.validate(args)

    def test_dynamo_validation_can_skip_http_probe_for_local_verifier(self):
        graph = {
            "spec": {
                "components": [
                    {"name": "epp", "type": "epp"},
                    {"name": "decode", "type": "worker"},
                ]
            }
        }
        deployment = {
            "metadata": {"name": "sim-decode", "generation": 1},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 1, "readyReplicas": 1},
        }
        args = types.SimpleNamespace(
            namespace="dynamo-sim",
            graph_deployment="sim",
            target=None,
            model="m",
            skip_http_probe=True,
        )
        with patch.object(
            validation.subprocess,
            "check_output",
            side_effect=[json.dumps(graph), json.dumps({"items": [deployment]})],
        ), patch.object(validation, "load_script") as loader:
            result = validation.validate(args)
        self.assertTrue(result["http_probe_skipped"])
        loader.assert_not_called()

    def test_dynamo_gpu_uses_real_aggregated_workers(self):
        graph = yaml.safe_load(
            (
                ROOT
                / "dynamo/deploy/gpu/overlays/aggregated/dynamo-gpu-agg.yaml"
            ).read_text()
        )
        image = "pinned"
        for component in graph["spec"]["components"]:
            for container in component["podTemplate"]["spec"]["containers"]:
                container["image"] = image
        self.assertEqual(len(dynamo.pinned_components(graph, image, gpu=True)), 2)
        cache_config = {"model_cache_pvc": "dynamo-model-cache"}
        dynamo.validate_model_cache(
            cache_config,
            graph,
            {"spec": {"accessModes": ["ReadWriteMany"]}},
        )
        with self.assertRaisesRegex(ValueError, "does not mount"):
            dynamo.validate_model_cache(
                {"model_cache_pvc": "other-cache"},
                graph,
                {"spec": {"accessModes": ["ReadWriteMany"]}},
            )
        with self.assertRaisesRegex(ValueError, "requires RWX"):
            dynamo.validate_model_cache(
                cache_config,
                graph,
                {"spec": {"accessModes": ["ReadWriteOnce"]}},
            )
        with self.assertRaisesRegex(RuntimeError, "dynamo.mocker"):
            dynamo.pinned_components(graph, image, gpu=False)
        config = {
            "namespace": "dynamo-gpu",
            "release": "dynamo-gpu",
            "replicas": ["max"],
        }
        pods = [
            {
                "metadata": {
                    "namespace": "dynamo-gpu",
                    "labels": {
                        "nvidia.com/dynamo-graph-deployment-name": "dynamo-gpu",
                        "nvidia.com/dynamo-component": component,
                    },
                }
            }
            for component in ("decode",)
        ]
        kube = Mock(
            side_effect=[json.dumps({"items": []}), json.dumps({"items": pods})]
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(dynamo, "maximum_replicas", return_value=(3, [])) as maximum,
        ):
            resolved = dynamo.resolve_gpu_capacity(
                config, graph, kube, Path(tmp), resume=False
            )
        self.assertEqual(resolved["replicas"], [3])
        capacity, _, observed = maximum.call_args.args
        self.assertEqual(capacity["tensor_parallelism"], 1)
        self.assertEqual(capacity["model_cpu"], "16")
        self.assertEqual(capacity["model_memory"], str(128 * 1024**3))
        self.assertEqual(
            observed[0]["metadata"]["labels"]["experiment.psap.redhat.com/run"],
            "dynamo-gpu",
        )

    def test_dynamo_variant_places_epp_and_gateway_on_router_node(self):
        graph = {
            "spec": {
                "components": [
                    {
                        "name": "epp",
                        "type": "epp",
                        "podTemplate": {
                            "spec": {
                                "nodeSelector": {"workload": "routing"},
                                "containers": [
                                    {"name": "main", "resources": {"limits": {}}}
                                ]
                            }
                        },
                    }
                ]
            }
        }
        gateway = {
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app": "router"}},
                "template": {
                    "spec": {
                        "nodeSelector": {"kubernetes.io/hostname": "cpu-router"}
                    }
                }
            }
        }
        ctx = types.SimpleNamespace(
            config={
                "release": "dynamo-sim",
                "target": (
                    "http://inference-gateway-istio.dynamo-sim.svc.cluster.local:80"
                ),
                "router_node": "cpu-router",
                "epp_component": "epp",
                "rollout_timeout_seconds": 600,
            },
            kube=Mock(
                side_effect=[
                    json.dumps(graph),
                    0,
                    0,
                    0,
                    json.dumps(gateway),
                    json.dumps(
                        {
                            "items": [
                                {
                                    "metadata": {"name": "epp-a"},
                                    "spec": {"nodeName": "cpu-router"},
                                }
                            ]
                        }
                    ),
                    0,
                    0,
                    json.dumps(gateway),
                    json.dumps(
                        {
                            "items": [
                                {
                                    "metadata": {"name": "gateway-a"},
                                    "spec": {"nodeName": "cpu-router"},
                                }
                            ]
                        }
                    ),
                ]
            ),
        )
        hooks = Dynamo()
        hooks.gpu = False
        hooks.defaults = {"epp": {"main": {}}}

        hooks.variant(ctx, "default")

        graph_patch = ctx.kube.call_args_list[1]
        graph_payload = json.loads(
            graph_patch.args[graph_patch.args.index("-p") + 1]
        )
        epp = graph_payload["spec"]["components"][0]
        self.assertEqual(
            epp["podTemplate"]["spec"]["nodeSelector"][
                "kubernetes.io/hostname"
            ],
            "cpu-router",
        )
        self.assertEqual(
            epp["podTemplate"]["spec"]["nodeSelector"]["workload"],
            "routing",
        )
        deployment_patches = [
            call
            for call in ctx.kube.call_args_list
            if call.args[:2] == ("patch", "deployment")
        ]
        self.assertEqual(
            [call.args[2] for call in deployment_patches],
            ["dynamo-sim-epp", "inference-gateway-istio"],
        )
        for call in deployment_patches:
            payload = call.args[call.args.index("-p") + 1]
            self.assertIn("cpu-router", payload)

    def test_llmd_gpu_uses_configured_target(self):
        configured_target = "http://custom-gateway.llm-d-gpu.svc.cluster.local:8080"
        ctx = types.SimpleNamespace(
            config={
                **gpu_config(),
                "target": configured_target,
            },
            command=Mock(),
        )
        hooks = LlmdGpu()

        hooks.validate(
            ctx,
            {"input_tokens": "32", "output_tokens": "16"},
            "/tmp/validation.json",
        )

        command = ctx.command.call_args.args[0]
        self.assertEqual(command[command.index("--target") + 1], configured_target)
        self.assertIn("--local-probe", command)
        self.assertNotIn("--client-pod", command)
        arguments = hooks.job_arguments(ctx)
        self.assertEqual(
            arguments[arguments.index("--gateway-svc") + 1],
            "custom-gateway.llm-d-gpu.svc.cluster.local:8080",
        )

    def test_llmd_gpu_variant_pins_epp_and_operator_gateway(self):
        resources = {
            "requests": {"cpu": "8", "memory": "16Gi"},
            "limits": {"cpu": "8", "memory": "16Gi"},
        }
        deployment = {
            "spec": {"selector": {"matchLabels": {"app": "epp"}}}
        }
        pod = {
            "metadata": {},
            "spec": {
                "containers": [{"name": "epp", "resources": resources}]
            },
        }
        ctx = types.SimpleNamespace(
            config={
                **gpu_config(),
                "release": "gpu",
                "epp_component": "epp",
                "router_node": "cpu-router",
                "rollout_timeout_seconds": 600,
            },
            apply=Mock(),
            kube=Mock(
                side_effect=[
                    0,
                    0,
                    json.dumps(deployment),
                    json.dumps({"items": [pod]}),
                ]
            ),
        )
        hooks = LlmdGpu()
        with patch.object(
            gpu, "render", return_value=({}, [])
        ), patch(
            "sweep.backends.pin_deployments_to_node"
        ) as pin:
            hooks.variant(ctx, "default")

        pin.assert_called_once_with(
            ctx,
            ["gpu-epp", "gpu-inference-gateway-istio"],
            "cpu-router",
            600,
        )

    def test_llmd_gpu_rejects_target_with_a_path(self):
        config = {
            **gpu_config(),
            "target": "http://gpu-inference-gateway-istio.llm-d-gpu.svc/v1",
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            path.write_text(yaml.safe_dump(config))
            with self.assertRaisesRegex(ValueError, "HTTP origin"):
                gpu.checked_config(path)

    def test_dynamo_gpu_variant_does_not_move_gateway_without_router_node(self):
        graph = {
            "spec": {
                "components": [
                    {
                        "name": "epp",
                        "type": "epp",
                        "podTemplate": {
                            "spec": {
                                "containers": [
                                    {"name": "main", "resources": {"limits": {}}}
                                ]
                            }
                        },
                    }
                ]
            }
        }
        ctx = types.SimpleNamespace(
            config={"release": "dynamo-gpu", "router_node": None},
            kube=Mock(side_effect=[json.dumps(graph), 0]),
        )
        hooks = Dynamo()
        hooks.gpu = True
        hooks.defaults = {"epp": {"main": {}}}

        hooks.variant(ctx, "default")

        self.assertEqual(len(ctx.kube.call_args_list), 2)
        self.assertEqual(ctx.kube.call_args_list[1].args[1], "dynamographdeployment")

    def test_container_build_uses_repository_root_inputs(self):
        dockerfile = (ROOT / "orchestrator/Dockerfile").read_text()
        for directive in (
            "COPY scripts scripts",
            "COPY configs configs",
            "COPY llm-d llm-d",
        ):
            self.assertIn(directive, dockerfile)
        ignored = (ROOT / ".containerignore").read_text().splitlines()
        for directory in ("configs", "llm-d", "orchestrator", "scripts"):
            self.assertIn(f"!{directory}/", ignored)

    def test_dynamo_gpu_validation_accepts_epp_and_real_backend_eos(self):
        graph = {
            "spec": {
                "components": [
                    {"name": "epp", "type": "epp"},
                    {"name": "decode", "type": "worker"},
                ]
            }
        }
        deployments = [
            {
                "metadata": {"name": "dynamo-gpu-" + name, "generation": 1},
                "spec": {"replicas": 1},
                "status": {"observedGeneration": 1, "readyReplicas": 1},
            }
            for name in ("epp", "decode")
        ]
        args = types.SimpleNamespace(
            namespace="dynamo-gpu",
            graph_deployment="dynamo-gpu",
            target="http://inference-gateway-istio:80",
            model="m",
        )
        probe = Mock(return_value={"requests": 1})
        with (
            patch.dict(
                os.environ,
                {
                    "REAL_BACKEND": "true",
                    "DYNAMO_EPP_LIMITS": "{}",
                    "DYNAMO_EPP_COMPONENT": "epp",
                },
            ),
            patch.object(
                validation.subprocess,
                "check_output",
                side_effect=[json.dumps(graph), json.dumps({"items": deployments})],
            ),
            patch.object(
                validation,
                "load_script",
                return_value=types.SimpleNamespace(stream_probe=probe),
            ),
        ):
            validation.validate(args)
        self.assertTrue(probe.call_args.args[0].real_backend)

    def test_dashboard_reads_backend_metadata_and_prefill_resources(self):
        dashboard = load("dashboard", "scripts/sweep/dashboard.py")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            report = directory / "consolidated-results.txt"
            report.touch()
            (directory / "run-metadata.json").write_text(
                json.dumps({"backend": "dynamo-gpu"})
            )
            self.assertEqual(dashboard.infer_platform_name(report), "DYNAMO GPU")
            scenario = directory / "1r-64c-128it-128ot"
            scenario.mkdir()
            (scenario / "pod-resource-usage.csv").write_text(
                "timestamp,component,pod,cpu_millicores,memory_mib\n2026-10-06T12:00:00Z,prefill,dynamo-gpu-prefill-a,100,2048\n"
            )
            samples, _ = dashboard.parse_resource_samples(
                report, [{"test": scenario.name}]
            )
            self.assertEqual(samples[0]["component"], "prefill")
