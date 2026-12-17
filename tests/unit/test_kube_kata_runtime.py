"""Canonical maintained Kata inputs, owner composition and inert native checks."""

# pylint: disable=missing-class-docstring,missing-function-docstring,protected-access
# pylint: disable=import-outside-toplevel

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

from infrastructure.qemu import qemu
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import SoftwareContext, load_software_runtimes, software_action_groups
from modules.software.kubecontrol.node_artifact import NodeArtifact
from tests.unit import test_kubecontrol_inputs, test_scoped_software

ROOT = Path(__file__).resolve().parents[2]


class KubeKataRuntimeTests(unittest.TestCase):  # pylint: disable=too-many-public-methods
    def modules(self):
        from modules.software.kube_kata import descriptor, runtime
        return descriptor, runtime

    def options(self, runtime="kata-qemu", metrics=False):
        options = {**test_kubecontrol_inputs.KubecontrolInputTests().options(), "runtime": runtime,
                   "runtime_filesystem": "overlayfs"}
        if runtime in ("kata-qemu", "kata-fc"):
            options["kata_artifact"] = {"archive": "/private/kata.tar.xz", "sha256":
                "266c906222c85b67867dea3c9bdb58c6da0b656be3a29f9e0bed227c939f3f26"}
            options["image_pins"]["jaeger"] = {
                "source_ref": "jaegertracing/all-in-one@sha256:"
                              "232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf",
                "config_digest": "sha256:"
                                 "fff73fa2c692ad543c12e1a356e6f6783d60858430e08841eb3cccb04d8bf1f6"}
        if runtime == 'kata-fc':
            options['runtime_filesystem'] = 'devmapper'
        if metrics:
            options["resource_metrics"] = {"kubelet_insecure_tls": True}
            options["image_pins"]["metrics-server"] = {
                "source_ref": "registry.k8s.io/metrics-server/metrics-server@sha256:"
                              "78e46b57096ec75e302fbc853e36359555df5c827bb009ecfe66f97474cc2a5a",
                "config_digest": "sha256:"
                                 "48d9cfaaf3904a3821b1e71e50d7cbcf52fb19d5286c59e0f86b1389d189b19c"}
        return options

    def selection(self, runtime="kata-qemu"):
        descriptor, _runtime = self.modules()
        config = descriptor.DESCRIPTOR.resolve_options(self.options(runtime), "fixture", "config")
        return SimpleNamespace(id="maintained-kata", config=config, assigned_vm_ids=(1, 2))

    def test_first_runtime_has_exact_kubernetes_subset_and_worker_only_jaeger(self):
        descriptor, _runtime = self.modules()
        resources = (SimpleNamespace(vm_id=1, tier="cloud", tags={"role": "controller"}),
                     SimpleNamespace(vm_id=2, tier="cloud", tags={"role": "worker"}))
        for arm, count in (("runc", 9), ("kata-qemu", 10), ("kata-fc", 10)):
            selection = self.selection(arm)
            actions = descriptor.DESCRIPTOR.plan_actions(selection, resources)
            images = descriptor.DESCRIPTOR.plan_images(selection, "software.module:owned",
                                                        resources, actions)
            self.assertEqual(len(images), count)
            self.assertEqual(len(actions), 2 if arm == "runc" else 3)
            self.assertEqual(actions[0].vm_ids, (1, 2))
            if arm != "runc":
                jaeger, = (image for image in images if image.role == "jaeger")
                self.assertEqual((jaeger.owner, jaeger.target_vm_ids),
                                 ("software.module:owned", (2,)))

    def test_unimplemented_arms_mutable_inputs_and_extra_roles_refused(self):
        descriptor, _runtime = self.modules()
        for update in ({"runtime": "kata-fc"}, {"runtime_filesystem": "foreign"},
                       {"kata_artifact": {"archive": "relative", "sha256": "a" * 64}}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                descriptor.DESCRIPTOR.resolve_options({**self.options(), **update}, "x", "config")
        options = self.options()
        options["image_pins"]["jaeger"]["source_ref"] = "jaegertracing/all-in-one:1.47"
        with self.assertRaises(ValueError):
            descriptor.DESCRIPTOR.resolve_options(options, "x", "config")
        options = self.options("runc")
        options["kata_artifact"] = self.options()["kata_artifact"]
        with self.assertRaises(ValueError):
            descriptor.DESCRIPTOR.resolve_options(options, "x", "config")

    def test_actual_devmapper_software_dispatch_keeps_the_same_actions_and_worker_scope(self):
        experiment, lock = self.resolved(extra_options={'runtime_filesystem': 'devmapper'})
        loaded = load_software_runtimes(experiment, lock.plan, repo_root=ROOT)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(experiment.software[0].config['runtime_filesystem'], 'devmapper')
        software, = (phase for phase in lock.plan.phases if phase.phase == 'software')
        self.assertEqual(len(software.actions), 3)
        fc, fc_lock = self.resolved('kata-fc')
        self.assertEqual(len(load_software_runtimes(fc, fc_lock.plan, repo_root=ROOT)), 1)
        self.assertEqual(fc.software[0].config['runtime'], 'kata-fc')
        self.assertEqual(fc.software[0].config['runtime_filesystem'], 'devmapper')
        descriptor, _runtime = self.modules()
        with self.assertRaises(ValueError):
            descriptor.DESCRIPTOR.resolve_options({**self.options('runc'),
                'runtime_filesystem': 'devmapper'}, 'x', 'config')

    def test_normal_software_dispatch_rejects_firecracker_benchmark_before_effects(self):
        _descriptor, runtime = self.modules()
        for arm in ('runc', 'kata-qemu', 'kata-fc'):
            experiment, lock = self.resolved(arm)
            plan = replace(lock.plan, targets=(*lock.plan.targets, 'benchmark'))
            experiment = replace(experiment, run=replace(experiment.run, targets=plan.targets))
            with self.subTest(arm=arm), mock.patch.object(runtime, 'prepare') as prepare:
                if arm == 'kata-fc':
                    with self.assertRaisesRegex(ValueError, 'software-only'):
                        load_software_runtimes(experiment, plan, repo_root=ROOT)
                else:
                    self.assertEqual(len(load_software_runtimes(
                        experiment, plan, repo_root=ROOT)), 1)
                prepare.assert_not_called()

    def resolved(self, arm="kata-qemu", metrics=False, *, extra_options=None):
        helper = test_kubecontrol_inputs.KubecontrolInputTests()
        self.addCleanup(helper.doCleanups)
        module, record, option = helper.fixture()
        record["source"]["version"] = "KUBE_GIT_VERSION='v1.27.0'\n"
        helper.save_manifest(module, record, option)
        directory = Path(option["archive"]).parent
        options = {**self.options(arm, metrics), "node_artifact": option, **(extra_options or {})}
        documents = {
            "environment": {"kind": "ContinuumEnvironment", "schema_version": 1,
                            "provider": {"name": "qemu", "config": {
                                "base_path": str(directory / "runtime")}}},
            "software": {"kind": "ContinuumSoftware", "schema_version": 1,
                         "software": {"modules": [{"id": "maintained-kata", "type": "kube_kata",
                             "assign_to": {"match": {"tier": "cloud"}}, "config": options}]}},
            "experiment": {"kind": "ContinuumExperiment", "schema_version": 1,
                           "use": {"environment": "./environment.yaml",
                                   "software": "./software.yaml"},
                           "run": {"targets": ["infrastructure", "software"]},
                           "infrastructure": {"clusters": [{"id": "cloud", "tier": "cloud",
                               "resources": {"vms": {"count": 2, "spec": {
                                   "cores": 2, "memory_gb": 4, "cpu_quota": 1.0}}}}]}},
        }
        for name, document in documents.items():
            (directory / (name + ".yaml")).write_text(yaml.safe_dump(document))
        experiment = resolve_experiment(directory / "experiment.yaml")
        return experiment, prepare_lock(experiment)

    def test_dense_pod_capacity_uses_scoped_kubeadm_configuration(self):
        capacity = {'max_pods': 500, 'node_cidr_prefix': 22}
        experiment, lock = self.resolved('runc', extra_options={'pod_capacity': capacity})
        load_software_runtimes(experiment, lock.plan, repo_root=ROOT)
        self.assertEqual(experiment.software[0].config['pod_capacity'], capacity)
        descriptor, runtime = self.modules()
        for invalid in ({'max_pods': 110, 'node_cidr_prefix': 22}, {'max_pods': 500},
                        {'max_pods': 500.0, 'node_cidr_prefix': 22},
                        {**capacity, 'controller_args': {}}, None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'pod_capacity'):
                descriptor.DESCRIPTOR.resolve_options(
                    {**self.options('runc'), 'pod_capacity': invalid}, 'fixture', 'config')
        fixture, _runtime, context = self.prepared_context('runc')
        kube = runtime.kubecontrol.kubernetes
        assets = SimpleNamespace(authority=fixture.authority, flannel_manifest='',
                                 software_repository=fixture.authority,
                                 image=lambda _role: SimpleNamespace(immutable_ref='pause'))
        join = '/run/continuum-kubeadm-' + '1'*32 + '.sh'
        normal, controller, _names = kube._inventory(context, assets, join)
        self.assertNotIn('continuum_scoped_kubeadm_init', normal['all']['vars'])
        context = replace(context, selection=experiment.software[0])
        dense, _controller, _names = kube._inventory(context, assets, join)
        variables = dense['all']['vars']
        self.assertEqual(variables['continuum_scoped_kubeadm_init_path'], join[:-3]+'-init.yml')
        init, cluster, kubelet = yaml.safe_load_all(variables['continuum_scoped_kubeadm_init'])
        self.assertEqual(init['nodeRegistration']['name'], controller.name.replace('_', ''))
        self.assertEqual(init['localAPIEndpoint']['advertiseAddress'], controller.ip)
        self.assertEqual(cluster['apiServer']['certSANs'], [controller.ip])
        self.assertEqual(cluster['imageRepository'], fixture.authority)
        self.assertEqual(cluster['networking']['podSubnet'], '10.244.0.0/16')
        self.assertEqual(cluster['controllerManager']['extraArgs'], {'node-cidr-mask-size': '22'})
        self.assertEqual(kubelet, {'apiVersion': 'kubelet.config.k8s.io/v1beta1',
                                  'kind': 'KubeletConfiguration', 'maxPods': 500})

    def _capacity_readback(self):
        _fixture, runtime, context = self.prepared_context('runc')
        kube = runtime.kubecontrol.kubernetes
        controller = context.targets[0][1]
        names = {guest.name.replace('_', ''): guest.ip for _vm, guest in context.targets}
        nodes = []
        native = {}
        for index, (name, address) in enumerate(names.items()):
            cidr = f'10.244.{4 * index}.0/22'
            nodes.append({'metadata': {'name': name},
                'spec': {'podCIDR': cidr, 'podCIDRs': [cidr]}, 'status': {
                    'allocatable': {'pods': '500'},
                    'addresses': [{'type': 'InternalIP', 'address': address}],
                    'conditions': [{'type': 'Ready', 'status': 'True'},
                                   {'type': 'NetworkUnavailable', 'status': 'False',
                                    'reason': 'FlannelIsUp'}]}})
            native[name] = ['FLANNEL_NETWORK=10.244.0.0/16',
                            f'FLANNEL_SUBNET=10.244.{4 * index}.1/22']

        def query(guest, args):
            if args[0] == 'kubectl':
                self.assertEqual(guest, controller)
                self.assertEqual(args, ('kubectl', '--request-timeout=10s', 'get',
                                        'nodes', '-o', 'json'))
                return [json.dumps({'items': nodes})]
            self.assertEqual(args, ('sudo', '-n', 'cat', '/run/flannel/subnet.env'))
            return native[guest.name.replace('_', '')]

        probe = mock.Mock(side_effect=query)
        expected = {'max_pods': 500, 'node_cidr_prefix': 22}

        def check():
            kube._check_pod_capacity(probe, controller, names, context.targets, expected)

        worker = nodes[1]
        return check, worker, native[worker['metadata']['name']], probe

    def test_dense_readback_checks_node_capacity_and_each_flannel_assignment(self):
        check, worker, native, probe = self._capacity_readback()
        check()
        self.assertEqual(probe.call_count, 3)
        capacity = worker['status']['allocatable']
        capacity['pods'] = '110'
        with self.assertRaisesRegex(ValueError, 'unexpected pod capacity or CIDR'):
            check()
        capacity['pods'] = '500'
        native.append('FLANNEL_NETWORK=10.245.0.0/16')
        with self.assertRaisesRegex(ValueError, 'Flannel subnet differs'):
            check()
        native.pop()
        native[1] = 'FLANNEL_SUBNET=10.244.0.1/22'
        with self.assertRaisesRegex(ValueError, 'Flannel subnet differs'):
            check()

    def test_ready_worker_can_lag_flannel_until_the_last_capacity_probe(self):
        check, worker, _native, probe = self._capacity_readback()
        conditions = worker['status']['conditions']
        signal = conditions.pop()

        def settle(seconds):
            self.assertEqual(seconds, 5)
            if probe.call_count == 4:
                conditions.append(signal)

        with mock.patch('modules.software.kubernetes.runtime.time.sleep', side_effect=settle):
            check()
        self.assertEqual([call.args[1][0] for call in probe.call_args_list],
                         ['kubectl'] * 5 + ['sudo'] * 2)

    def test_missing_flannel_condition_exhausts_before_native_reads(self):
        check, worker, _native, probe = self._capacity_readback()
        worker['status']['conditions'].pop()
        with mock.patch('modules.software.kubernetes.runtime.time.sleep') as wait:
            with self.assertRaisesRegex(ValueError, 'Flannel.*' + worker['metadata']['name']):
                check()
        self.assertEqual(wait.call_args_list, [mock.call(5)] * 4)
        self.assertEqual(probe.call_count, 5)

    def test_flannel_wait_rechecks_the_scoped_node_and_assignment(self):
        for changed in ('pods', 'ip', 'cidr'):
            with self.subTest(changed=changed):
                self._assert_changed_assignment_rejected(changed)

    def _assert_changed_assignment_rejected(self, changed):
        check, worker, _native, probe = self._capacity_readback()
        status = worker['status']
        signal = status['conditions'].pop()

        def replace_assignment(_seconds):
            status['conditions'].append(signal)
            if changed == 'pods':
                status['allocatable']['pods'] = '110'
            elif changed == 'ip':
                status['addresses'][0]['address'] = '192.0.2.1'
            else:
                worker['spec'] = {'podCIDR': '10.244.8.0/22',
                                  'podCIDRs': ['10.244.8.0/22']}

        with mock.patch('modules.software.kubernetes.runtime.time.sleep',
                        side_effect=replace_assignment), self.assertRaises(ValueError):
            check()
        self.assertEqual(probe.call_count, 2)

    def test_invalid_flannel_condition_and_command_errors_are_not_retried(self):
        check, worker, _native, probe = self._capacity_readback()
        conditions = worker['status']['conditions']
        signal = conditions.pop()
        with mock.patch('modules.software.kubernetes.runtime.time.sleep') as wait:
            for flags in ([signal, signal], [dict(signal, status='True')],
                          [dict(signal, reason='Other')], [{'type': 'NetworkUnavailable'}]):
                conditions[1:] = flags
                with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, 'Flannel'):
                    check()
            conditions[1:] = [signal]
            query = probe.side_effect

            def unreachable(guest, args):
                if args[0] == 'kubectl':
                    return query(guest, args)
                raise TimeoutError('SSH timeout')

            probe.side_effect = ValueError('bad node query')
            with self.assertRaisesRegex(ValueError, 'bad node query'):
                check()
            probe.side_effect = unreachable
            with self.assertRaisesRegex(TimeoutError, 'SSH timeout'):
                check()
            wait.assert_not_called()

    def test_optional_metrics_actual_frozen_dispatch_preserves_default_action_shapes(self):
        descriptor, _runtime = self.modules()
        for arm in ("runc", "kata-qemu"):
            baseline, baseline_lock = self.resolved(arm)
            experiment, lock = self.resolved(arm, metrics=True)
            self.assertNotIn("resource_metrics", baseline.software[0].config)
            admitted = load_software_runtimes(experiment, lock.plan, repo_root=ROOT)
            self.assertEqual(len(admitted), 1)
            phase = next(item for item in lock.plan.phases if item.phase == "software")
            original = next(item for item in baseline_lock.plan.phases
                            if item.phase == "software")
            self.assertEqual((len(phase.actions), len(phase.images)),
                             (len(original.actions) + 1, len(original.images) + 1))
            self.assertEqual(phase.actions[-1].action.vm_ids, (1,))
            image, = (image for image in phase.images if image.role == "metrics-server")
            self.assertEqual(image.target_vm_ids, (1, 2))
            bad = self.options(arm, metrics=True)
            for change in ({"kubelet_insecure_tls": 1}, {"unknown": True}, {}):
                with self.subTest(arm=arm, option=change), self.assertRaises(ValueError):
                    descriptor.DESCRIPTOR.resolve_options(
                        {**bad, "resource_metrics": change}, "fixture", "config")
            with self.assertRaises(ValueError):
                descriptor.DESCRIPTOR.resolve_options(
                    {**bad, "resource_metrics": None}, "fixture", "config")

    def test_actual_frozen_dispatch_and_artifact_base_preserve_true_owner(self):
        _descriptor, runtime = self.modules()
        for arm in ("runc", "kata-qemu", "kata-fc"):
            experiment, lock = self.resolved(arm)
            admitted = load_software_runtimes(experiment, lock.plan, repo_root=ROOT)
            owner, = admitted
            self.assertEqual((owner.id, admitted[owner].module_type),
                             ("maintained-kata", "kube_kata"))
            selection, = experiment.software
            actions = software_action_groups(experiment, lock.plan)[owner]
            with mock.patch.object(runtime.artifact, "verify_archive") as archive:
                recipe = runtime.base_recipe(selection, "127.0.0.1:5000")
            self.assertEqual(recipe.playbooks[0], "modules/software/kubecontrol/base.yml")
            self.assertEqual(recipe.variables["rm_k8s_binary_override_tarball_path"],
                             selection.config["node_artifact"]["archive"])
            closure = qemu.validate_base_recipe_sources({
                "base": str(ROOT), "infrastructure": {"wireless_network_preset": ""},
                "domains": {"software": {"modules": [{"id": selection.id,
                    "type": "kube_kata", "config": {}}]}},
            }, recipe)
            self.assertIn(str(ROOT / "roles/resource_manager/kubecontrol_node/files/check_node.py"),
                          closure)
            kata_role = ROOT / "roles/resource_manager/kata_containers/tasks/canonical.yml"
            self.assertNotIn(str(kata_role), closure)
            if arm != "runc":
                archive.assert_called_once_with(selection.config["kata_artifact"])
            else:
                archive.assert_not_called()
            bad_action = replace(actions[0], action=replace(actions[0].action, vm_ids=(1,)))
            with self.assertRaises(ValueError):
                runtime.preflight(experiment, lock.plan, selection, (bad_action, *actions[1:]))

    def test_corrupt_kata_archive_refused_before_kubernetes_queries_or_actions(self):
        _descriptor, runtime = self.modules()
        context = SimpleNamespace(selection=self.selection())
        with mock.patch.object(runtime.artifact, "verify_archive",
                               side_effect=ValueError("hash")), \
                mock.patch.object(runtime.kubecontrol, "prepare") as backend:
            with self.assertRaisesRegex(ValueError, "hash"):
                runtime.prepare(context)
            backend.assert_not_called()

    def test_private_clock_witness_admits_exact_one_and_hundred_pod_inputs(self):
        from modules.benchmarks.empty_kata import runtime as empty_kata
        from modules.runtime_dispatch import load_benchmark_runtime
        from modules.software.kube_kata import artifact, metrics

        option = {'path': '/operator/witness', 'sha256': artifact.WITNESS_SHA256}
        experiment, lock = self.resolved(extra_options={'clock_witness': option})
        with self.assertRaises(ValueError):
            load_software_runtimes(experiment, lock.plan, repo_root=ROOT)
        directory = Path(experiment.provider.config['base_path']).parent
        env_file = directory/'environment.yaml'
        env = yaml.safe_load(env_file.read_bytes())
        config = env['provider']['config']
        config.update(cpu_pin=True, delete_on_exit=True, guest_release='22.04', netperf=False)
        env_file.write_text(yaml.safe_dump(env))
        canonical = (ROOT/'configs/experiments/parity/qemu_kube_kata_empty_startup'
                     /'01_kube_kata_empty_pod.yaml')
        case = yaml.safe_load(canonical.read_bytes())
        case['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
        case['benchmark']['config']['applications_per_worker'] = 1
        fixture = directory/'experiment.yaml'
        fixture.write_text(yaml.safe_dump(case))
        current = resolve_experiment(fixture)
        prepared = prepare_lock(current)
        self.assertEqual(load_benchmark_runtime(prepared, repo_root=ROOT).procedure_id,
                         'empty_kata')
        self.assertEqual(len(load_software_runtimes(current, prepared.plan, repo_root=ROOT)), 1)
        self.assertIn('clock-witness.json', empty_kata.result_roles({
            'applications_per_worker': 1, 'clock_witness_sha256': artifact.WITNESS_SHA256}))
        self.assertNotIn('clock-witness.json', empty_kata.result_roles({
            'applications_per_worker': 1}))
        case['benchmark']['config']['applications_per_worker'] = 100
        fixture.write_text(yaml.safe_dump(case))
        dense = resolve_experiment(fixture)
        with self.assertRaisesRegex(ValueError, 'hundred-Pod'):
            load_benchmark_runtime(prepare_lock(dense), repo_root=ROOT)

        software_path = directory/'software.yaml'
        software = yaml.safe_load(software_path.read_bytes())
        owner = software['software']['modules'][0]['config']
        owner['node_artifact'].update(
            sha256='1a93540528d0b68c41294f997d09c75ad682d383693d0470254571de7781b2b7',
            manifest_sha256='3ced1e3c3b523bf227cff953c1ba58dd65b25755057c554e16c7c23bcdc618d3')
        owner['resource_metrics'] = {'kubelet_insecure_tls': True, 'r04_selection_capture': True}
        owner['image_pins']['metrics-server'] = {
            'source_ref': 'oci-archive:/operator/transport.tar@'+metrics.R04_TRANSPORT_LEAF,
            'config_digest': metrics.R04_TRANSPORT_CONFIG}
        software_path.write_text(yaml.safe_dump(software))
        dense = resolve_experiment(fixture)
        dense_lock = prepare_lock(dense)
        self.assertEqual(load_benchmark_runtime(dense_lock, repo_root=ROOT).procedure_id,
                         'empty_kata')
        self.assertEqual(len(load_software_runtimes(dense, dense_lock.plan, repo_root=ROOT)), 1)
        self.assertEqual(empty_kata.result_roles({
            'applications_per_worker': 100, 'clock_witness_sha256': artifact.WITNESS_SHA256}),
            (*empty_kata.HUNDRED_ROLES, 'clock-witness.json'))
        owner['image_pins']['metrics-server'].update(
            source_ref='oci-archive:/operator/old.tar@'+metrics.R04_CAPTURE_LEAF,
            config_digest=metrics.R04_CAPTURE_CONFIG)
        software_path.write_text(yaml.safe_dump(software))
        wrong_producer = resolve_experiment(fixture)
        with self.assertRaisesRegex(ValueError, 'hundred-Pod'):
            load_benchmark_runtime(prepare_lock(wrong_producer), repo_root=ROOT)

    def test_private_clock_wrapper_is_exact_and_only_for_qemu(self):
        _descriptor, runtime = self.modules()
        nonce = '9'*32
        context = SimpleNamespace(evidence_root=Path('/invocation')/nonce/'software/module-2')
        self.assertEqual(runtime._witness_nonce(context), nonce)
        task = ROOT/'roles/resource_manager/kata_containers/tasks/clock_witness.yml'
        recipe = yaml.safe_load(task.read_bytes())
        wrapper = recipe[-1]['ansible.builtin.copy']['content'].replace(
            '{{ rm_kata_containers_clock_witness_nonce }}', nonce)
        self.assertEqual(wrapper, runtime._shim_wrapper('qemu', nonce))
        self.assertEqual(runtime._shim_wrapper('fc', nonce), runtime._shim_wrapper('fc'))

    def test_public_archive_reader_refuses_corruption_and_links(self):
        from modules.software.kube_kata import artifact
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "kata.tar.xz"
            raw = b"stand-in for the separately pinned public archive"
            path.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            with mock.patch.object(artifact, "RELEASE_BYTES", len(raw)), \
                    mock.patch.object(artifact, "RELEASE_SHA256", digest):
                self.assertEqual(artifact.verify_archive({"archive": str(path), "sha256": digest}),
                                 path)
                path.write_bytes(b"X" + raw[1:])
                with self.assertRaisesRegex(ValueError, "hash"):
                    artifact.verify_archive({"archive": str(path), "sha256": digest})
                link = Path(directory) / "link"
                link.symlink_to(path)
                with self.assertRaisesRegex(ValueError, "canonical"):
                    artifact.verify_archive({"archive": str(link), "sha256": digest})

    def test_normal_pilot_requires_the_existing_admitted_flannel_for_kata(self):
        from modules import pilot_execution
        experiment, _lock = self.resolved("runc")
        with self.assertRaisesRegex(ValueError, "flannel_manifest"):
            pilot_execution._software_flannel(
                experiment, SimpleNamespace(flannel_manifest=None))

    def test_canonical_role_refuses_bad_bytes_before_extraction_and_cleans_stage(self):
        role = ROOT / "roles/resource_manager/kata_containers/tasks/main.yml"
        tasks = yaml.safe_load(role.read_text())
        self.assertTrue(any(task.get("ansible.builtin.import_tasks") == "canonical.yml"
                            for task in tasks), "explicit canonical role branch is missing")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            role_root = root / "roles/kata_containers"
            shutil.copytree(role.parent.parent, role_root)
            canonical = role_root / "tasks/canonical.yml"
            tasks = yaml.safe_load(canonical.read_text())
            marker = root / "EXTRACTION-WAS-REACHED"
            for task in tasks[2]["block"]:
                if "ansible.builtin.unarchive" in task:
                    del task["ansible.builtin.unarchive"]
                    task["ansible.builtin.command"] = {"argv": [sys.executable, "-c",
                        "from pathlib import Path; Path(" + repr(str(marker))
                        + ").touch(); raise SystemExit(1)"]}
            canonical.write_text(yaml.safe_dump(tasks, sort_keys=False))
            archive = root / "wrong.tar.xz"
            archive.write_bytes(b"wrong")
            play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                     "become": False, "vars": {
                         "ansible_python_interpreter": sys.executable,
                         "ansible_remote_tmp": str(root / "remote"),
                         "rm_kata_containers_canonical": True,
                         "rm_kata_containers_use_overlayfs": True,
                         "rm_kata_containers_archive": str(archive),
                         "rm_kata_containers_archive_sha256":
                             self.options()["kata_artifact"]["sha256"],
                         "rm_kata_containers_jaeger_image_ref": "127.0.0.1:5000/jaeger@sha256:"
                             "232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf",
                         "rm_kata_containers_owner": "software.module:owned",
                         "rm_kata_containers_guest_uuid": "00000000-0000-0000-0000-000000000002",
                         "rm_kata_containers_jaeger_container_name":
                             "continuum-kata-00000000-0000-0000-0000-000000000002",
                     }, "roles": ["kata_containers"]}]
            path = root / "play.yml"
            path.write_text(yaml.safe_dump(play))
            environment = {**os.environ, "ANSIBLE_ROLES_PATH": str(root / "roles"),
                           "ANSIBLE_LOCAL_TEMP": str(root / "local"),
                           "ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"}
            executable = Path(sys.executable).with_name("ansible-playbook")
            result = subprocess.run([str(executable), "-i", "localhost,", str(path)],
                                    env=environment, capture_output=True, text=True,
                                    check=False, timeout=60)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Refuse changed release bytes", result.stdout, result.stderr)
            self.assertIn("Remove only this invocation private Kata archive staging", result.stdout)
            self.assertNotIn("Download Kata static release archive", result.stdout)
            self.assertNotIn("TASK [kata_containers : Extract", result.stdout)
            self.assertFalse(marker.exists())

    def test_real_canonical_input_assert_accepts_shared_jaeger_and_refuses_wrong_refs(self):
        """Exercise only the actual inert input assertion, never installation tasks."""
        role = ROOT / "roles/resource_manager/kata_containers/tasks/canonical.yml"
        guard = yaml.safe_load(role.read_text())[0]
        digest = '232e9d012ed3d9cffd304b74539e4c8792cee70042283de9975d9195578541bf'
        direct = '127.0.0.1:5000/jaeger@sha256:' + digest
        prefix = '127.0.0.1:5000/continuum/group/research-04.test_owner/software/'
        shared = prefix + 'a' * 64 + '/jaeger@sha256:' + digest
        cases = [('direct', direct, True), ('shared', shared, True),
                 ('foreign_authority', shared.replace('127.0.0.1', '192.0.2.1'), False),
                 ('foreign_root', shared.replace('/continuum/', '/foreign/'), False),
                 ('wrong_digest', shared[:-1] + '0', False),
                 ('tag', shared.split('@')[0] + ':1.47', False),
                 ('missing_namespace', '127.0.0.1:5000/continuum/software/' + 'a' * 64
                  + '/jaeger@sha256:' + digest, False),
                 ('uppercase_namespace', shared.replace('/group/', '/Group/'), False),
                 ('empty_component', shared.replace('/group/', '/group//'), False),
                 ('bad_component', shared.replace('/group/', '/group-/'), False),
                 ('uppercase_cohort', prefix + 'A' * 64 + '/jaeger@sha256:' + digest, False),
                 ('short_cohort', prefix + 'a' * 63 + '/jaeger@sha256:' + digest, False),
                 ('wrong_image', shared.replace('/jaeger@', '/pause@'), False),
                 ('trailing_path', shared + '/extra', False)]
        tasks = []
        for label, reference, accepted in cases:
            tasks.extend([{**guard, 'name': label, 'vars': {
                'rm_kata_containers_jaeger_image_ref': reference},
                'register': 'observed_guard', 'ignore_errors': True},
                {'name': 'Check ' + label, 'ansible.builtin.assert': {
                    'that': ['observed_guard.failed == ' + str(not accepted).lower()]}}])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'become': False, 'vars': {
                         'rm_kata_containers_version': '3.1.3',
                         'rm_kata_containers_runtime_filesystem': 'overlayfs',
                         'rm_kata_containers_runtime': 'kata-qemu',
                         'rm_kata_containers_use_overlayfs': True,
                         'rm_kata_containers_archive': '/inert/not-used.tar.xz',
                         'rm_kata_containers_archive_sha256':
                             self.options()['kata_artifact']['sha256'],
                         'rm_kata_containers_owner': 'software.module:owned',
                         'rm_kata_containers_guest_uuid': '00000000-0000-0000-0000-000000000002',
                         'rm_kata_containers_jaeger_container_name':
                             'continuum-kata-00000000-0000-0000-0000-000000000002',
                     }, 'tasks': tasks}]
            path = root / 'play.yml'
            path.write_text(yaml.safe_dump(play, sort_keys=False))
            environment = {**os.environ, 'ANSIBLE_LOCAL_TEMP': str(root / 'local'),
                           'ANSIBLE_STDOUT_CALLBACK': 'default', 'ANSIBLE_NOCOLOR': '1'}
            executable = Path(sys.executable).with_name('ansible-playbook')
            result = subprocess.run([str(executable), '-i', 'localhost,', str(path)],
                                    env=environment, capture_output=True, text=True,
                                    check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_real_jaeger_guard_accepts_exact_absence_and_refuses_foreign_or_errors(self):
        role = ROOT / "roles/resource_manager/kata_containers/tasks/canonical.yml"
        block = yaml.safe_load(role.read_text())[2]["block"]
        guard = next(task for task in block
                     if task["name"] == "Refuse a conflicting Jaeger container")
        name = "continuum-kata-00000000-0000-0000-0000-000000000002"
        owner = "software.module:maintained-kata"
        guest_uuid = "00000000-0000-0000-0000-000000000002"

        def existing(observed_owner=owner, observed_uuid=guest_uuid):
            return {"rc": 0, "stderr": "", "stdout": json.dumps([{"Config": {"Labels": {
                "io.continuum.owner": observed_owner,
                "io.continuum.guest_uuid": observed_uuid}}}])}

        absence = {"rc": 1, "stdout": "[]\n", "stderr":
                   "Error response from daemon: No such container: " + name + "\n"}
        cases = [("docker26_absence", absence, True),
                 ("legacy_container_absence", {**absence, "stderr":
                  "Error: No such container: " + name + "\n"}, True),
                 ("legacy_object_absence", {**absence, "stderr":
                  "Error: No such object: " + name + "\n"}, True),
                 ("owned_existing", existing(), True),
                 ("foreign_owner", existing("software.module:foreign"), False),
                 ("foreign_guest", existing(observed_uuid="foreign"), False),
                 ("wrong_absence_name", {**absence, "stderr":
                  absence["stderr"].replace(name, "another-container")}, False),
                 ("daemon_error", {**absence, "stderr":
                  "Cannot connect to the Docker daemon\n"}, False),
                 ("mixed_error", {**absence, "stderr":
                  absence["stderr"] + "unexpected daemon error\n"}, False),
                 ("unexpected_stdout", {**absence, "stdout": "unexpected\n"}, False),
                 ("other_status", {**absence, "rc": 2}, False)]
        tasks = []
        for label, record, accepted in cases:
            tasks.extend([{**guard, "name": label, "vars": {
                "rm_kata_containers_existing": record}, "register": "observed_guard",
                "ignore_errors": True}, {"name": "Check " + label,
                "ansible.builtin.assert": {"that": [
                    "observed_guard.failed == " + str(not accepted).lower()]}}])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            play = [{"hosts": "localhost", "connection": "local", "gather_facts": False,
                     "become": False, "vars": {
                         "rm_kata_containers_jaeger_container_name": name,
                         "rm_kata_containers_owner": owner,
                         "rm_kata_containers_guest_uuid": guest_uuid}, "tasks": tasks}]
            path = root / "play.yml"
            path.write_text(yaml.safe_dump(play, sort_keys=False))
            environment = {**os.environ, "ANSIBLE_LOCAL_TEMP": str(root / "local"),
                           "ANSIBLE_STDOUT_CALLBACK": "default", "ANSIBLE_NOCOLOR": "1"}
            executable = Path(sys.executable).with_name("ansible-playbook")
            result = subprocess.run([str(executable), "-i", "localhost,", str(path)],
                                    env=environment, capture_output=True, text=True,
                                    check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("docker inspect rc=1; stderr=Cannot connect", result.stdout)

    def prepared_context(self, arm="kata-qemu", metrics=False):
        descriptor, runtime = self.modules()
        fixture = test_scoped_software.ScopedSoftwareTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        options = descriptor.DESCRIPTOR.resolve_options(self.options(arm, metrics),
                                                         "fixture", "config")
        selection = replace(fixture.experiment.software[0], descriptor=descriptor.DESCRIPTOR,
                            config=options)
        resources = tuple(vm for vm in fixture.experiment.infrastructure.resources
                          if vm.vm_id in selection.assigned_vm_ids)
        actions = tuple(SimpleNamespace(action=action) for action in
                        descriptor.DESCRIPTOR.plan_actions(selection, resources))
        images = descriptor.DESCRIPTOR.plan_images(selection, "software.module:" + selection.id,
                                                   resources, actions)
        staged = tuple(test_scoped_software.StagedImage(
            image.local_name,
            f"{fixture.authority}/{image.local_name.split(':')[0]}@{image.source_manifest_digest}",
            test_scoped_software.ImageIdentity(test_scoped_software.LeafManifest(
                image.source_manifest_digest,
                test_scoped_software.BlobDescriptor(image.expected_config_digest, 1, "config"), ()),
                "linux/amd64"), ((image.owner, image.role),)) for image in images)
        fixture.images = {image.role: (f"{fixture.authority}/{record.local_name}",
                                      record.immutable_ref, record.identity.config_digest)
                          for image, record in zip(images, staged)}
        context = SoftwareContext(
            selection, actions, tuple((vm, guest) for vm in resources for guest in fixture.guests
                                      if guest.vm_id == vm.vm_id),
            fixture.runner, fixture.key, fixture.known_hosts, fixture.root, images, staged,
            fixture.forwards, fixture.flannel_source, fixture.root,
        )
        return fixture, runtime, context

    def native_query(self, fixture, context, _context, guest, arguments, **options):
        # pylint: disable=too-many-return-statements
        descriptor, _runtime = self.modules()
        self.assertEqual(_context.selection.id, context.selection.id)
        self.assertIn(guest, [binding for _resource, binding in context.targets])
        if arguments[0] == '/usr/bin/dpkg-query':
            return ['containerd.io=1.7.27-1', 'docker-ce=5:26.1.3-1~ubuntu.22.04~jammy',
                    'docker-ce-cli=5:26.1.3-1~ubuntu.22.04~jammy']
        if arguments[0] == "/usr/bin/kubectl":
            self.assertIsNotNone(options["stderr_policy"])
            return [json.dumps({"items": [{"metadata": {"name": name}, "handler": name}
                                         for name in ("kata-qemu", "kata-fc", "runc")]})]
        if arguments[0] == "/opt/kata/bin/kata-runtime":
            return ["kata-runtime  : 3.1.3", "   OCI specs: 1.0.2-dev"]
        if arguments[:4] == ["sudo", "-n", "/bin/sh", "-c"]:
            return []
        if arguments[0] == "cat":
            hypervisor = "qemu" if "qemu" in arguments[1] else "fc"
            return ["#!/bin/bash", "KATA_CONF_FILE=/opt/kata/share/defaults/kata-containers/"
                    f"configuration-{hypervisor}.toml /opt/kata/bin/containerd-shim-kata-v2 \"$@\""]
        if arguments[:3] == ["sudo", "-n", "cat"]:
            if arguments[-1] == "/etc/containerd/config.toml":
                return ['[plugins."io.containerd.grpc.v1.cri".containerd]',
                        'snapshotter="overlayfs"', 'default_runtime_name="runc"',
                        *[f'[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.kata-{name}]\n'
                          f'runtime_type="io.containerd.kata-{name}.v2"'
                          for name in ("qemu", "fc")]]
            return ['[runtime]', 'enable_tracing=true']
        if arguments[:4] == ["sudo", "-n", "docker", "inspect"]:
            return [json.dumps([{"State": {"Running": True}, "Image": descriptor.JAEGER_CONFIG,
                "Config": {"Image": fixture.images["jaeger"][1], "Labels": {
                    "io.continuum.owner": "software.module:" + context.selection.id,
                    "io.continuum.guest_uuid": guest.uuid}}}])]
        if arguments[:4] == ["sudo", "-n", "docker", "image"]:
            return [json.dumps([{"Id": descriptor.JAEGER_CONFIG,
                                 "RepoDigests": [fixture.images["jaeger"][1]]}])]
        if arguments[0] == "curl":
            return ['{"data": [], "errors": null}']
        output, errors = fixture.command(["ssh", "--", guest.name + "@" + guest.ip, *arguments])
        self.assertFalse(errors)
        if arguments[-1] == "info":
            result = json.loads(output[0])
            result["config"]["containerd"] = {
                "snapshotter": "overlayfs", "defaultRuntimeName": "runc",
                "runtimes": {"kata-" + name: {"runtimeType": f"io.containerd.kata-{name}.v2"}
                             for name in ("qemu", "fc")}}
            return [json.dumps(result)]
        return output

    def test_real_kubernetes_prepare_and_three_inventories_keep_owner_and_worker_scope(self):
        fixture, runtime, context = self.prepared_context()
        node = NodeArtifact(Path("/private/node.tar.gz"), "a" * 64, {"version": "v1.27.0"}, {}, {})
        calls = []

        def query(*args, **kwargs):
            calls.append(args[2])
            return self.native_query(fixture, context, *args, **kwargs)

        with mock.patch.object(runtime.artifact, "verify_archive",
                               return_value=Path("/kata.tar.xz")), \
                mock.patch.object(runtime.kubecontrol, "verify_node_artifact", return_value=node), \
                mock.patch.object(runtime, "retained_query", side_effect=query), \
                mock.patch.object(runtime.kubecontrol.kubernetes, "retained_query",
                                  side_effect=query), \
                mock.patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                           hashlib.sha256(fixture.flannel_source).hexdigest()):
            prepared = runtime.prepare(context)
            self.assertEqual(len(prepared.inventories), 3)
            workers = prepared.inventories[2]["all"]["children"]["clouds"]["children"]
            worker = workers["kata_worker_2"]
            self.assertEqual(worker["vars"]["rm_kata_containers_guest_uuid"],
                             context.targets[1][1].uuid)
            self.assertNotIn("rm_kata_containers_guest_uuid",
                prepared.inventories[2]["all"]["children"]["cloudcontroller"]["hosts"]["vm_1"])
            variables = prepared.inventories[2]["all"]["vars"]
            self.assertEqual(variables["rm_kata_containers_jaeger_image_ref"],
                             fixture.images["jaeger"][1])
            for index in (0, 1, 2):
                prepared.after_action(index)
            with self.assertRaisesRegex(ValueError, "index"):
                prepared.after_action(3)
        self.assertTrue(any("runtimeclass" in arguments for arguments in calls))
        self.assertTrue(any("/opt/kata/bin/kata-runtime" in arguments for arguments in calls))
        self.assertIsNone(runtime.RUNTIME.verify_retained)

    def test_devmapper_native_readback_requires_owned_pool_service_and_loaded_plugin(self):
        _fixture, runtime, context = self.prepared_context()
        guest = context.targets[1][1]
        root = '/var/lib/continuum-kata-devmapper/'+guest.uuid
        owner = 'software.module:'+context.selection.id
        pool = 'continuum-kata-'+guest.uuid.replace('-', '')
        source_hash = hashlib.sha256((ROOT/
            'roles/resource_manager/kata_containers/files/devmapper.py').read_bytes()).hexdigest()
        observed = {'status_result': 'verified', 'owner': owner, 'guest_uuid': guest.uuid,
            'pool_name': pool, 'root_path': root,
            'source_sha256': source_hash,
            'receipt': {'uid': 0, 'schema_version': 1, 'pool_name': pool, 'owner': owner,
                'guest_uuid': guest.uuid, 'files': {}}, 'loops': {},
            'physical': {'filesystem_available_before_bytes': 8*1024**3,
                'filesystem_available_bytes': 8*1024**3-4096,
                'backing_allocated_bytes': {'data': 4096, 'meta': 8192}}}
        for index, (name, size) in enumerate((('data', 20*1024**3), ('meta', 10*1024**3))):
            observed['receipt']['files'][name] = {
                'name': name, 'bytes': size, 'device': 42, 'inode': index+100}
            observed['loops'][name] = {'backing': root+'/'+name, 'bytes': size,
                'device': '7:'+str(index), 'backing_inode': index+100,
                'backing_device': f'{os.major(42)}:{os.minor(42)}'}
        output = [[json.dumps(observed)],
                  ['ActiveState=active', 'Result=success', 'ExecMainStatus=0'],
                  ['Requires=continuum-kata-devmapper.service',
                   'After=local-fs.target continuum-kata-devmapper.service'],
                  ['io.containerd.snapshotter.v1 devmapper linux/amd64 ok']]
        with mock.patch.object(runtime, 'retained_query', side_effect=output) as query:
            runtime._pool_readback(context, guest)
        self.assertTrue(all(call.args[1] == guest for call in query.call_args_list))
        self.assertEqual(query.call_args_list[0].kwargs['timeout'], 60)
        self.assertIs(query.call_args_list[-1].kwargs['stderr_policy'], runtime._plugin_stderr)
        for kind in ('owner', 'service', 'ordering', 'plugin'):
            values = [list(lines) for lines in output]
            if kind == 'owner':
                changed = json.loads(values[0][0])
                changed['receipt']['owner'] = 'software.module:foreign'
                values[0] = [json.dumps(changed)]
            elif kind == 'service':
                values[1][0] = 'ActiveState=failed'
            elif kind == 'ordering':
                values[2][0] = 'Requires=local-fs.target'
            else:
                values[3][0] = 'io.containerd.snapshotter.v1 devmapper linux/amd64 error'
            with self.subTest(kind=kind), \
                    mock.patch.object(runtime, 'retained_query', side_effect=values), \
                    self.assertRaises(ValueError):
                runtime._pool_readback(context, guest)

    def test_plugin_warning_policy_is_exact_worker_query_only(self):
        _fixture, runtime, context = self.prepared_context()
        warnings = b''.join((
            b'time="2026-11-23T12:01:02Z" level=warning msg='+json.dumps(
                'DEPRECATION: The `'+name+'` property of '
                '`[plugins."io.containerd.grpc.v1.cri".registry]` is deprecated since containerd '
                'v1.5 and will be removed in containerd v2.1. Use `config_path` instead.'
            ).encode()+b'\n') for name in ('configs', 'mirrors'))
        self.assertTrue(runtime._plugin_stderr(warnings))
        for invalid in (warnings+ b'error\n', warnings[:-1], warnings+warnings,
                        warnings.replace(b'level=warning', b'level=error'),
                        warnings.replace(b'12:01:02Z', b'12:01:02+01:99'),
                        warnings.replace(b'2026-11-23', b'2026-13-23')):
            self.assertFalse(runtime._plugin_stderr(invalid))
        with mock.patch.object(runtime, 'retained_query', return_value=[]) as query:
            runtime._query(context, context.targets[0][1], list(runtime.PLUGIN_QUERY))
            self.assertIsNone(query.call_args.kwargs['stderr_policy'])
            runtime._query(context, context.targets[1][1], [*runtime.PLUGIN_QUERY, '--extra'])
            self.assertIsNone(query.call_args.kwargs['stderr_policy'])
            runtime._query(context, context.targets[1][1], list(runtime.PLUGIN_QUERY))
            self.assertIs(query.call_args.kwargs['stderr_policy'], runtime._plugin_stderr)

    def test_qemu_devmapper_uses_one_sandbox_cgroup_only_with_typed_native_readback(self):
        for value in ('false', None, '1', '"true"'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'cgroup'):
                self._devmapper_case('kata-qemu', ('sandbox-cgroup', value))

    def test_real_qemu_devmapper_cgroup_task_is_scoped_and_idempotent(self):
        block = yaml.safe_load((ROOT/'roles/resource_manager/kata_containers/tasks/'
                                'canonical.yml').read_text())[2]['block']
        task = next(row for row in block if row['name'] ==
                    'Use one systemd sandbox cgroup for QEMU devmapper')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tasks = []
            paths = []
            for arm, filesystem in (('kata-qemu', 'devmapper'), ('kata-qemu', 'overlayfs'),
                                    ('kata-fc', 'devmapper')):
                path = root/(arm+'-'+filesystem+'.toml')
                path.write_text('[runtime]\nsandbox_cgroup_only=false\nenable_tracing=true\n')
                paths.append((path, arm == 'kata-qemu' and filesystem == 'devmapper'))
                changed = {**task, 'ansible.builtin.replace': {
                    **task['ansible.builtin.replace'], 'path': str(path)}, 'vars': {
                        'rm_kata_containers_runtime': arm,
                        'rm_kata_containers_runtime_filesystem': filesystem}}
                tasks.extend([changed, {**changed, 'register': 'repeated'}, {
                    'name': 'Repeated correction makes no further change',
                    'ansible.builtin.assert': {'that': ['not repeated.changed']}}])
            play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                     'become': False, 'vars': {'ansible_python_interpreter': sys.executable},
                     'tasks': tasks}]
            path = root/'play.yml'
            path.write_text(yaml.safe_dump(play, sort_keys=False))
            environment = {**os.environ, 'ANSIBLE_LOCAL_TEMP': str(root/'local'),
                           'ANSIBLE_STDOUT_CALLBACK': 'default', 'ANSIBLE_NOCOLOR': '1'}
            result = subprocess.run([str(Path(sys.executable).with_name('ansible-playbook')),
                '-i', 'localhost,', str(path)], env=environment, capture_output=True,
                text=True, check=False, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            for config, expected in paths:
                self.assertIs(tomllib.loads(config.read_text())['runtime'][
                    'sandbox_cgroup_only'], expected)

    def test_devmapper_prepare_keeps_global_overlay_and_checks_worker_only_pool(self):
        self._devmapper_case('kata-qemu')

    def test_firecracker_prepare_checks_native_assets_config_and_isolated_snapshotter(self):
        self._devmapper_case('kata-fc')
        for fault in ('firecracker', 'jailer', 'path', 'jailer_path', 'kernel', 'image',
                      'rootfs_type', 'block_device_driver', 'written-selected',
                      'written-other', 'written-runc', 'loaded-selected', 'loaded-other',
                      'loaded-runc', 'not-executable'):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                self._devmapper_case('kata-fc', fault)

    def _devmapper_case(self, arm, fault=None):
        fixture, runtime, context = self.prepared_context(arm)
        context = replace(context, selection=replace(context.selection,
            config={**context.selection.config, 'runtime_filesystem': 'devmapper'}))
        node = NodeArtifact(Path('/private/node.tar.gz'), 'a'*64, {'version': 'v1.27.0'}, {}, {})

        def query(*args, **kwargs):
            arguments = args[2]
            if arguments[:3] == ['sudo', '-n', 'sha256sum']:
                return [('a'*64 if fault == 'firecracker' else runtime.FIRECRACKER_SHA256)
                        +'  /opt/kata/bin/firecracker',
                        ('b'*64 if fault == 'jailer' else runtime.JAILER_SHA256)
                        +'  /opt/kata/bin/jailer']
            if fault == 'not-executable' and arguments[-1].startswith(
                    'test -x /opt/kata/bin/firecracker'):
                raise ValueError('native executable check failed')
            output = self.native_query(fixture, context, *args, **kwargs)
            if arm == 'kata-qemu' and arguments[-1].endswith('/configuration-qemu.toml'):
                setting = fault[1] if isinstance(fault, tuple) else 'true'
                if setting is not None:
                    output += ['sandbox_cgroup_only='+setting]
            if arm == 'kata-fc' and arguments[-1].endswith('/configuration-fc.toml'):
                fields = {'path': '/opt/kata/bin/firecracker',
                    'jailer_path': '/opt/kata/bin/jailer',
                    'kernel': '/opt/kata/share/kata-containers/vmlinux.container',
                    'image': '/opt/kata/share/kata-containers/kata-containers.img',
                    'rootfs_type': 'ext4', 'block_device_driver': 'virtio-mmio'}
                if fault in fields:
                    fields[fault] = 'foreign'
                output += ['[hypervisor.firecracker]',
                           *[key+'='+json.dumps(value) for key, value in fields.items()]]
            if arguments[-1] == '/etc/containerd/config.toml':
                output = [line.replace('runtime_type="io.containerd.'+arm+'.v2"',
                    'runtime_type="io.containerd.'+arm+'.v2"\nsnapshotter="devmapper"')
                    for line in output]
                if fault == 'written-selected':
                    output = [line.replace('snapshotter="devmapper"', 'snapshotter="overlayfs"')
                              for line in output]
                if fault == 'written-other':
                    output = [line.replace('runtime_type="io.containerd.kata-qemu.v2"',
                        'runtime_type="io.containerd.kata-qemu.v2"\nsnapshotter="devmapper"')
                        for line in output]
                if fault == 'written-runc':
                    output += ['[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc]',
                               'snapshotter="devmapper"']
                guest = args[1]
                output.extend(['[plugins."io.containerd.snapshotter.v1.devmapper"]',
                    'async_remove=false', 'base_image_size="10GB"', 'discard_blocks=true',
                    'pool_name="continuum-kata-'+guest.uuid.replace('-', '')+'"',
                    'root_path="/var/lib/continuum-kata-devmapper/'+guest.uuid+'"'])
            elif arguments == ['sudo', '-n', 'crictl', 'info']:
                document = json.loads(output[0])
                routes = document['config']['containerd']['runtimes']
                routes[arm]['snapshotter'] = \
                    'devmapper'
                if fault == 'loaded-selected':
                    routes[arm]['snapshotter'] = 'overlayfs'
                if fault in ('loaded-other', 'loaded-runc'):
                    routes['kata-qemu' if fault == 'loaded-other' else 'runc'] = {
                        'runtimeType': 'io.containerd.kata-qemu.v2', 'snapshotter': 'devmapper'}
                output = [json.dumps(document)]
            return output

        with mock.patch.object(runtime.artifact, 'verify_archive', return_value=Path('/kata.xz')), \
                mock.patch.object(runtime.kubecontrol, 'verify_node_artifact', return_value=node), \
                mock.patch.object(runtime, 'retained_query', side_effect=query), \
                mock.patch.object(runtime.kubecontrol.kubernetes, 'retained_query',
                                  side_effect=query), \
                mock.patch.object(runtime, '_pool_readback') as readback, \
                mock.patch('modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256',
                           hashlib.sha256(fixture.flannel_source).hexdigest()):
            prepared = runtime.prepare(context)
            variables = prepared.inventories[2]['all']['vars']
            self.assertFalse(variables['rm_kata_containers_use_overlayfs'])
            self.assertEqual(variables['rm_kata_containers_runtime_filesystem'], 'devmapper')
            self.assertEqual(variables['rm_kata_containers_runtime'], arm)
            prepared.after_action(2)
            readback.assert_called_once_with(context, context.targets[1][1])

    def test_foreign_jaeger_binding_is_refused_before_kubernetes_native_preparation(self):
        _fixture, runtime, context = self.prepared_context()
        staged = tuple(replace(image, bindings=(("software.module:foreign", "jaeger"),))
                       if image.local_name == "jaeger:1.47" else image
                       for image in context.staged_images)
        with mock.patch.object(runtime.artifact, "verify_archive",
                               return_value=Path("/kata.tar.xz")), \
                mock.patch.object(runtime.kubecontrol, "prepare") as backend, \
                mock.patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                           hashlib.sha256(context.flannel_source).hexdigest()):
            with self.assertRaisesRegex(ValueError, "Jaeger identity"):
                runtime.prepare(replace(context, staged_images=staged))
            backend.assert_not_called()

    def test_runc_real_prepare_has_only_kubernetes_and_no_kata_or_jaeger(self):
        fixture, runtime, context = self.prepared_context("runc")
        node = NodeArtifact(Path("/private/node.tar.gz"), "a" * 64, {"version": "v1.27.0"}, {}, {})
        calls = []

        def query(*args, **kwargs):
            calls.append(args[2])
            return self.native_query(fixture, context, *args, **kwargs)

        with mock.patch.object(runtime.artifact, "verify_archive") as archive, \
                mock.patch.object(runtime.kubecontrol, "verify_node_artifact", return_value=node), \
                mock.patch.object(runtime.kubecontrol.kubernetes, "retained_query",
                                  side_effect=query), \
                mock.patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                           hashlib.sha256(fixture.flannel_source).hexdigest()):
            prepared = runtime.prepare(context)
            self.assertEqual(len(prepared.inventories), 2)
            prepared.after_action(0)
            prepared.after_action(1)
            archive.assert_not_called()
        self.assertFalse(any("docker" in arguments or "runtimeclass" in arguments
                             or "curl" in arguments for arguments in calls))

    def test_native_readback_rejects_unloaded_kata_handler_and_foreign_jaeger(self):
        fixture, runtime, context = self.prepared_context()
        node = NodeArtifact(Path("/private/node.tar.gz"), "a" * 64, {"version": "v1.27.0"}, {}, {})
        fault = [None]

        def query(*args, **kwargs):
            rows = self.native_query(fixture, context, *args, **kwargs)
            if fault[0] == "runtime" and args[2][-1] == "info":
                payload = json.loads(rows[0])
                payload["config"]["containerd"]["runtimes"]["kata-qemu"]["runtimeType"] = "foreign"
                return [json.dumps(payload)]
            if fault[0] == "jaeger" and args[2][:4] == ["sudo", "-n", "docker", "inspect"]:
                payload = json.loads(rows[0])
                payload[0]["Config"]["Labels"]["io.continuum.guest_uuid"] = "foreign"
                return [json.dumps(payload)]
            return rows

        with mock.patch.object(runtime.artifact, "verify_archive",
                               return_value=Path("/kata.tar.xz")), \
                mock.patch.object(runtime.kubecontrol, "verify_node_artifact", return_value=node), \
                mock.patch.object(runtime, "retained_query", side_effect=query), \
                mock.patch.object(runtime.kubecontrol.kubernetes, "retained_query",
                                  side_effect=query), \
                mock.patch("modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256",
                           hashlib.sha256(fixture.flannel_source).hexdigest()):
            prepared = runtime.prepare(context)
            for value in ("runtime", "jaeger"):
                fault[0] = value
                with self.subTest(fault=value), self.assertRaises(ValueError):
                    prepared.after_action(2)

    def test_actual_execute_software_admits_all_inventories_before_running_owned_plays(self):
        self.execute_owned_case()

    def test_optional_metrics_real_execute_preserves_controller_only_inventory(self):
        for arm in ('runc', 'kata-qemu'):
            with self.subTest(arm=arm):
                self.execute_owned_case(arm, metrics=True)

    def execute_owned_case(self, arm='kata-qemu', metrics=False):
        fixture, runtime, context = self.prepared_context(arm, metrics)
        resolved, _lock = self.resolved(arm, metrics)
        selection, = resolved.software
        owner = "software.module:" + selection.id
        staged = tuple(replace(image, bindings=((owner, declaration.role),))
                       for image, declaration in zip(context.staged_images, context.images))
        context = replace(context, selection=selection, staged_images=staged)
        fixture.experiment = replace(fixture.experiment, software=(
            context.selection, *fixture.experiment.software[1:]))
        fixture.plan = test_scoped_software.build_plan(fixture.experiment)
        fixture.staged = staged
        node = NodeArtifact(Path("/private/node.tar.gz"), "a" * 64, {"version": "v1.27.0"}, {}, {})
        calls = []

        def query(*args, **kwargs):
            calls.append(args[2])
            return self.native_query(fixture, context, *args, **kwargs)

        with mock.patch.object(runtime.artifact, "verify_archive",
                               return_value=Path("/kata.tar.xz")), \
                mock.patch.object(runtime.kubecontrol, "verify_node_artifact", return_value=node), \
                mock.patch.object(runtime, "retained_query", side_effect=query), \
                mock.patch("modules.software.phase_execution.retained_query", side_effect=query), \
                mock.patch.object(runtime.kubecontrol.kubernetes, "retained_query",
                                  side_effect=query), \
                mock.patch.object(runtime.metrics, 'verify') as verify:
            fixture.execute()
        if metrics:
            verify.assert_called_once()
            installed, = (row for row in fixture.inventories
                          if row[0] == runtime.metrics.PLAYBOOK)
            self.assertEqual(installed[2], ('vm_1',))
            self.assertEqual(set(installed[1]['all']['children']), {'cloudcontroller'})
            self.assertIn('--kubelet-insecure-tls',
                          installed[1]['all']['vars']['rm_kata_metrics_manifest'])
        else:
            verify.assert_not_called()
        if arm == 'runc':
            self.assertFalse(any(args[0] == '/usr/bin/dpkg-query' for args in calls))
            self.assertFalse(any(row[0].endswith('/kata.yml') for row in fixture.inventories))
            return
        kata, = (row for row in fixture.inventories
                 if row[0] == "modules/software/kube_kata/kata.yml")
        self.assertEqual(kata[2], ("vm_1", "vm_2"))
        workers = kata[1]["all"]["children"]["clouds"]
        worker = workers["children"]["kata_worker_2"]
        self.assertEqual(set(worker["hosts"]["vm_2"]), {
            "ansible_host", "ansible_user", "ansible_ssh_private_key_file",
            "ansible_python_interpreter"})
        self.assertEqual(worker["vars"]["rm_kata_containers_guest_uuid"],
                         context.targets[1][1].uuid)

    def test_changed_metrics_manifest_fails_before_kubernetes_preparation_queries(self):
        _fixture, runtime, context = self.prepared_context(metrics=True)
        with mock.patch.object(runtime.artifact, 'verify_archive', return_value=Path('/kata')), \
                mock.patch.object(runtime.metrics, 'render_manifest',
                                  side_effect=ValueError('manifest checksum')), \
                mock.patch.object(runtime.kubecontrol, 'prepare') as backend:
            with self.assertRaisesRegex(ValueError, 'manifest checksum'):
                runtime.prepare(context)
            backend.assert_not_called()


if __name__ == "__main__":
    unittest.main()
