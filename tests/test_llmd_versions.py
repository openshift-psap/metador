import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import yaml
from test_gpu_runs import config, gpu
from test_sim_validation import ROOT, orchestrator

VERSIONS=yaml.safe_load((ROOT/'llm-d/versions.yaml').read_text())


class ReleaseTests(unittest.TestCase):
    def test_release_pins_match_submodule_and_upstream_cuda_recipe(self):
        commit=subprocess.check_output(['git','-C',str(ROOT/'vendor/llm-d'),'rev-parse','HEAD'],text=True).strip()
        self.assertEqual(commit,VERSIONS['submodule_commit'])
        recipe=yaml.safe_load((ROOT/'vendor/llm-d/guides/recipes/modelserver/components/images/gpu-vllm/release/kustomization.yaml').read_text())
        image=recipe['images'][0]
        self.assertEqual(f'{image["newName"]}:{image["newTag"]}',VERSIONS['vllm_cuda_image'])
        self.assertEqual(gpu.VERSION,VERSIONS['router_chart'])
        self.assertEqual(orchestrator.VERSION,VERSIONS['router_chart'])

    def test_sim_manifests_follow_release(self):
        kustomize=yaml.safe_load((ROOT/'llm-d/deploy/sim/kustomize/kustomization.yaml').read_text())
        image=kustomize['images'][0]
        self.assertEqual(f'{image["newName"]}:{image["newTag"]}',VERSIONS['inference_sim_image'])
        example=yaml.safe_load((ROOT/'configs/sweeps/llm-d-gpu.sweep.example.yaml').read_text())
        self.assertEqual(example['image'],VERSIONS['vllm_cuda_image'])
        self.assertNotIn('tensor_parallelism',example)
        self.assertNotIn('gpu_node_selector',example)
        self.assertEqual(example['replicas'],['max'])

    def test_sim_and_gpu_use_istio_gateway_mode(self):
        for target, gateway in [
            ('sim', 'llm-d-inference-gateway'),
            ('gpu', 'gpu-inference-gateway'),
        ]:
            values = yaml.safe_load(
                (ROOT/f'llm-d/deploy/{target}/router-values.yaml').read_text()
            )
            self.assertEqual(values['provider']['name'], 'istio')
            self.assertTrue(values['httpRoute']['create'])
            self.assertEqual(values['httpRoute']['inferenceGatewayName'], gateway)
            gateway_file = (
                'base/gateway.yaml' if target == 'gpu' else 'gateway.yaml'
            )
            gateway_path = ROOT/f'llm-d/deploy/{target}'/gateway_file
            manifests = list(yaml.safe_load_all(gateway_path.read_text()))
            self.assertFalse(
                any(manifest['kind'] == 'ConfigMap' for manifest in manifests)
            )
            gateway_manifest = next(
                manifest for manifest in manifests if manifest['kind'] == 'Gateway'
            )
            self.assertEqual(gateway_manifest['spec']['gatewayClassName'], 'istio')
            self.assertNotIn('infrastructure', gateway_manifest['spec'])

    def test_gpu_cache_is_downloaded_and_mounted_by_decode(self):
        pvc = yaml.safe_load(
            (ROOT/'llm-d/deploy/gpu/base/model-cache-pvc.yaml').read_text()
        )
        job = yaml.safe_load(
            (ROOT/'llm-d/deploy/gpu/base/model-download-job.yaml').read_text()
        )
        decode_path = (
            ROOT/'llm-d/deploy/gpu/overlays/aggregated/llm-d-gpu-agg.yaml'
        )
        decode = yaml.safe_load(decode_path.read_text())
        self.assertIn('ReadWriteMany', pvc['spec']['accessModes'])
        job_claims = [
            volume.get('persistentVolumeClaim', {}).get('claimName')
            for volume in job['spec']['template']['spec']['volumes']
        ]
        decode_claims = [
            volume.get('persistentVolumeClaim', {}).get('claimName')
            for volume in decode['spec']['template']['spec']['volumes']
        ]
        self.assertIn('llm-d-model-cache', job_claims)
        self.assertIn('llm-d-model-cache', decode_claims)
        self.assertEqual(
            decode['spec']['template']['spec']['initContainers'][0]['name'],
            'wait-for-model',
        )

    def test_gpu_decode_config_matches_manifest_defaults(self):
        config = yaml.safe_load(
            (ROOT/'llm-d/deploy/gpu/base/config.yaml').read_text()
        )['data']
        manifest = yaml.safe_load(
            (
                ROOT/'llm-d/deploy/gpu/overlays/aggregated/'
                'llm-d-gpu-agg.yaml'
            ).read_text()
        )
        container = manifest['spec']['template']['spec']['containers'][0]
        requests = container['resources']['requests']
        limits = container['resources']['limits']

        self.assertEqual(
            container['args'],
            [
                '--model',
                'MODEL_NAME',
                '--served-model-name',
                'MODEL_NAME',
                '--kv-events-config',
                '{"enable_kv_cache_events":true}',
            ],
        )
        self.assertEqual(config['DECODE_GPU_COUNT'], requests['nvidia.com/gpu'])
        self.assertEqual(config['DECODE_GPU_COUNT'], limits['nvidia.com/gpu'])
        self.assertEqual(config['DECODE_CPU'], requests['cpu'])
        self.assertEqual(config['DECODE_CPU'], limits['cpu'])
        self.assertEqual(config['DECODE_MEMORY_REQUEST'], requests['memory'])
        self.assertEqual(config['DECODE_MEMORY_LIMIT'], limits['memory'])
        self.assertEqual(
            config['DECODE_EPHEMERAL_STORAGE_REQUEST'],
            requests['ephemeral-storage'],
        )
        self.assertEqual(
            config['DECODE_EPHEMERAL_STORAGE_LIMIT'],
            limits['ephemeral-storage'],
        )

    def test_dynamo_gpu_decode_config_matches_manifest_defaults(self):
        config = yaml.safe_load(
            (ROOT/'dynamo/deploy/gpu/base/config.yaml').read_text()
        )['data']

        manifest = yaml.safe_load(
            (
                ROOT/'dynamo/deploy/gpu/overlays/aggregated/'
                'dynamo-gpu-agg.yaml'
            ).read_text()
        )
        component = next(
            item for item in manifest['spec']['components']
            if item['name'] == 'decode'
        )
        container = component['podTemplate']['spec']['containers'][0]
        requests = container['resources']['requests']
        limits = container['resources']['limits']
        removed_arguments = {
            '--tensor-parallel-size',
            '--gpu-memory-utilization',
            '--max-model-len',
            '--enable-prefix-caching',
            '--block-size',
        }

        self.assertTrue(removed_arguments.isdisjoint(container['args']))
        kv_events_index = container['args'].index('--kv-events-config') + 1
        self.assertEqual(
            container['args'][kv_events_index],
            '{"enable_kv_cache_events":true}',
        )
        self.assertEqual(
            config['DECODE_GPU_COUNT'], requests['nvidia.com/gpu']
        )
        self.assertEqual(
            config['DECODE_GPU_COUNT'], limits['nvidia.com/gpu']
        )
        self.assertEqual(config['DECODE_CPU'], requests['cpu'])
        self.assertEqual(config['DECODE_CPU'], limits['cpu'])
        self.assertEqual(config['DECODE_MEMORY_REQUEST'], requests['memory'])
        self.assertEqual(config['DECODE_MEMORY_LIMIT'], limits['memory'])
        self.assertEqual(
            config['DECODE_EPHEMERAL_STORAGE_REQUEST'],
            requests['ephemeral-storage'],
        )
        self.assertEqual(
            config['DECODE_EPHEMERAL_STORAGE_LIMIT'],
            limits['ephemeral-storage'],
        )

    def test_llmd_and_dynamo_resources_are_aligned(self):
        dynamo_sim = yaml.safe_load(
            (ROOT/'dynamo/deploy/sim/sim-agg.yaml').read_text()
        )
        dynamo_gpu = yaml.safe_load(
            (
                ROOT/'dynamo/deploy/gpu/overlays/aggregated/'
                'dynamo-gpu-agg.yaml'
            ).read_text()
        )
        llmd_sim_decode = yaml.safe_load(
            (ROOT/'llm-d/deploy/sim/kustomize/patch-sim-decode.yaml').read_text()
        )
        llmd_sim_router = yaml.safe_load(
            (ROOT/'llm-d/deploy/sim/router-values.yaml').read_text()
        )
        llmd_gpu_decode = yaml.safe_load(
            (
                ROOT/'llm-d/deploy/gpu/overlays/aggregated/'
                'llm-d-gpu-agg.yaml'
            ).read_text()
        )
        llmd_gpu_router = yaml.safe_load(
            (ROOT/'llm-d/deploy/gpu/router-values.yaml').read_text()
        )

        def component_resources(graph, name):
            component = next(
                item for item in graph['spec']['components']
                if item['name'] == name
            )
            return component['podTemplate']['spec']['containers'][0]['resources']

        simulator_decode_resources = {
            'requests': {'cpu': '2', 'memory': '2Gi'},
            'limits': {'cpu': '2', 'memory': '2Gi'},
        }
        self.assertEqual(
            component_resources(dynamo_sim, 'decode'),
            simulator_decode_resources,
        )
        self.assertEqual(
            llmd_sim_decode['spec']['template']['spec']['containers'][0][
                'resources'
            ],
            simulator_decode_resources,
        )
        self.assertEqual(
            component_resources(dynamo_sim, 'epp'),
            llmd_sim_router['router']['epp']['resources'],
        )
        self.assertEqual(
            component_resources(dynamo_sim, 'decode'),
            llmd_sim_decode['spec']['template']['spec']['containers'][0][
                'resources'
            ],
        )
        self.assertEqual(
            component_resources(dynamo_gpu, 'epp'),
            llmd_gpu_router['router']['epp']['resources'],
        )
        self.assertEqual(
            component_resources(dynamo_gpu, 'decode'),
            llmd_gpu_decode['spec']['template']['spec']['containers'][0][
                'resources'
            ],
        )




if __name__=='__main__': unittest.main()
