"""Offline contracts for the fresh canonical KubeEdge software cohort."""

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

import yaml
from jinja2 import Environment, StrictUndefined

from infrastructure.ansible import AnsibleRunner
from infrastructure.oci_image_identity import BlobDescriptor, ImageIdentity, LeafManifest
from infrastructure.pinned_image_registry import OwnedRegistry, SharedRegistry, StagedImage
from infrastructure.registry_forwarding import RegistryForwards
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.runtime_dispatch import SoftwareContext, load_software_runtimes
from modules.software.kubeedge import runtime as kubeedge_runtime
from modules.software.kubernetes.runtime_assets import KubernetesAssets, RuntimeImage
from tests.unit.workload_fixtures import pilot_pin_fixture
from tests.unit.test_scoped_software import flannel_fixture


ROOT = Path(__file__).resolve().parents[2]


class KubeEdgeRuntimeTests(unittest.TestCase):
    """Resolve real software locks and reject unsupported plans before host effects."""
    def setUp(self):
        self.root = Path(self.enterContext(
            tempfile.TemporaryDirectory()))  # pylint: disable=consider-using-with
        pins, _ = pilot_pin_fixture()
        self.environment = {
            'schema_version': 1, 'kind': 'ContinuumEnvironment',
            'provider': {'name': 'qemu', 'config': {
                'base_path': str(self.root/'allocation'), 'guest_release': '22.04',
                'cpu_pin': False, 'delete_on_exit': True,
                'external_physical_machines': [], 'netperf': False,
                'ip': {'prefix': '192.0', 'middle': 2, 'middle_base': 3},
            }},
        }
        self.software = {
            'schema_version': 1, 'kind': 'ContinuumSoftware',
            'software': {'modules': [{
                'id': 'edge-stack', 'type': 'kubeedge',
                'assign_to': {'any_of': [{'tier': 'cloud'}, {'tier': 'edge'}]},
                'config': {'kube_version': 'v1.27.0', 'image_pins': pins},
            }]},
        }
        self.experiment = {
            'schema_version': 1, 'kind': 'ContinuumExperiment',
            'use': {'environment': './environment.yaml', 'software': './software.yaml'},
            'run': {'targets': ['infrastructure', 'software'], 'registry_refresh': 'missing'},
            'infrastructure': {
                'clusters': [self.cluster('cloud', 1), self.cluster('edge', 1)],
                'network': {'emulation': False, 'wireless_preset': '4g', 'overrides': {}},
            },
        }

    @staticmethod
    def cluster(tier, count):
        """Construct one explicit resource cluster."""
        return {'id': tier, 'tier': tier, 'resources': {'vms': {
            'count': count, 'spec': {'cores': 2, 'memory_gb': 4, 'cpu_quota': 1.0},
        }}}

    def resolve(self):
        """Use actual YAML composition and installed module discovery."""
        for name in ('environment', 'software', 'experiment'):
            (self.root/(name+'.yaml')).write_text(yaml.safe_dump(getattr(self, name)))
        return resolve_experiment(self.root/'experiment.yaml')

    def test_real_lock_loads_exact_fresh_actions_images_and_base(self):
        """One through ten edges retain exact actions, image closure and stock packages."""
        for edges in (1, 2, 10):
            with self.subTest(edges=edges):
                self.experiment['infrastructure']['clusters'][1] = self.cluster('edge', edges)
                prepared = prepare_lock(self.resolve())
                selection, = prepared.experiment.software
                runtimes = load_software_runtimes(
                    prepared.experiment, prepared.plan, repo_root=ROOT)
                runtime, = runtimes.values()
                self.assertEqual(runtime.module_type, 'kubeedge')
                self.assertIsNone(runtime.verify_retained)
                phase, = (row for row in prepared.plan.phases if row.phase == 'software')
                self.assertEqual(len(phase.images), 13)
                self.assertEqual([row.action.playbook for row in phase.actions], [
                    'modules/software/kubeedge/registry.yml',
                    'modules/software/kubeedge/cluster.yml',
                ])
                self.assertTrue(all(row.action.vm_ids == selection.assigned_vm_ids
                                    for row in phase.actions))
                resources = prepared.experiment.infrastructure.resources
                self.assertEqual([vm.tags['role'] for vm in resources],
                                 ['controller', *['worker']*edges])
                recipe = runtime.base_recipe(selection, '127.0.0.1:5000')
                self.assertEqual(recipe.variables['continuum_k8s_package_version'], '1.27.0-2.1')
                self.assertEqual(recipe.variables['continuum_containerd_package_version'],
                                 '1.7.27-1')
                self.assertTrue(recipe.variables['continuum_scoped_kubeedge'])

    def test_wrong_topology_cohort_and_action_fail_before_host_effects(self):
        """Neither extra roles nor edited compiled actions authorize execution."""
        for tier, count in (('cloud', 2), ('edge', 11), ('endpoint', 1)):
            with self.subTest(tier=tier, count=count):
                self.experiment['infrastructure']['clusters'][1] = self.cluster(tier, count)
                with self.assertRaises(ValueError):
                    prepare_lock(self.resolve())
        self.experiment['infrastructure']['clusters'][1] = self.cluster('edge', 1)
        self.software['software']['modules'][0]['config']['kube_version'] = 'v1.35.0'
        with self.assertRaises(ValueError):
            prepare_lock(self.resolve())
        self.software['software']['modules'][0]['config']['kube_version'] = 'v1.27.0'
        prepared = prepare_lock(self.resolve())
        phase = next(row for row in prepared.plan.phases if row.phase == 'software')
        altered = replace(phase, actions=phase.actions[:1])
        plan = replace(prepared.plan, phases=tuple(
            altered if row.phase == 'software' else row for row in prepared.plan.phases))
        with self.assertRaises(ValueError):
            load_software_runtimes(prepared.experiment, plan, repo_root=ROOT)

    def context(self):
        """Prepare genuine typed staged-image and forwarding fixtures without host effects."""
        prepared = prepare_lock(self.resolve())
        selection, = prepared.experiment.software
        phase = next(row for row in prepared.plan.phases if row.phase == 'software')
        resources = prepared.experiment.infrastructure.resources
        guests = tuple(GuestBinding(vm.vm_id, 'local', 'runner', vm.tier+str(vm.vm_id)+'_runner',
                       str(UUID(int=vm.vm_id)), '192.0.2.'+str(vm.vm_id),
                       self.root/'overlay', self.root/'seed') for vm in resources)
        staged = tuple(StagedImage(image.local_name,
            '127.0.0.1:5000/'+image.local_name.split(':')[0]+'@'+image.source_manifest_digest,
            ImageIdentity(LeafManifest(image.source_manifest_digest,
                BlobDescriptor(image.expected_config_digest,1,'config'),()),'linux/amd64'),
            ((image.owner,image.role),)) for image in phase.images)
        forwards = RegistryForwards(
            OwnedRegistry('127.0.0.1:5000','127.0.0.1:5000','1'*64,True,'2'*32), guests,
            tuple(Mock(spec=['assert_live']) for _guest in guests))
        scratch = self.root/'scratch'
        scratch.mkdir(mode=0o700)
        return SoftwareContext(selection,phase.actions,tuple(zip(resources,guests)),
            Mock(spec=AnsibleRunner),self.root/'key',self.root/'known_hosts',scratch,
            phase.images,staged,forwards,flannel_fixture(),self.root/'evidence',guests)

    def test_preparation_has_exact_private_inventories_and_rejects_changed_images(self):
        """The existing registry handoff authenticates all thirteen declared images."""
        context = self.context()
        digest = hashlib.sha256(context.flannel_source).hexdigest()
        with (
            patch('modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256',digest),
            patch.object(kubeedge_runtime,'retained_query',
                         side_effect=AssertionError('early effect')),
        ):
            prepared = kubeedge_runtime.prepare(context)
            self.assertEqual(prepared.inventories[0],prepared.inventories[1])
            inventory = prepared.inventories[0]['all']
            self.assertEqual(set(inventory['children']),{'cloudcontroller','edges'})
            variables = inventory['vars']
            self.assertEqual(Path(variables['continuum_scoped_kubeedge_token_file']).parent,
                             context.scratch)
            self.assertTrue(variables['continuum_scoped_kubeedge_guest_token_file'].startswith(
                '/tmp/kubeedge-'))
            for role in ('cloudcore','iptables-manager','edgecore-installation','mosquitto'):
                index = next(index for index,image in enumerate(context.staged_images)
                             if (context.images[index].owner,role) in image.bindings)
                original = context.staged_images[index]
                wrong = replace(original,identity=replace(original.identity,
                    manifest=replace(original.identity.manifest,digest='sha256:'+'0'*64)))
                changed = replace(context,staged_images=tuple(
                    wrong if row == original else row for row in context.staged_images))
                with self.subTest(role=role),self.assertRaises(ValueError):
                    kubeedge_runtime.prepare(changed)

    def test_shared_installer_repository_keeps_the_transport_authority(self):
        """Give kubeadm and keadm the repository containing the verified cohort."""
        context = self.context()
        authority = context.forwards.registry.loopback
        registry = SharedRegistry(authority, 'continuum/course', context.images)
        staged = tuple(replace(image, immutable_ref=(
            authority + '/' + registry.destination(declaration).partition(':')[0]
            + '@' + declaration.source_manifest_digest))
            for image, declaration in zip(context.staged_images, context.images))
        context = replace(context, staged_images=staged,
                          forwards=replace(context.forwards, registry=registry))
        digest = hashlib.sha256(context.flannel_source).hexdigest()
        with patch('modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256', digest):
            prepared = kubeedge_runtime.prepare(context)
        variables = prepared.inventories[0]['all']['vars']
        self.assertEqual(variables['continuum_kubeedge_image_repository'],
                         registry.software_repository)
        self.assertEqual(variables['rm_containerd_setup_registry_ip'], authority)

    def test_rendered_join_preserves_version_and_registry_in_one_command(self):
        """Run the actual rendered shell against inert tools in a closed PATH."""
        task_file = ROOT/'roles/resource_manager/kubeedge_edge_join/tasks/main.yml'
        tasks = yaml.safe_load(task_file.read_bytes())
        script = next(row['ansible.builtin.shell'] for row in tasks
                      if row['name'] == 'Join edge node to CloudCore')
        environment = Environment(undefined=StrictUndefined, trim_blocks=True)
        environment.filters.update(bool=bool,quote=shlex.quote)
        tools = self.root/'tools'
        tools.mkdir()
        (tools/'cat').symlink_to('/usr/bin/cat')
        captured = self.root/'arguments.json'
        fake = tools/'keadm'
        fake.write_text('#!'+sys.executable+'\nimport json,sys\n'
                        'json.dump(sys.argv[1:],open('+repr(str(captured))+',"w"))\n')
        fake.chmod(0o700)
        token = self.root/'token'
        token.write_text('test-only-token')
        variables = {'continuum_scoped_kubeedge':True,
            'continuum_kubeedge_image_repository':'127.0.0.1:5000',
            'continuum_scoped_kubeedge_guest_token_file':str(token),
            'rm_kubeedge_edge_join_cloud_ip':'192.0.2.1',
            'rm_kubeedge_edge_join_kubeedge_version':'1.22.0'}
        for trimmed in (False, True):
            environment.trim_blocks = trimmed
            for scoped in (False, True):
                with self.subTest(trimmed=trimmed, scoped=scoped):
                    variables['continuum_scoped_kubeedge'] = scoped
                    rendered = environment.from_string(script).render(variables)
                    result = subprocess.run(['/bin/bash'],input=rendered,text=True,
                        capture_output=True,env={'PATH':str(tools)},timeout=10,check=False)
                    self.assertEqual(result.returncode,0,result.stderr)
                    arguments = json.loads(captured.read_text())
                    expected = ['join', '--cloudcore-ipport=192.0.2.1:10000',
                        '--token=test-only-token', '--cgroupdriver=systemd',
                        '--kubeedge-version=1.22.0']
                    if scoped:
                        expected.extend(['--image-repository=127.0.0.1:5000',
                            '--remote-runtime-endpoint=unix:///run/containerd/containerd.sock'])
                    self.assertEqual(arguments, expected)

    def test_real_ansible_join_preserves_status_and_does_not_reset_success(self):
        """Use Ansible's own templating with inert tools, never real reset or removal."""
        ansible = Path(sys.executable).with_name('ansible-playbook')
        if not ansible.is_file():
            self.skipTest('ansible-playbook beside test Python is required')
        tasks = yaml.safe_load((ROOT/'roles/resource_manager/kubeedge_edge_join/tasks/main.yml')
                               .read_bytes())
        join = next(row for row in tasks if row['name'] == 'Join edge node to CloudCore')
        join = {**join, 'args': {**join['args'], 'creates': str(self.root/'absent-config')},
                'environment': {'PATH': str(self.root/'join-tools'),
                                'CAPTURE': '{{ capture_file }}', 'JOIN_EXIT': '{{ join_exit }}'}}
        tools = self.root/'join-tools'
        tools.mkdir()
        (tools/'cat').symlink_to('/usr/bin/cat')
        for name in ('keadm', 'systemctl', 'rm', 'sleep'):
            fake = tools/name
            fake.write_text('#!'+sys.executable+'\nimport json,os,sys\n'
                'from pathlib import Path\n'
                'with open(os.environ["CAPTURE"],"a") as stream:\n'
                '    stream.write(json.dumps([Path(sys.argv[0]).name,*sys.argv[1:]])+"\\n")\n'
                'sys.exit(int(os.environ["JOIN_EXIT"]) if '
                'Path(sys.argv[0]).name=="keadm" and sys.argv[1]=="join" else 0)\n')
            fake.chmod(0o700)
        token = self.root/'join-token'
        token.write_text('test-only-token')
        (self.root/'join.cfg').write_text('[defaults]\nstdout_callback=default\n')
        for scoped in (False, True):
            for exit_code in (0, 7):
                with self.subTest(scoped=scoped, exit_code=exit_code):
                    captured = self.root/f'join-{scoped}-{exit_code}.jsonl'
                    variables = {'ansible_python_interpreter': sys.executable,
                        'continuum_scoped_kubeedge': scoped,
                        'continuum_kubeedge_image_repository': '127.0.0.1:5000',
                        'continuum_scoped_kubeedge_guest_token_file': str(token),
                        'rm_kubeedge_edge_join_continuum_home': str(self.root),
                        'rm_kubeedge_edge_join_cloud_ip': '192.0.2.1',
                        'rm_kubeedge_edge_join_kubeedge_version': '1.22.0',
                        'rm_kubeedge_edge_join_state': {'stat': {'exists': False}},
                        'capture_file': str(captured), 'join_exit': str(exit_code)}
                    play = [{'hosts': 'all', 'gather_facts': False, 'vars': variables,
                        'tasks': [join, {'name': 'Check actual shell status',
                            'ansible.builtin.assert': {'that':
                                f'rm_kubeedge_edge_join_result.rc == {exit_code}'}}]}]
                    path = self.root/'join.yml'
                    path.write_text(yaml.safe_dump(play))
                    result = subprocess.run([str(ansible), '-i', 'localhost,', '-c', 'local',
                        str(path)],capture_output=True,text=True,timeout=30,
                        env={**os.environ,'ANSIBLE_CONFIG':str(self.root/'join.cfg'),
                             'ANSIBLE_HOME':str(self.root/'join-home'),
                             'ANSIBLE_LOCAL_TEMP':str(self.root/'join-tmp')},check=False)
                    self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                    calls = [json.loads(line) for line in captured.read_text().splitlines()]
                    joins = [call for call in calls if call[:2] == ['keadm', 'join']]
                    self.assertEqual(len(joins), 1 if exit_code == 0 else 3)
                    self.assertTrue(all(not any(arg.startswith('rc=') for arg in call)
                                        for call in joins))
                    self.assertEqual(len(calls), 1 if exit_code == 0 else 11)

    def test_rendered_cloud_init_keeps_both_platform_components_schedulable(self):
        """Only the canonical branch adds controller tolerations for the iptables DaemonSet."""
        task_file = ROOT/'roles/resource_manager/kubeedge_cloudcore/tasks/main.yml'
        tasks = yaml.safe_load(task_file.read_bytes())
        command = next(row['ansible.builtin.command'] for row in tasks
                       if row['name'] == 'Initialize KubeEdge CloudCore')
        environment = Environment(undefined=StrictUndefined)
        environment.filters['bool'] = bool
        for scoped in (False,True):
            with self.subTest(scoped=scoped):
                variables = {'continuum_scoped_kubeedge':scoped,
                    'continuum_kubeedge_image_repository':'127.0.0.1:5000',
                    'rm_kubeedge_cloudcore_username':'controller',
                    'rm_kubeedge_cloudcore_cloud_ip':'192.0.2.1',
                    'rm_kubeedge_cloudcore_kubeedge_version':'1.22.0',
                    'rm_kubeedge_cloudcore_enable_incluster_config':True}
                arguments = shlex.split(environment.from_string(command).render(variables))
                settings = dict(arguments[index+1].split('=',1)
                                for index,value in enumerate(arguments) if value == '--set')
                for component in ('cloudCore','iptablesManager'):
                    if component == 'iptablesManager' and not scoped:
                        self.assertFalse(any(key.startswith(component+'.tolerations')
                                             for key in settings))
                        continue
                    for index,taint in enumerate(('control-plane','master')):
                        prefix = component+'.tolerations['+str(index)+'].'
                        self.assertEqual(settings[prefix+'key'],'node-role.kubernetes.io/'+taint)
                        self.assertEqual(settings[prefix+'operator'],'Exists')
                        self.assertEqual(settings[prefix+'effect'],'NoSchedule')

    def test_actual_cluster_playbook_cleans_tokens_after_each_role_failure(self):
        """Execute the real block/always flow with inert roles and local temporary files."""
        ansible = Path(sys.executable).with_name('ansible-playbook')
        if not ansible.is_file():
            self.skipTest('ansible-playbook beside test Python is required')
        for failure in ('none','cloud','edge'):
            with self.subTest(failure=failure):
                work = self.root/failure
                work.mkdir()
                local, guest = work/'local-token', work/'guest-token'
                flannel = work/'flannel.yaml'
                for role in ('kubeedge_cloudcore','kubeedge_edge_join'):
                    tasks = work/'roles'/role/'tasks'
                    tasks.mkdir(parents=True)
                    content = [{'name':'Create inert owned fixture files',
                                'ansible.builtin.copy':{'dest':str(path),
                                    'content':'test-only-token','mode':'0600'}}
                               for path in ((local,guest,flannel) if role.endswith('cloudcore')
                                            else (guest,))]
                    point = 'cloud' if role.endswith('cloudcore') else 'edge'
                    content.append({'name':'Controlled inert role outcome',
                        'ansible.builtin.assert':{'that':'failure_point != '+repr(point)}})
                    (tasks/'main.yml').write_text(yaml.safe_dump(content))
                playbook = work/'cluster.yml'
                playbook.write_bytes((ROOT/'modules/software/kubeedge/cluster.yml').read_bytes())
                inventory = {'all':{'vars':{
                    'ansible_connection':'local','ansible_become':False,
                    'ansible_python_interpreter':sys.executable,'failure_point':failure,
                    'continuum_scoped_kubeedge_token_file':str(local),
                    'continuum_scoped_kubeedge_guest_token_file':str(guest),
                    'continuum_scoped_flannel_path':str(flannel),
                },'children':{'cloudcontroller':{'hosts':{'controller':{}}},
                              'edges':{'hosts':{'edge':{}}}}}}
                (work/'inventory.yml').write_text(yaml.safe_dump(inventory))
                (work/'ansible.cfg').write_text(
                    '[defaults]\nroles_path='+str(work/'roles')+'\nstdout_callback=default\n')
                result = subprocess.run([str(ansible),'-i',str(work/'inventory.yml'),
                    '--forks','1',str(playbook)],capture_output=True,text=True,timeout=60,
                    env={**os.environ,'ANSIBLE_CONFIG':str(work/'ansible.cfg'),
                         'ANSIBLE_HOME':str(work/'ansible-home'),
                         'ANSIBLE_LOCAL_TEMP':str(work/'ansible-tmp')},check=False)
                self.assertEqual(result.returncode == 0,failure == 'none',
                                 result.stdout+'\n'+result.stderr)
                self.assertFalse(local.exists(),result.stdout)
                self.assertFalse(guest.exists(),result.stdout)
                self.assertFalse(flannel.exists(),result.stdout)

    def test_real_join_error_reporter_redacts_before_bounding_and_keeps_failures(self):
        """Actual Ansible output exposes useful errors without a full or truncated token."""
        ansible = Path(sys.executable).with_name('ansible-playbook')
        if not ansible.is_file():
            self.skipTest('ansible-playbook beside test Python is required')
        tasks = yaml.safe_load((ROOT/'roles/resource_manager/kubeedge_edge_join/tasks/main.yml')
                               .read_bytes())
        reporter = next(row for row in tasks
                        if row['name'] == 'Report a redacted KubeEdge join failure')
        secret = 'sensitive-token-'*60
        token = self.root/'reporter-token'
        token.write_text(secret+'\n')
        token.chmod(0o600)
        (self.root/'reporter.cfg').write_text('[defaults]\nstdout_callback=default\n')
        examples = (
            ({'rc':1,'stdout':secret+' join failure '+'x'*8000,
              'stderr':'actionable image error '+secret},False),
            ({'stdout':'missing status','stderr':''},False),
            ({'rc':0,'stdout':secret},True),
            ({'skipped':True},True),
        )
        for number,(result_value,succeeds) in enumerate(examples):
            with self.subTest(number=number):
                play = [{'name':'Exercise the real secret-safe reporter','hosts':'all',
                    'gather_facts':False,'vars':{
                        'continuum_scoped_kubeedge_token_file':str(token),
                        'rm_kubeedge_edge_join_continuum_home':str(self.root),
                        'rm_kubeedge_edge_join_result':result_value,
                    },'tasks':[reporter]}]
                path = self.root/('reporter-'+str(number)+'.yml')
                path.write_text(yaml.safe_dump(play))
                result = subprocess.run([str(ansible),'-i','localhost,','-c','local',str(path)],
                    capture_output=True,text=True,timeout=30,
                    env={**os.environ,'ANSIBLE_CONFIG':str(self.root/'reporter.cfg'),
                         'ANSIBLE_HOME':str(self.root/'reporter-home'),
                         'ANSIBLE_LOCAL_TEMP':str(self.root/'reporter-tmp')},check=False)
                self.assertEqual(result.returncode == 0,succeeds,result.stdout+result.stderr)
                self.assertNotIn('sensitive-token-',result.stdout+result.stderr)
                if number == 0:
                    self.assertIn('actionable image error',result.stdout)
                    self.assertIn('[redacted]',result.stdout)


class KubeEdgeReadinessTests(unittest.TestCase):
    """The real readiness verifier must read binary identity without starting a daemon."""

    def fixture(self):
        """Provide native readbacks for the exact controller and edge cohort."""
        names = {name: SimpleNamespace(vm_id=index, name=name, ip='192.0.2.'+str(index))
                 for index, name in enumerate(('controller', 'edge'), 1)}
        nodes = {'items': [{'metadata': {'name': name, 'uid': name+'-uid'}, 'status': {
            'addresses': [{'type': 'InternalIP', 'address': guest.ip}],
            'conditions': [{'type': 'Ready', 'status': 'True'}],
            'nodeInfo': {'kubeletVersion': 'v1.27.0' if name == 'controller'
                         else 'v1.31.12-kubeedge-v1.22.0',
                         'containerRuntimeVersion': 'containerd://1.7.27'}}}
            for name, guest in names.items()]}
        state = SimpleNamespace(nodes=nodes,
            edgecore_sha='196bc1eb6f240bd45336552c69adf8d52798552044a9a3ffe61478a49c032964',
            public_config=['cgroupDriver: systemd',
                           'containerRuntimeEndpoint: unix:///run/containerd/containerd.sock',
                           'imageServiceEndpoint: unix:///run/containerd/containerd.sock'])
        calls = []
        def query(guest, arguments, **_options):
            calls.append((guest, arguments))
            if arguments[0] == 'kubectl':
                payload = (state.nodes if 'nodes' in arguments else
                           {key: {'gitVersion': 'v1.27.0'}
                            for key in ('clientVersion', 'serverVersion')})
                return [json.dumps(payload)]
            if 'sha256sum' in arguments:
                digest = (state.edgecore_sha if arguments[-1].endswith('/edgecore') else
                          'af36b787e02f1a9dd355ecfeb25fc3eb9a1ab212df43fdc7b343ca20e435ecf4')
                return [digest+'  '+arguments[-1]]
            if arguments == ('systemctl', 'is-active', 'edgecore'):
                return ['active']
            if 'grep' in arguments:
                self.assertEqual(arguments, ('sudo', '-n', 'grep', '-E',
                    '^[[:space:]]*(cgroupDriver|containerRuntimeEndpoint|imageServiceEndpoint):',
                    '/etc/kubeedge/config/edgecore.yaml'))
                return state.public_config
            raise AssertionError('Unexpected command; must not execute edgecore: '+repr(arguments))
        return state, query, calls, names

    def test_readiness_uses_passive_binary_identity_and_preserves_native_checks(self):
        """Ready nodes and active edgecore are checked without invoking its executable."""
        _state, query, calls, names = self.fixture()
        with patch.object(kubeedge_runtime, '_verify_namespace_pods') as verify:
            kubeedge_runtime._verify_ready(None, query, names['controller'], names)  # pylint: disable=protected-access
        self.assertEqual(verify.call_count, 3)
        self.assertIn((names['edge'],
                       ('sudo', '-n', 'sha256sum', '/usr/local/bin/edgecore')), calls)
        self.assertFalse(any(arguments[:3] == ('sudo', '-n', 'edgecore')
                             for _guest, arguments in calls))

    def test_readiness_rejects_wrong_binary_and_runtime_cohort(self):
        """Ready status cannot excuse a changed installed binary or runtime version."""
        for failure in ('binary', 'controller-runtime', 'edge-runtime', 'edge-version',
                        'config-missing', 'config-wrong', 'config-duplicate'):
            with self.subTest(failure=failure):
                state, query, _calls, names = self.fixture()
                if failure == 'binary':
                    state.edgecore_sha = '0'*64
                elif failure.startswith('config-'):
                    if failure == 'config-missing':
                        state.public_config.pop()
                    elif failure == 'config-wrong':
                        state.public_config[1] = 'containerRuntimeEndpoint: unix:///wrong.sock'
                    else:
                        state.public_config.append(state.public_config[1])
                else:
                    index = 0 if failure == 'controller-runtime' else 1
                    field = ('kubeletVersion' if failure == 'edge-version'
                             else 'containerRuntimeVersion')
                    state.nodes['items'][index]['status']['nodeInfo'][field] = 'changed'
                with patch.object(kubeedge_runtime, '_verify_namespace_pods'), (
                    self.assertRaises(ValueError)
                ):
                    kubeedge_runtime._verify_ready(None, query, names['controller'], names)  # pylint: disable=protected-access


def provider_fixture():
    """Supply real-shaped API and native CRI observations for two edge guests."""

    names = {name: SimpleNamespace(vm_id=index, name=name, ip='192.0.2.'+str(index))
             for index, name in enumerate(('controller', 'edge1', 'edge2'), start=1)}
    roles = {'cloudcore': (1,), 'iptables-manager': (1,), 'mosquitto': (2, 3), 'pause': (1, 2, 3)}
    images = tuple(RuntimeImage(role, '127.0.0.1:5000/'+role+':fixed',
        '127.0.0.1:5000/'+role+'@sha256:'+hashlib.sha256(role.encode()).hexdigest(),
        'sha256:'+hashlib.sha256((role+'config').encode()).hexdigest(), ids)
        for role, ids in roles.items())
    assets = KubernetesAssets('127.0.0.1:5000', images, 'unused')
    def owner(kind, name):
        return {'kind':kind, 'name':name, 'uid':kind+'-'+name, 'controller':True}
    deployment = {'kind':'Deployment', 'metadata':owner('Deployment','cloudcore')}
    replica = {'kind':'ReplicaSet', 'metadata':{
        **owner('ReplicaSet','cloudcore-rs'), 'ownerReferences':[deployment['metadata']]}}
    daemons = [{'kind':'DaemonSet', 'metadata':owner('DaemonSet',name)}
               for name in ('cloud-iptables-manager','edge-eclipse-mosquitto')]
    api = {'deployments':{'items':[deployment]}, 'replicasets':{'items':[replica]},
           'daemonsets':{'items':daemons}, 'pods':{'items':[]}}
    native, sandboxes = {}, {}
    for role, ids in roles.items():
        if role == 'pause':
            continue
        image = assets.image(role)
        for vm_id in ids:
            guest = next(row for row in names.values() if row.vm_id == vm_id)
            name = role+'-'+guest.name
            uid = 'pod-'+name
            identity = hashlib.sha256(uid.encode()).hexdigest()
            parent = (replica['metadata'] if role == 'cloudcore' else
                      daemons[0 if role == 'iptables-manager' else 1]['metadata'])
            component = 'edge-eclipse-mosquitto' if role == 'mosquitto' else role
            pod = {'metadata':{'name':name,'namespace':'kubeedge','uid':uid,
                               'ownerReferences':[parent]},
                   'spec':{'nodeName':guest.name,
                           'containers':[{'name':component,'image':image.alias}]},
                   'status':{'phase':'Running','conditions':[{'type':'Ready','status':'True'}],
                             'containerStatuses':[{'name':component,'ready':True,'restartCount':0,
                                 'state':{'running':{}},'containerID':'containerd://'+identity}]}}
            api['pods']['items'].append(pod)
            native[identity] = {'status':{'id':identity,'metadata':{'name':component},
                'state':'CONTAINER_RUNNING',
                'labels':{'io.kubernetes.pod.uid':uid},'imageRef':image.immutable_ref}}
            sandboxes[uid] = hashlib.sha256((uid+'sandbox').encode()).hexdigest()
    state = SimpleNamespace(api=api, native=native, sandboxes=sandboxes,
                            pause_ref=assets.image('pause').alias, native_pod_uids={}, queries=[],
                            image_inspections={reference: {'status': {
                                'id': image.config_digest, 'repoDigests': [image.immutable_ref]}}
                                for image in images
                                for reference in (image.alias, image.immutable_ref)})
    def native_metadata(row):
        metadata = row['metadata']
        return {key: (state.native_pod_uids.get(metadata['uid'], metadata['uid'])
                      if key == 'uid' else metadata[key]) for key in ('name', 'namespace', 'uid')}
    def query(guest, arguments, **_options):
        state.queries.append((guest.vm_id, arguments))
        if arguments[0] == 'kubectl':
            payload = api[arguments[3]]
        elif 'inspect' in arguments:
            payload = native[arguments[-1]]
        elif 'pods' in arguments:
            payload = {'items':[{'id':sandboxes[row['metadata']['uid']],
                                  'metadata':native_metadata(row),'state':'SANDBOX_READY'}
                for row in api['pods']['items'] if row['spec']['nodeName'] == guest.name
                and row['metadata']['uid'] in sandboxes]}
        elif 'inspectp' in arguments:
            uid = next(uid for uid,value in sandboxes.items() if value == arguments[-1])
            metadata = native_metadata(next(row for row in api['pods']['items']
                                            if row['metadata']['uid'] == uid))
            payload = {'status':{'id':arguments[-1],'metadata':metadata},
                       'info':{'image':state.pause_ref}}
        elif 'inspecti' in arguments:
            payload = state.image_inspections[arguments[-1]]
        else:
            raise AssertionError(arguments)
        return [json.dumps(payload)]
    return state, query, names, assets


def flannel_provider_fixture():
    """Completed init records remain in the API after their native containers are absent."""
    state, query, names, _assets = provider_fixture()
    images = tuple(RuntimeImage(role, '127.0.0.1:5000/'+role+':fixed',
        '127.0.0.1:5000/'+role+'@sha256:'+hashlib.sha256(role.encode()).hexdigest(),
        'sha256:'+hashlib.sha256((role+'config').encode()).hexdigest(), (1, 2, 3))
        for role in ('flannel', 'flannel-cni-plugin', 'pause'))
    assets = KubernetesAssets('127.0.0.1:5000', images, 'unused')
    parent = {'kind': 'DaemonSet', 'name': 'kube-flannel-ds', 'uid': 'flannel-daemon',
              'controller': True}
    state.api.update(deployments={'items': []}, replicasets={'items': []},
        daemonsets={'items': [{'kind': 'DaemonSet', 'metadata': parent}]}, pods={'items': []})
    state.native.clear()
    state.sandboxes.clear()
    state.image_inspections = {reference: {'status': {
        'id': image.config_digest, 'repoDigests': [image.immutable_ref]}}
        for image in images for reference in (image.alias, image.immutable_ref)}
    for guest in names.values():
        uid = 'flannel-pod-'+str(guest.vm_id)
        image = assets.image('flannel')
        identity = hashlib.sha256((uid+'main').encode()).hexdigest()
        pod = {'metadata': {'name': 'kube-flannel-ds-'+str(guest.vm_id),
                           'namespace': 'kube-flannel', 'uid': uid, 'ownerReferences': [parent]},
            'spec': {'nodeName': guest.name, 'containers': [
                {'name': 'kube-flannel', 'image': image.alias}], 'initContainers': []},
            'status': {'phase': 'Running', 'conditions': [{'type': 'Ready', 'status': 'True'}],
                'containerStatuses': [{'name': 'kube-flannel', 'ready': True, 'restartCount': 0,
                    'state': {'running': {}}, 'containerID': 'containerd://'+identity}],
                'initContainerStatuses': []}}
        for name, role in (('install-cni-plugin', 'flannel-cni-plugin'),
                           ('install-cni', 'flannel')):
            selected = assets.image(role)
            cid = 'containerd://'+hashlib.sha256((uid+name).encode()).hexdigest()
            pod['spec']['initContainers'].append({'name': name, 'image': selected.alias})
            pod['status']['initContainerStatuses'].append({'name': name, 'ready': True,
                'restartCount': 0, 'containerID': cid, 'imageID': selected.immutable_ref,
                'state': {'terminated': {'exitCode': 0, 'reason': 'Completed',
                                         'containerID': cid}}})
        state.api['pods']['items'].append(pod)
        state.native[identity] = {'status': {'id': identity, 'metadata': {'name': 'kube-flannel'},
            'state': 'CONTAINER_RUNNING', 'labels': {'io.kubernetes.pod.uid': uid},
            'imageRef': image.immutable_ref}}
        state.sandboxes[uid] = hashlib.sha256((uid+'sandbox').encode()).hexdigest()
    return state, query, names, assets


def static_provider_fixture():
    """Use distinct API mirror UIDs and native file hashes for all four static components."""
    state, query, names, _assets = provider_fixture()
    static_roles = ('kube-apiserver', 'kube-controller-manager', 'kube-scheduler', 'etcd')
    roles = (*static_roles, 'kube-proxy', 'coredns', 'pause')
    images = tuple(RuntimeImage(role, '127.0.0.1:5000/'+role+':fixed',
        '127.0.0.1:5000/'+role+'@sha256:'+hashlib.sha256(role.encode()).hexdigest(),
        'sha256:'+hashlib.sha256((role+'config').encode()).hexdigest(), (1,)) for role in roles)
    assets = KubernetesAssets('127.0.0.1:5000', images, 'unused')
    deployment = {'kind': 'Deployment', 'name': 'coredns', 'uid': 'dns-deployment',
                  'controller': True}
    replica = {'kind': 'ReplicaSet', 'name': 'coredns-rs', 'uid': 'dns-replica',
               'controller': True}
    daemon = {'kind': 'DaemonSet', 'name': 'kube-proxy', 'uid': 'proxy-daemon',
              'controller': True}
    state.api.update(deployments={'items': [{'kind': 'Deployment', 'metadata': deployment}]},
        replicasets={'items': [{'kind': 'ReplicaSet', 'metadata': {
            **replica, 'ownerReferences': [deployment]}}]},
        daemonsets={'items': [{'kind': 'DaemonSet', 'metadata': daemon}]}, pods={'items': []})
    state.native.clear()
    state.sandboxes.clear()
    for role in roles[:-1]:
        image = assets.image(role)
        api_uid = 'api-'+role
        native_uid = hashlib.sha256((role+'file').encode()).hexdigest()[:32]
        annotations = {}
        if role in static_roles:
            parent = {'kind': 'Node', 'name': 'controller', 'uid': 'node-controller',
                      'controller': True}
            annotations = {'kubernetes.io/config.source': 'file',
                           'kubernetes.io/config.mirror': native_uid,
                           'kubernetes.io/config.hash': native_uid}
            state.native_pod_uids[api_uid] = native_uid
        else:
            parent = replica if role == 'coredns' else daemon
            native_uid = api_uid
        identity = hashlib.sha256((role+'container').encode()).hexdigest()
        pod = {'metadata': {'name': role+'-controller', 'namespace': 'kube-system',
                           'uid': api_uid, 'annotations': annotations,
                           'ownerReferences': [parent]},
            'spec': {'nodeName': 'controller',
                     'containers': [{'name': role, 'image': image.alias}]},
            'status': {'phase': 'Running', 'conditions': [{'type': 'Ready', 'status': 'True'}],
                       'containerStatuses': [{'name': role, 'ready': True, 'restartCount': 0,
                           'state': {'running': {}}, 'containerID': 'containerd://'+identity}]}}
        state.api['pods']['items'].append(pod)
        state.native[identity] = {'status': {'id': identity, 'metadata': {'name': role},
            'state': 'CONTAINER_RUNNING', 'labels': {'io.kubernetes.pod.uid': native_uid},
            'imageRef': image.immutable_ref}}
        state.sandboxes[api_uid] = hashlib.sha256((role+'sandbox').encode()).hexdigest()
    return state, query, names, assets


class KubeEdgeNativeBindingTests(unittest.TestCase):
    """Replay complete provider ownership, image and per-edge sandbox observations."""

    def verify(self, query, names, assets):
        """Exercise the actual backend verifier without process effects."""
        kubeedge_runtime._verify_namespace_pods(  # pylint: disable=protected-access
            query, names['controller'], names, assets, 'kubeedge', node_uids={})

    def test_complete_native_provider_with_two_edges(self):
        """The complete API/CRI fixture has all declared per-edge brokers and pause bindings."""
        _state, query, names, assets = provider_fixture()
        self.verify(query, names, assets)

    def test_static_mirror_uids_bind_both_containers_and_pause_sandboxes(self):
        """File-backed static Pods use their verified mirror hash in native CRI metadata."""
        _state, query, names, assets = static_provider_fixture()
        kubeedge_runtime._verify_namespace_pods(  # pylint: disable=protected-access
            query, names['controller'], names, assets, 'kube-system',
            node_uids={'controller': 'node-controller'})

    def test_completed_flannel_init_binds_api_completion_and_native_image_inventory(self):
        """Past init-process retention is unnecessary for exact completed image evidence."""
        state, query, names, assets = flannel_provider_fixture()
        kubeedge_runtime._verify_namespace_pods(  # pylint: disable=protected-access
            query, names['controller'], names, assets, 'kube-flannel', node_uids={})
        for pod in state.api['pods']['items']:
            for status in pod['status']['initContainerStatuses']:
                identity = status['containerID'].split('://')[1]
                self.assertNotIn(identity, state.native)
                self.assertFalse(any('inspect' in argv and argv[-1] == identity
                                     for _vm_id, argv in state.queries))
                self.assertTrue(any('inspecti' in argv and argv[-1] == status['imageID']
                                    for _vm_id, argv in state.queries))

    def test_completed_init_rejects_changed_completion_image_or_sidecar(self):
        """Completion records must bind the exact fixed component, ID and verified image."""
        for failure in ('exit', 'reason', 'terminal-id', 'duplicate-id', 'image',
                        'native-config', 'native-leaf', 'sidecar', 'missing-image'):
            with self.subTest(failure=failure):
                state, query, names, assets = flannel_provider_fixture()
                pod = state.api['pods']['items'][0]
                status = pod['status']['initContainerStatuses'][0]
                terminal = status['state']['terminated']
                if failure == 'exit':
                    terminal['exitCode'] = 1
                elif failure == 'reason':
                    terminal['reason'] = 'Error'
                elif failure == 'terminal-id':
                    terminal['containerID'] = 'containerd://'+'0'*64
                elif failure == 'duplicate-id':
                    status['containerID'] = pod['status']['containerStatuses'][0]['containerID']
                    terminal['containerID'] = status['containerID']
                elif failure == 'image':
                    status['imageID'] = assets.image('flannel').immutable_ref
                elif failure == 'missing-image':
                    del status['imageID']
                elif failure == 'sidecar':
                    pod['spec']['initContainers'][0]['restartPolicy'] = 'Always'
                else:
                    image = state.image_inspections[status['imageID']]['status']
                    if failure == 'native-config':
                        image['id'] = 'sha256:'+'0'*64
                    else:
                        image['repoDigests'] = ['foreign/image@sha256:'+'0'*64]
                with self.assertRaises(ValueError):
                    kubeedge_runtime._verify_namespace_pods(  # pylint: disable=protected-access
                        query, names['controller'], names, assets, 'kube-flannel', node_uids={})

    def test_static_identity_mutations_fail_without_accepting_either_uid(self):
        """A mirror annotation cannot excuse changed owners or native identities."""
        for failure in ('missing-mirror', 'wrong-hash', 'malformed-mirror',
                        'wrong-source', 'wrong-node',
                        'native-api-uid', 'sandbox-uid', 'collision', 'nonstatic-mirror'):
            with self.subTest(failure=failure):
                state, query, names, assets = static_provider_fixture()
                pods = state.api['pods']['items']
                pod = pods[0]
                annotations = pod['metadata']['annotations']
                identity = pod['status']['containerStatuses'][0]['containerID'].split('://')[1]
                if failure == 'missing-mirror':
                    del annotations['kubernetes.io/config.mirror']
                elif failure == 'wrong-hash':
                    annotations['kubernetes.io/config.hash'] = '0'*32
                elif failure == 'malformed-mirror':
                    annotations['kubernetes.io/config.hash'] = 'z'*32
                    annotations['kubernetes.io/config.mirror'] = 'z'*32
                    state.native_pod_uids[pod['metadata']['uid']] = 'z'*32
                    state.native[identity]['status']['labels']['io.kubernetes.pod.uid'] = 'z'*32
                elif failure == 'wrong-source':
                    annotations['kubernetes.io/config.source'] = 'api'
                elif failure == 'wrong-node':
                    pod['metadata']['ownerReferences'][0]['uid'] = 'foreign-node'
                elif failure == 'native-api-uid':
                    state.native[identity]['status']['labels']['io.kubernetes.pod.uid'] = (
                        pod['metadata']['uid'])
                elif failure == 'sandbox-uid':
                    state.native_pod_uids[pod['metadata']['uid']] = 'foreign-sandbox'
                elif failure == 'collision':
                    other = pods[1]
                    other['metadata']['annotations'].update(annotations)
                    native_uid = annotations['kubernetes.io/config.mirror']
                    state.native_pod_uids[other['metadata']['uid']] = native_uid
                    cid = other['status']['containerStatuses'][0]['containerID'].split('://')[1]
                    state.native[cid]['status']['labels']['io.kubernetes.pod.uid'] = native_uid
                else:
                    other = pods[-1]
                    other['metadata']['annotations'].update(annotations)
                    cid = other['status']['containerStatuses'][0]['containerID'].split('://')[1]
                    state.native[cid]['status']['labels']['io.kubernetes.pod.uid'] = (
                        annotations['kubernetes.io/config.mirror'])
                with self.assertRaises(ValueError):
                    kubeedge_runtime._verify_namespace_pods(  # pylint: disable=protected-access
                        query, names['controller'], names, assets, 'kube-system',
                        node_uids={'controller': 'node-controller'})

    def test_native_mutations_fail_closed(self):
        """Coherent API records cannot excuse missing edges or foreign native identities."""
        for failure in ('missing-edge', 'replica-owner', 'pod-owner', 'image', 'placement',
                        'duplicate-pod', 'native-label', 'native-image', 'sandbox', 'pause',
                        'coherent-component-swap'):
            with self.subTest(failure=failure):
                state, query, names, assets = provider_fixture()
                pods = state.api['pods']['items']
                if failure == 'missing-edge':
                    pods.pop()
                elif failure == 'replica-owner':
                    state.api['replicasets']['items'][0]['metadata']['ownerReferences'][0] = {
                        'kind':'Deployment','name':'foreign','uid':'foreign','controller':True}
                elif failure == 'pod-owner':
                    pods[0]['metadata']['ownerReferences'] = [{
                        'kind':'ReplicaSet','name':'foreign','uid':'foreign','controller':True}]
                elif failure == 'image':
                    pods[0]['spec']['containers'][0]['image'] = 'public/foreign:latest'
                elif failure == 'placement':
                    pods[0]['spec']['nodeName'] = 'edge1'
                elif failure == 'duplicate-pod':
                    pods.append(pods[0])
                elif failure == 'native-label':
                    labels = next(iter(state.native.values()))['status']['labels']
                    labels['io.kubernetes.pod.uid'] = 'foreign'
                elif failure == 'native-image':
                    next(iter(state.native.values()))['status']['imageRef'] = 'sha256:'+'0'*64
                elif failure == 'sandbox':
                    state.sandboxes.clear()
                elif failure == 'pause':
                    state.pause_ref = 'public/pause:latest'
                elif failure == 'coherent-component-swap':
                    first = pods[0]['spec']['containers'][0]
                    second = pods[1]['spec']['containers'][0]
                    first['image'],second['image'] = second['image'],first['image']
                    first_native,second_native,*_ = state.native.values()
                    first_status,second_status = first_native['status'],second_native['status']
                    first_status['imageRef'],second_status['imageRef'] = (
                        second_status['imageRef'],first_status['imageRef'])
                with self.assertRaises(ValueError):
                    self.verify(query, names, assets)
