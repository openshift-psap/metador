import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

import yaml

from test_sim_validation import ROOT, write_experiments
from test_sweep_engine import FakeContext, FakeHooks, config, fake_refresh
from sweep import engine
from sweep.config import checked_config
from sweep.consolidate import find_logs
from sweep.experiment_retry import ExperimentFailed, run_experiment
from sweep import reports


SCENARIO = "1r-4c-128it-32ot"


class RetryContext(FakeContext):
    def __init__(self, *args, failures=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.failures = list(failures)
        self.deadlines = []

    def execute_jobs(self, stage, results, arguments):
        self.deadlines.append(int(arguments[-1]))
        super().execute_jobs(stage, results, arguments)
        scenario = results / SCENARIO
        (scenario / "raw").mkdir()
        (scenario / "raw/result.json").write_text(str(len(self.deadlines)))
        (scenario / "shard.log").write_text("attempt " + str(len(self.deadlines)))
        failure = self.failures.pop(0) if self.failures else None
        if failure == "exception":
            raise RuntimeError("bringup or executor failed")
        if failure:
            (scenario / failure).write_text("failed" if failure != "route-validation.json" else '{"failed":true}')


class ExperimentRetryTests(unittest.TestCase):
    def run_case(self, base, failures=(), refresh=None):
        directory = base / "run"
        directory.mkdir()
        context = RetryContext(config(), directory, failures=failures)
        stage = write_experiments(base / "stage", "sim-short-output", [1], [4], duration=30)
        results = base / "results"
        with patch.object(engine, "load_script", return_value=types.SimpleNamespace(refresh=refresh or fake_refresh)):
            run_experiment(context, FakeHooks(), stage, results, "sim-short-output", {}, SCENARIO)
        return context, stage, results

    def test_first_success_has_no_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            context, _, results = self.run_case(Path(tmp))
            self.assertEqual(context.deadlines, [60])
            self.assertFalse((results / ".attempts" / SCENARIO / "attempt-1").exists())
            timing = json.loads((results / ".attempts" / SCENARIO / "timings.json").read_text())
            self.assertGreaterEqual(timing["experiment_pipeline"]["duration_seconds"], 0)

    def test_each_required_component_failure_retries_every_shard(self):
        for failure in ("outcome.txt", "artifact-outcome.txt", "telemetry-outcome.txt", "route-validation.json", "exception"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                context, _, results = self.run_case(Path(tmp), [failure])
                self.assertEqual(context.deadlines, [60, 120])
                self.assertEqual(context.events.count("profile"), 2)
                history = results / ".attempts" / SCENARIO
                self.assertEqual((history / "attempt-1/raw/result.json").read_text(), "1")
                self.assertEqual((results / SCENARIO / "raw/result.json").read_text(), "2")
                journal = json.loads((history / "attempts.json").read_text())
                self.assertEqual([a["outcome"] for a in journal], ["failed", "complete"])
                self.assertEqual(find_logs(results), [(SCENARIO, results / SCENARIO / "shard.log")])

    def test_first_retry_success_preserves_initial_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            context, _, results = self.run_case(Path(tmp), ["exception"])
            self.assertEqual(context.deadlines, [60, 120])
            history = results / ".attempts" / SCENARIO
            self.assertEqual((history / "attempt-1/raw/result.json").read_text(), "1")
            self.assertFalse((history / "attempt-2").exists())
            self.assertEqual((results / SCENARIO / "raw/result.json").read_text(), "2")

    def test_exhaustion_and_resume_never_grant_a_third_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            ctx = RetryContext(config(), directory, failures=["exception"] * 2)
            stage = write_experiments(base / "stage", "sim-short-output", [1], [4], duration=30)
            for _ in range(2):
                with self.assertRaises(ExperimentFailed):
                    run_experiment(ctx, FakeHooks(), stage, base / "results", "profile", {}, SCENARIO)
            self.assertEqual(ctx.deadlines, [60, 120])

    def test_report_failure_retries_whole_experiment(self):
        calls = []

        def refresh(path):
            calls.append(path)
            if len(calls) == 1:
                raise RuntimeError("report failed")
            fake_refresh(path)

        with tempfile.TemporaryDirectory() as tmp:
            context, _, _ = self.run_case(Path(tmp), refresh=refresh)
            self.assertEqual(context.deadlines, [60, 120])

    def test_report_generation_ignores_archived_failed_attempt_logs(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            results = Path(tmp) / "default/20260101-000000"
            scenario = results / SCENARIO
            scenario.mkdir(parents=True)
            (scenario / "outcome.txt").write_text("complete")
            (scenario / "telemetry-outcome.txt").write_text("disabled")
            log = []
            for title, columns in reports.con.TABLE_COLUMNS.items():
                row = ["concurrent"] + ["1"] * (len(columns) - 1)
                if title == "Run Summary Info":
                    row = ["concurrent", "2026-01-01T00:00:00", "2026-01-01T00:00:30", "30", "0", "0", "100", "0", "0", "100", "0", "0"]
                log.extend([title, "| " + " | ".join(row) + " |"])
            (scenario / "shard.log").write_text("\n".join(log))
            failed = results / ".attempts" / SCENARIO / "attempt-1"
            failed.mkdir(parents=True)
            (failed / "shard.log").write_text("Traceback: failed first attempt")
            reports.refresh(results)
            status = json.loads((results / "report-status.json").read_text())
            self.assertEqual(status["status"], "generated")
            self.assertEqual(status["records"], 1)
            self.assertEqual(status["logs"], 1)
            self.assertIn("<html", (results / "benchmark-dashboard.html").read_text())

    def test_no_comparable_report_is_a_required_component_failure(self):
        def empty_report(path):
            (path / "report-status.json").write_text('{"status":"no-comparable-results"}')

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "report was not generated"):
                self.run_case(Path(tmp), refresh=empty_report)
            journal = Path(tmp) / "results/.attempts" / SCENARIO / "attempts.json"
            self.assertEqual(len(json.loads(journal.read_text())), 2)

    def test_exhausted_experiment_continues_next_and_resume_preserves_budget(self):
        class MatrixContext(FakeContext):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.calls = []

            def execute_jobs(self, stage, results, arguments):
                obj = yaml.safe_load(next(stage.glob("*.yaml")).read_text())
                concurrency = obj["spec"]["load_generation"]["total_concurrency"]
                self.calls.append((concurrency, int(arguments[-1])))
                scenario = results / f"1r-{concurrency}c-128it-32ot"
                for filename, value in {
                    "outcome.txt": "failed" if concurrency == 4 else "complete",
                    "artifact-outcome.txt": "complete",
                    "telemetry-outcome.txt": "disabled",
                    "route-validation.json": "{}",
                }.items():
                    (scenario / filename).write_text(value)
                if concurrency == 4 or sum(c == 8 for c, _ in self.calls) < 2:
                    raise RuntimeError("benchmark failed")

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            cfg = {**config(), "concurrencies": [4, 8]}
            ctx = MatrixContext(cfg, directory)
            with patch.object(engine, "ROOT", base), patch.object(engine, "load_script", return_value=types.SimpleNamespace(refresh=fake_refresh)):
                with self.assertRaisesRegex(RuntimeError, "exhausted"):
                    engine.execute(ctx, FakeHooks())
                self.assertEqual(ctx.calls, [(4, 60), (4, 120), (8, 60), (8, 120)])
                outcomes = json.loads((directory / "scenario-outcomes.json").read_text())
                self.assertEqual([r["attempt_count"] for r in outcomes], [2, 2])
                self.assertEqual([r["job_outcome"] for r in outcomes], ["failed", "complete"])
                resumed = MatrixContext(cfg, directory, resume=True)
                with self.assertRaisesRegex(RuntimeError, "exhausted"):
                    engine.execute(resumed, FakeHooks())
                self.assertEqual(resumed.calls, [])
                self.assertEqual(resumed.status["phase"], "failed")

    def test_resume_with_one_failed_attempt_has_one_retry_remaining(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            results = base / "results"
            history = results / ".attempts" / SCENARIO
            history.mkdir(parents=True)
            (history / "attempts.json").write_text(json.dumps([
                {"attempt": 1, "outcome": "failed"},
            ]))
            (results / SCENARIO).mkdir()
            ctx = RetryContext(config(), directory)
            stage = write_experiments(base / "stage", "sim-short-output", [1], [4], duration=30)
            with patch.object(engine, "load_script", return_value=types.SimpleNamespace(refresh=fake_refresh)):
                run_experiment(ctx, FakeHooks(), stage, results, "profile", {}, SCENARIO)
            self.assertEqual(ctx.deadlines, [120])
            self.assertTrue((history / "attempt-1").exists())

    def test_resume_preserves_exhausted_and_legacy_third_attempt_histories(self):
        for count in (2, 3):
            for outcome in ("failed", "complete"):
                with self.subTest(count=count, outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    directory = base / "run"
                    directory.mkdir()
                    results = base / "results"
                    history = results / ".attempts" / SCENARIO
                    history.mkdir(parents=True)
                    attempts = [{"attempt": n, "outcome": "failed"} for n in range(1, count + 1)]
                    attempts[-1]["outcome"] = outcome
                    journal = history / "attempts.json"
                    journal.write_text(json.dumps(attempts))
                    original = journal.read_bytes()
                    scenario = results / SCENARIO
                    scenario.mkdir()
                    for filename, value in {
                        "outcome.txt": outcome,
                        "artifact-outcome.txt": "complete",
                        "telemetry-outcome.txt": "disabled",
                        "route-validation.json": "{}",
                    }.items():
                        (scenario / filename).write_text(value)
                    (scenario / "raw.json").write_text("preserved raw result")
                    ctx = RetryContext(config(), directory)
                    if outcome == "failed":
                        with self.assertRaises(ExperimentFailed):
                            run_experiment(ctx, FakeHooks(), base, results, "profile", {}, SCENARIO)
                    else:
                        run_experiment(ctx, FakeHooks(), base, results, "profile", {}, SCENARIO)
                    self.assertEqual(ctx.deadlines, [])
                    self.assertEqual(journal.read_bytes(), original)
                    self.assertEqual((scenario / "raw.json").read_text(), "preserved raw result")

    def test_active_jobs_are_fatal_not_experiment_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            ctx = RetryContext(config(), directory)
            with patch.object(ctx, "assert_idle", side_effect=RuntimeError("overlapping load")):
                with self.assertRaisesRegex(RuntimeError, "overlapping load") as error:
                    run_experiment(ctx, FakeHooks(), base, base / "results", "profile", {}, SCENARIO)
            self.assertNotIsInstance(error.exception, ExperimentFailed)
            self.assertEqual(ctx.deadlines, [])

    def test_retry_is_scoped_to_one_combination_not_the_profile(self):
        class MatrixContext(FakeContext):
            calls = []

            def execute_jobs(self, stage, results, arguments):
                files = list(stage.glob("*.yaml"))
                self_test.assertEqual(len(files), 1)
                obj = yaml.safe_load(files[0].read_text())
                concurrency = obj["spec"]["load_generation"]["total_concurrency"]
                self.calls.append((concurrency, int(arguments[-1])))
                scenario = results / f"1r-{concurrency}c-128it-32ot"
                scenario.mkdir(exist_ok=True)
                for filename, value in {"outcome.txt": "complete", "artifact-outcome.txt": "complete",
                                        "telemetry-outcome.txt": "disabled", "route-validation.json": "{}"}.items():
                    (scenario / filename).write_text(value)
                if concurrency == 8 and sum(c == 8 for c, _ in self.calls) == 1:
                    raise RuntimeError("one shard failed")

        self_test = self
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            ctx = MatrixContext({**config(), "concurrencies": [4, 8]}, directory)
            with patch.dict(os.environ, {}, clear=True), patch.object(engine, "ROOT", base), patch.object(engine, "load_script", return_value=types.SimpleNamespace(refresh=fake_refresh)):
                engine.execute(ctx, FakeHooks())
            self.assertEqual(ctx.calls, [(4, 60), (8, 60), (8, 120)])

    def test_interrupted_attempt_consumes_retry_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            results = base / "results"
            history = results / ".attempts" / SCENARIO
            history.mkdir(parents=True)
            (history / "attempts.json").write_text('[{"attempt":1,"outcome":"running"}]')
            (results / SCENARIO).mkdir()
            ctx = RetryContext(config(), directory)
            stage = write_experiments(base / "stage", "sim-short-output", [1], [4], duration=30)
            with patch.object(engine, "load_script", return_value=types.SimpleNamespace(refresh=fake_refresh)):
                run_experiment(ctx, FakeHooks(), stage, results, "profile", {}, SCENARIO)
            self.assertEqual(ctx.deadlines, [120])

    def test_failed_cleanup_blocks_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            results = base / "results"
            results.mkdir()
            (results / "cleanup-failed-test").touch()
            ctx = RetryContext(config(), directory)
            with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
                run_experiment(ctx, FakeHooks(), base, results, "profile", {}, SCENARIO)
            self.assertEqual(ctx.deadlines, [])

    def test_cleanup_failure_on_last_attempt_remains_fatal(self):
        class CleanupFailure(RetryContext):
            def execute_jobs(self, stage, results, arguments):
                try:
                    super().execute_jobs(stage, results, arguments)
                finally:
                    if len(self.deadlines) == 2:
                        (results / "cleanup-failed-test").touch()

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            ctx = CleanupFailure(config(), directory, failures=["exception"] * 2)
            stage = write_experiments(base / "stage", "sim-short-output", [1], [4], duration=30)
            with self.assertRaisesRegex(RuntimeError, "cleanup failed") as error:
                run_experiment(ctx, FakeHooks(), stage, base / "results", "profile", {}, SCENARIO)
            self.assertNotIsInstance(error.exception, ExperimentFailed)
            self.assertEqual(ctx.deadlines, [60, 120])

    def test_time_based_manifests_and_deadlines_for_all_shards(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = write_experiments(Path(tmp), "sim-streaming", [8], [8192], duration=75)
            for timeout in (150, 300):
                output = subprocess.check_output([
                    "bash", str(ROOT / "scripts/sweep/benchmark_jobs.sh"), "--dry-run",
                    "--experiments-dir", str(stage), "--name", "default",
                    "--job-timeout-seconds", str(timeout),
                ], text=True)
                documents = output.split("apiVersion: batch/v1\n")[1:]
                self.assertEqual(len(documents), 8)
                for document in documents:
                    job = yaml.safe_load("apiVersion: batch/v1\n" + document.split("\n---")[0])
                    self.assertEqual(job["spec"]["activeDeadlineSeconds"], timeout)
                    self.assertEqual(job["spec"]["backoffLimit"], 0)
                    container = job["spec"]["template"]["spec"]["containers"][0]
                    env = {v["name"]: v.get("value") for v in container["env"]}
                    self.assertEqual(json.loads(env["GUIDELLM__SPEC__CONSTRAINTS"]), [{"kind": "max_duration", "seconds": 75}])

    def test_rejects_legacy_request_caps_and_invalid_durations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            for changes in ({"requests_per_scenario": 8000}, {"benchmark_duration_seconds": 0},
                            {"benchmark_duration_seconds": True}, {"benchmark_duration_seconds": 1.5}):
                path.write_text(yaml.safe_dump({"backend": "dynamo-sim", **changes}))
                with self.assertRaises(ValueError):
                    checked_config(path)

    def test_failed_shard_cancels_siblings_instead_of_waiting_for_their_deadline(self):
        script = (ROOT / "scripts/sweep/benchmark_jobs.sh").read_text()
        body = script.split("wait_for_jobs() {", 1)[1].split("\n}\n", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            jobs = lambda active: json.dumps({"items": [
                {"metadata": {"name": "failed"}, "status": {"conditions": [{"type": "Failed", "status": "True"}]}},
                {"metadata": {"name": "sibling"}, "status": {"conditions": [] if active else [{"type": "Failed", "status": "True"}]}},
            ]})
            (base / "before.json").write_text(jobs(True))
            (base / "after.json").write_text(jobs(False))
            shell = '''
benchmark_helper() { python3 "$HELPER" "$@"; }
sleep() { :; }
kubectl() {
  if [[ "$1" == get ]]; then
    if [[ -f "$DATA/patched" ]]; then cat "$DATA/after.json"; else cat "$DATA/before.json"; fi
  else
    printf '%s\\n' "$*" >> "$DATA/commands"
    touch "$DATA/patched"
  fi
}
NAMESPACE=test RUN_ID=test JOB_TIMEOUT_SECONDS=100
wait_for_jobs() { BODY
}
if wait_for_jobs test 2; then exit 0; else exit $?; fi
'''.replace("BODY", body)
            result = subprocess.run(["bash", "-c", shell], env={**os.environ, "DATA": str(base),
                                    "HELPER": str(ROOT / "scripts/sweep/benchmark_helpers.py")}, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            commands = (base / "commands").read_text()
            self.assertIn("patch job sibling", commands)
            self.assertIn('"activeDeadlineSeconds":1', commands)
            self.assertNotIn("patch job failed", commands)

    def test_rollout_failure_has_no_individual_component_retry(self):
        script = (ROOT / "scripts/sweep/benchmark_jobs.sh").read_text()
        body = script.split("wait_for_decode_rollout() {", 1)[1].split("\n}\n", 1)[0]
        result = subprocess.run(["bash", "-c", '''
NAMESPACE=test DECODE_DEPLOYMENT=decode
kubectl() { echo call >&2; return 1; }
wait_for_decode_rollout() { BODY
}
wait_for_decode_rollout 10s
'''.replace("BODY", body)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.count("call"), 1)

    def test_old_serving_pods_must_disappear_before_fresh_scale_up(self):
        script = (ROOT / "scripts/sweep/benchmark_jobs.sh").read_text()
        body = script.split("scale_replicas() {", 1)[1].split("\n}\n", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            commands = Path(tmp) / "commands"
            shell = '''
set -euo pipefail
NAMESPACE=test DECODE_DEPLOYMENT=decode DYNAMO_MANAGED=false
ROLLOUT_TIMEOUT_SECONDS=17 VALIDATE_GATEWAY=gateway
kubectl() {
    printf '%s\\n' "$*" >> "$COMMANDS"
    if [[ "$1" == get ]]; then echo '{"spec":{"selector":{"matchLabels":{"app":"decode"}}}}'; fi
    if [[ "$1" == wait && "${FAIL_DELETE:-false}" == true ]]; then return 1; fi
}
benchmark_helper() { python3 "$HELPER" "$@"; }
wait_for_decode_rollout() { :; }
sleep() { :; }
scale_replicas() { BODY
}
scale_replicas 0
scale_replicas 8
'''.replace("BODY", body)
            env = {**os.environ, "COMMANDS": str(commands), "HELPER": str(ROOT / "scripts/sweep/benchmark_helpers.py")}
            result = subprocess.run(["bash", "-c", shell], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = commands.read_text()
            self.assertLess(calls.index("--for=delete"), calls.index("--replicas=8"))
            self.assertIn("--timeout=17s", calls)
            commands.write_text("")
            result = subprocess.run(["bash", "-c", shell], env={**env, "FAIL_DELETE": "true"}, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("--replicas=8", commands.read_text())
