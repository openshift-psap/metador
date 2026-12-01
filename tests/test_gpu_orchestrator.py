import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import yaml
from test_gpu_runs import config, gpu
from test_sim_validation import ROOT, load

import sweep.runtime as sweep_runtime

prepare = load('prepare_gpu_job', 'scripts/sweep-orchestrator.py')


class GpuOrchestratorTests(unittest.TestCase):

    def test_cluster_setting_discovery_reports_green_info_steps(self):
        with (
            patch.object(prepare, 'discover_fs_group', return_value=(1000, 'test')),
            patch.object(prepare, 'discover_run_as_user', return_value=(1001, 'test')),
            patch.object(
                prepare,
                'discover_storage_class',
                return_value=('rwx', 'test'),
            ),
            patch.object(prepare, 'info') as info,
        ):
            settings = prepare.discover_cluster_settings({
                'namespace': 'test',
                'release': 'test',
            })
        self.assertEqual(settings, (1000, 1001, 'rwx', None))
        self.assertEqual(
            [item.args[0] for item in info.call_args_list],
            [
                'Discovering fsGroup for namespace test...',
                'Discovered fsGroup: 1000 (test)',
                'Discovering runAsUser for namespace test...',
                'Discovered runAsUser: 1001 (test)',
                'Discovering StorageClass for namespace test...',
                'Discovered StorageClass: rwx (test)',
            ],
        )

    def test_existing_workflow_is_exposed_by_prepare_subcommand(self):
        arguments = prepare.build_parser().parse_args([
            'prepare',
            '--config', 'run.yaml',
            '--image', 'registry.example/orchestrator:test',
            '--run-id', 'run-001',
            '--kubeconfig', 'cluster.yaml',
            '--output', 'bundle.yaml',
        ])
        self.assertEqual(arguments.command, 'prepare')
        self.assertIs(arguments.handler, prepare.run_prepare)
        self.assertEqual(arguments.config, Path('run.yaml'))
        self.assertEqual(arguments.output, Path('bundle.yaml'))

        with self.assertRaises(SystemExit):
            prepare.build_parser().parse_args([
                'prepare',
                '--config', 'run.yaml',
                '--image', 'registry.example/orchestrator:test',
                '--run-id', 'run-001',
                '--kubeconfig', 'cluster.yaml',
                '--output', 'bundles',
            ])

        with self.assertRaises(SystemExit):
            prepare.build_parser().parse_args([
                'prepare',
                '--config', 'run.yaml',
                '--image', 'registry.example/orchestrator:test',
                '--run-id', 'run-001',
            ])

        deploy = prepare.build_parser().parse_args([
            'deploy',
            '--manifest', 'sweep-job.yaml',
            '--kubeconfig', 'cluster.yaml',
        ])
        self.assertEqual(deploy.command, 'deploy')
        self.assertIs(deploy.handler, prepare.run_deploy)
        self.assertEqual(deploy.manifest, Path('sweep-job.yaml'))

        start = prepare.build_parser().parse_args([
            'start',
            '--manifest', 'sweep-job.yaml',
            '--kubeconfig', 'cluster.yaml',
        ])
        self.assertEqual(start.command, 'start')
        self.assertIs(start.handler, prepare.run_start)
        self.assertEqual(start.manifest, Path('sweep-job.yaml'))

        logs = prepare.build_parser().parse_args([
            'logs',
            '--manifest', 'sweep-job.yaml',
            '--kubeconfig', 'cluster.yaml',
        ])
        self.assertEqual(logs.command, 'logs')
        self.assertIs(logs.handler, prepare.run_logs)
        self.assertEqual(logs.manifest, Path('sweep-job.yaml'))

        status = prepare.build_parser().parse_args([
            'status',
            '--manifest', 'sweep-job.yaml',
            '--kubeconfig', 'cluster.yaml',
        ])
        self.assertEqual(status.command, 'status')
        self.assertIs(status.handler, prepare.run_status)
        self.assertEqual(status.manifest, Path('sweep-job.yaml'))

        stop = prepare.build_parser().parse_args([
            'stop',
            '--manifest', 'sweep-job.yaml',
            '--kubeconfig', 'cluster.yaml',
        ])
        self.assertEqual(stop.command, 'stop')
        self.assertIs(stop.handler, prepare.run_stop)
        self.assertEqual(stop.manifest, Path('sweep-job.yaml'))

        undeploy = prepare.build_parser().parse_args([
            'undeploy',
            '--manifest', 'sweep-job.yaml',
            '--kubeconfig', 'cluster.yaml',
        ])
        self.assertEqual(undeploy.command, 'undeploy')
        self.assertIs(undeploy.handler, prepare.run_undeploy)
        self.assertEqual(undeploy.manifest, Path('sweep-job.yaml'))

    def test_lifecycle_commands_manage_the_orchestrator_job(self):
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / 'sweep-job.yaml'
            manifest.write_text(yaml.safe_dump_all([
                {
                    'apiVersion': 'v1',
                    'kind': 'ConfigMap',
                    'metadata': {'name': 'sweep-config', 'namespace': 'test'},
                },
                {
                    'apiVersion': 'batch/v1',
                    'kind': 'Job',
                    'metadata': {
                        'name': 'sweep-run-001',
                        'namespace': 'test',
                        'labels': {
                            'app.kubernetes.io/managed-by': 'sweep-orchestrator',
                            'experiment.psap.redhat.com/orchestrator-run-id':
                                'run-001',
                        },
                    },
                    'spec': {'suspend': True},
                },
            ]))
            arguments = type('Arguments', (), {
                'manifest': manifest,
                'kubeconfig': Path('cluster.yaml'),
            })()
            with (
                patch.object(prepare.subprocess, 'run') as deploy_run,
                patch.object(prepare, 'kubectl_json', return_value=None),
                patch.object(prepare, 'info') as deploy_info,
            ):
                prepare.run_deploy(arguments)
            with (
                patch.object(prepare.subprocess, 'run') as start_run,
                patch.object(prepare, 'info') as start_info,
            ):
                prepare.run_start(arguments)
            with (
                patch.object(prepare.subprocess, 'run') as logs_run,
                patch.object(prepare, 'info') as logs_info,
            ):
                logs_run.return_value.returncode = 0
                logs_run.return_value.stderr = ''
                prepare.run_logs(arguments)
            with (
                patch.object(prepare.subprocess, 'run') as stop_run,
                patch.object(prepare, 'info') as stop_info,
            ):
                prepare.run_stop(arguments)
            with (
                patch.object(prepare.subprocess, 'run') as undeploy_run,
                patch.object(prepare, 'info') as undeploy_info,
            ):
                prepare.run_undeploy(arguments)
        self.assertEqual(
            [item.args[0] for item in deploy_run.call_args_list],
            [
                [
                    'kubectl', '--kubeconfig', 'cluster.yaml',
                    'apply', '-f', '-',
                ],
                [
                    'kubectl', '--kubeconfig', 'cluster.yaml',
                    'create', '-f', '-',
                ],
            ],
        )
        self.assertEqual(
            [item.args[0] for item in start_run.call_args_list],
            [
                [
                    'kubectl', '--kubeconfig', 'cluster.yaml', '-n', 'test',
                    'patch', 'job', 'sweep-run-001', '--type=merge', '-p',
                    '{"spec":{"suspend":false}}',
                ],
            ],
        )
        self.assertEqual(
            [item.args[0] for item in logs_run.call_args_list],
            [
                [
                    'kubectl', '--kubeconfig', 'cluster.yaml', '-n', 'test',
                    'logs', '-f', 'job/sweep-run-001', '--container',
                    'orchestrator',
                ],
            ],
        )
        self.assertEqual(
            [item.args[0] for item in stop_run.call_args_list],
            [
                [
                    'kubectl', '--kubeconfig', 'cluster.yaml', '-n', 'test',
                    'patch', 'job', 'sweep-run-001', '--type=merge', '-p',
                    '{"spec":{"suspend":true}}',
                ],
            ],
        )
        self.assertEqual(
            [item.args[0] for item in undeploy_run.call_args_list],
            [
                [
                    'kubectl', '--kubeconfig', 'cluster.yaml', '-n', 'test',
                    'delete', 'jobs', '--selector',
                    'app.kubernetes.io/managed-by=sweep-orchestrator,'
                    'experiment.psap.redhat.com/orchestrator-run-id=run-001',
                    '--ignore-not-found', '--cascade=foreground', '--wait=true',
                ],
                [
                    'kubectl', '--kubeconfig', 'cluster.yaml',
                    'delete', '-f', str(manifest), '--ignore-not-found',
                ],
            ],
        )
        self.assertTrue(all(item.kwargs == {
            'cwd': prepare.ROOT,
            'check': True,
        } for item in (
            start_run.call_args_list
            + stop_run.call_args_list
            + undeploy_run.call_args_list
        )))
        self.assertTrue(all(item.kwargs == {
            'cwd': prepare.ROOT,
            'text': True,
            'stderr': subprocess.PIPE,
        } for item in logs_run.call_args_list))
        self.assertTrue(all(
            item.kwargs['cwd'] == prepare.ROOT
            and item.kwargs['check'] is True
            and item.kwargs['text'] is True
            and isinstance(item.kwargs['input'], str)
            for item in deploy_run.call_args_list
        ))
        self.assertEqual(
            [item.args[0] for item in deploy_info.call_args_list],
            [f'Deployed orchestrator manifest: {manifest}'],
        )
        self.assertEqual(
            [item.args[0] for item in start_info.call_args_list],
            ['Started benchmark Job: test/sweep-run-001'],
        )
        self.assertEqual(
            [item.args[0] for item in logs_info.call_args_list],
            ['Streaming benchmark Job logs: test/sweep-run-001'],
        )
        self.assertEqual(
            [item.args[0] for item in stop_info.call_args_list],
            ['Stopped benchmark Job: test/sweep-run-001'],
        )
        self.assertEqual(
            [item.args[0] for item in undeploy_info.call_args_list],
            [f'Undeployed all resources in manifest: {manifest}'],
        )

    def test_logs_retry_while_orchestrator_container_is_initializing(self):
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / 'sweep-job.yaml'
            manifest.write_text(yaml.safe_dump({
                'apiVersion': 'batch/v1',
                'kind': 'Job',
                'metadata': {'name': 'sweep-run-001', 'namespace': 'test'},
            }))
            arguments = type('Arguments', (), {
                'manifest': manifest,
                'kubeconfig': Path('cluster.yaml'),
            })()
            initializing = subprocess.CompletedProcess(
                [],
                1,
                stderr=(
                    'container "orchestrator" in pod "sweep-run-001-abc" '
                    'is waiting to start: PodInitializing'
                ),
            )
            running = subprocess.CompletedProcess([], 0, stderr='')
            with (
                patch.object(
                    prepare.subprocess,
                    'run',
                    side_effect=[initializing, initializing, running],
                ) as logs_run,
                patch.object(prepare.time, 'sleep') as sleep,
                patch.object(prepare, 'warning') as warning,
                patch.object(prepare, 'info'),
            ):
                prepare.run_logs(arguments)

        self.assertEqual(logs_run.call_count, 3)
        self.assertEqual(
            [item.args[0] for item in sleep.call_args_list],
            [prepare.LOG_RETRY_DELAY_SECONDS, prepare.LOG_RETRY_DELAY_SECONDS],
        )
        self.assertEqual(warning.call_count, 2)

    def test_status_reports_state_and_prints_logs_only_for_terminal_jobs(self):
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / 'sweep-job.yaml'
            manifest.write_text(yaml.safe_dump({
                'apiVersion': 'batch/v1',
                'kind': 'Job',
                'metadata': {'name': 'sweep-run-001', 'namespace': 'test'},
            }))
            arguments = type('Arguments', (), {
                'manifest': manifest,
                'kubeconfig': Path('cluster.yaml'),
            })()
            for condition, expected, command_count in (
                (None, 'in-progress', 1),
                ('Complete', 'completed', 1),
                ('Failed', 'Errored', 2),
            ):
                conditions = [] if condition is None else [{
                    'type': condition,
                    'status': 'True',
                }]
                job_status = {
                    'conditions': conditions,
                    'active': 1 if expected == 'in-progress' else 0,
                    'succeeded': 1 if expected == 'completed' else 0,
                    'failed': 1 if expected == 'Errored' else 0,
                }
                response = subprocess.CompletedProcess(
                    [],
                    0,
                    json.dumps({'status': job_status}),
                    '',
                )
                side_effect = [response]
                if command_count == 2:
                    side_effect.append(subprocess.CompletedProcess([], 0))
                with (
                    patch.object(
                        prepare.subprocess,
                        'run',
                        side_effect=side_effect,
                    ) as run,
                    patch.object(prepare, 'info') as info,
                ):
                    self.assertEqual(prepare.run_status(arguments), expected)
                self.assertEqual(run.call_count, command_count)
                status_message = (
                    f'Benchmark Job status: {expected} '
                    f'(namespace=test, job=sweep-run-001, '
                    f'active={job_status["active"]}, '
                    f'succeeded={job_status["succeeded"]}, '
                    f'failed={job_status["failed"]})'
                )
                info.assert_any_call(status_message)
                if expected == 'completed':
                    logs_command = [
                        prepare.sys.executable,
                        str(Path(prepare.__file__).resolve()),
                        'logs',
                        '--manifest', str(manifest.resolve()),
                        '--kubeconfig', str(Path('cluster.yaml').resolve()),
                    ]
                    info.assert_any_call(
                        f'Run for more details: {prepare.shlex.join(logs_command)}'
                    )
                    self.assertEqual(info.call_count, 2)
                else:
                    self.assertEqual(info.call_count, 1)
                if command_count == 2:
                    self.assertEqual(
                        run.call_args_list[1].args[0][-2:],
                        ['logs', 'job/sweep-run-001'],
                    )

    def test_deploy_refuses_to_mutate_an_existing_job(self):
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / 'sweep-job.yaml'
            manifest.write_text(yaml.safe_dump({
                'apiVersion': 'batch/v1',
                'kind': 'Job',
                'metadata': {'name': 'sweep-run-001', 'namespace': 'test'},
            }))
            arguments = type('Arguments', (), {
                'manifest': manifest,
                'kubeconfig': Path('cluster.yaml'),
            })()
            with (
                patch.object(prepare, 'kubectl_json', return_value={'kind': 'Job'}),
                patch.object(prepare.subprocess, 'run') as run,
                self.assertRaisesRegex(ValueError, 'pod templates are immutable'),
            ):
                prepare.run_deploy(arguments)
        run.assert_not_called()

    def test_prepare_writes_bundle_beside_config_or_to_requested_directory(self):
        base = {
            'config': Path('/configs/run.yaml'),
            'image': 'registry.example/orchestrator:test',
            'platform': 'linux/amd64',
            'run_id': 'run-001',
            'job_name': 'sweep-run-001',
            'kubeconfig': None,
            'resume': False,
            'enable_monitoring': False,
        }
        objects = [{'apiVersion': 'v1', 'kind': 'List', 'items': []}]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for supplied, expected in (
                (None, root / 'config/orchestrator/sweep-job.yaml'),
                (root / 'custom-name.yaml', root / 'custom-name.yaml'),
            ):
                arguments = type('Arguments', (), {
                    **base,
                    'config': root / 'config/run.yaml',
                    'output': supplied,
                })()
                with (
                    patch.object(prepare, 'checked_config', return_value={'release': 'test'}),
                    patch.object(
                        prepare,
                        'ensure_job_absent',
                        return_value='sweep-run-001',
                    ),
                    patch.object(
                        prepare,
                        'discover_cluster_settings',
                        return_value=(1000, 1000, 'storage', None),
                    ),
                    patch.object(prepare, 'build_and_push', return_value='image@sha256:digest'),
                    patch.object(prepare, 'run_directory_exists', return_value=False),
                    patch.object(prepare, 'render', return_value=objects),
                    patch('builtins.print') as output_message,
                ):
                    output = prepare.run_prepare(arguments)
                self.assertEqual(output, expected)
                self.assertTrue(output.is_file())
                output_message.assert_any_call(
                    f'{prepare.GREEN}Deploy and start the following manifest '
                    f'file to run the benchmark for this configuration: '
                    f'{expected}{prepare.RESET}'
                )

    def test_prepare_rejects_existing_run_without_resume(self):
        arguments = type('Arguments', (), {
            'config': Path('/configs/run.yaml'),
            'image': 'registry.example/orchestrator:test',
            'platform': 'linux/amd64',
            'run_id': 'run-001',
            'job_name': None,
            'kubeconfig': Path('cluster.yaml'),
            'resume': False,
            'enable_monitoring': False,
            'output': None,
        })()
        with (
            patch.object(
                prepare,
                'checked_config',
                return_value={'namespace': 'test', 'release': 'test'},
            ),
            patch.object(
                prepare,
                'ensure_job_absent',
                return_value='test-orchestrator-run-001',
            ),
            patch.object(
                prepare,
                'discover_cluster_settings',
                return_value=(1000, 1001, 'storage', None),
            ),
            patch.object(
                prepare,
                'build_and_push',
                return_value='image@sha256:digest',
            ) as build,
            patch.object(prepare, 'run_directory_exists', return_value=True),
            patch.object(prepare, 'warning') as warning,
            patch.object(prepare, 'render') as render,
            self.assertRaisesRegex(ValueError, 'Refusing to overwrite'),
        ):
            prepare.run_prepare(arguments)
        self.assertIn('different --run-id', warning.call_args.args[0])
        self.assertIn('--resume', warning.call_args.args[0])
        build.assert_not_called()
        render.assert_not_called()

    def test_prepare_job_collision_prints_delete_command(self):
        config = {'namespace': 'test', 'release': 'release'}
        with (
            patch.object(prepare, 'kubectl_json', return_value={'kind': 'Job'}),
            patch.object(prepare, 'error') as error,
            self.assertRaisesRegex(ValueError, 'Job already exists'),
        ):
            prepare.ensure_job_absent(
                config,
                'run-001',
                'custom-job',
                Path('/tmp/cluster.yaml'),
            )
        message = error.call_args.args[0]
        self.assertIn('test/custom-job already exists', message)
        self.assertIn('different Job name with --job-name', message)
        self.assertIn(
            'kubectl --kubeconfig /tmp/cluster.yaml -n test delete job custom-job',
            message,
        )

    def test_run_directory_inspection_uses_read_only_results_pvc(self):
        config = {'namespace': 'test', 'release': 'release'}
        responses = [
            {
                'metadata': {
                    'annotations': {
                        'experiment.psap.redhat.com/orchestrator-image':
                            'registry/prior@sha256:old'
                    }
                },
                'status': {'phase': 'Bound'},
            },
            {
                'items': [
                    {
                        'spec': {
                            'nodeName': 'worker-1',
                            'volumes': [
                                {
                                    'persistentVolumeClaim': {
                                        'claimName': 'release-orchestrator-results'
                                    }
                                }
                            ],
                        }
                    }
                ]
            },
        ]
        completed = subprocess.CompletedProcess([], 0, '', '')
        logs = subprocess.CompletedProcess([], 0, 'exists\n', '')
        with (
            patch.object(prepare, 'kubectl_json', side_effect=responses),
            patch.object(
                prepare.subprocess,
                'run',
                side_effect=[completed, completed, logs, completed],
            ) as run,
        ):
            exists = prepare.run_directory_exists(
                config,
                'run-001',
                'registry/image@sha256:digest',
                1000,
                1001,
                Path('cluster.yaml'),
            )
        self.assertTrue(exists)
        manifest = json.loads(run.call_args_list[0].kwargs['input'])
        self.assertEqual(
            manifest['spec']['containers'][0]['env'],
            [{'name': 'SWEEP_RUN_ID', 'value': 'run-001'}],
        )
        self.assertEqual(
            manifest['spec']['containers'][0]['image'],
            'registry/prior@sha256:old',
        )
        self.assertTrue(
            manifest['spec']['containers'][0]['volumeMounts'][0]['readOnly']
        )
        self.assertTrue(
            manifest['spec']['volumes'][0]['persistentVolumeClaim']['readOnly']
        )
        self.assertEqual(
            manifest['spec']['nodeSelector'],
            {'kubernetes.io/hostname': 'worker-1'},
        )
        self.assertEqual(
            run.call_args_list[-1].args[0][-5:],
            [
                'delete', 'pod', manifest['metadata']['name'],
                '--ignore-not-found', '--wait=false',
            ],
        )

    def test_missing_results_pvc_reports_that_deployment_will_create_it(self):
        config = {'namespace': 'test', 'release': 'release'}
        with (
            patch.object(prepare, 'kubectl_json', return_value=None),
            patch.object(prepare, 'info') as info,
            patch.object(prepare.subprocess, 'run') as run,
        ):
            exists = prepare.run_directory_exists(
                config,
                'run-001',
                'registry/image:test',
                1000,
                1001,
            )
        self.assertFalse(exists)
        info.assert_called_once_with(
            'Results PVC test/release-orchestrator-results does not exist; '
            "deployment will create it. Run ID 'run-001' is available."
        )
        run.assert_not_called()

    def test_discovers_fs_group_from_namespace_annotations(self):
        namespace = {
            'metadata': {'annotations': {
                'openshift.io/sa.scc.supplemental-groups': '1001010000/10000'
            }}
        }
        with patch.object(prepare, 'kubectl_json', return_value=namespace):
            value, source = prepare.discover_fs_group('test')
        self.assertEqual(value, 1001010000)
        self.assertEqual(source, 'openshift.io/sa.scc.supplemental-groups')

    def test_fs_group_falls_back_to_uid_range_and_rejects_missing_ranges(self):
        namespace = {'metadata': {'annotations': {
            'openshift.io/sa.scc.uid-range': '1001020000/10000'
        }}}
        with patch.object(prepare, 'kubectl_json', return_value=namespace):
            self.assertEqual(prepare.discover_fs_group('test')[0], 1001020000)
        with patch.object(
            prepare,
            'kubectl_json',
            side_effect=[{'metadata': {'annotations': {}}}, {'items': []}],
        ), self.assertRaisesRegex(RuntimeError, 'no admitted pod'):
            prepare.discover_fs_group('test')

    def test_fs_group_falls_back_to_an_admitted_pod_identity(self):
        namespace = {'metadata': {'annotations': {}}}
        pods = {'items': [{
            'metadata': {'name': 'worker-1'},
            'status': {'containerStatuses': [{
                'user': {'linux': {'gid': 0, 'uid': 1000}}
            }]},
        }]}
        with patch.object(prepare, 'kubectl_json', side_effect=[namespace, pods]):
            self.assertEqual(
                prepare.discover_fs_group('test'),
                (1000, 'admitted pod worker-1'),
            )

    def test_discovers_run_as_user_from_annotation_or_admitted_pod(self):
        namespace = {'metadata': {'annotations': {
            'openshift.io/sa.scc.uid-range': '1001030000/10000'
        }}}
        with patch.object(prepare, 'kubectl_json', return_value=namespace):
            self.assertEqual(
                prepare.discover_run_as_user('test'),
                (1001030000, 'openshift.io/sa.scc.uid-range'),
            )

        namespace = {'metadata': {'annotations': {}}}
        pods = {'items': [{
            'metadata': {'name': 'worker-1'},
            'status': {'containerStatuses': [{
                'user': {'linux': {'gid': 0, 'uid': 1000}}
            }]},
        }]}
        with patch.object(prepare, 'kubectl_json', side_effect=[namespace, pods]):
            self.assertEqual(
                prepare.discover_run_as_user('test'),
                (1000, 'admitted pod worker-1'),
            )

    def test_storage_class_reuses_pvc_or_discovers_newest_default(self):
        pvc = {'spec': {'storageClassName': 'existing-class', 'accessModes': ['ReadWriteMany']}}
        with patch.object(prepare, 'kubectl_json', return_value=pvc) as kube:
            self.assertEqual(
                prepare.discover_storage_class('test', 'sim-orchestrator'),
                ('existing-class', 'existing PVC'),
            )
            self.assertEqual(kube.call_count, 1)

        classes = {'items': [
            {'metadata': {'name': 'old', 'creationTimestamp': '2026-01-01',
                          'annotations': {'storageclass.kubernetes.io/is-default-class': 'true'}}},
            {'metadata': {'name': 'new', 'creationTimestamp': '2026-02-01',
                          'annotations': {'storageclass.kubernetes.io/is-default-class': 'true'}}},
        ]}
        with patch.object(prepare, 'kubectl_json', side_effect=[None, classes]):
            self.assertEqual(
                prepare.discover_storage_class('test', 'sim-orchestrator'),
                ('new', 'cluster default'),
            )

    def test_discovers_monitoring_ca_for_cross_namespace_copy(self):
        c = {**config(), 'monitoring': {
            'url': 'https://prometheus.monitoring.svc:9090',
            'ca_configmap': 'prometheus-ca',
            'ca_configmap_namespace': 'monitoring',
            'token_file': '',
        }}
        with patch.object(prepare, 'kubectl_json', return_value={
            'data': {'ca.crt': 'certificate'}
        }) as kube:
            self.assertEqual(prepare.discover_monitoring_ca(c), 'certificate\n')
        kube.assert_called_once_with(
            '-n', 'monitoring', 'get', 'configmap', 'prometheus-ca',
            kubeconfig=None,
        )

    def test_build_and_push_uses_same_image_and_repository_root(self):
        image = 'registry.example/sweep-orchestrator:test'
        digest = 'sha256:' + 'a' * 64
        with patch.object(prepare.subprocess, 'run') as run, \
                patch.object(prepare, 'push_image', return_value=digest) as push, \
                patch.object(prepare.shutil, 'which', return_value='/usr/bin/docker'), \
                patch.object(prepare, 'info') as info:
            reference = prepare.build_and_push(image)
        self.assertEqual(reference, f'registry.example/sweep-orchestrator@{digest}')
        self.assertEqual(
            run.call_args.args[0],
            [
                'docker', 'build', '--platform', 'linux/amd64', '--file',
                'orchestrator/Dockerfile', '--tag', image, '.',
            ],
        )
        self.assertEqual(run.call_args.kwargs, {'cwd': prepare.ROOT, 'check': True})
        push.assert_called_once_with(image, engine='docker')
        self.assertEqual(
            [item.args[0] for item in info.call_args_list],
            [
                'Selected container engine: docker',
                f'Built orchestrator image: {image}',
                f'Pushed orchestrator image: {image} ({digest})',
                f'Pinned orchestrator image: {reference}',
            ],
        )

    def test_push_image_reads_standard_docker_digest(self):
        digest = 'sha256:' + 'b' * 64
        responses = [
            subprocess.CompletedProcess([], 0, '', ''),
            subprocess.CompletedProcess([], 0, f'digest: {digest} size: 123\n', ''),
        ]
        with patch.object(prepare.subprocess, 'run', side_effect=responses) as run:
            self.assertEqual(prepare.push_image('registry.example/image:test', engine='docker'), digest)
        self.assertEqual(run.call_args_list[1].args[0], [
            'docker', 'push', 'registry.example/image:test'
        ])

    def test_container_engine_prefers_docker_then_podman(self):
        for available, expected in (
            ({'docker'}, 'docker'),
            ({'podman'}, 'podman'),
            ({'docker', 'podman'}, 'docker'),
        ):
            with self.subTest(available=available):
                with patch.object(prepare.shutil, 'which', side_effect=lambda name: name if name in available else None):
                    self.assertEqual(prepare.container_engine(), expected)

    def test_missing_container_engine_fails_before_build(self):
        with patch.object(prepare.shutil, 'which', return_value=None), \
                patch.object(prepare.subprocess, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'Install Docker or Podman'):
                prepare.build_and_push('registry.example/image:test')
            run.assert_not_called()

    def test_podman_build_and_push_use_same_engine_and_platform(self):
        digest = 'sha256:' + 'c' * 64
        with patch.object(prepare.shutil, 'which', side_effect=lambda name: '/usr/bin/podman' if name == 'podman' else None), \
                patch.object(prepare.subprocess, 'run') as run, \
                patch.object(prepare, 'push_image', return_value=digest) as push:
            result = prepare.build_and_push('registry.example/image:test', 'linux/arm64')
        self.assertEqual(result, f'registry.example/image@{digest}')
        self.assertEqual(run.call_args.args[0][:4], ['podman', 'build', '--platform', 'linux/arm64'])
        push.assert_called_once_with('registry.example/image:test', engine='podman')

    def test_podman_push_reads_digestfile(self):
        digest = 'sha256:' + 'd' * 64

        def run(command, **kwargs):
            if command[-1] == '--help':
                return subprocess.CompletedProcess(command, 0, '--digestfile string', '')
            Path(command[command.index('--digestfile') + 1]).write_text(digest + '\n')
            return subprocess.CompletedProcess(command, 0, '', '')

        with patch.object(prepare.subprocess, 'run', side_effect=run) as execute:
            self.assertEqual(prepare.push_image('registry.example/image:test', engine='podman'), digest)
        self.assertEqual(execute.call_args_list[0].args[0], ['podman', 'push', '--help'])
        self.assertEqual(execute.call_args_list[1].args[0][:3], ['podman', 'push', '--digestfile'])

    def test_build_failure_does_not_switch_engine_or_push(self):
        error = subprocess.CalledProcessError(1, ['docker', 'build'])
        with patch.object(prepare.shutil, 'which', return_value='/usr/bin/docker') as which, \
                patch.object(prepare.subprocess, 'run', side_effect=error), \
                patch.object(prepare, 'push_image') as push:
            with self.assertRaises(subprocess.CalledProcessError):
                prepare.build_and_push('registry.example/image:test')
            which.assert_called_once_with('docker')
            push.assert_not_called()

    def test_push_failure_propagates_without_switching_engine(self):
        responses = [subprocess.CompletedProcess([], 0, '', ''),
                     subprocess.CalledProcessError(1, ['podman', 'push'])]
        with patch.object(prepare.subprocess, 'run', side_effect=responses) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                prepare.push_image('registry.example/image:test', engine='podman')
        self.assertTrue(all(call.args[0][0] == 'podman' for call in run.call_args_list))

    def test_invalid_digestfile_is_rejected(self):
        def run(command, **kwargs):
            if command[-1] == '--help':
                return subprocess.CompletedProcess(command, 0, '--digestfile string', '')
            Path(command[command.index('--digestfile') + 1]).write_text('not-a-digest')
            return subprocess.CompletedProcess(command, 0, '', '')

        with patch.object(prepare.subprocess, 'run', side_effect=run):
            with self.assertRaisesRegex(RuntimeError, 'invalid digest'):
                prepare.push_image('registry.example/image:test', engine='podman')

    def test_image_repository_preserves_registry_port(self):
        self.assertEqual(
            prepare.image_repository('registry.example:5000/project/image:test'),
            'registry.example:5000/project/image',
        )

    def test_build_and_push_rejects_digest_reference(self):
        with self.assertRaisesRegex(ValueError, 'writable tag'):
            prepare.build_and_push('registry.example/orchestrator@sha256:1234')

    def test_custom_monitoring_uses_existing_ca_without_openshift_binding(self):
        c = {**config(), 'backend': 'llm-d-gpu', 'run_as_user': 1000, 'monitoring': {
            'url': 'https://prometheus.monitoring.svc:9090', 'ca_configmap': 'prometheus-ca', 'token_file': ''}}
        objects = prepare.render(
            c, 'registry/image:test', 'custom-monitoring', 1000,
            enable_monitoring=True,
        )
        self.assertFalse(any(o.get('roleRef', {}).get('name') == 'cluster-monitoring-view' for o in objects))
        self.assertFalse(any(o['kind'] == 'ConfigMap' and
                             'service.beta.openshift.io/inject-cabundle' in o['metadata'].get('annotations', {})
                             for o in objects))
        pod = next(o for o in objects if o['kind'] == 'Job')['spec']['template']['spec']
        self.assertEqual(pod['securityContext']['runAsUser'], 1000)
        self.assertTrue(next(o for o in objects if o['kind'] == 'Job')['spec']['suspend'])
        volume = next(v for v in pod['volumes'] if v['name'] == 'service-ca')
        self.assertEqual(volume['configMap'], {'name': 'prometheus-ca',
                         'items': [{'key': 'ca.crt', 'path': 'service-ca.crt'}]})
        env = {v['name']: v['value'] for v in pod['containers'][0]['env']}
        self.assertEqual(env['PROMETHEUS_URL'], c['monitoring']['url'])
        self.assertEqual(env['PROMETHEUS_TOKEN_FILE'], '')
        with patch.dict(os.environ, {**env, 'KUBERNETES_SERVICE_HOST': 'api'}, clear=True), \
                patch.object(sweep_runtime.Path, 'write_text'):
            sweep_runtime.configure_in_cluster(c['namespace'])
            self.assertEqual(os.environ['PROMETHEUS_TOKEN_FILE'], '')
            self.assertEqual(os.environ['PROMETHEUS_CA_FILE'], '/var/run/service-ca/service-ca.crt')

    def test_custom_monitoring_copies_ca_from_source_namespace(self):
        c = {**config(), 'backend': 'llm-d-gpu', 'run_as_user': 1000,
             'monitoring': {
                 'url': 'https://prometheus.monitoring.svc:9090',
                 'ca_configmap': 'prometheus-ca',
                 'ca_configmap_namespace': 'monitoring',
                 'token_file': '',
             }}
        objects = prepare.render(
            c, 'registry/image:test', 'copied-ca', 1000,
            monitoring_ca='certificate\n',
            enable_monitoring=True,
        )
        copied = next(
            o for o in objects
            if o['kind'] == 'ConfigMap' and o['metadata']['name'] == 'prometheus-ca'
        )
        self.assertEqual(copied['metadata']['namespace'], c['namespace'])
        self.assertEqual(copied['data']['ca.crt'], 'certificate\n')

    def test_custom_monitoring_rejects_insecure_or_incomplete_settings(self):
        for monitoring in ({'url': 'http://prom', 'ca_configmap': 'ca'},
                           {'url': 'https://prom'}, {'url': 'https://user:password@prom', 'ca_configmap': 'ca'}):
            with self.subTest(monitoring=monitoring), self.assertRaises(ValueError):
                prepare.render(
                    {**config(), 'monitoring': monitoring}, 'image', 'check',
                    1000, run_as_user=1000, enable_monitoring=True,
                )

    def test_service_account_config_uses_token_file_and_monitoring_ca(self):
        with patch.dict(os.environ, {'KUBERNETES_SERVICE_HOST':'api.example', 'KUBERNETES_SERVICE_PORT':'443'}, clear=True), \
             patch.object(sweep_runtime.Path, 'write_text') as write:
            sweep_runtime.configure_in_cluster('llm-d-gpu')
            saved = json.loads(write.call_args.args[0])
            user = saved['users'][0]['user']
            self.assertEqual(user, {'tokenFile':'/var/run/secrets/kubernetes.io/serviceaccount/token'})
            self.assertEqual(saved['contexts'][0]['context']['namespace'],'llm-d-gpu')
            self.assertEqual(os.environ['PROMETHEUS_TOKEN_FILE'],user['tokenFile'])
            self.assertIn('PROMETHEUS_CA_FILE',os.environ)
            self.assertNotIn('PROMETHEUS_TOKEN',os.environ)

    def test_prepared_images_reject_stale_model_and_epp(self):
        c={**config(), 'epp_component':'scheduler'}
        correct = [{'spec':{'template':{'spec':{'containers':[{'image':image}]}}}}
                   for image in [c['image'],gpu.COMPONENT_VERSIONS['router_epp_image']]]
        from unittest.mock import Mock
        kube = Mock(side_effect=[json.dumps(obj) for obj in correct])
        gpu.verify_prepared_images(c, kube)
        self.assertEqual(kube.call_args_list[1].args[2], 'gpu-scheduler')
        correct[1]['spec']['template']['spec']['containers'][0]['image']='stale'
        with self.assertRaisesRegex(RuntimeError,'must use prepared image'):
            gpu.verify_prepared_images(c, Mock(side_effect=[json.dumps(obj) for obj in correct]))

    def test_manifest_has_persistent_storage_and_gpu_namespace_rbac(self):
        c={**config(), 'backend':'llm-d-gpu'}; image='quay.io/example/sweep@sha256:1234'
        objects=prepare.render(c,image,'run-20261006',1000,run_as_user=1000)
        job=next(obj for obj in objects if obj['kind']=='Job')
        self.assertTrue(job['spec']['suspend']);self.assertEqual(job['spec']['backoffLimit'],0)
        pod=job['spec']['template']['spec']; container=pod['containers'][0]
        self.assertEqual(pod['restartPolicy'],'Never')
        self.assertEqual(pod['securityContext']['runAsUser'],1000)
        self.assertNotIn('nodeSelector',pod)
        self.assertEqual(container['image'],image)
        self.assertEqual(container['resources'], {
            'requests': {'cpu': '100m', 'memory': '16Gi'},
            'limits': {'cpu': '1', 'memory': '16Gi'},
        })
        self.assertEqual(pod['initContainers'][0]['image'],image)
        env={x['name']:x['value'] for x in container['env']}
        self.assertEqual(env['SWEEP_CONFIG'],'/var/run/sweep-config/run.yaml')
        self.assertEqual(env['MONITORING_ENABLED'],'false')
        self.assertFalse(any(name.startswith('PROMETHEUS_') for name in env))
        self.assertNotIn('service-ca', {v['name'] for v in pod['volumes']})
        self.assertNotIn('service-ca', {v['name'] for v in container['volumeMounts']})
        embedded = next(
            obj for obj in objects
            if obj['kind'] == 'ConfigMap' and 'run.yaml' in obj.get('data', {})
        )
        self.assertFalse(yaml.safe_load(embedded['data']['run.yaml'])['monitoring_enabled'])
        self.assertFalse(any(
            obj.get('roleRef', {}).get('name') == 'cluster-monitoring-view'
            for obj in objects
        ))
        self.assertNotIn('SWEEP_KIND',env)
        self.assertEqual(env['RESULTS_PVC_ROOT'],'/workspace/results/llm-d-gpu')
        self.assertEqual(env['SWEEP_RUN_AS_USER'],'1000')
        self.assertEqual(env['SWEEP_RUN_DIR'],'/workspace/artifacts/llm-d-gpu/runs/run-20261006')
        self.assertEqual(env['SWEEP_ORCHESTRATOR_RUN_ID'],'run-20261006')
        self.assertEqual(env['SWEEP_RESUME'],'false')
        expected_labels = {
            'app.kubernetes.io/managed-by': 'sweep-orchestrator',
            'experiment.psap.redhat.com/orchestrator-run-id': 'run-20261006',
        }
        self.assertTrue(expected_labels.items() <= job['metadata']['labels'].items())
        self.assertTrue(
            expected_labels.items()
            <= job['spec']['template']['metadata']['labels'].items()
        )
        self.assertEqual(container['volumeMounts'][0]['subPath'],'results')
        self.assertEqual(container['volumeMounts'][1]['subPath'],'metadata')
        cluster_role=next(obj for obj in objects if obj['kind']=='ClusterRole')
        self.assertIn({'apiGroups':[''],'resources':['pods'],'verbs':['list']},cluster_role['rules'])
        self.assertTrue(all(obj['metadata'].get('namespace',c['namespace'])==c['namespace'] for obj in objects))
        replacement=prepare.render(c,image,'run-20261006',1000,resume=True,
                                   job_name='gpu-resume',run_as_user=1000)
        pod2=next(obj for obj in replacement if obj['kind']=='Job')['spec']['template']['spec']
        self.assertEqual(pod2['containers'][0]['resources'], container['resources'])
        self.assertEqual(pod2['volumes'][0],pod['volumes'][0])
        env2={x['name']:x['value'] for x in pod2['containers'][0]['env']}
        self.assertEqual(env2['SWEEP_RUN_DIR'],env['SWEEP_RUN_DIR'])
        self.assertEqual(env2['SWEEP_RESUME'],'true')
