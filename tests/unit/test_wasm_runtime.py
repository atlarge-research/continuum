"""Closed WAMR addon inputs and additive runtime configuration."""

# pylint: disable=missing-class-docstring,missing-function-docstring
# pylint: disable=import-outside-toplevel
from copy import deepcopy
from dataclasses import replace
import hashlib
from pathlib import Path
import tempfile
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.descriptor_discovery import ModuleKind, discover_modules
from input.configuration.resolved_lock import prepare_lock
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from tests.unit.test_wasm_memory_runtime import prepared

ROOT = Path(__file__).resolve().parents[2]


class WasmRuntimeTests(unittest.TestCase):
    def test_closed_inputs_and_exact_container_only_annotation(self):
        from modules.software.wasm_runtime import descriptor, runtime
        options = {'crun': {'path': '/private/crun', 'sha256': descriptor.CRUN_SHA256},
                   'libiwasm': {'path': '/private/libiwasm.so',
                               'sha256': descriptor.LIBRARY_SHA256}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for mutation in ('hash', 'relative', 'extra'):
            changed = deepcopy(options)
            if mutation == 'hash':
                changed['crun']['sha256'] = 'a'*64
            elif mutation == 'relative':
                changed['libiwasm']['path'] = 'relative'
            else:
                changed['enabled'] = True
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                descriptor.resolve_options(changed, 'fixture', 'config')
        self.assertEqual(runtime.HANDLER['container_annotations'],
                         ['module.wasm.image/variant'])
        self.assertEqual(runtime.HANDLER['pod_annotations'], [])

    def test_actual_frozen_resolver_and_both_runtime_dispatchers(self):
        from modules.software.wasm_runtime import descriptor, runtime
        from modules.benchmarks.wasm_memory.descriptor import WAMR_PIN
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            pins = {}
            for name, size in (('crun', 3499664), ('libiwasm', 599896)):
                path = root/name
                raw = b'x'*size
                path.write_bytes(raw)
                digest = hashlib.sha256(raw).hexdigest()
                pins[name] = {'path': str(path), 'sha256': digest}
                constant = 'CRUN_SHA256' if name == 'crun' else 'LIBRARY_SHA256'
                self.enterContext(patch.object(descriptor, constant, digest))
            software = yaml.safe_load((root/'software.yaml').read_text())
            software['software']['modules'].append({'id': 'wamr', 'type': 'wasm_runtime',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': pins})
            (root/'software.yaml').write_text(yaml.safe_dump(software))
            experiment = yaml.safe_load((ROOT/
                'projects/wasm-memory/r12-crun-wamr-pods010.yaml').read_text())
            experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            experiment['benchmark']['config'].update(arm='crun-wamr',
                                                     image_pins={'worker': WAMR_PIN})
            (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
            descriptors = discover_modules()
            namespace = descriptors[(ModuleKind.SOFTWARE,
                                     'wasm_runtime')].resolve_options.__globals__
            with patch.dict(namespace, {'CRUN_SHA256': descriptor.CRUN_SHA256,
                                       'LIBRARY_SHA256': descriptor.LIBRARY_SHA256}):
                locked = prepare_lock(resolve_experiment(root/'experiment.yaml',
                                                         descriptors=descriptors))
            runtimes = load_software_runtimes(locked.experiment, locked.plan, repo_root=ROOT)
            self.assertEqual(len(runtimes), 2)
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            phase = locked.plan.phases[1]
            self.assertEqual((len(phase.images), len(phase.actions)), (10, 5))
            self.assertEqual([entry.action.vm_ids for entry in phase.actions[-2:]], [(2,), (1,)])
            addon = locked.experiment.software[-1]
            (root/'crun').write_bytes(b'y'*3499664)
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                load_software_runtimes(locked.experiment, locked.plan, repo_root=ROOT)
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                runtime.base_recipe(addon, '127.0.0.1:5000')

    def test_additive_toml_preserves_all_existing_settings_and_refuses_other_routes(self):
        from modules.software.wasm_runtime import check_runtime as checker
        source = ('version = 2\n[plugins."io.containerd.grpc.v1.cri"]\n'
                  'sandbox_image="pinned"\n'
                  '[plugins."io.containerd.grpc.v1.cri".containerd]\n'
                  'default_runtime_name="runc"\nsnapshotter="overlayfs"\n'
                  '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc]\n'
                  'runtime_type="io.containerd.runc.v2"\n').encode()
        result = checker.render(source)
        self.assertTrue(result.startswith(source))
        self.assertIn(b'pod_annotations = []', result)
        for bad in (result, source.replace(b'"runc"', b'"crun"'),
                    source.replace(b'overlayfs', b'devmapper')):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                checker.render(bad)

    def test_missing_library_or_relocation_diagnostic_fails_before_activation(self):
        from modules.software.wasm_runtime import check_runtime as checker
        for returncode, output, error in ((1, b'libyajl.so.2 => not found\n', b''),
                (0, b'undefined symbol: missing\n', b''), (0, b'', b'warning\n')):
            child = SimpleNamespace(returncode=returncode, stdout=output, stderr=error)
            with self.subTest(child=child), patch.object(checker.subprocess, 'run',
                    return_value=child), self.assertRaises(ValueError):
                checker.checked(['/usr/bin/ldd', '-r', '/private/crun'], {})

    def test_actual_install_missing_guest_dependency_publishes_nothing(self):
        from modules.software.wasm_runtime import check_runtime as checker
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root/'config.toml'
            source = ('version=2\n[plugins."io.containerd.grpc.v1.cri".containerd]\n'
                      'default_runtime_name="runc"\nsnapshotter="overlayfs"\n'
                      '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc]\n'
                      'runtime_type="io.containerd.runc.v2"\n').encode()
            config.write_bytes(source)
            prefix = root/'installed'
            original_stat = Path.lstat
            def metadata(path):
                if path == config:
                    return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_uid=0)
                return original_stat(path)
            with patch.object(checker, 'PREFIX', str(prefix)), \
                    patch.object(checker.Path, 'lstat', metadata), \
                    patch.object(checker, 'binary', return_value={'sha256': 'a'*64}), \
                    patch.object(checker, 'checked', side_effect=ValueError(
                        'libyajl.so.2 => not found')) as probe, \
                    self.assertRaisesRegex(ValueError, 'libyajl'):
                checker.install(root, config)
            self.assertEqual(probe.call_args.args[0], ['/usr/bin/ldd', '-r', str(root/'crun')])
            self.assertFalse(prefix.exists())
            self.assertEqual(config.read_bytes(), source)
            self.assertFalse(config.with_name('.continuum-wamr-config.tmp').exists())

    def test_addon_inventories_preserve_shared_transport_admission(self):
        from tests.unit.test_kube_kata_runtime import KubeKataRuntimeTests
        from modules.software.wasm_runtime import descriptor, runtime
        from modules.software.phase_execution import _admit_inventory
        fixture = KubeKataRuntimeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        original, _backend, context = fixture.prepared_context('runc', metrics=True)
        selection = replace(context.selection, id='wamr', descriptor=descriptor.DESCRIPTOR,
                            config={})
        context = replace(context, selection=selection)
        with patch.object(runtime, 'verify_artifacts', return_value={'crun': b'fixed',
                                                                   'libiwasm': b'fixed'}):
            result = runtime.prepare(context)
        targets = {guest.vm_id: guest for _resource, guest in context.targets}
        for inventory, vm_id in zip(result.inventories, (2, 1)):
            action = SimpleNamespace(vm_ids=(vm_id,))
            _admit_inventory(inventory, action, targets, original.key)
        self.assertIsNone(runtime.RUNTIME.verify_retained)
