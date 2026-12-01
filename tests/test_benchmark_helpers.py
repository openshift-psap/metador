import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from sweep import benchmark_helpers as helpers
from test_sim_validation import write_experiments


class BenchmarkHelperTests(unittest.TestCase):
    def test_shell_has_no_inline_python_programs(self):
        source = (ROOT / "scripts/sweep/benchmark_jobs.sh").read_text()
        self.assertNotIn("<<'PY'", source)
        self.assertNotIn("python3 -c", source)
        self.assertNotIn("import json", source)

    def test_transient_errors_and_permanent_authorization_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stderr"
            for message in (
                "TLS HANDSHAKE TIMEOUT", "timed out", "connection refused",
                "connection reset", "connection lost", "service unavailable",
                "unexpected EOF", "no endpoints available",
            ):
                path.write_text(message)
                self.assertTrue(helpers.transient_api_error(path), message)
            path.write_text("Forbidden: service account cannot create jobs")
            self.assertFalse(helpers.transient_api_error(path))

    def test_results_path_boundary_and_run_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "results"
            root.mkdir()
            helpers.validate_results_path(root / "nested", root)
            with self.assertRaises(ValueError):
                helpers.validate_results_path(root / ".." / "outside", root)
            link = root / "link"
            link.symlink_to(Path(tmp), target_is_directory=True)
            with self.assertRaises(ValueError):
                helpers.validate_results_path(link / "outside", root)
        self.assertRegex(helpers.run_id(), r"^[0-9a-f]{10}$")

    def test_parse_all_profiles_and_sharded_durations(self):
        with tempfile.TemporaryDirectory() as tmp:
            for profile, tokens in (
                ("sim-streaming", (128, 128)),
                ("sim-short-output", (128, 32)),
                ("sim-long-output", (128, 2048)),
                ("sim-long-input", (8192, 1024)),
            ):
                directory = write_experiments(Path(tmp) / profile, profile, [8], [2048])
                values = helpers.parse_config(
                    directory / "8r-2048c.yaml", ROOT / "configs/benchmark-profiles"
                ).split("|")
                self.assertEqual(values, [
                    f"{profile}-8r-2048c", "8", "2048", "1024", "2", "300",
                    profile, "300", "true", str(tokens[0]), str(tokens[1]),
                ])

    def test_missing_profile_has_original_failure_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = write_experiments(Path(tmp) / "experiments", "absent", [8], [64])
            with self.assertRaisesRegex(SystemExit, "BenchmarkProfile 'absent'.*was not found"):
                helpers.parse_config(directory / "8r-64c.yaml", Path(tmp))

    def test_timing_completion_failure_and_telemetry_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timings.json"
            with patch.object(helpers.time, "time", side_effect=[100, 103.1234, 107]):
                helpers.record_timing_event(path, "benchmark", "started")
                helpers.record_timing_event(path, "benchmark", "completed")
                helpers.record_timing_event(path, "experiment", "failed")
            data = json.loads(path.read_text())
            self.assertEqual(data["benchmark"]["duration_seconds"], 3.123)
            self.assertEqual(data["benchmark"]["started_at"], "1970-01-01T00:01:40Z")
            self.assertEqual(data["experiment"]["failed_unix_seconds"], 107)
            self.assertNotIn("duration_seconds", data["experiment"])
            self.assertFalse(path.with_suffix(".json.tmp").exists())
            output = Path(tmp) / "nested" / "resource-usage.csv"
            helpers.record_telemetry_window(output, "100", "107")
            self.assertEqual(
                json.loads(output.with_name("telemetry-window.json").read_text()),
                {"start": 100, "end": 107},
            )

    def test_all_selector_operators(self):
        for operator, values, labels, expected in (
            ("In", ["a"], {"key": "a"}, True),
            ("In", ["a"], {}, False),
            ("NotIn", ["a"], {"key": "a"}, False),
            ("NotIn", ["a"], {}, True),
            ("Exists", [], {"key": "a"}, True),
            ("Exists", [], {}, False),
            ("DoesNotExist", [], {"key": "a"}, False),
            ("DoesNotExist", [], {}, True),
        ):
            with self.subTest(operator=operator, labels=labels):
                selector = {"matchExpressions": [{"key": "key", "operator": operator, "values": values}]}
                self.assertEqual(helpers.matches_selector(selector, labels), expected)
        self.assertFalse(helpers.matches_selector({"matchLabels": {"key": "a"}}, {"key": "b"}))

    def test_affinity_and_placement_keep_roles_nodes_and_terminal_pods(self):
        def pod(name, labels, node, containers, phase="Running"):
            return {
                "metadata": {"name": name, "namespace": "test", "uid": name, "labels": labels},
                "spec": {"nodeName": node, "containers": [{"name": c} for c in containers]},
                "status": {"phase": phase, "conditions": [{"type": "Ready", "status": "True"}]},
            }

        deployments = {"items": [
            {"metadata": {"name": name}, "spec": {"selector": {"matchLabels": {"app": name}}}}
            for name in ("decode", "epp")
        ]}
        pods = {"items": [
            pod("decode-live", {"app": "decode"}, "worker-b", ["main"]),
            pod("decode-old", {"app": "decode"}, "old-node", ["main"], "Succeeded"),
            pod("epp-live", {"app": "epp"}, "worker-a", ["main"]),
            pod("load", {"experiment": "scenario", "run-id": "shard"}, "load-node", ["guidellm"]),
            pod("coordinator", {"experiment.psap.redhat.com/orchestrator-run-id": "run"}, "load-node",
                ["orchestrator"]),
            pod("unrelated", {}, "other-node", ["main"]),
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            deployment_path, pods_path = directory / "deployments.json", directory / "pods.json"
            deployment_path.write_text(json.dumps(deployments))
            pods_path.write_text(json.dumps(pods))
            affinity = helpers.build_guidellm_affinity(deployment_path, pods_path, "decode", "epp", "run")
            self.assertEqual(
                affinity["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
                ["nodeSelectorTerms"][0]["matchExpressions"][0]["values"],
                ["worker-a", "worker-b"],
            )
            extra = helpers.build_guidellm_affinity(
                deployment_path, pods_path, "decode", "epp", "run",
                json.dumps(["bad-storage-node", "worker-a", "bad-storage-node"]),
            )
            self.assertEqual(
                extra["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
                ["nodeSelectorTerms"][0]["matchExpressions"][0]["values"],
                ["bad-storage-node", "worker-a", "worker-b"],
            )
            self.assertEqual(extra["podAntiAffinity"], affinity["podAntiAffinity"])
            shared = helpers.build_guidellm_affinity(
                deployment_path, pods_path, "decode", "epp", "run",
                '["manual-node"]', "true",
            )
            cli = subprocess.check_output([
                sys.executable, str(ROOT / "scripts/sweep/benchmark_helpers.py"),
                "guidellm-affinity", str(deployment_path), str(pods_path), "decode", "epp",
                "run", '["manual-node"]', "true",
            ], text=True)
            self.assertEqual(json.loads(cli), shared)
            self.assertEqual(
                shared["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
                ["nodeSelectorTerms"][0]["matchExpressions"][0]["values"],
                ["manual-node", "worker-a"],
            )
            with self.assertRaises(ValueError):
                helpers.build_guidellm_affinity(deployment_path, pods_path, "decode", "epp", "run", "[]", "yes")
            output = directory / "placement.json"
            helpers.record_pod_placement(
                deployment_path, pods_path, "decode", "epp", "scenario", "shard", "run", output
            )
            recorded = json.loads(output.read_text())
            self.assertEqual(recorded["namespace"], "test")
            self.assertEqual([(p["role"], p["pod"]) for p in recorded["pods"]], [
                ("decode", "decode-live"), ("decode", "decode-old"), ("epp", "epp-live"),
                ("guidellm", "load"), ("orchestrator", "coordinator"),
            ])
            pods_path.write_text(json.dumps({"items": pods["items"][1:]}))
            with self.assertRaisesRegex(SystemExit, "No scheduled pods found.*decode"):
                helpers.build_guidellm_affinity(deployment_path, pods_path, "decode", "epp", "run")
            with self.assertRaisesRegex(SystemExit, "No scheduled pods found.*decode"):
                helpers.build_guidellm_affinity(deployment_path, pods_path, "decode", "epp", "run", "[]", "true")

    def test_non_ready_pods_component_index_and_terminal_job_conditions(self):
        document = {"items": [
            {"metadata": {"name": "decode-ready"}, "status": {
                "conditions": [{"type": "Ready", "status": "True"}]}},
            {"metadata": {"name": "decode-pending"}},
            {"metadata": {"name": "unrelated-pending"}},
        ]}
        self.assertEqual(helpers.non_ready_pods(document, "decode"), ["decode-pending"])
        self.assertEqual(helpers.decode_component_index({"spec": {"components": [
            {"name": "epp"}, {"name": "Decode"},
        ]}}), 1)
        with self.assertRaisesRegex(SystemExit, "decode component not found"):
            helpers.decode_component_index({"spec": {"components": []}})
        self.assertEqual(helpers.job_counts({"items": [
            {"status": {"conditions": [{"type": "Complete", "status": "True"}]}},
            {"status": {"conditions": [{"type": "Failed", "status": "True"}]}},
            {"status": {"failed": 1, "conditions": [{"type": "Complete", "status": "False"}]}},
            {},
        ]}), (4, 1, 1))

    def test_active_scenario_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            path.write_text('{"request_totals": {}}')
            with patch.object(helpers.time, "time", return_value=42):
                helpers.update_active_scenario(path, "scenario", "/results/scenario")
            self.assertEqual(json.loads(path.read_text()), {
                "request_totals": {}, "active_scenario": "scenario",
                "scenario_results": "/results/scenario", "updated_at": 42,
            })
            self.assertFalse(path.with_suffix(".tmp").exists())

    def test_cli_stdin_and_exit_status_without_pythonpath(self):
        command = [sys.executable, "-I", str(ROOT / "scripts/sweep/benchmark_helpers.py")]
        result = subprocess.run(command + ["job-counts"], input='{"items": [{}, {}]}',
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "2 0 0\n")
        result = subprocess.run(command + ["not-ready-pods", "decode"], input='{"items": []}',
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stderr"
            for message, status in (("connection reset", 0), ("Forbidden", 1)):
                path.write_text(message)
                result = subprocess.run(command + ["transient-api-error", str(path)], capture_output=True)
                self.assertEqual(result.returncode, status)

    def test_kubectl_retry_uses_helper_and_never_retries_forbidden(self):
        source = (ROOT / "scripts/sweep/benchmark_jobs.sh").read_text()
        prefix = source.split("NAMESPACE=", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            stub = directory / "kubectl"
            stub.write_text(
                "#!/usr/bin/env python3\n"
                "import os,pathlib,sys\n"
                "p=pathlib.Path(os.environ['COUNTER_FILE'])\n"
                "n=int(p.read_text()) if p.exists() else 0\n"
                "p.write_text(str(n+1))\n"
                "if n == 0 or os.environ['API_ERROR'] == 'Forbidden':\n"
                " print(os.environ['API_ERROR'],file=sys.stderr);sys.exit(1)\n"
                "print('ok')\n"
            )
            stub.chmod(0o755)
            for error, expected_calls, expected_status in (("connection reset", 2, 0), ("Forbidden", 1, 1)):
                counter = directory / error.replace(" ", "-")
                env = {
                    **os.environ, "PATH": tmp + os.pathsep + os.environ["PATH"],
                    "COUNTER_FILE": str(counter), "API_ERROR": error,
                }
                script = prefix + f'\nREPO_ROOT="{ROOT}"\nAPI_RETRY_ATTEMPTS=2\nsleep() {{ :; }}\nkubectl get pods\n'
                result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected_status, result.stderr)
                self.assertEqual(int(counter.read_text()), expected_calls)


if __name__ == "__main__":
    unittest.main()
