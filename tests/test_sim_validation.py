import importlib
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import types
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]


def write_experiments(directory, profile, replicas, concurrencies, duration=300):
    directory.mkdir(parents=True, exist_ok=True)
    for replica in replicas:
        for concurrency in concurrencies:
            instances = max(1, concurrency // 1024)
            experiment = {
                "apiVersion": "benchflow.io/v1alpha1",
                "kind": "Experiment",
                "metadata": {"name": f"{profile}-{replica}r-{concurrency}c"},
                "spec": {
                    "benchmark_profile": profile,
                    "execution": {"duration_seconds": duration},
                    "overrides": {"scale": {"replicas": replica}},
                    "load_generation": {
                        "instances": instances,
                        "total_concurrency": concurrency,
                        "concurrency_per_instance": concurrency // instances,
                    },
                },
            }
            path = directory / f"{replica}r-{concurrency}c.yaml"
            path.write_text(yaml.safe_dump(experiment))
    return directory


def load(name, path):
    if path.startswith('scripts/sweep/'):
        import sys
        sys.path.insert(0, str(ROOT / 'scripts'))
        return importlib.import_module('sweep.' + Path(path).stem)
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validation = load('validation', 'scripts/sweep/sim_validation.py')
orchestrator = load('orchestrator', 'scripts/sweep/backend_llmd_sim.py')


class RouteValidationTests(unittest.TestCase):
    def test_llmd_sim_post_run_validation_uses_configured_model(self):
        from sweep.backends import LlmdSim

        model = "RedHatAI/Qwen3.6-35B-A3B-FP8"
        ctx = types.SimpleNamespace(config={"release": "sim", "epp_component": "epp", "model": model})
        profile = {"input_tokens": 8192, "output_tokens": 1024}
        with patch.object(orchestrator, "run") as run:
            LlmdSim().validate(ctx, profile, Path("/tmp/restored-route-validation.json"))

        command = run.call_args.args[0]
        self.assertIn("--model", command)
        self.assertEqual(command[command.index("--model") + 1], model)
        self.assertEqual(command[command.index("--input-tokens") + 1], 8192)
        self.assertEqual(command[command.index("--output-tokens") + 1], 1024)
        self.assertIn("--local-probe", command)

    def test_llmd_sim_validation_preserves_default_model(self):
        with patch.object(orchestrator, "run") as run:
            orchestrator.validation(
                "check", {"input_tokens": 128, "output_tokens": 32}, Path("/tmp/route.json")
            )

        command = run.call_args.args[0]
        self.assertIn("--model", command)
        self.assertEqual(command[command.index("--model") + 1], "Qwen/Qwen3-0.6B")

    def test_llmd_sim_in_cluster_validation_does_not_require_route_client(self):
        profile = {"input_tokens": 128, "output_tokens": 32}
        with patch.object(orchestrator, "run") as run:
            orchestrator.validation(
                "check",
                profile,
                Path("/tmp/route.json"),
                epp_deployment="sim-epp",
                local_probe=True,
            )

        command = run.call_args.args[0]
        self.assertIn("--local-probe", command)
        self.assertNotIn("--epp-metrics-target", command)
        self.assertNotIn("--client-pod", command)

    def test_local_probe_does_not_exec_into_a_client_pod(self):
        args = types.SimpleNamespace(
            local_probe=True,
            command="check",
            epp_deployment="gpu-epp",
            epp_metrics_target=None,
            namespace="llm-d-gpu",
        )
        expected = {"requests": 1}
        with patch.object(validation, "stream_probe", return_value=expected) as probe, \
             patch.object(validation, "kube") as kube:
            self.assertEqual(validation.remote_probe(args), expected)
        probe.assert_called_once_with(args)
        kube.assert_not_called()
        self.assertIsNone(args.epp_metrics_target)

    def test_stale_or_missing_gateway_conditions_block(self):
        obj = {'metadata': {'generation': 2}, 'status': {'conditions': [
            {'type':'Accepted','status':'True','observedGeneration':2},
            {'type':'Programmed','status':'True','observedGeneration':1}]}}
        self.assertFalse(validation.current_conditions(obj, ['Accepted','Programmed']))
        obj['status']['conditions'][1]['observedGeneration'] = 2
        self.assertTrue(validation.current_conditions(obj, ['Accepted','Programmed']))

    def test_stream_counts_content_not_role_or_usage(self):
        chunks = [ {'model':'m','choices':[{'delta':{'role':'assistant'}}]},
                   {'model':'m','choices':[{'delta':{'content':'a'}}]},
                   {'model':'m','choices':[{'delta':{'content':'b'}}]},
                   {'model':'m','choices':[],'usage':{'completion_tokens':2}} ]
        response = io.BytesIO((''.join('data: '+json.dumps(x)+'\n\n' for x in chunks)
                              +'data: [DONE]\n\n').encode())
        with patch.object(validation.time, 'monotonic', side_effect=[1.1,1.2]):
            result = validation.read_stream(response, 1.0)
        self.assertEqual(result['content_chunks'], 2)
        self.assertEqual(result['usage']['completion_tokens'], 2)
        self.assertAlmostEqual(result['ttft_ms'], 100)
        self.assertAlmostEqual(result['itl_ms'], 100)

    def test_incomplete_or_error_stream_is_rejected(self):
        with self.assertRaises(RuntimeError):
            validation.read_stream(io.BytesIO(b'data: {"error":"failed"}\n'), 0)
        with self.assertRaises(RuntimeError):
            validation.read_stream(io.BytesIO(b'data: {"choices":[]}\n'), 0)

    def test_reasoning_only_stream_is_valid_for_both_field_names(self):
        for field in ('reasoning', 'reasoning_content'):
            with self.subTest(field=field):
                chunks = [{'model': 'm', 'choices': [{'delta': {field: text}}]}
                          for text in ('one', 'two')]
                data = ''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks)
                with patch.object(validation.time, 'monotonic', side_effect=[1.1, 1.2]):
                    result = validation.read_stream(io.BytesIO((data + 'data: [DONE]\n\n').encode()), 1.0)
                self.assertEqual(result['content_chunks'], 2)
                self.assertEqual(result['model'], 'm')

    def test_mixed_reasoning_and_content_in_one_chunk_counts_once(self):
        chunk = {'model': 'm', 'choices': [{'delta': {'content': 'a', 'reasoning': 'b'}}]}
        data = ('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n').encode()
        result = validation.read_stream(io.BytesIO(data), 0, min_chunks=1)
        self.assertEqual(result['content_chunks'], 1)

    def test_wrong_token_count_is_rejected(self):
        args = types.SimpleNamespace(model='m',input_tokens=128,output_tokens=128,
                                     target='http://example',requests=1,concurrency=1,epp_metrics_target=None)
        response=io.BytesIO(b'')
        sample={'usage':{'completion_tokens':127},'content_chunks':127,'model':'m'}
        with patch.object(validation.urllib.request, 'urlopen', return_value=response), \
             patch.object(validation, 'read_stream', return_value=sample):
            with self.assertRaises(RuntimeError): validation.stream_probe(args)

    def test_http_error_includes_backend_response_body(self):
        args = types.SimpleNamespace(
            model='m', input_tokens=2, output_tokens=2,
            target='http://example', requests=1, concurrency=1,
            epp_metrics_target=None, real_backend=True,
        )
        error = urllib.error.HTTPError(
            'http://example/v1/chat/completions', 400, 'Bad Request', {},
            io.BytesIO(b'{"error":{"message":"invalid model"}}'),
        )
        with patch.object(validation.urllib.request, 'urlopen', side_effect=error):
            with self.assertRaisesRegex(
                RuntimeError, r'HTTP 400.*invalid model'
            ):
                validation.stream_probe(args)

    def test_successful_response_without_epp_activity_is_rejected(self):
        args = types.SimpleNamespace(model='m', input_tokens=2, output_tokens=2,
                                     target='http://example', requests=1, concurrency=1,
                                     epp_metrics_target='http://metrics')
        metric = b'llm_d_epp_scheduler_attempts_total{result="success"} 0\n'
        sample = {'ttft_ms':1,'itl_ms':1,'usage':{'completion_tokens':2},'content_chunks':2,'model':'m'}
        with patch.object(validation.urllib.request,'urlopen',side_effect=[io.BytesIO(metric),io.BytesIO(b''),io.BytesIO(metric)]), \
             patch.object(validation,'read_stream',return_value=sample):
            with self.assertRaisesRegex(RuntimeError,'EPP scheduling activity'):
                validation.stream_probe(args)


class RunnerTests(unittest.TestCase):
    def test_dry_run_has_numeric_order_unique_jobs_and_deadlines(self):
        with tempfile.TemporaryDirectory() as tmp:
            experiments_dir = write_experiments(
                Path(tmp) / "experiments",
                "sim-streaming",
                [8, 16, 32],
                [64, 256, 1024, 2048, 4096, 8192],
            )
            result = subprocess.check_output(['bash',str(ROOT/'scripts/sweep/benchmark_jobs.sh'),
                '--experiments-dir',str(experiments_dir),
                '--name','test','--dry-run'],text=True)
        experiments = re.findall(r'^--- sim-streaming-(\d+)r-(\d+)c ---$',result,re.M)
        expected=[(str(r),str(c)) for r in [8,16,32] for c in [64,256,1024,2048,4096,8192]]
        self.assertEqual(experiments,expected)
        jobs=[next(yaml.safe_load_all(x)) for x in re.findall(r'^apiVersion: batch/v1\n.*?^---$',result,re.M|re.S)]
        self.assertEqual(len(jobs),51)
        self.assertEqual(len({x['metadata']['name'] for x in jobs}),51)
        for job in jobs:
            self.assertEqual(job['spec']['activeDeadlineSeconds'],600)
            self.assertEqual(job['spec']['backoffLimit'],0)
            pod = job['spec']['template']['spec']
            self.assertNotIn('nodeSelector', pod)
            self.assertEqual(pod['containers'][0]['resources'], {
                'requests': {'cpu': '16', 'memory': '32Gi'},
                'limits': {'cpu': '16', 'memory': '32Gi'},
            })
            self.assertEqual(pod['volumes'], [{'name': 'results', 'persistentVolumeClaim': {
                'claimName': 'sim-orchestrator-results',
            }}])
            self.assertEqual([container['name'] for container in pod['containers']], ['guidellm'])
            self.assertTrue(pod['containers'][0]['volumeMounts'][0]['subPath'].endswith('/raw'))
            env = {
                item['name']: item['value']
                for item in job['spec']['template']['spec']['containers'][0]['env']
            }
            self.assertNotIn(
                'validate_backend', json.loads(env['GUIDELLM__SPEC__BACKEND'])
            )

if __name__ == '__main__':
    unittest.main()
