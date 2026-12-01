import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from test_sim_validation import load

retrieval = load("retrieval", "scripts/sweep/retrieval.py")
reports_cli = load("reports_cli", "scripts/reports.py")


def job(name="smoke", phase="Complete"):
    return {
        "metadata": {"name": name, "creationTimestamp": "2026-10-07T15:00:00Z"},
        "status": {"conditions": [{"type": phase, "status": "True"}]},
        "spec": {
            "template": {
                "spec": {
                    "serviceAccountName": "orchestrator",
                    "securityContext": {"fsGroup": 1000},
                    "volumes": [
                        {
                            "name": "results",
                            "persistentVolumeClaim": {"claimName": "results"},
                        }
                    ],
                    "containers": [
                        {
                            "name": "orchestrator",
                            "image": "image@sha256:123",
                            "env": [
                                {
                                    "name": "SWEEP_RUN_DIR",
                                    "value": "/workspace/artifacts/test/runs/run",
                                },
                                {"name": "RESULTS_PVC", "value": "results"},
                            ],
                        }
                    ],
                }
            }
        },
    }


class RetrievalTests(unittest.TestCase):
    def test_reports_refresh_and_compare_interfaces_are_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            results = root / "results"
            results.mkdir()
            with (
                patch(
                    "sys.argv",
                    ["reports.py", "refresh", "--results-dir", str(results)],
                ),
                patch.object(reports_cli, "refresh") as refresh,
            ):
                self.assertEqual(reports_cli.main(), 0)
            refresh.assert_called_once_with(results)

            left = root / "left"
            right = root / "right"
            output = root / "comparison.html"
            with (
                patch(
                    "sys.argv",
                    [
                        "reports.py",
                        "compare",
                        "--left",
                        str(left),
                        "--right",
                        str(right),
                        "--left-label",
                        "Left",
                        "--right-label",
                        "Right",
                        "--output",
                        str(output),
                    ],
                ),
                patch.object(
                    reports_cli,
                    "compare_results",
                    return_value={},
                ) as compare,
            ):
                self.assertEqual(reports_cli.main(), 0)
            compare.assert_called_once_with(
                left,
                right,
                output,
                "Left",
                "Right",
                False,
            )

    def test_reports_retrieve_uses_config_parent_for_runs_and_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "experiment/run.yaml"
            kubeconfig = root / "kubeconfig"
            with (
                patch(
                    "sys.argv",
                    [
                        "reports.py",
                        "retrieve",
                        "--config",
                        str(config),
                        "--kubeconfig",
                        str(kubeconfig),
                        "--run-id",
                        "run-001",
                    ],
                ),
                patch.object(
                    reports_cli,
                    "checked_config",
                    return_value={"namespace": "test"},
                ),
                patch.object(reports_cli, "retrieve", return_value={}) as retrieve,
            ):
                self.assertEqual(reports_cli.main(), 0)
            retrieve.assert_called_once_with(
                kubeconfig,
                "test",
                "run-001",
                config.resolve().parent,
            )

    def source_archive(self, base, missing=False, with_raw=False, retry_outcome=None,
                       profile_config=None, variant="default"):
        source = base / "source"
        run = source / "metadata/runs/run"
        run.mkdir(parents=True)
        (run / "orchestrator-config.json").write_text(
            json.dumps(
                dict(
                    namespace="test",
                    variants=["default"],
                    profiles=profile_config if profile_config is not None else ["sim-short-output"],
                )
            )
        )
        (run / "results-layout.json").write_text(
            json.dumps(dict(format="dynamo-v1", timestamp="20261007-150000"))
        )
        if not missing:
            result = (
                source / f"results/{variant}-short-output/20261007-150000/1r-4c-128it-32ot"
            )
            result.mkdir(parents=True)
            (result / "raw.json").write_text('{"successful":16}')
            if retry_outcome:
                history = result.parent / ".attempts" / result.name
                first = history / "attempt-1"
                first.mkdir(parents=True)
                (first / "outcome.txt").write_text("failed")
                (first / "failure.log").write_text("original attempt failure")
                (history / "attempts.json").write_text(json.dumps([
                    {"attempt": 1, "outcome": "failed", "benchmark_timeout_seconds": 60},
                    {"attempt": 2, "outcome": retry_outcome, "benchmark_timeout_seconds": 120},
                ]))
                (result / "outcome.txt").write_text(retry_outcome)
                (result.parent / "benchmark-dashboard.html").write_text("<html>final attempt report</html>")
                (run / "run-timings.json").write_text('{"duration_seconds":200}')
            if with_raw:
                (result / "raw").mkdir()
                (result / "raw/shard.json").write_text('{"benchmarks":[{"metrics":{},"requests":[1,2]}]}')
        unrelated = source / "results/default-short-output/20261006-150000"
        unrelated.mkdir(parents=True)
        (unrelated / "old.json").write_text("{}")
        archive = base / "download.tar"
        code = retrieval.ARCHIVE_SOURCE.replace(
            "Path('/source')", "Path(" + repr(str(source)) + ")"
        )
        with archive.open("wb") as output:
            subprocess.run(
                ["python3", "-c", code, "test", "run"], stdout=output, check=True
            )
        return archive

    def test_retrieval_uses_profile_variant_overrides_not_the_global_cross_product(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            archive = self.source_archive(base, profile_config={
                "sim-short-output": {"benchmark_duration_seconds": 60, "variants": ["no-limits"]},
            }, variant="no-limits")
            manifest = retrieval.verify_archive(archive, base / "staging", "test", "run")
            self.assertEqual(manifest["missing_results"], [])
            results = [f["path"] for f in manifest["files"] if f["path"].startswith("results/")]
            self.assertTrue(results)
            self.assertTrue(all(p.startswith("results/no-limits-short-output/") for p in results))

    def test_retry_reports_and_failed_attempts_round_trip_without_symlinks(self):
        for outcome in ("complete", "failed"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                manifest = retrieval.verify_archive(self.source_archive(base, retry_outcome=outcome), base / "staging", "test", "run")
                destination = base / "retrieved"
                destination.mkdir()
                retrieval.install_verified(base / "staging", destination, manifest)
                results = destination / "results/default-short-output/20261007-150000"
                self.assertEqual((results / "1r-4c-128it-32ot/outcome.txt").read_text(), outcome)
                self.assertEqual((results / ".attempts/1r-4c-128it-32ot/attempt-1/failure.log").read_text(), "original attempt failure")
                self.assertTrue((results / "benchmark-dashboard.html").is_file())
                self.assertTrue((destination / "runs/run/run-timings.json").is_file())

    def test_retained_raw_results_round_trip_with_verified_derived_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            staging = base / "staging"
            manifest = retrieval.verify_archive(self.source_archive(base, with_raw=True), staging, "test", "run")
            raw = "results/default-short-output/20261007-150000/1r-4c-128it-32ot/raw/shard.json"
            record = next(entry for entry in manifest["files"] if entry["path"] == raw)
            original = (staging / raw).read_bytes()
            self.assertEqual(record["sha256"], hashlib.sha256(original).hexdigest())
            destination = base / "retrieved"
            destination.mkdir()
            retrieval.install_verified(staging, destination, manifest)
            self.assertEqual((destination / raw).read_bytes(), original)
            self.assertEqual(json.loads((destination / raw).read_text())["benchmarks"][0]["requests"], [1, 2])

    def test_exact_run_checksum_structure_and_idempotence(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            archive = self.source_archive(base)
            staging = base / "staging"
            manifest = retrieval.verify_archive(archive, staging, "test", "run")
            self.assertEqual(len(manifest["files"]), 3)
            self.assertFalse(any("20261006" in f["path"] for f in manifest["files"]))
            destination = base / "output"
            destination.mkdir()
            retrieval.install_verified(staging, destination, manifest)
            retrieval.install_verified(staging, destination, manifest)
            raw = (
                destination
                / "results/default-short-output/20261007-150000/1r-4c-128it-32ot/raw.json"
            )
            self.assertEqual(json.loads(raw.read_text())["successful"], 16)
            self.assertTrue(
                (destination / "runs/run/results-layout.json").exists()
            )

    def test_partial_failed_run_preserves_metadata_and_missing_result_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            manifest = retrieval.verify_archive(
                self.source_archive(base, True), base / "staging", "test", "run"
            )
            self.assertEqual(
                manifest["missing_results"],
                ["results/default-short-output/20261007-150000"],
            )
            self.assertEqual(len(manifest["files"]), 2)

    def test_conflicting_local_files_do_not_partially_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            manifest = retrieval.verify_archive(
                self.source_archive(base), base / "staging", "test", "run"
            )
            destination = base / "output"
            target = destination / manifest["files"][-1]["path"]
            target.parent.mkdir(parents=True)
            target.write_text("local data")
            with self.assertRaisesRegex(ValueError, "Local file differs"):
                retrieval.install_verified(base / "staging", destination, manifest)
            self.assertEqual(target.read_text(), "local data")
            self.assertFalse((destination / manifest["files"][0]["path"]).exists())

    def test_invalid_members_and_checksums_are_rejected(self):
        for name, kind, hash_value in [
            ("../escape", "file", None),
            ("runs/run/link", "symlink", None),
            ("runs/run/data", "file", "bad"),
        ]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                content = b"data"
                manifest = dict(
                    format="sweep-retrieval-v1",
                    namespace="test",
                    run_id="run",
                    timestamp="20261007-150000",
                    files=[
                        dict(
                            path=name,
                            size=4,
                            sha256=hash_value or hashlib.sha256(content).hexdigest(),
                        )
                    ],
                )
                archive = base / "bad.tar"
                with tarfile.open(archive, "w") as stream:
                    data = json.dumps(manifest).encode()
                    info = tarfile.TarInfo("retrieval-manifest.json")
                    info.size = len(data)
                    stream.addfile(info, io.BytesIO(data))
                    info = tarfile.TarInfo(name)
                    if kind == "symlink":
                        info.type = tarfile.SYMTYPE
                        info.linkname = "/outside"
                    else:
                        info.size = len(content)
                    stream.addfile(info, io.BytesIO(content))
                with self.assertRaises(ValueError):
                    retrieval.verify_archive(archive, base / "staging", "test", "run")

    def test_resume_selection_and_active_run_rejection(self):
        first = job("initial", "Failed")
        resumed = job("resume")
        resumed["metadata"]["creationTimestamp"] = "2026-10-07T16:00:00Z"
        selected, _, _ = retrieval.source_job([first, resumed], "test", "run")
        self.assertEqual(selected["metadata"]["name"], "resume")
        resumed["status"] = {}
        with self.assertRaisesRegex(ValueError, "active/suspended"):
            retrieval.source_job([first, resumed], "test", "run")

    def test_reader_mounts_readonly_without_api_token_on_original_node(self):
        selected, container, env = retrieval.source_job([job()], "test", "run")
        spec = retrieval.reader_manifest(
            "test", "reader", "run", selected, container, env, "cpu-node"
        )["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertTrue(spec["volumes"][0]["persistentVolumeClaim"]["readOnly"])
        self.assertTrue(spec["containers"][0]["volumeMounts"][0]["readOnly"])
        self.assertEqual(spec["containers"][0]["command"][-1], retrieval.REMOTE_ARCHIVE)
        self.assertIn("readinessProbe", spec["containers"][0])
        self.assertEqual(spec["volumes"][1], {"name": "transfer", "emptyDir": {}})
        self.assertEqual(spec["nodeSelector"], {"kubernetes.io/hostname": "cpu-node"})

    def test_reader_cleanup_on_transfer_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            config = base / "kubeconfig"
            config.write_text("fixture")
            calls = []

            def execute(argv, **kwargs):
                calls.append(argv)
                if "exec" in argv:
                    raise subprocess.CalledProcessError(1, argv)
                data = {}
                if "jobs" in argv:
                    data = {"items": [job()]}
                elif "pvc" in argv:
                    data = {"status": {"phase": "Bound"}}
                elif "pods" in argv:
                    data = {"items": [{"spec": {"nodeName": "cpu-node"}}]}
                elif "pod" in argv and "get" in argv:
                    data = {
                        "status": {
                            "phase": "Running",
                            "conditions": [{"type": "Ready", "status": "True"}],
                        }
                    }
                return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

            with (
                patch.object(retrieval.shutil, "which", return_value="/usr/bin/oc"),
                patch.object(retrieval.subprocess, "run", side_effect=execute),
                patch.object(retrieval.time, "sleep"),
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    retrieval.retrieve(config, "test", "run", base / "output")
            self.assertTrue(any("delete" in call and "pod" in call for call in calls))
            self.assertTrue(
                any("get" in call and "pod" in call for call in calls)
            )
            self.assertFalse(list((base / "output").glob(".sweep-retrieval-*")))

    def test_archive_stream_retries_only_interrupted_chunk(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            kubeconfig = base / "kubeconfig"
            kubeconfig.write_text("fixture")
            archive = base / "results.tar"
            responses = [
                (b"xx", 1, b"unexpected EOF"),
                (b"abcd", 0, b""),
                (b"ef", 0, b""),
            ]

            def execute(_command, **kwargs):
                content, returncode, stderr = responses.pop(0)
                kwargs["stdout"].write(content)
                return subprocess.CompletedProcess(_command, returncode, stderr=stderr)

            with (
                patch.object(retrieval.subprocess, "run", side_effect=execute) as run,
                patch.object(retrieval, "TRANSFER_CHUNK_BYTES", 4),
                patch.object(retrieval.time, "sleep") as sleep,
            ):
                retrieval.stream_archive(
                    "/usr/bin/oc",
                    kubeconfig,
                    "test",
                    "reader",
                    archive,
                    6,
                )

            self.assertEqual(run.call_count, 3)
            self.assertEqual(archive.read_bytes(), b"abcdef")
            sleep.assert_called_once_with(1)
