import copy
import io
import json
from pathlib import Path
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch
import yaml
from test_sim_validation import ROOT, load, validation, write_experiments

from sweep.helpers import maximum_replicas

gpu = load('gpu','scripts/sweep/backend_llmd_gpu.py')
prom = load('prom','scripts/sweep/telemetry.py')


def config():
    c=yaml.safe_load((ROOT/'configs/sweeps/llm-d-gpu.sweep.example.yaml').read_text())
    c.update(model='google/gemma-4-26b-it',
        image='registry.example/rhaiis@sha256:1234',
        model_cache_pvc='models',router_node='cpu-router')
    c['backend']='llm-d-gpu'
    return c


def decode_deployment(node_selector=None):
    return {
        'spec': {'template': {'spec': {
            'nodeSelector': node_selector or {'gpu-pool': 'h100'},
            'tolerations': [],
            'containers': [{'resources': {'requests': {
                'nvidia.com/gpu': '1', 'cpu': '8', 'memory': '16Gi',
            }}}],
        }}},
    }


class GpuTests(unittest.TestCase):
    def test_render_only_manages_gateway_objects_and_router_variants(self):
        for variant in ['default','no-limits']:
            values,objects=gpu.render(config(),variant)
            self.assertEqual(len(objects),2)
            self.assertFalse(any(x['kind']=='Deployment' for x in objects))
            self.assertFalse(any(x['kind']=='ConfigMap' for x in objects))
            gateway = next(x for x in objects if x['kind']=='Gateway')
            self.assertNotIn('infrastructure', gateway['spec'])
            self.assertEqual(values['router']['inferencePool']['failureMode'],'FailClose')
            self.assertEqual(values['provider']['name'],'istio')
            self.assertEqual(values['router']['modelServers']['matchLabels'],{
                'experiment.psap.redhat.com/run':'gpu',
                'llm-d.ai/role':'decode',
            })
            if variant=='no-limits':
                self.assertEqual(
                    values['router']['epp']['resources']['requests'],
                    {'cpu':'8','memory':'16Gi'},
                )
                self.assertEqual(
                    values['router']['epp']['resources']['limits'],
                    {'cpu':None,'memory':None},
                )
            else:
                self.assertEqual(values['router']['epp']['resources'],{
                    'requests':{'cpu':'8','memory':'16Gi'},
                    'limits':{'cpu':'8','memory':'16Gi'},
                })

    def test_removed_deployment_parameters_are_rejected(self):
        path = None
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.yaml'
            c = config()
            c['model_cpu'] = '8'
            path.write_text(yaml.safe_dump(c))
            with self.assertRaisesRegex(ValueError, 'unsupported llm-d GPU'):
                gpu.checked_config(path)

    def test_maximum_accounts_for_other_gpu_and_memory_requests(self):
        def node(name,memory):
            return {'metadata':{'name':name,'labels':{'gpu-pool':'h100'}},'spec':{},'status':{'conditions':[{'type':'Ready','status':'True'}],
                'allocatable':{'nvidia.com/gpu':'4','cpu':'64','memory':memory}}}
        nodes=[node('a','512Gi'),node('b','128Gi'),node('tainted','512Gi')]
        nodes[2]['spec']['taints']=[{'key':'reserved','effect':'NoSchedule'}]
        other={'metadata':{'namespace':'other','labels':{}},'status':{'phase':'Running'},'spec':{'nodeName':'a','containers':[
            {'resources':{'requests':{'nvidia.com/gpu':'2','cpu':'16','memory':'96Gi'}}}]}}
        own=copy.deepcopy(other); own['metadata']={'namespace':'llm-d-gpu','labels':{'experiment.psap.redhat.com/run':'gpu'}}
        capacity = gpu.deployment_capacity_config(config(), decode_deployment())
        count,slots=maximum_replicas(capacity,nodes,[other,own])
        self.assertEqual(count,6)
        self.assertEqual([x['replicas'] for x in slots],[2,4])

    def test_rwo_cache_requires_single_host_and_public_model_needs_no_secret(self):
        pvc={'spec':{'accessModes':['ReadWriteOnce']}}
        with self.assertRaisesRegex(ValueError,'pinned to one hostname'):
            gpu.validate_model_cache(pvc, {'gpu-pool':'h100'})
        gpu.validate_model_cache(pvc, {'kubernetes.io/hostname':'test-gpu'})

    def test_capacity_settings_come_from_decode_deployment(self):
        capacity = gpu.deployment_capacity_config(
            config(), decode_deployment({'nvidia.com/gpu.product':'NVIDIA-H200'})
        )
        self.assertEqual(capacity['tensor_parallelism'],1)
        self.assertEqual(capacity['model_cpu'],'8')
        self.assertEqual(capacity['model_memory'],str(16 * 1024**3))
        self.assertEqual(
            capacity['gpu_node_selector'],
            {'nvidia.com/gpu.product':'NVIDIA-H200'},
        )

    def test_capacity_settings_follow_gpu_manifest_requests(self):
        deployment = yaml.safe_load(
            (
                ROOT / 'llm-d/deploy/gpu/overlays/aggregated/'
                'llm-d-gpu-agg.yaml'
            ).read_text()
        )
        capacity = gpu.deployment_capacity_config(config(), deployment)
        self.assertEqual(capacity['model_cpu'], '16')
        self.assertEqual(capacity['model_memory'], str(128 * 1024**3))

    def test_real_backend_accepts_eos_and_does_not_send_ignore_eos(self):
        args=types.SimpleNamespace(real_backend=True,model='m',input_tokens=4,output_tokens=128,target='http://example',
                                   requests=1,concurrency=1,epp_metrics_target=None)
        sample={'usage':{'completion_tokens':1},'content_chunks':1,'model':'m','ttft_ms':1,'itl_ms':None}
        with patch.object(validation.urllib.request,'urlopen',return_value=io.BytesIO(b'')) as urlopen, \
             patch.object(validation,'read_stream',return_value=sample):
            result=validation.stream_probe(args)
        body=json.loads(urlopen.call_args.args[0].data)
        self.assertNotIn('ignore_eos',body)
        self.assertEqual(result['requests'],1)
        self.assertIsNone(result['itl_ms'])

    def test_control_plane_uses_gpu_resource_names_and_rejects_wrong_pool(self):
        args=types.SimpleNamespace(namespace='llm-d-gpu',gateway='gpu-inference-gateway',route='gpu',pool='gpu',
                                   decode_deployment='gpu-decode',epp_deployment='gpu-epp')
        def conditions(names):
            return [{'type':x,'status':'True','observedGeneration':1} for x in names]
        gateway={'metadata':{'generation':1},'status':{'conditions':conditions(['Accepted','Programmed'])}}
        route={'metadata':{'generation':1},'spec':{'rules':[{'backendRefs':[{'kind':'InferencePool','name':'gpu'}]}]},
               'status':{'parents':[{'parentRef':{'name':args.gateway},'conditions':conditions(['Accepted','ResolvedRefs'])}]}}
        pool={'spec':{'endpointPickerRef':{'failureMode':'FailClose'}}}
        deployment={'metadata':{'generation':1},'spec':{'replicas':1},'status':{'observedGeneration':1,'readyReplicas':1}}
        with patch.object(validation,'kube',side_effect=[json.dumps(x) for x in [gateway,route,pool,deployment,deployment]]) as kube:
            validation.check_control_plane(args)
        self.assertIn((args,'get','inferencepool','gpu','-o','json'),[x.args for x in kube.call_args_list])
        route['spec']['rules'][0]['backendRefs'][0]['name']='other'
        with patch.object(validation,'kube',side_effect=[json.dumps(gateway),json.dumps(route)]):
            with self.assertRaisesRegex(RuntimeError,'selected InferencePool'):
                validation.check_control_plane(args)


    def test_selected_matrix_keeps_runner_safety_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            experiments_dir = write_experiments(
                Path(tmp) / "experiments", "sim-streaming", [32], [64]
            )
            output=subprocess.check_output(['bash',str(ROOT/'scripts/sweep/benchmark_jobs.sh'),'--experiments-dir',str(experiments_dir),
                '--name','gpu-test','--model-name','google/gemma-4-26b-it','--replicas','32','--concurrencies','64',
                '--job-timeout-seconds','14400','--rollout-timeout-seconds','3600','--dry-run'],text=True)
        self.assertIn('--- sim-streaming-32r-64c ---',output)
        self.assertNotIn('--- sim-streaming-8r-',output)
        self.assertIn('activeDeadlineSeconds: 14400',output)
        self.assertIn('backoffLimit: 0',output)

    def test_dcgm_query_accepts_exported_workload_namespace(self):
        query=prom.gpu_query('DCGM_FI_DEV_FB_USED','llm-d-gpu-validation')
        self.assertEqual(query,'DCGM_FI_DEV_FB_USED{namespace="llm-d-gpu-validation"} or DCGM_FI_DEV_FB_USED{exported_namespace="llm-d-gpu-validation"}')

    def test_gpu_gateway_classification_uses_configured_name(self):
        args=types.SimpleNamespace(epp_pod_prefix='gpu-epp',decode_deployment='gpu-decode')
        self.assertEqual(prom.component_for_pod(args,'gpu-inference-gateway-istio-abc'),'gateway')
        self.assertEqual(prom.component_for_pod(args,'gpu-decode-abc'),'decode')


if __name__=='__main__': unittest.main()
