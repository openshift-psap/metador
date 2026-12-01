import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch
import yaml
from test_sim_validation import ROOT, load
from sweep.engine import Context, execute
import sweep.engine as engine
from sweep.backends import backend_hooks

runner = load("runner", "scripts/run-sweep.py")


def config():
    return dict(
        backend="dynamo-sim",
        mode="smoke",
        namespace="test",
        release="test",
        replicas=[1],
        concurrencies=[4],
        profiles=["sim-short-output"],
        variants=["default"],
        benchmark_duration_seconds=30,
        model="Qwen/Qwen3-0.6B",
    )


def fake_refresh(path):
    (path / "report-status.json").write_text('{"status":"generated"}')
    (path / "benchmark-dashboard.html").write_text("<html>test report</html>")


class FakeContext(Context):
    def __init__(self, *args, fail=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.events = []
        self.fail = fail

    def preflight(self):
        self.events.append("preflight")

    def assert_idle(self):
        self.events.append("idle")

    def snapshot(self, name):
        self.events.append(name)

    def execute_jobs(self, stage, results, arguments):
        self.events.append("jobs")
        manifest = yaml.safe_load(next(stage.glob("*.yaml")).read_text())
        assert manifest["spec"]["execution"] == {"duration_seconds": 30}
        scenario = results / "1r-4c-128it-32ot"
        scenario.mkdir(parents=True, exist_ok=True)
        (scenario / "outcome.txt").write_text("failed" if self.fail else "complete")
        (scenario / "telemetry-outcome.txt").write_text("complete")
        (scenario / "artifact-outcome.txt").write_text("complete")
        (scenario / "route-validation.json").write_text("{}")
        if self.fail:
            raise RuntimeError("benchmark failed")


class FakeHooks:
    def prepare(self, ctx):
        ctx.events.append("prepare")

    def monitoring(self, ctx):
        ctx.events.append("monitoring")

    def variant(self, ctx, variant):
        ctx.events.append(variant)

    def profile(self, ctx, name, profile):
        ctx.events.append("profile")

    def validate(self, ctx, profile, path):
        ctx.events.append("validate")
        path.write_text("{}")

    def job_arguments(self, ctx):
        return []


class EngineTests(unittest.TestCase):
    def test_all_backend_hooks_share_engine(self):
        for name in ("llm-d-sim", "llm-d-gpu", "dynamo-sim", "dynamo-gpu"):
            hooks = backend_hooks({"backend": name})
            for method in (
                "prepare",
                "monitoring",
                "variant",
                "profile",
                "validate",
                "job_arguments",
            ):
                self.assertTrue(callable(getattr(hooks, method)))

    def test_container_startup_requires_config_and_uses_same_runner(self):
        import io

        with (
            patch.object(runner.sys, "argv", ["run-sweep.py"]),
            patch.dict(os.environ, {"SWEEP_KIND": "gpu"}, clear=True),
            patch.object(runner.sys, "stderr", io.StringIO()),
        ):
            with self.assertRaises(SystemExit):
                runner.main()
        with (
            patch.object(runner.sys, "argv", ["run-sweep.py"]),
            patch.dict(
                os.environ,
                {
                    "SWEEP_CONFIG": "/config/run.yaml",
                    "SWEEP_RUN_DIR": "/data/run",
                    "SWEEP_RESUME": "true",
                },
                clear=True,
            ),
            patch.object(runner, "run", return_value=0) as run,
        ):
            self.assertEqual(runner.main(), 0)
            run.assert_called_once_with(
                Path("/config/run.yaml"), Path("/data/run"), True, False
            )

    def test_dry_run_does_not_require_run_directory(self):
        with (
            patch.object(
                runner.sys,
                "argv",
                ["run-sweep.py", "--config", "/config/run.yaml", "--dry-run"],
            ),
            patch.dict(os.environ, {}, clear=True),
            patch.object(runner, "run", return_value=0) as run,
        ):
            self.assertEqual(runner.main(), 0)
            run.assert_called_once_with(Path("/config/run.yaml"), None, False, True)

    def test_normal_run_requires_run_directory(self):
        import io

        with (
            patch.object(
                runner.sys,
                "argv",
                ["run-sweep.py", "--config", "/config/run.yaml"],
            ),
            patch.dict(os.environ, {}, clear=True),
            patch.object(runner.sys, "stderr", io.StringIO()) as error,
        ):
            with self.assertRaises(SystemExit):
                runner.main()
            self.assertIn("--run-dir is required unless --dry-run is used", error.getvalue())

    def test_lifecycle_validates_after_jobs_and_resume_skips_completed_stage(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {}, clear=True),
        ):
            directory = Path(tmp) / "checkpoint"
            directory.mkdir()
            ctx = FakeContext(config(), directory)
            with (
                patch.object(engine, "ROOT", Path(tmp)),
                patch.object(
                    engine,
                    "load_script",
                    return_value=types.SimpleNamespace(refresh=fake_refresh),
                ),
            ):
                execute(ctx, FakeHooks())
                self.assertLess(ctx.events.index("jobs"), ctx.events.index("validate"))
                self.assertEqual(ctx.status["phase"], "complete")
                self.assertEqual(
                    len(json.loads((directory / "scenario-outcomes.json").read_text())),
                    1,
                )
                resumed = FakeContext(config(), directory, resume=True)
                execute(resumed, FakeHooks())
                self.assertNotIn("jobs", resumed.events)
                self.assertEqual(resumed.status["phase"], "complete")

    def test_monitoring_can_be_disabled_by_runtime_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "checkpoint"
            directory.mkdir()
            ctx = FakeContext({**config(), "monitoring_enabled": False}, directory)
            with (
                patch.object(engine, "ROOT", Path(tmp)),
                patch.object(
                    engine,
                    "load_script",
                    return_value=types.SimpleNamespace(refresh=fake_refresh),
                ),
            ):
                execute(ctx, FakeHooks())
            self.assertNotIn("monitoring", ctx.events)

    def test_monitoring_environment_overrides_runtime_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "checkpoint"
            directory.mkdir()
            ctx = FakeContext({**config(), "monitoring_enabled": True}, directory)
            with (
                patch.dict(os.environ, {"MONITORING_ENABLED": "false"}, clear=True),
                patch.object(engine, "ROOT", Path(tmp)),
                patch.object(
                    engine,
                    "load_script",
                    return_value=types.SimpleNamespace(refresh=fake_refresh),
                ),
            ):
                execute(ctx, FakeHooks())
            self.assertNotIn("monitoring", ctx.events)

    def test_failure_preserves_partial_outcomes_and_records_failed_status(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {}, clear=True),
        ):
            directory = Path(tmp) / "checkpoint"
            directory.mkdir()
            ctx = FakeContext(config(), directory, fail=True)
            with (
                patch.object(engine, "ROOT", Path(tmp)),
                patch.object(
                    engine,
                    "load_script",
                    return_value=types.SimpleNamespace(refresh=fake_refresh),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "benchmark failed"):
                    execute(ctx, FakeHooks())
            self.assertEqual(ctx.status["phase"], "failed")
            self.assertIn("failure", ctx.events)
            self.assertEqual(
                json.loads((directory / "scenario-outcomes.json").read_text())[0][
                    "job_outcome"
                ],
                "failed",
            )

    def test_api_retry_handles_transient_failure_but_not_authorization(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(config(), Path(tmp))
            transient = subprocess.CompletedProcess([], 1, "", "TLS handshake timeout")
            okay = subprocess.CompletedProcess([], 0, "{}", "")
            with (
                patch.object(
                    engine.subprocess, "run", side_effect=[transient, okay]
                ) as call,
                patch.object(engine.time, "sleep"),
            ):
                self.assertEqual(ctx.kube("get", "pods", capture=True), "{}")
                self.assertEqual(call.call_count, 2)
            denied = subprocess.CompletedProcess([], 1, "", "Forbidden: missing RBAC")
            with patch.object(engine.subprocess, "run", return_value=denied) as call:
                with self.assertRaises(subprocess.CalledProcessError):
                    ctx.kube("get", "pods")
                self.assertEqual(call.call_count, 1)

    def test_api_retry_count_rejects_zero_and_noninteger_values(self):
        from sweep.config import checked_config

        source = yaml.safe_load(
            (ROOT / "configs/sweeps/llm-d-sim.smoke.example.yaml").read_text()
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for value in (0, 11, True, "5"):
                source["api_retry_attempts"] = value
                path.write_text(yaml.safe_dump(source))
                with self.assertRaisesRegex(ValueError, "api_retry_attempts"):
                    checked_config(path)

    def test_api_timeout_is_not_passed_to_remote_exec_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(config(), Path(tmp))
            with patch.object(
                engine.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as call:
                ctx.kube("exec", "client", "--", "python3", "-c", "print(1)")
            argv = call.call_args.args[0]
            self.assertLess(argv.index("--request-timeout=30s"), argv.index("--"))
            self.assertEqual(
                argv[argv.index("--") + 1 :], ["python3", "-c", "print(1)"]
            )

    def test_job_executor_keeps_kubectl_flags_before_remote_command(self):
        prefix = (
            (ROOT / "scripts/sweep/benchmark_jobs.sh")
            .read_text()
            .split("NAMESPACE=", 1)[0]
        )
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "kubectl"
            stub.write_text(
                "#!/usr/bin/env python3\nimport json,sys\nprint(json.dumps(sys.argv[1:]))\n"
            )
            stub.chmod(0o755)
            result = subprocess.check_output(
                [
                    "bash",
                    "-c",
                    prefix
                    + "\nkubectl run probe -- curl -sf http://frontend/v1/models",
                ],
                env={**os.environ, "PATH": tmp + ":" + os.environ["PATH"]},
                text=True,
            )
            argv = json.loads(result)
            self.assertLess(argv.index("--request-timeout=30s"), argv.index("--"))
            self.assertEqual(
                argv[argv.index("--") + 1 :],
                ["curl", "-sf", "http://frontend/v1/models"],
            )

    def test_rollout_keeps_its_explicit_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(config(), Path(tmp))
            with patch.object(
                engine.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ) as call:
                ctx.kube("rollout", "status", "deployment/test", "--timeout=600s")
            self.assertIn("--request-timeout=0", call.call_args.args[0])

    def test_report_failure_does_not_hide_benchmark_failure(self):
        def broken_refresh(path):
            raise ValueError("report failed")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {}, clear=True),
        ):
            directory = Path(tmp) / "checkpoint"
            directory.mkdir()
            ctx = FakeContext(config(), directory, fail=True)
            with (
                patch.object(engine, "ROOT", Path(tmp)),
                patch.object(
                    engine,
                    "load_script",
                    return_value=types.SimpleNamespace(refresh=broken_refresh),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "benchmark failed"):
                    execute(ctx, FakeHooks())
            self.assertIn("benchmark failed", ctx.status["error"])
            self.assertNotIn("report failed", ctx.status["error"])

    def test_restored_route_failure_retries_the_whole_experiment(self):
        class BrokenRoute(FakeHooks):
            def validate(self, ctx, profile, output):
                raise RuntimeError("route unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "checkpoint"
            directory.mkdir()
            ctx = FakeContext(config(), directory)
            with patch.object(engine, "ROOT", Path(tmp)):
                with self.assertRaisesRegex(RuntimeError, "route unavailable"):
                    execute(ctx, BrokenRoute())
            self.assertEqual(ctx.events.count("jobs"), 2)
            self.assertEqual(ctx.status["phase"], "failed")

    def test_packaged_modules_run_in_command_and_shell_subprocesses(self):
        import io
        import sys
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(config(), Path(tmp))
            help_text = ctx.command(
                [sys.executable, "-m", "sweep.sim_validation", "--help"], capture=True
            )
            self.assertIn("--real-backend", help_text)
            script = Path(tmp) / "module-check.sh"
            script.write_text("python3 -m sweep.dynamo_validation --help")
            output = io.StringIO()
            with redirect_stdout(output):
                ctx.command(["bash", script])
            self.assertIn("--graph-deployment", output.getvalue())

    def test_current_checkpoint_version_and_layout_guards(self):
        from sweep.result_paths import initialize_layout

        with tempfile.TemporaryDirectory() as tmp:
            ctx = Context(config(), Path(tmp), resume=True)
            (ctx.directory / "component-versions.json").write_text('{"release":"old"}')
            with self.assertRaisesRegex(ValueError, "changed backend checkpoint"):
                ctx.checkpoint("component-versions.json", {"release": "new"})
            with self.assertRaisesRegex(ValueError, "Current shared-layout"):
                initialize_layout(ctx.directory, resume=True)

    def test_orchestrator_owns_execution_and_rejects_changed_resume_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = yaml.safe_load(
                (ROOT / "configs/sweeps/llm-d-sim.smoke.example.yaml").read_text()
            )
            path = Path(tmp) / "config.yaml"
            path.write_text(yaml.safe_dump(source))
            directory = Path(tmp) / "checkpoint"
            with (
                patch.object(runner, "configure_in_cluster"),
                patch.object(runner, "execute") as execution,
            ):
                self.assertEqual(runner.run(path, directory), 0)
                timing = json.loads((directory / "run-timings.json").read_text())
                self.assertEqual(timing["outcome"], "complete")
                self.assertGreaterEqual(timing["duration_seconds"], 0)
                self.assertIn("started_at", timing)
                self.assertIn("completed_at", timing)
                self.assertEqual(runner.run(path, directory, resume=True), 0)
                self.assertEqual(execution.call_count, 2)
                source["benchmark_duration_seconds"] = 8
                path.write_text(yaml.safe_dump(source))
                with self.assertRaisesRegex(
                    ValueError, "original orchestrator configuration"
                ):
                    runner.run(path, directory, resume=True)

    def test_orchestrator_records_failed_run_timing(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = yaml.safe_load(
                (ROOT / "configs/sweeps/llm-d-sim.smoke.example.yaml").read_text()
            )
            path = Path(tmp) / "config.yaml"
            path.write_text(yaml.safe_dump(source))
            directory = Path(tmp) / "checkpoint"
            with (
                patch.object(runner, "configure_in_cluster"),
                patch.object(runner, "execute", side_effect=RuntimeError("failed")),
            ):
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    runner.run(path, directory)
            timing = json.loads((directory / "run-timings.json").read_text())
            self.assertEqual(timing["outcome"], "failed")
            self.assertGreaterEqual(timing["duration_seconds"], 0)
            self.assertIn("started_at", timing)
            self.assertIn("failed_at", timing)


if __name__ == "__main__":
    unittest.main()
