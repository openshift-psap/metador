import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('prom', ROOT/'scripts/sweep/telemetry.py')
prom = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prom)


class OrchestratorTests(unittest.TestCase):
    def test_prepared_job_cannot_launch_benchmarks(self):
        job = yaml.safe_load((ROOT / "orchestrator/job.yaml").read_text())
        self.assertTrue(job['spec']['suspend'])
        self.assertEqual(job['spec']['backoffLimit'], 0)
        pod = job['spec']['template']['spec']
        self.assertEqual(pod['restartPolicy'], 'Never')
        self.assertEqual(pod['serviceAccountName'], 'sim-orchestrator')
        self.assertTrue(any('persistentVolumeClaim' in v for v in pod['volumes']))

    def test_monitoring_reads_rotating_token_for_each_request(self):
        import io
        seen = []
        def open_request(request, **kwargs):
            seen.append(request.get_header('Authorization'))
            return io.StringIO(json.dumps({'status':'success','data':{'result':[]}}))
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp)/'token'
            with patch.dict(os.environ, {'PROMETHEUS_TOKEN_FILE':str(token)}), \
                 patch.object(prom.urllib.request, 'urlopen', side_effect=open_request):
                for value in ['first', 'rotated']:
                    token.write_text(value)
                    prom.api_request('https://example.invalid','query',{'query':'up'},False)
        self.assertEqual(seen, ['Bearer first','Bearer rotated'])
