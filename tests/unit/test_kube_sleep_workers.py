"""Admission checks for a cached startup Job with distinct worker VMs."""

# pylint: disable=missing-function-docstring
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import UUID

from input.configuration.runtime_receipt import canonical_json, decode_json
from modules.benchmarks import kube_headroom, kube_sleep_cache
from modules.benchmarks.mem_usage import admission
from tests.unit.test_mem_usage_bindings import PAUSE, runc_config
from tests.unit.test_mem_usage_runtime import _node
from tests.unit.test_stress_kata import CONFIG, collector


class WorkerAdmissionTests(unittest.TestCase):
    """Check all workers, including the last one in the ordered assignment."""

    def cluster(self, count):
        size = kube_headroom.WorkerSize(50, 6, 32) if count == 2 else kube_headroom.SMALL
        guests = [SimpleNamespace(vm_id=i, name=f'cloud{i}', ip=f'192.0.2.{i}',
                                  uuid=str(UUID(int=i+30))) for i in range(1, count+2)]
        nodes = [_node(guest) for guest in guests]
        boots = {}
        for guest, node in zip(guests, nodes, strict=True):
            node['metadata']['labels'] = {'kubernetes.io/hostname': guest.name}
            status = node['status']
            boots[guest.vm_id] = status['nodeInfo']['bootID'] = str(UUID(int=500+guest.vm_id))
            for key in ('capacity', 'allocatable'):
                status[key].update(cpu=str(size.cores), memory=f'{size.memory_gib}Gi')

        def command(guest, args):
            self.assertIn(guest, guests[1:])
            if args[-1] == '/proc/sys/kernel/random/boot_id':
                return (boots[guest.vm_id]+'\n').encode()
            if args[-1] == '/proc/meminfo':
                return (f'MemTotal: {size.memory_gib*1024**2} kB\n'
                        f'MemAvailable: {size.memory_gib*1024**2} kB\n').encode()
            self.assertEqual(args, ('sudo', '-n', 'crictl', 'info'))
            return canonical_json(runc_config())

        def assigned(name):
            guest = workers[name].guest
            uid = str(UUID(int=900+guest.vm_id))
            return [{'metadata': {'uid': uid, 'labels': {'app': 'flannel'}},
                     'spec': {'nodeName': name, 'hostNetwork': True, 'containers': [{}]},
                     'status': {'phase': 'Running',
                                'conditions': [{'type': 'Ready', 'status': 'True'}]}}], '801'

        workers = {guest.name: kube_sleep_cache.Worker(guest) for guest in guests[1:]}
        run = SimpleNamespace(controller=guests[0], workers=workers, size=size, command=command,
            kube=lambda *_: canonical_json({'apiVersion': 'v1', 'kind': 'List', 'items': nodes}),
            raw=lambda _: canonical_json({'kubeletconfig': {'maxPods': 110}}),
            runtime='runc', snapshotter='overlayfs', node_identities={}, save=Mock(),
            assigned=assigned)
        return run, nodes, boots

    def test_capacity_on_each_guest_includes_the_larger_cpu_request(self):
        for count, cores in ((2, '3'), (4, '2')):
            run, _, boots = self.cluster(count)
            admission.headroom(run, PAUSE, 'initial-capacity.json')
            role, raw = run.save.call_args.args
            self.assertEqual(role, 'initial-capacity.json')
            records = decode_json(raw)['workers']
            self.assertEqual(records.keys(), run.workers.keys())
            for name, state in run.workers.items():
                record = records[name]
                self.assertEqual(record['worker'], name)
                self.assertEqual(record['boot_id'], boots[state.guest.vm_id])
                self.assertEqual(record['demand_with_allowance'],
                                 {'cpu': cores, 'memory': str(run.size.request_bytes)})

    def test_collector_and_configuration_are_bound_to_each_guest(self):
        run, _, _ = self.cluster(2)
        run.runtime, run.class_uid = 'kata-qemu', None
        run.software_owner, run.jaeger_reference = 'software.module:stock', 'jaeger'
        owner = SimpleNamespace(kata=SimpleNamespace(owner=run.software_owner,
                                                     reference=run.jaeger_reference))
        guests = [state.guest for state in run.workers.values()]
        collectors = {g.name: collector(owner, g) for g in guests}
        configs = {g.name: CONFIG for g in guests}
        kube, command = run.kube, run.command

        def inspect(guest, args):
            if args[-1] == '/dev/kvm':
                return b''
            if args[2:3] == ('cat',):
                return configs[guest.name]
            if args[2:4] == ('docker', 'inspect'):
                self.assertEqual(args[-1], 'continuum-kata-'+guest.uuid)
                return canonical_json([collectors[guest.name]])
            return command(guest, args)

        def cluster(*args):
            if args[1] == 'runtimeclass':
                return canonical_json({'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass',
                    'handler': run.runtime, 'metadata': {'uid': str(UUID(int=604)),
                                                        'name': run.runtime}})
            return kube(*args)

        run.kube, run.command = cluster, inspect
        admission.nodes(run)
        for name, state in run.workers.items():
            self.assertEqual(state.collector_id, collectors[name]['Id'])
        last = guests[-1].name
        configs[last] += b'\n'
        with self.assertRaisesRegex(ValueError, 'configuration changed'):
            admission.nodes(run)
        configs[last] = CONFIG
        collectors[last]['Id'] = 'e'*64
        with self.assertRaisesRegex(ValueError, 'collector changed'):
            admission.nodes(run)

    def test_reject_overlaps_and_an_undersized_or_rebooted_last_worker(self):
        for problem in ('cpu', 'cidr', 'hostname', 'uid', 'boot', 'reboot', 'identity'):
            run, nodes, boots = self.cluster(4)
            with self.subTest(problem=problem), self.assertRaises(ValueError):
                last = nodes[-1]
                if problem == 'cpu':
                    last['status']['allocatable']['cpu'] = '1999m'
                elif problem == 'cidr':
                    last['spec']['podCIDR'] = '10.244.1.128/25'
                elif problem == 'hostname':
                    last['metadata']['labels']['kubernetes.io/hostname'] = 'cloud2'
                elif problem == 'uid':
                    last['metadata']['uid'] = nodes[1]['metadata']['uid']
                elif problem == 'boot':
                    last['status']['nodeInfo']['bootID'] = boots[5] = boots[2]
                elif problem == 'reboot':
                    boots[5] = boots[2]
                else:
                    admission.nodes(run)
                    last['status']['nodeInfo']['bootID'] = boots[5] = str(UUID(int=800))
                admission.headroom(run, PAUSE, 'worker-capacity.json')
            run.save.assert_not_called()
