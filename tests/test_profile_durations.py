import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

import yaml

from sweep import engine
from sweep.config import benchmark_duration, checked_config, execution_plan
from sweep.helpers import experiments
from test_sim_validation import ROOT
from test_sweep_engine import FakeContext, FakeHooks, config, fake_refresh
from test_unified_sweep import configurations
from test_gpu_runs import gpu, config as gpu_config


class ProfileDurationTests(unittest.TestCase):
    def test_only_duration_and_variants_can_be_overridden(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for source in configurations():
                for key in ("replicas", "concurrencies", "model", "backend", "guidellm_exclude_nodes", "monitoring_enabled", "typo"):
                    path.write_text(yaml.safe_dump({**source, "profiles": {"sim-short-output": {key: 1}}}))
                    with self.subTest(backend=source["backend"], key=key), self.assertRaisesRegex(ValueError, "Unsupported overrides"):
                        checked_config(path)
                for variants in (None, [], "default", ["unknown"], ["default", "default"]):
                    path.write_text(yaml.safe_dump({**source, "profiles": {"sim-short-output": {"variants": variants}}}))
                    with self.assertRaisesRegex(ValueError, "variants"):
                        checked_config(path)

    def test_profile_variants_replace_defaults_and_count_only_selected_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for source in configurations():
                source.update(variants=["default"], profiles={
                    "sim-short-output": {},
                    "sim-long-output": {"variants": ["no-limits"]},
                    "sim-long-input": {"variants": ["default", "no-limits"]},
                })
                path.write_text(yaml.safe_dump(source))
                parsed = checked_config(path)
                plan = execution_plan(parsed)
                self.assertEqual(plan["scenarios"], 4 * len(parsed["replicas"]) * len(parsed["concurrencies"]))
                self.assertEqual(plan["profiles"]["sim-long-output"]["variants"], ["no-limits"])
                self.assertEqual(plan["profiles"]["sim-short-output"]["variants"], ["default"])

    def test_old_profile_list_is_normalized_and_separate_duration_map_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            path.write_text(yaml.safe_dump({"backend": "dynamo-sim", "profiles": ["sim-long-input"]}))
            self.assertEqual(checked_config(path)["profiles"], {"sim-long-input": {}})
            path.write_text(yaml.safe_dump({"backend": "dynamo-sim", "profile_durations_seconds": {}}))
            with self.assertRaisesRegex(ValueError, "Move profile_durations_seconds"):
                checked_config(path)

    def test_gateway_timeout_covers_the_longest_selected_profile_retry(self):
        source = gpu_config()
        source.update(benchmark_duration_seconds=75,
                      profiles={"sim-short-output": {}, "sim-long-output": {"benchmark_duration_seconds": 180}})
        values, _ = gpu.render(source, "default")
        self.assertEqual(values["httpRoute"]["requestTimeout"], "720s")

    def test_overrides_and_fallback_flow_to_all_backend_manifests(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for source in configurations():
                with self.subTest(backend=source["backend"]):
                    source.update(
                        benchmark_duration_seconds=75,
                        profiles={"sim-streaming": {}, "sim-short-output": {},
                                  "sim-long-output": {"benchmark_duration_seconds": 180},
                                  "sim-long-input": {"benchmark_duration_seconds": 240}},
                    )
                    path.write_text(yaml.safe_dump(source))
                    parsed = checked_config(path)
                    plan = execution_plan(parsed)
                    for profile, (_, rows) in experiments(parsed).items():
                        expected = {"sim-long-output": 180, "sim-long-input": 240}.get(profile, 75)
                        self.assertEqual(plan["profiles"][profile]["benchmark_duration_seconds"], expected)
                        for _, manifest in rows:
                            self.assertEqual(manifest["spec"]["execution"], {"duration_seconds": expected})

    def test_invalid_overrides_are_rejected_for_every_backend(self):
        invalid = (None, [], 60, {"typo-profile": {}}, {"sim-long-output": None},
                   {"sim-long-output": {"benchmark_duration_seconds": 0}},
                   {"sim-long-output": {"benchmark_duration_seconds": -1}},
                   {"sim-long-output": {"benchmark_duration_seconds": True}},
                   {"sim-long-output": {"benchmark_duration_seconds": 1.5}},
                   {"sim-long-output": {"benchmark_duration_seconds": "60"}})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for source in configurations():
                for override in invalid:
                    with self.subTest(backend=source["backend"], override=override):
                        path.write_text(yaml.safe_dump({**source, "profiles": override}))
                        with self.assertRaises(ValueError):
                            checked_config(path)

    def test_smoke_duration_limit_cannot_be_bypassed_with_an_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for backend in ("llm-d-sim", "llm-d-gpu", "dynamo-sim", "dynamo-gpu"):
                source = {"backend": backend, "mode": "smoke", "profiles": {"sim-short-output": {"benchmark_duration_seconds": 90}}}
                path.write_text(yaml.safe_dump(source))
                with self.assertRaisesRegex(ValueError, "1–60 benchmark seconds"):
                    checked_config(path)
                source["profiles"]["sim-short-output"]["benchmark_duration_seconds"] = 45
                path.write_text(yaml.safe_dump(source))
                self.assertEqual(benchmark_duration(checked_config(path), "sim-short-output"), 45)

    def test_each_profile_uses_its_own_duration_on_both_attempts(self):
        class TimedContext(FakeContext):
            def execute_jobs(self, stage, results, arguments):
                manifest = yaml.safe_load(next(stage.glob("*.yaml")).read_text())
                profile = manifest["spec"]["benchmark_profile"]
                self.variant_calls.append((profile, results.parent.name))
                self.calls.append((profile, manifest["spec"]["execution"]["duration_seconds"], int(arguments[-1])))
                output_tokens = 32 if profile == "sim-short-output" else 2048
                scenario = results / f"1r-4c-128it-{output_tokens}ot"
                scenario.mkdir(exist_ok=True)
                for name, value in {"outcome.txt": "complete", "artifact-outcome.txt": "complete",
                                    "telemetry-outcome.txt": "disabled", "route-validation.json": "{}"}.items():
                    (scenario / name).write_text(value)
                if sum(p == profile for p, _, _ in self.calls) == 1:
                    raise RuntimeError("first attempt failure")

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            ctx = TimedContext({**config(), "profiles": {"sim-short-output": {},
                                "sim-long-output": {"benchmark_duration_seconds": 90, "variants": ["no-limits"]}}}, directory)
            ctx.calls = []
            ctx.variant_calls = []
            with patch.object(engine, "ROOT", base), patch.object(engine, "load_script", return_value=types.SimpleNamespace(refresh=fake_refresh)):
                engine.execute(ctx, FakeHooks())
            self.assertEqual(ctx.calls, [("sim-short-output", 30, 60), ("sim-short-output", 30, 120),
                                        ("sim-long-output", 90, 180), ("sim-long-output", 90, 360)])
            self.assertEqual(ctx.variant_calls, [("sim-short-output", "default-short-output")] * 2
                             + [("sim-long-output", "no-limits-long-output")] * 2)
            outcomes = json.loads((directory / "scenario-outcomes.json").read_text())
            self.assertEqual([(r["profile"], r["variant"]) for r in outcomes],
                             [("sim-short-output", "default"), ("sim-long-output", "no-limits")])
            journals = list(base.glob("results/test/*/*/.attempts/*/attempts.json"))
            self.assertEqual(len(journals), 2)
            for path in journals:
                attempts = json.loads(path.read_text())
                duration = 90 if "2048ot" in path.parent.name else 30
                self.assertEqual([a["benchmark_duration_seconds"] for a in attempts], [duration, duration])

    def test_comparisons_are_created_only_for_profiles_with_both_variants(self):
        class ComparisonContext(FakeContext):
            def execute_jobs(self, stage, results, arguments):
                obj = yaml.safe_load(next(stage.glob("*.yaml")).read_text())
                name = obj["spec"]["benchmark_profile"]
                tokens = 32 if name == "sim-short-output" else 2048
                scenario = results / f"1r-4c-128it-{tokens}ot"
                scenario.mkdir(exist_ok=True)
                for filename, value in {"outcome.txt": "complete", "artifact-outcome.txt": "complete",
                                        "telemetry-outcome.txt": "disabled", "route-validation.json": "{}"}.items():
                    (scenario / filename).write_text(value)

            def command(self, argv, **kwargs):
                self.commands.append(list(map(str, argv)))

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            base = Path(tmp)
            directory = base / "run"
            directory.mkdir()
            ctx = ComparisonContext({**config(), "profiles": {
                "sim-short-output": {"variants": ["default", "no-limits"]},
                "sim-long-output": {},
            }}, directory)
            ctx.commands = []
            with patch.object(engine, "ROOT", base), patch.object(engine, "load_script", return_value=types.SimpleNamespace(refresh=fake_refresh)):
                engine.execute(ctx, FakeHooks())
            self.assertEqual(len(ctx.commands), 1)
            self.assertIn("compare", ctx.commands[0])
            self.assertIn(str(directory / "sim-short-output-resource-comparison.html"), ctx.commands[0])
            self.assertEqual(len(json.loads((directory / "scenario-outcomes.json").read_text())), 3)

    def test_generated_shards_use_the_profile_override_not_the_fallback(self):
        source = {**config(), "replicas": [1], "concurrencies": [2048],
                  "profiles": {"sim-short-output": {"benchmark_duration_seconds": 45}}}
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            for filename, manifest in experiments(source)["sim-short-output"][1]:
                (stage / filename).write_text(yaml.safe_dump(manifest))
            output = subprocess.check_output([
                "bash", str(ROOT / "scripts/sweep/benchmark_jobs.sh"), "--dry-run",
                "--experiments-dir", str(stage), "--name", "default",
            ], text=True)
            documents = output.split("apiVersion: batch/v1\n")[1:]
            self.assertEqual(len(documents), 2)
            for document in documents:
                job = yaml.safe_load("apiVersion: batch/v1\n" + document.split("\n---")[0])
                self.assertEqual(job["spec"]["activeDeadlineSeconds"], 90)
                env = job["spec"]["template"]["spec"]["containers"][0]["env"]
                constraints = next(v["value"] for v in env if v["name"] == "GUIDELLM__SPEC__CONSTRAINTS")
                self.assertEqual(json.loads(constraints), [{"kind": "max_duration", "seconds": 45}])
