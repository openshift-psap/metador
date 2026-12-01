import argparse
import csv
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch
from sweep import dashboard, telemetry, engine


class MetricAvailabilityTests(unittest.TestCase):
    def test_preflight_waits_for_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = types.SimpleNamespace(api_request=lambda *args: None)
            with patch.object(api, 'api_request', side_effect=[{'result': []}, {'result': [1]}]), patch.object(engine, 'load_script', return_value=api), patch.object(engine.time, 'sleep') as sleep, patch.dict(os.environ, PROMETHEUS_URL='https://example.invalid'):
                engine.Context({"backend": "dynamo-sim"}, Path(tmp)).monitoring({'cpu': 'cpu'})
            self.assertEqual(sleep.call_count, 1)
            self.assertEqual(json.loads((Path(tmp)/'monitoring-preflight.json').read_text())['cpu']['availability'], 'available')

    def test_preflight_empty_after_deadline_is_not_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = types.SimpleNamespace(api_request=lambda *args: {'result': []})
            with patch.object(engine, 'load_script', return_value=api), patch.object(engine.time, 'monotonic', side_effect=[0, 121]), patch.dict(os.environ, PROMETHEUS_URL='https://example.invalid'):
                engine.Context({"backend": "dynamo-sim"}, Path(tmp)).monitoring({'cpu': 'cpu'})
            self.assertEqual(json.loads((Path(tmp)/'monitoring-preflight.json').read_text())['cpu']['availability'], 'not_available')

    def test_api_errors_still_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = types.SimpleNamespace(api_request=lambda *args: None)
            with patch.object(engine, 'load_script', return_value=api), patch.object(api, 'api_request', side_effect=RuntimeError('Forbidden')), patch.dict(os.environ, PROMETHEUS_URL='https://example.invalid'), self.assertRaisesRegex(RuntimeError, 'Forbidden'):
                engine.Context({"backend": "dynamo-sim"}, Path(tmp)).monitoring({'cpu': 'cpu'})

    def test_partial_cpu_memory_samples_remain_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            args=argparse.Namespace(output=Path(tmp)/'resources.csv',decode_deployment='sim-decode',epp_pod_prefix='sim-epp')
            telemetry.write_results(args,{(1.,'sim-decode-pod'):0.}, {(2.,'sim-decode-pod'):5.})
            with args.output.open() as f:
                rows=list(csv.DictReader(f))
            self.assertEqual(rows[0]['cpu_millicores'], '0.000000')
            self.assertEqual(rows[0]['memory_mib'], '')
            self.assertEqual(rows[1]['cpu_millicores'], '')
            self.assertEqual(telemetry.write_results(args,{},{}), 0)

    def test_collection_empty_optional_series_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            args=argparse.Namespace(check=False,url='https://example.invalid',namespace='test',output=Path(tmp)/'resources.csv',decode_deployment='sim-decode',epp_pod_prefix='sim-epp',rate_window='1m')
            with patch.object(telemetry,'parse_args',return_value=args), patch.object(telemetry,'range_query',return_value=[]), patch.dict(os.environ,REQUIRE_DYNAMO_GPU_METRICS='true'):
                self.assertEqual(telemetry.main(),0)
            self.assertEqual(json.loads((Path(tmp)/'telemetry-availability.json').read_text())['gpu_utilization'],'not_available')

    def test_dashboard_preserves_nulls_and_reports_na(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            scenario=base/'test'
            scenario.mkdir()
            (scenario/'pod-resource-usage.csv').write_text('timestamp,component,pod,cpu_millicores,memory_mib\n2026-10-07T00:00:00Z,decode,pod,,5\n')
            record=dict(test='test',configuration='smoke',replicas=1,concurrency=4,input_tokens=128,output_tokens=32)
            samples,warnings=dashboard.parse_resource_samples(base/'report.txt',[record])
            self.assertEqual(warnings,[])
            data=dashboard.build_resource_data(samples,[record],warnings)
            self.assertIsNone(data['summaries'][0]['cpu_mean'])
            self.assertIn('N/A',dashboard.build_resource_summary_table(data))

    def test_dashboard_does_not_warn_when_monitoring_is_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            scenario = base / 'test'
            scenario.mkdir()
            (scenario / 'telemetry-outcome.txt').write_text('disabled\n')
            samples, warnings = dashboard.parse_resource_samples(
                base / 'report.txt', [{'test': 'test'}]
            )
            self.assertEqual(samples, [])
            self.assertEqual(warnings, [])
