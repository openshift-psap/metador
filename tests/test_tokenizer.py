import json
import os
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

import yaml

from test_sim_validation import ROOT, write_experiments
from test_unified_sweep import configurations
from sweep.config import checked_config
from sweep.backends import LlmdSim, sim


class TokenizerTests(unittest.TestCase):
    def test_llmd_sim_replaces_stale_gpt2_environment_with_model_or_override(self):
        for override in (None, "org/custom-tokenizer"):
            with self.subTest(override=override):
                config = {"release": "sim", "epp_component": "epp", "model": "org/custom-model"}
                if override:
                    config["tokenizer_model"] = override
                deployments = [{"spec": {"template": {"spec": {"containers": [{"image": image}]}}}}
                               for image in (sim.COMPONENT_VERSIONS["inference_sim_image"],
                                             sim.COMPONENT_VERSIONS["router_epp_image"])]
                ctx = types.SimpleNamespace(config=config, command=Mock(), checkpoint=Mock(),
                                            kube=Mock(side_effect=[json.dumps(d) for d in deployments]))
                with patch.dict(os.environ, {"TOKENIZER_MODEL": "gpt2"}), patch.object(sim, "run"), patch.object(sim, "kube"):
                    LlmdSim().prepare(ctx)
                    self.assertEqual(os.environ["TOKENIZER_MODEL"], override or config["model"])

    def test_all_backends_default_to_configured_model_and_preserve_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for config in configurations():
                for model in ("Qwen/Qwen3-0.6B", "org/custom-model"):
                    with self.subTest(backend=config["backend"], model=model):
                        config["model"] = model
                        config.pop("tokenizer_model", None)
                        path.write_text(yaml.safe_dump(config))
                        self.assertEqual(checked_config(path)["tokenizer_model"], model)
                        config["tokenizer_model"] = "org/custom-tokenizer"
                        path.write_text(yaml.safe_dump(config))
                        self.assertEqual(checked_config(path)["tokenizer_model"], "org/custom-tokenizer")

    def test_invalid_tokenizer_is_rejected_for_all_backends(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.yaml"
            for config in configurations():
                for value in (None, "", "   ", 123):
                    with self.subTest(backend=config["backend"], value=value):
                        config["tokenizer_model"] = value
                        path.write_text(yaml.safe_dump(config))
                        with self.assertRaisesRegex(ValueError, "tokenizer_model"):
                            checked_config(path)

    def test_generated_job_uses_final_model_argument_unless_explicitly_overridden(self):
        with tempfile.TemporaryDirectory() as tmp:
            experiments = write_experiments(Path(tmp), "sim-short-output", [1], [4])
            env = {key: value for key, value in os.environ.items() if key != "TOKENIZER_MODEL"}
            for model_argument in ([], ["--model-name", "org/custom-model"], ["--model-name=org/custom-model"]):
                for override in (None, "org/custom-tokenizer"):
                    with self.subTest(arguments=model_argument, override=override):
                        current = dict(env)
                        if override:
                            current["TOKENIZER_MODEL"] = override
                        output = subprocess.check_output([
                            "bash", str(ROOT / "scripts/sweep/benchmark_jobs.sh"),
                            "--experiments-dir", str(experiments), "--name", "default", "--dry-run",
                            *model_argument,
                        ], env=current, text=True)
                        job = yaml.safe_load("apiVersion: batch/v1\n" + output.split("apiVersion: batch/v1\n")[1].split("\n---")[0])
                        container = job["spec"]["template"]["spec"]["containers"][0]
                        values = {entry["name"]: entry["value"] for entry in container["env"]}
                        backend = json.loads(values["GUIDELLM__SPEC__BACKEND"])
                        tokenizer = json.loads(values["GUIDELLM__SPEC__TOKENIZER"])
                        expected = override or ("org/custom-model" if model_argument else "Qwen/Qwen3-0.6B")
                        self.assertEqual(tokenizer["model"], expected)
                        if override is None:
                            self.assertEqual(tokenizer["model"], backend["model"])
