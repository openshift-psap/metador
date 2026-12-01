import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from sweep import result_artifacts as artifacts
from sweep import benchmark_helpers as helpers
from sweep import engine, reports
from sweep.config import checked_config
from test_sim_validation import load, write_experiments
from test_sweep_engine import FakeContext, FakeHooks, config
from test_unified_sweep import configurations

prepare = load("prepare_rwx", "scripts/sweep-orchestrator.py")


def job(name, terminal="Complete"):
    return {
        "kind": "Job", "metadata": {"name": name},
        "status": {"conditions": [{"type": terminal, "status": "True"}]},
    }


def write_raw(scenario, name, metrics=None):
    path = scenario / "raw" / f"{name}.json"
    path.parent.mkdir(exist_ok=True)
    document = {"benchmarks": [{
        "metrics": {"request_totals": {"successful": 16}} if metrics is None else metrics,
        "requests": [{"prompt": "retained request data"}],
    }]}
    path.write_text(json.dumps(document, indent=2) + "\n")
    return path


class ResultArtifactTests(unittest.TestCase):
    def test_parse_once_preserves_raw_and_publishes_metrics_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            raw = write_raw(directory, "shard")
            original = raw.read_bytes()
            destination = directory / "shard.json"
            with patch.object(artifacts.json, "load", wraps=json.load) as parse:
                artifacts.extract_metrics(raw, destination)
                self.assertEqual(parse.call_count, 1)
            self.assertEqual(raw.read_bytes(), original)
            self.assertEqual(json.loads(destination.read_text()), {"request_totals": {"successful": 16}})
            self.assertFalse(destination.with_suffix(".json.tmp").exists())

    def test_invalid_json_schema_never_replaces_existing_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            raw, destination = directory / "raw.json", directory / "metrics.json"
            for document in ([], {}, {"benchmarks": []}, {"benchmarks": [None]},
                             {"benchmarks": [{}]}, {"benchmarks": [{"metrics": []}]},
                             {"benchmarks": [{"metrics": {}}]}):
                raw.write_text(json.dumps(document))
                original = raw.read_bytes()
                destination.write_text("previous metrics")
                with self.assertRaises(ValueError):
                    artifacts.extract_metrics(raw, destination)
                self.assertEqual(raw.read_bytes(), original)
                self.assertEqual(destination.read_text(), "previous metrics")

    def test_partial_json_is_preserved_and_not_polled(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            raw = directory / "raw.json"
            raw.write_text('{"benchmarks": [')
            with self.assertRaises(json.JSONDecodeError):
                artifacts.extract_metrics(raw, directory / "metrics.json")
            self.assertEqual(raw.read_text(), '{"benchmarks": [')
            self.assertFalse((directory / "metrics.json").exists())

    def test_failed_atomic_write_preserves_raw_and_previous_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            raw = write_raw(directory, "shard")
            original = raw.read_bytes()
            destination = directory / "metrics.json"
            destination.write_text("previous metrics")
            with patch.object(artifacts.json, "dump", side_effect=OSError("storage unavailable")):
                with self.assertRaises(OSError):
                    artifacts.extract_metrics(raw, destination)
            self.assertEqual(raw.read_bytes(), original)
            self.assertEqual(destination.read_text(), "previous metrics")
            self.assertFalse(destination.with_suffix(".json.tmp").exists())

    def test_collect_multiple_terminal_shards_keeps_job_and_request_outcomes_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_raw(directory, "success")
            write_raw(directory, "failed-job", {"request_totals": {"failed": 3}})
            document = {"items": [job("success"), job("failed-job", "Failed"), {"kind": "Pod"}]}
            original = json.dumps(document)
            report = artifacts.collect(directory, document)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(len(report["jobs"]), 2)
            self.assertEqual(json.dumps(document), original)
            self.assertEqual((directory / "artifact-outcome.txt").read_text(), "complete\n")
            self.assertEqual(json.loads((directory / "failed-job.json").read_text())["request_totals"], {"failed": 3})
            for entry in report["jobs"]:
                self.assertGreater(entry["raw_bytes"], entry["metrics_bytes"])
                self.assertGreaterEqual(entry["duration_seconds"], 0)

    def test_missing_empty_or_invalid_results_fail_artifacts_not_job_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "raw").mkdir()
            (directory / "raw/empty.json").write_text("")
            (directory / "raw/invalid.json").write_text('{"unfinished":')
            document = {"items": [job(name) for name in ("missing", "empty", "invalid")]}
            report = artifacts.collect(directory, document)
            self.assertEqual(report["status"], "failed")
            self.assertEqual([r["status"] for r in report["jobs"]], ["failed"] * 3)
            self.assertTrue(all(j["status"]["conditions"][0]["type"] == "Complete" for j in document["items"]))
            self.assertEqual((directory / "raw/invalid.json").read_text(), '{"unfinished":')
            self.assertEqual((directory / "artifact-outcome.txt").read_text(), "failed\n")

    def test_active_job_is_never_read_even_if_json_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_raw(directory, "running")
            with patch.object(artifacts, "extract_metrics") as extract:
                report = artifacts.collect(directory, {"items": [job("running", "Suspended")]})
            extract.assert_not_called()
            self.assertEqual(report["status"], "failed")
            self.assertIn("terminal", report["jobs"][0]["error"])

    def test_no_expected_jobs_is_not_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(artifacts.collect(Path(tmp), {"items": []})["status"], "failed")

    def test_pod_lifetime_includes_startup_and_teardown_not_only_benchmark_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_raw(directory, "shard")
            pod = {
                "kind": "Pod", "metadata": {
                    "name": "load", "labels": {"batch.kubernetes.io/job-name": "shard"},
                    "creationTimestamp": "2026-10-15T12:00:00Z",
                },
                "status": {"containerStatuses": [{
                    "name": "guidellm", "state": {"terminated": {"finishedAt": "2026-10-15T12:15:16Z"}},
                }]},
            }
            report = artifacts.collect(directory, {"items": [job("shard"), pod]})
            timing = report["jobs"][0]["pod_lifetimes"][0]
            self.assertEqual(timing["duration_seconds"], 916)
            self.assertEqual(timing["created_at"], "2026-10-15T12:00:00Z")
            self.assertEqual(timing["finished_at"], "2026-10-15T12:15:16Z")
            pod["status"] = {}
            self.assertIsNone(artifacts.pod_lifetimes([pod], "shard")[0]["duration_seconds"])
            self.assertEqual(artifacts.pod_lifetimes([pod], "another-shard"), [])

    def test_cli_collects_from_shared_path_and_returns_artifact_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            document = directory / "jobs-and-pods.json"
            document.write_text(json.dumps({"items": [job("shard")]}))
            raw = write_raw(directory, "shard")
            command = [sys.executable, "-I", str(ROOT / "scripts/sweep/result_artifacts.py"),
                       str(directory), str(document)]
            success = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(success.stdout)["status"], "complete")
            raw.write_text("broken")
            failure = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(failure.returncode, 1)
            self.assertEqual(json.loads(failure.stdout)["status"], "failed")

    def test_reporting_marks_invalid_artifacts_without_changing_job_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            scenario = directory / "1r-4c-128it-32ot"
            scenario.mkdir()
            (scenario / "outcome.txt").write_text("complete")
            jobs = {"items": [job("missing")]}
            (scenario / "jobs-and-pods.json").write_text(json.dumps(jobs))
            artifacts.collect(scenario, jobs)
            reports.refresh(directory)
            status = json.loads((scenario / "artifact-status.json").read_text())
            self.assertEqual(status["artifact_outcome"], "failed")
            self.assertEqual(status["missing_raw_json"], ["raw/missing.json"])
            self.assertEqual(status["missing_metrics_json"], ["missing.json"])
            self.assertEqual((scenario / "outcome.txt").read_text(), "complete")

    def test_comparison_rejects_invalid_artifacts_even_with_metrics_and_clean_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            scenario = directory / "1r-4c-128it-32ot"
            scenario.mkdir()
            (scenario / "outcome.txt").write_text("complete")
            (scenario / "artifact-status.json").write_text(json.dumps({"artifact_outcome": "failed"}))
            record = {
                "test": scenario.name,
                "run_summary": {name: "0" for name in (
                    "Input errors", "Output errors", "Input incomplete", "Output incomplete",
                )},
            }
            with patch("sweep.comparison.build_records", return_value=[record]):
                compared = reports.comparison_records(directory / "consolidated-results.txt", "platform")
            self.assertEqual(compared[0]["quality_reasons"], ["invalid-artifacts"])


class SharedResultsStorageTests(unittest.TestCase):
    def test_only_rwx_claims_are_accepted(self):
        artifacts.require_rwx({"spec": {"accessModes": ["ReadWriteMany"]}}, "namespace/results")
        for modes in ([], ["ReadWriteOnce"], ["ReadWriteOncePod"], ["ReadOnlyMany"]):
            with self.subTest(modes=modes), self.assertRaisesRegex(ValueError, "must support ReadWriteMany"):
                artifacts.require_rwx({"spec": {"accessModes": modes}}, "namespace/results")

    def test_raw_mount_subpath_stays_inside_selected_results_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(helpers.results_subpath(root / "config/time/scenario/raw", root, "results"),
                             "results/config/time/scenario/raw")
            self.assertEqual(helpers.results_subpath(root / "raw", root, "nested/results"), "nested/results/raw")
            for directory, prefix in ((root / "../outside", "results"), (root / "raw", "../outside"),
                                      (root / "raw", "/absolute")):
                with self.assertRaises(ValueError):
                    helpers.results_subpath(directory, root, prefix)

    def test_storage_discovery_rejects_rwo_and_conflicting_classes_without_mutation(self):
        with patch.object(prepare, "kubectl_json", return_value={
            "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "block"},
        }), patch.object(prepare.subprocess, "run") as mutate:
            with self.assertRaisesRegex(ValueError, "Keep the existing claim/data"):
                prepare.discover_storage_class("test", "release-orchestrator", requested="rwx")
            mutate.assert_not_called()
        with patch.object(prepare, "kubectl_json", return_value={
            "spec": {"accessModes": ["ReadWriteMany"], "storageClassName": "existing-rwx"},
        }):
            with self.assertRaisesRegex(ValueError, "not 'other-rwx'"):
                prepare.discover_storage_class("test", "release-orchestrator", requested="other-rwx")

    def test_explicit_storage_class_is_looked_up_before_rendering(self):
        with patch.object(prepare, "kubectl_json", side_effect=[None, {}]) as kube:
            self.assertEqual(prepare.discover_storage_class("test", "release", requested="rwx"),
                             ("rwx", "configuration (must support RWX)"))
        self.assertEqual(kube.call_args.args, ("get", "storageclass", "rwx"))

    def test_storage_configuration_and_rwx_rendering_are_shared_by_all_backends(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for config in configurations():
                config["results_storage_class"] = "shared-rwx"
                config["results_pvc"] = "fresh-rwx-results"
                path.write_text(yaml.safe_dump(config))
                normalized = checked_config(path)
                self.assertEqual(normalized["results_storage_class"], "shared-rwx")
                objects = prepare.render(normalized, "image@sha256:test", "run-001", 1000, run_as_user=1000)
                pvc = next(o for o in objects if o["kind"] == "PersistentVolumeClaim")
                self.assertEqual(pvc["spec"]["accessModes"], ["ReadWriteMany"])
                self.assertEqual(pvc["spec"]["storageClassName"], "shared-rwx")
                self.assertEqual(pvc["metadata"]["name"], "fresh-rwx-results")
                pod = next(o for o in objects if o["kind"] == "Job")["spec"]["template"]["spec"]
                self.assertEqual(pod["volumes"][0]["persistentVolumeClaim"]["claimName"], "fresh-rwx-results")
                self.assertIn({"name": "RESULTS_PVC", "value": "fresh-rwx-results"}, pod["containers"][0]["env"])
                for value in ("", "../escape", 42, "bad..name"):
                    config["results_storage_class"] = value
                    path.write_text(yaml.safe_dump(config))
                    with self.assertRaisesRegex(ValueError, "results_storage_class"):
                        checked_config(path)

    def test_storage_discovery_and_run_inspection_use_explicit_claim(self):
        with patch.object(prepare, "kubectl_json", return_value=None) as kube:
            self.assertFalse(prepare.run_directory_exists(
                {"namespace": "test", "release": "release", "results_pvc": "fresh-rwx"},
                "run", "image", 1000, 1000,
            ))
            self.assertEqual(kube.call_args.args[-1], "fresh-rwx")
        pvc = {"spec": {"storageClassName": "rwx", "accessModes": ["ReadWriteMany"]}}
        with patch.object(prepare, "kubectl_json", return_value=pvc) as kube:
            self.assertEqual(prepare.discover_storage_class("test", "release", claim_name="fresh-rwx"),
                             ("rwx", "existing PVC"))
            self.assertEqual(kube.call_args.args[-1], "fresh-rwx")

    def test_sharded_jobs_share_raw_directory_but_never_output_filenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = write_experiments(Path(tmp), "sim-short-output", [8], [2048])
            output = subprocess.check_output([
                "bash", str(ROOT / "scripts/sweep/benchmark_jobs.sh"), "--experiments-dir", str(directory),
                "--name", "default", "--dry-run",
            ], env={**os.environ, "SIM_RESULTS_TIMESTAMP": "20260101-000000"}, text=True)
            jobs = [yaml.safe_load("apiVersion: batch/v1\n" + chunk.split("\n---", 1)[0])
                    for chunk in output.split("apiVersion: batch/v1\n")[1:]]
            self.assertEqual(len(jobs), 2)
            paths = []
            for job in jobs:
                pod = job["spec"]["template"]["spec"]
                self.assertEqual(len(pod["containers"]), 1)
                self.assertIn("persistentVolumeClaim", pod["volumes"][0])
                env = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
                paths.append(json.loads(env["GUIDELLM__SPEC__OUTPUTS"])[0]["path"])
            self.assertNotEqual(*paths)
            self.assertEqual(jobs[0]["spec"]["template"]["spec"]["containers"][0]["volumeMounts"],
                             jobs[1]["spec"]["template"]["spec"]["containers"][0]["volumeMounts"])

    def test_runtime_preflight_requires_rwx_before_benchmark_mutations(self):
        with tempfile.TemporaryDirectory() as tmp:
            volume = Path(tmp) / "results/test"
            volume.mkdir(parents=True)
            context = engine.Context(config(), Path(tmp))
            for mode in ("ReadWriteOnce", "ReadWriteMany"):
                def kube(*args, **kwargs):
                    return json.dumps({"spec": {"accessModes": [mode]}}) if args[0] == "get" else "yes"

                with patch.object(engine, "ROOT", Path(tmp)), patch.object(context, "kube", side_effect=kube):
                    with patch.dict(os.environ, {"RESULTS_PVC": "results"}):
                        if mode == "ReadWriteOnce":
                            with self.assertRaisesRegex(ValueError, "ReadWriteMany"):
                                context.preflight()
                        else:
                            context.preflight()
            self.assertFalse((volume / ".orchestrator-preflight").exists())

    def test_completed_job_with_failed_artifacts_cannot_complete_the_run(self):
        class MissingArtifacts(FakeContext):
            def execute_jobs(self, stage, results, arguments):
                super().execute_jobs(stage, results, arguments)
                (results / "1r-4c-128it-32ot/artifact-outcome.txt").write_text("failed")

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "run"
            directory.mkdir()
            context = MissingArtifacts(config(), directory)
            with patch.object(engine, "ROOT", Path(tmp)), patch.dict(os.environ, {}, clear=True):
                with patch.object(engine, "load_script", return_value=types.SimpleNamespace(refresh=lambda path: None)):
                    with self.assertRaisesRegex(RuntimeError, "artifact"):
                        engine.execute(context, FakeHooks())
            rows = json.loads((directory / "scenario-outcomes.json").read_text())
            self.assertEqual(rows[0]["job_outcome"], "complete")
            self.assertEqual(rows[0]["artifact_outcome"], "failed")
            self.assertEqual(context.status["phase"], "failed")
