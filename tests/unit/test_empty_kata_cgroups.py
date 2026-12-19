"""Observe the actual task set, systemd scope and unified cgroup for a Kata QEMU sandbox."""

# pylint: disable=missing-function-docstring
from copy import deepcopy
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from modules.benchmarks import kube_kata_bindings as bindings
from modules.benchmarks.empty_kata import cgroups

BOOT = str(UUID(int=7))
REQUEST = {'pid': 1500, 'pod_uid': str(UUID(int=8)), 'sandbox_id': 'a'*64}
NATIVE = {'vmm': {'pid': 1500, 'start_ticks': 55}, 'shim': {'pid': 1499}}


def scope_reply(item):
    """Include another process and its extra thread alongside the two QEMU tasks."""
    pid = item['pid']
    unit = 'cri-containerd-'+item['sandbox_id']+'.scope'
    parent = 'kubepods-burstable-pod'+item['pod_uid'].replace('-', '_')+'.slice'
    path = '/kubepods.slice/kubepods-burstable.slice/'+parent+'/'+unit
    properties = (f'Slice={parent}\nControlGroup={path}\nDelegate=yes\nCPUAccounting=yes\n'
                  f'MemoryAccounting=yes\nId={unit}\nActiveState=active\nSubState=running\n')
    before = [{'tid': tid, 'ppid': pid-1, 'state': 'S', 'num_threads': 2,
               'start_ticks': ticks, 'cgroup': '0::'+path+'\n'}
              for tid, ticks in ((pid, 55), (pid+5000, 60))]
    after = deepcopy(before)
    after[0]['state'] = 'R'
    return {'properties': properties, 'type': 'domain\n', 'procs': f'{pid-1}\n{pid}\n',
            'threads': f'{pid-1}\n{pid}\n{pid+5000}\n{pid+6000}\n',
            'before': before, 'after': after}


class SandboxScopeTests(unittest.TestCase):
    """Match the native systemd record and both task enumerations on one worker."""

    def test_guest_observes_native_files_and_only_queries_the_expected_unit(self):
        expected = scope_reply(REQUEST)
        expected['after'][0]['state'] = 'S'
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root/'proc'
            boot = proc/'sys/kernel/random/boot_id'
            boot.parent.mkdir(parents=True)
            boot.write_text(BOOT+'\n')
            for task in expected['before']:
                tid = str(task['tid'])
                path = proc/'1500/task'/tid
                path.mkdir(parents=True)
                fields = ['S', '1499']+['0']*15+['2', '0', str(task['start_ticks'])]
                (path/'stat').write_text(tid+' (worker ) qemu) '+' '.join(fields)+'\n')
                (path/'cgroup').write_text(task['cgroup'])
            scope = root/'cgroup'/expected['before'][0]['cgroup'].strip()[4:]
            scope.mkdir(parents=True)
            for name in ('type', 'procs', 'threads'):
                (scope/('cgroup.'+name)).write_text(expected[name])
            result = CompletedProcess([], 0, expected['properties'].encode(), b'')
            with (patch.object(cgroups, 'PROC', proc),
                  patch.object(cgroups, 'GROUPS', root/'cgroup'),
                  patch.object(cgroups.subprocess, 'run', return_value=result) as systemctl):
                report = cgroups.observe([REQUEST])
                self.assertEqual(report, {'boot_id': BOOT, 'scopes': [expected],
                                          'boot_after': BOOT})
                systemctl.assert_called_once()
                argv, = systemctl.call_args.args
                self.assertEqual(argv[:3], ['/usr/bin/systemctl', 'show', scope.name])
                lines = expected['properties'].splitlines()
                self.assertEqual(sorted(argv[3:]), sorted(
                    '--property='+line.split('=')[0] for line in lines))
                self.assertTrue(systemctl.call_args.kwargs['check'])
                result.stderr = b'warning'
                with self.assertRaises(ValueError):
                    cgroups.observe([REQUEST])

    def test_malformed_requests_fail_before_native_reads(self):
        for bad in ([], [REQUEST]*9, [dict(REQUEST, pid=True)], [dict(REQUEST, pid=-3)],
                    [dict(REQUEST, sandbox_id='../other')], [dict(REQUEST, pod_uid='a/b')]):
            with (self.subTest(bad=bad), patch.object(Path, 'open', side_effect=AssertionError),
                  patch.object(cgroups.subprocess, 'run', side_effect=AssertionError),
                  self.assertRaises(ValueError)):
                cgroups.observe(bad)

    def test_qemu_may_share_the_scope_but_must_own_its_stable_task_list(self):
        scope = scope_reply(REQUEST)
        self.assertEqual(bindings.scope_threads(REQUEST, NATIVE, scope),
                         ({1500, 6500}, {1499, 7500}))
        for key, value in (('tid', 1500), ('tid', True), ('state', 'Z'), ('start_ticks', 61),
                           ('start_ticks', 60.0), ('num_threads', 3), ('cgroup', '0::/other\n')):
            bad = deepcopy(scope)
            bad['after'][1][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                bindings.scope_threads(REQUEST, NATIVE, bad)
        for key, value in (('ppid', 1501), ('start_ticks', 54), ('tid', 1499)):
            bad = deepcopy(scope)
            for phase in ('before', 'after'):
                bad[phase][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                bindings.scope_threads(REQUEST, NATIVE, bad)
        for phase in ('before', 'after'):
            scope[phase].pop()
        with self.assertRaises(ValueError):
            bindings.scope_threads(REQUEST, NATIVE, scope)

    def test_matching_out_of_range_tid_is_impossible(self):
        for tid in (1, 2**31, 9999999999):
            scope = scope_reply(REQUEST)
            for phase in ('before', 'after'):
                scope[phase][1]['tid'] = tid
            scope['threads'] = scope['threads'].replace('6500', str(tid))
            with self.subTest(tid=tid), self.assertRaises(ValueError):
                bindings.scope_threads(REQUEST, NATIVE, scope)

    def test_both_kernel_lists_and_the_delegated_unit_must_match(self):
        scope = scope_reply(REQUEST)
        props = scope['properties']
        for key, value in (('procs', '1499\n'), ('procs', scope['procs']+'6500\n'),
                           ('threads', '1499\n1500\n7500\n'),
                           ('threads', scope['threads']+'6500\n'), ('type', 'threaded\n')):
            with self.subTest(key=key), self.assertRaises(ValueError):
                bindings.scope_threads(REQUEST, NATIVE, {**scope, key: value})
        for old in ('Delegate=yes', 'MemoryAccounting=yes', 'CPUAccounting=yes',
                    'ActiveState=active', 'SubState=running', 'Id=cri', 'Slice=kubepods',
                    'ControlGroup=/kubepods.slice'):
            bad = dict(scope, properties=props.replace(old, old+'-other'))
            with self.subTest(old=old), self.assertRaises(ValueError):
                bindings.scope_threads(REQUEST, NATIVE, bad)
        with self.assertRaises(ValueError):
            bindings.scope_threads(REQUEST, NATIVE, dict(scope, properties=props+'Delegate=no\n'))
