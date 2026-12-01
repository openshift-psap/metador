import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from test_sim_validation import ROOT, write_experiments
from test_unified_sweep import configurations
from sweep.config import checked_config
from sweep.engine import Context


EXCLUDED = ["g1238bc", "g12463e", "g124daa", "g134dfa", "gc37d06", "gf2a19e"]


class GuideLLMPlacementTests(unittest.TestCase):
    def test_worker_colocation_requires_explicit_simulator_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for config in configurations():
                path.write_text(yaml.safe_dump(config))
                self.assertFalse(checked_config(path)["guidellm_allow_worker_colocation"])
                for value in (True, "true", 1, None):
                    config["guidellm_allow_worker_colocation"] = value
                    path.write_text(yaml.safe_dump(config))
                    if value is True and config["backend"] in ("llm-d-sim", "dynamo-sim"):
                        self.assertTrue(checked_config(path)["guidellm_allow_worker_colocation"])
                    else:
                        with self.assertRaisesRegex(ValueError, "guidellm_allow_worker_colocation"):
                            checked_config(path)

    def test_executor_scopes_and_resets_colocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for backend, enabled, expected in (("llm-d-sim", True, "true"),
                                              ("llm-d-sim", False, "false"),
                                              ("dynamo-sim", True, "true"),
                                              ("dynamo-sim", False, "false"),
                                              ("llm-d-gpu", True, "false"),
                                              ("dynamo-gpu", True, "false")):
                ctx = Context({"backend": backend, "namespace": "test", "release": "sim",
                               "guidellm_allow_worker_colocation": enabled}, directory)
                with patch.dict(os.environ, {"GUIDELLM_ALLOW_WORKER_COLOCATION": "stale"}):
                    with patch.object(ctx, "command"):
                        ctx.execute_jobs(directory / "experiments", directory / "results/run", [])
                    self.assertEqual(os.environ["GUIDELLM_ALLOW_WORKER_COLOCATION"], expected)

    def test_exclusion_configuration_shared_by_all_backends(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for config in configurations():
                with self.subTest(backend=config["backend"]):
                    path.write_text(yaml.safe_dump(config))
                    self.assertEqual(checked_config(path)["guidellm_exclude_nodes"], [])
                    config["guidellm_exclude_nodes"] = EXCLUDED
                    path.write_text(yaml.safe_dump(config))
                    self.assertEqual(checked_config(path)["guidellm_exclude_nodes"], EXCLUDED)
                    for invalid in (None, "g124daa", [123], [""], ["bad node"], ["../node"]):
                        config["guidellm_exclude_nodes"] = invalid
                        path.write_text(yaml.safe_dump(config))
                        with self.assertRaisesRegex(ValueError, "guidellm_exclude_nodes"):
                            checked_config(path)

    def test_every_generated_shard_has_required_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            experiments = write_experiments(Path(tmp), "sim-streaming", [8], [8192])
            output = subprocess.check_output([
                "bash", str(ROOT / "scripts/sweep/benchmark_jobs.sh"), "--dry-run",
                "--experiments-dir", str(experiments), "--name", "default",
            ], text=True, env={**os.environ, "GUIDELLM_EXCLUDE_NODES": json.dumps(EXCLUDED)})
            documents = output.split("apiVersion: batch/v1\n")[1:]
            self.assertEqual(len(documents), 8)
            for document in documents:
                job = yaml.safe_load("apiVersion: batch/v1\n" + document.split("\n---")[0])
                pod = job["spec"]["template"]["spec"]
                affinity = pod["affinity"]
                terms = affinity["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
                self.assertEqual(terms, [{"matchExpressions": [{
                    "key": "kubernetes.io/hostname", "operator": "NotIn", "values": EXCLUDED,
                }]}])
                self.assertEqual(affinity["podAntiAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"][0]["weight"], 100)
                self.assertNotIn("nodeSelector", pod)
                self.assertEqual([c["name"] for c in pod["containers"]], ["guidellm"])

    def test_executor_exports_configured_nodes_and_clears_stale_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for excluded in (EXCLUDED, []):
                ctx = Context({"backend": "dynamo-sim", "namespace": "test", "release": "sim",
                               "guidellm_exclude_nodes": excluded}, directory)
                with patch.dict(os.environ, {"GUIDELLM_EXCLUDE_NODES": '["stale-node"]'}):
                    with patch.object(ctx, "command") as command:
                        ctx.execute_jobs(directory / "experiments", directory / "results/run", [])
                    self.assertEqual(json.loads(os.environ["GUIDELLM_EXCLUDE_NODES"]), excluded)
                    command.assert_called_once()
