import importlib.util
import io
import json
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location(
    "verify_serving", ROOT / "scripts/verify-serving.py"
)
verify_serving = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify_serving)


class VerifyServingTests(unittest.TestCase):
    def test_main_defaults_output_to_validation_under_config_parent(self):
        config = {
            "backend": "llm-d-sim",
            "namespace": "llm-d-sim",
            "release": "sim",
            "model": "Qwen/Qwen3-0.6B",
        }
        ctx = Mock()
        ctx.assert_idle = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "run.yaml"
            config_path.write_text("backend: llm-d-sim\n")
            expected_output = config_path.resolve().parent / "validation"
            with (
                patch(
                    "sys.argv",
                    [
                        "verify-serving.py",
                        "--config",
                        str(config_path),
                        "--kubeconfig",
                        "/tmp/kubeconfig",
                    ],
                ),
                patch.object(verify_serving, "checked_config", return_value=config),
                patch.object(verify_serving, "Context", return_value=ctx) as context,
                patch.object(
                    verify_serving,
                    "validate_deployment",
                    return_value={"validation": "complete"},
                ) as validate,
            ):
                verify_serving.main()

        context.assert_called_once_with(config, expected_output)
        validate.assert_called_once_with(config, ctx, expected_output)

    def test_fetches_the_served_model_from_openai_models_endpoint(self):
        response = io.BytesIO(b'{"data":[{"id":"served-model"}]}')
        with patch.object(
            verify_serving.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            model = verify_serving.fetch_served_model(
                "http://127.0.0.1:32123", "configured-model"
            )
        self.assertEqual(model, "served-model")
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url, "http://127.0.0.1:32123/v1/models"
        )
        self.assertEqual(request.get_header("X-gateway-model-name"), "configured-model")
        self.assertEqual(urlopen.call_args.kwargs, {"timeout": 30})

    def test_validates_existing_deployment_without_applying_resources(self):
        config = {
            "backend": "llm-d-sim",
            "namespace": "llm-d-sim",
            "release": "sim",
            "model": "Qwen/Qwen3-0.6B",
            "profiles": ["sim-short-output"],
        }
        ctx = Mock(config=config)
        hooks = Mock()

        def validate(_ctx, _profile, output):
            output.write_text("{}\n")

        hooks.validate.side_effect = validate
        matrix = {"sim-short-output": ({"input_tokens": 128, "output_tokens": 32}, [])}
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            verify_serving, "backend_hooks", return_value=hooks
        ), patch.object(verify_serving, "experiments", return_value=matrix):
            summary = verify_serving.validate_deployment(config, ctx, Path(tmp))
            self.assertTrue((Path(tmp) / "deployment-validation.json").is_file())
            self.assertTrue((Path(tmp) / "validation-summary.json").is_file())
        hooks.prepare.assert_called_once_with(ctx)
        hooks.validate.assert_called_once()
        self.assertFalse(summary["cluster_resources_changed"])
        self.assertFalse(ctx.apply.called)

    def test_dynamo_probe_uses_local_port_forward_not_cluster_target(self):
        config = {
            "backend": "dynamo-sim",
            "namespace": "dynamo-sim",
            "release": "sim",
            "model": "Qwen/Qwen3-0.6B",
            "target": "http://sim-epp.dynamo-sim.svc.cluster.local:8000",
        }
        ctx = Mock(config=config)

        def command(argv):
            output = Path(argv[argv.index("--output") + 1])
            output.write_text(json.dumps({"deployments": ["sim-decode"]}) + "\n")

        ctx.command.side_effect = command
        profile = {"input_tokens": 128, "output_tokens": 32}
        forwarded = nullcontext(("http://127.0.0.1:32123", "sim-epp", 8000))
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            verify_serving, "port_forward", return_value=forwarded
        ) as port_forward, patch.object(
            verify_serving,
            "fetch_served_model",
            return_value="served-model",
        ) as fetch_model, patch.object(
            verify_serving.sim_validation,
            "stream_probe",
            return_value={"requests": 1},
        ) as stream_probe:
            output = verify_serving.validate_dynamo_deployment(
                ctx, profile, Path(tmp)
            )
            result = json.loads(output.read_text())
            discovery = json.loads((Path(tmp) / "model-discovery.json").read_text())
        command_argv = ctx.command.call_args.args[0]
        self.assertIn("--skip-http-probe", command_argv)
        self.assertNotIn("--target", command_argv)
        port_forward.assert_called_once_with(config["namespace"], config["target"])
        self.assertEqual(
            stream_probe.call_args.args[0].target, "http://127.0.0.1:32123"
        )
        self.assertEqual(stream_probe.call_args.args[0].model, "served-model")
        self.assertEqual(
            stream_probe.call_args.args[0].gateway_model, config["model"]
        )
        fetch_model.assert_called_once_with(
            "http://127.0.0.1:32123", config["model"]
        )
        self.assertEqual(result["port_forward_service"], "sim-epp")
        self.assertEqual(result["served_model"], "served-model")
        self.assertEqual(discovery["configured_model"], config["model"])
        self.assertEqual(discovery["served_model"], "served-model")


if __name__ == "__main__":
    unittest.main()
