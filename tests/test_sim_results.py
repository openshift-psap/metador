import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from sweep.result_paths import configuration_name, initialize_layout, result_path

from sweep import reports as refresh
from test_sim_validation import write_experiments


class RuntimeResultsTests(unittest.TestCase):
    def test_canonical_paths_and_stable_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "checkpoint"
            directory.mkdir()
            first = initialize_layout(directory)
            self.assertEqual(first, initialize_layout(directory, resume=True))
            for variant in ("default", "no-limits"):
                for profile in (
                    "sim-streaming",
                    "sim-short-output",
                    "sim-long-output",
                    "sim-long-input",
                ):
                    path = result_path(ROOT, "llm-d-sim", directory, variant, profile)
                    self.assertEqual(
                        path,
                        ROOT
                        / "results/llm-d-sim"
                        / configuration_name(variant, profile)
                        / first["timestamp"],
                    )
            with self.assertRaises(ValueError):
                configuration_name("default", "unknown")

    def test_report_refresh_with_real_shard_logs_and_missing_artifacts(self):
        source = ROOT / "results/llm-d-sim/default/20261002-135124/8r-64c-128it-128ot"
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "default/20260101-000000"
            directory.mkdir(parents=True)
            scenario = directory / source.name
            shutil.copytree(source, scenario)
            refresh.refresh(directory)
            status = json.loads((directory / "report-status.json").read_text())
            self.assertEqual(status["status"], "generated")
            self.assertEqual(status["records"], 1)
            self.assertIn("<html", (directory / "benchmark-dashboard.html").read_text())
            artifact = json.loads((scenario / "artifact-status.json").read_text())
            self.assertEqual(artifact["missing_job_logs"], [])
            self.assertEqual(artifact["request_status"], "no-errors-in-summary")
            self.assertTrue(artifact["missing_raw_json"])
            for name in artifact["missing_raw_json"]:
                (scenario / name).write_text("{}")
            refresh.refresh(directory)
            self.assertEqual(
                json.loads((scenario / "artifact-status.json").read_text())[
                    "missing_raw_json"
                ],
                [],
            )
            # A successful Kubernetes Job can contain failed requests.
            con = refresh.con
            log = next(scenario.glob("*.log"))
            lines = log.read_text().splitlines()
            row = con.extract_table_row(log.read_text(), "Run Summary Info", 12)
            for index, line in enumerate(lines):
                if (
                    line.strip().startswith("|")
                    and con.parse_pipe_row(line.strip()) == row
                ):
                    row[8] = "1"
                    lines[index] = "| " + " | ".join(row) + " |"
                    break
            log.write_text("\n".join(lines))
            refresh.refresh(directory)
            self.assertEqual((scenario / "outcome.txt").read_text().strip(), "complete")
            self.assertEqual(
                json.loads((scenario / "artifact-status.json").read_text())[
                    "request_status"
                ],
                "errors",
            )

    def test_failure_without_logs_is_recorded_without_breaking_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            scenario = directory / "8r-64c-128it-128ot"
            scenario.mkdir()
            (scenario / "outcome.txt").write_text("failed")
            refresh.refresh(directory)
            self.assertEqual(
                json.loads((directory / "report-status.json").read_text())["status"],
                "no-comparable-results",
            )
            self.assertIn(
                "failed,no-summary", (directory / "scenario-outcomes.csv").read_text()
            )

    def test_guidellm_job_writes_to_shared_pvc_without_exporter(self):
        import os
        import yaml

        env = {
            **os.environ,
            "RESULTS_PVC": "test-results",
            "RESULTS_PVC_ROOT": str(ROOT / "results/dynamo-sim"),
            "RESULTS_PVC_SUBPATH": "results",
            "RESULTS_FS_GROUP": "1000",
            "SWEEP_RUN_AS_USER": "1000",
            "SIM_RESULTS_TIMESTAMP": "20260101-000000",
        }
        with tempfile.TemporaryDirectory() as tmp:
            experiments_dir = write_experiments(
                Path(tmp) / "experiments", "sim-streaming", [8], [64]
            )
            command = [
                "bash",
                str(ROOT / "scripts/sweep/benchmark_jobs.sh"),
                "--dry-run",
                "--experiments-dir",
                str(experiments_dir),
                "--name",
                "default",
                "--namespace",
                "dynamo-sim",
                "--replicas",
                "8",
                "--concurrencies",
                "64",
            ]
            output = subprocess.run(
                command, env=env, capture_output=True, text=True, check=True
            ).stdout
        document = (
            "apiVersion:" + output.split("apiVersion:", 1)[1].split("\n---", 1)[0]
        )
        job = yaml.safe_load(document)
        pod = job["spec"]["template"]["spec"]
        self.assertEqual(pod["volumes"], [{"name": "results", "persistentVolumeClaim": {
            "claimName": "test-results",
        }}])
        self.assertEqual(
            [container["name"] for container in pod["containers"]],
            ["guidellm"],
        )
        self.assertEqual(pod["containers"][0]["volumeMounts"], [{
            "name": "results", "mountPath": "/results",
            "subPath": "results/default/20260101-000000/8r-64c-128it-128ot/raw",
        }])
        environment = {item["name"]: item.get("value") for item in pod["containers"][0]["env"]}
        self.assertEqual(environment["GUIDELLM__LOGGING__CONSOLE_LOG_LEVEL"], "DEBUG")
        self.assertNotIn("GUIDELLM__LOGGING__LOG_FILE_LEVEL", environment)
        self.assertNotIn("GUIDELLM__LOGGING__LOG_FILE", environment)
        self.assertNotIn("command", pod["containers"][0])
        self.assertEqual(pod["securityContext"]["fsGroup"], 1000)
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod["securityContext"]["runAsUser"], 1000)
