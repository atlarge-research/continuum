"""Closed WAMR and Wasmtime shim inputs and additive runtime configuration."""

# pylint: disable=missing-class-docstring,missing-function-docstring
# pylint: disable=import-outside-toplevel
# pylint: disable=too-many-public-methods
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import stat
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.descriptor_discovery import ModuleKind, discover_modules
from input.configuration.resolved_lock import prepare_lock
from modules.pilot_execution import _base_recipes
from modules.runtime_dispatch import load_benchmark_runtime, load_software_runtimes
from modules.software.kube_kata import metrics
from tests.unit.kata_fixtures import kata_context
from tests.unit.wasm_memory_fixtures import prepared

ROOT = Path(__file__).resolve().parents[2]


class WasmRuntimeTests(unittest.TestCase):
    def test_private_dense_metrics_image_requires_exact_hundred_pod_memory_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            software_path = root/'software.yaml'
            experiment_path = root/'experiment.yaml'
            software = yaml.safe_load(software_path.read_bytes())
            experiment = yaml.safe_load((ROOT/'projects/wasm-memory/'
                'r12-runc-python-memory-pods100.yaml').read_bytes())
            experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            options = software['software']['modules'][0]['config']
            stock = options['image_pins']['metrics-server']
            pin = {
                'source_ref': 'oci-archive:/private/dense.oci.tar@'
                    'sha256:7e27510ee4cccf0fa53be99670cc592d9d9fc5adfc14666b1aecd350f784a9e7',
                'config_digest':
                    'sha256:1c2a98b8f33823cec079e56f303b628a09525b5d61bb1950daa83182943a9624'}
            options['resource_metrics']['r12_dense_selection_capture'] = True
            options['image_pins']['metrics-server'] = pin
            options['pod_capacity'] = {'max_pods': 500, 'node_cidr_prefix': 22}

            def admit():
                software_path.write_text(yaml.safe_dump(software))
                experiment_path.write_text(yaml.safe_dump(experiment))
                locked = prepare_lock(resolve_experiment(experiment_path))
                load_software_runtimes(locked.experiment, locked.plan, repo_root=ROOT)
                load_benchmark_runtime(locked, repo_root=ROOT)
                return locked

            locked = admit()
            phase, = (row for row in locked.plan.phases if row.phase == 'software')
            image, = (image for image in phase.images if image.role == 'metrics-server')
            self.assertEqual((image.source_ref, image.expected_config_digest, image.target_vm_ids),
                             (pin['source_ref'], pin['config_digest'], (1, 2)))
            options['image_pins']['metrics-server'] = stock
            with self.assertRaisesRegex(ValueError, 'pinned Metrics'):
                admit()
            options['image_pins']['metrics-server'] = pin
            capacity = options.pop('pod_capacity')
            with self.assertRaisesRegex(ValueError, '500-Pod /22'):
                admit()
            options['pod_capacity'] = capacity
            experiment['benchmark']['config']['pods'] = 10
            with self.assertRaisesRegex(ValueError, 'requires the hundred-Pod R12 memory'):
                admit()
            experiment['run']['targets'] = ['infrastructure', 'software']
            experiment.pop('benchmark')
            with self.assertRaisesRegex(ValueError, 'requires the hundred-Pod R12 memory'):
                admit()

    def test_private_metrics_image_is_admitted_only_for_fresh_ten_pod_memory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            software_path = root/'software.yaml'
            experiment_path = root/'experiment.yaml'
            software = yaml.safe_load(software_path.read_bytes())
            experiment = yaml.safe_load(experiment_path.read_bytes())
            options = software['software']['modules'][0]['config']
            stock_pin = options['image_pins']['metrics-server']
            capture_pin = {
                'source_ref': 'oci-archive:/private/selection.oci.tar@'
                'sha256:9ae09518bdd47f7adb522b45db89d6adce5d996e8e832dcf570c610a33bcab6c',
                'config_digest':
                'sha256:8e936557fb2678b7c9c872a06bb3e492a9bf94137403eafab575e3913487598d'}
            options['resource_metrics']['r12_selection_capture'] = True
            options['image_pins']['metrics-server'] = capture_pin

            def admit():
                software_path.write_text(yaml.safe_dump(software))
                experiment_path.write_text(yaml.safe_dump(experiment))
                locked = prepare_lock(resolve_experiment(experiment_path))
                load_software_runtimes(locked.experiment, locked.plan, repo_root=ROOT)
                return locked

            with self.assertRaisesRegex(ValueError, 'requires the ten-Pod R12 memory'):
                admit()
            experiment['benchmark']['config'].update({'pass': 'memory', 'sleep_time': 6000})
            phase = next(row for row in admit().plan.phases if row.phase == 'software')
            image, = (image for image in phase.images if image.role == 'metrics-server')
            self.assertEqual((image.source_ref, image.expected_config_digest, image.target_vm_ids),
                             (capture_pin['source_ref'], capture_pin['config_digest'], (1, 2)))
            self.assertEqual(phase.actions[-1].action.vm_ids, (1,))
            for pin in (stock_pin, {**capture_pin, 'config_digest': metrics.CONFIG},
                        {**capture_pin, 'source_ref': capture_pin['source_ref'].replace(
                            'oci-archive:/private/selection.oci.tar', 'registry.example/metrics')},
                        {**capture_pin, 'source_ref': capture_pin['source_ref'][:-1]+'0'}):
                options['image_pins']['metrics-server'] = pin
                with self.subTest(pin=pin), self.assertRaisesRegex(ValueError, 'pinned Metrics'):
                    admit()
            options['image_pins']['metrics-server'] = capture_pin
            options['resource_metrics'].pop('r12_selection_capture')
            with self.assertRaisesRegex(ValueError, 'pinned Metrics'):
                admit()
            options['resource_metrics']['r12_selection_capture'] = False
            with self.assertRaisesRegex(ValueError, 'r12_selection_capture'):
                admit()
            options['resource_metrics']['r12_selection_capture'] = True
            experiment['run']['targets'] = ['infrastructure', 'software']
            experiment.pop('benchmark')
            with self.assertRaisesRegex(ValueError, 'requires the ten-Pod R12 memory'):
                admit()

    def test_native_dense_case_resolves_existing_provider_and_shared_dispatch_without_addon(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            experiment = yaml.safe_load((ROOT/'projects/wasm-memory/'
                'r12-runc-python-pods100.yaml').read_bytes())
            experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
            locked = prepare_lock(resolve_experiment(root/'experiment.yaml'))
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            self.assertEqual(len(load_software_runtimes(locked.experiment, locked.plan,
                                                      repo_root=ROOT)), 1)
            phase, = (row for row in locked.plan.phases if row.phase == 'benchmark')
            self.assertEqual(phase.images[0].platform, 'linux/amd64')
            self.assertEqual(locked.experiment.benchmark.config['pods'], 100)

    def test_loaded_crun_rejects_path_spec_and_snapshotter_overrides(self):
        from modules.software.wasm_runtime import check_runtime, runtime

        for arm in ('crun-python', 'crun-wamr', 'crun-wasmtime', 'crun-wasmer', 'crun-wasmedge'):
            annotations = [] if arm == 'crun-python' else ['module.wasm.image/variant']
            route = {'runtimeType': 'io.containerd.runc.v2', 'PodAnnotations': annotations,
                     'options': {'BinaryName': check_runtime.crun_spec(arm)['wrapper'],
                                 'SystemdCgroup': True}}
            live = {'config': {'containerd': {'defaultRuntimeName': 'runc',
                    'snapshotter': 'overlayfs', 'runtimes': {arm: route}}}}
            runtime.check_loaded(live, arm=arm)
            route.update(runtimePath='', runtimeEngine='', runtimeRoot='', baseRuntimeSpec='',
                         snapshotter='overlayfs')
            runtime.check_loaded(live, arm=arm)
            for field in ('runtimePath', 'runtimeEngine', 'runtimeRoot', 'baseRuntimeSpec',
                          'snapshotter'):
                for value in (None, False, 'devmapper' if field == 'snapshotter' else '/other'):
                    with self.subTest(arm=arm, field=field, value=value), \
                            patch.dict(route, {field: value}), self.assertRaises(ValueError):
                        runtime.check_loaded(live, arm=arm)

    def test_crun_python_exact_recovered_native_route_never_loads_engine(self):
        from modules.software.wasm_runtime import descriptor, runtime, check_runtime as checker
        pins = {'crun_python': {'path': '/private/crun_exec',
                               'sha256': descriptor.PYTHON_CRUN_SHA256},
                'libyajl': {'path': '/private/libyajl', 'sha256': descriptor.YAJL_SHA256}}
        self.assertEqual(descriptor.resolve_options(pins, 'fixture', 'config'), pins)
        changed = deepcopy(pins)
        changed['crun_python']['sha256'] = descriptor.CRUN_SHA256
        with self.assertRaises(ValueError):
            descriptor.resolve_options(changed, 'fixture', 'config')
        before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
        rendered = checker.render(before, arm='crun-python')
        import tomllib
        document = tomllib.loads(rendered.decode())
        route = document['plugins']['io.containerd.grpc.v1.cri']['containerd']['runtimes'].pop(
            'crun-python')
        self.assertEqual(route['pod_annotations'], [])
        self.assertEqual(route['container_annotations'], [])
        self.assertEqual(document, tomllib.loads(before.decode()))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            experiment = yaml.safe_load((ROOT/'projects/wasm-memory/'
                'r12-crun-python-pods010.yaml').read_bytes())
            experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            software = yaml.safe_load((root/'software.yaml').read_bytes())
            software['software']['modules'].append({'id': 'native-crun', 'type': 'wasm_runtime',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': pins})
            (root/'software.yaml').write_text(yaml.safe_dump(software))
            (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
            locked = prepare_lock(resolve_experiment(root/'experiment.yaml'))
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            stage, prefix = root/'stage', root/'private-python'
            stage.mkdir()
            for name in ('crun', 'libyajl.so.2'):
                (stage/name).write_bytes(b'exact synthetic artifact')
            (stage/'yajl.LICENSE').write_bytes((ROOT/
                'modules/software/wasm_runtime/yajl.LICENSE').read_bytes())
            config = root/'config.toml'
            config.write_bytes(before)
            original_stat = Path.lstat
            def metadata(path):
                handlers = Path('/usr/local/lib/crun/handlers')
                if path in handlers.parents:
                    return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
                if path == handlers:
                    raise FileNotFoundError(path)
                info = original_stat(path)
                if path == config or path in prefix.parents:
                    return SimpleNamespace(st_mode=info.st_mode & ~0o022,
                                           st_nlink=info.st_nlink, st_uid=0)
                return info
            def probe(argv, _environment):
                if argv[0] == '/usr/bin/ldd':
                    library = prefix/'lib' if Path(argv[-1]).parent.name == 'bin' else stage
                    return {'stdout': 'libyajl.so.2 => '+str(library/'libyajl.so.2')+' (0x123)\n'}
                return {'stdout': 'crun version 1.15.0.0.0.55-a27ae-dirty\n'
                    'commit: 2d478501c9e354480b3f9bf96a244b093e87bc94\n+WASM:wamr\n'}
            with patch.object(checker, 'PYTHON_PREFIX', str(prefix)), \
                    patch.object(Path, 'lstat', metadata), \
                    patch.object(checker, 'binary', side_effect=lambda _p, digest: {
                        'sha256': digest, 'bytes': 1}), \
                    patch.object(checker, 'checked', side_effect=probe), \
                    patch.object(checker.ctypes, 'CDLL') as engine:
                checker.install(stage, config, arm='crun-python')
            engine.assert_not_called()
            self.assertEqual((prefix/'bin/crun-python').read_bytes(), checker.WRAPPER_BYTES.replace(
                checker.PREFIX.encode(), str(prefix).encode()))
            provenance = json.loads((prefix/'receipt.json').read_bytes())['python_provenance']
            self.assertFalse(provenance['source_correspondence_qualified'])
            self.assertFalse(provenance['license_closure_qualified'])
            self.assertFalse(provenance['historical_equivalence'])
            self.assertNotIn('libiwasm.so', {row.name for row in (prefix/'lib').iterdir()})
            self.assertEqual(runtime.runtime_class('owned', arm='crun-python')['handler'],
                             'crun-python')

    def test_crun_wasmedge014_exact_soname_member_source_license_and_closure(self):
        # pylint: disable=too-many-locals
        from modules.software.wasm_runtime import descriptor, check_runtime as checker
        pins = {'crun_wasmedge': {'path': '/private/crun',
                                 'sha256': descriptor.WASMEDGE_CRUN_SHA256},
                'libwasmedge': {'path': '/private/libwasmedge.so.0.1.0',
                               'sha256': descriptor.WASMEDGE_LIBRARY_SHA256},
                'libyajl': {'path': '/private/libyajl.so.2', 'sha256': descriptor.YAJL_SHA256}}
        self.assertEqual(descriptor.resolve_options(pins, 'fixture', 'config'), pins)
        changed = deepcopy(pins)
        changed['libwasmedge']['sha256'] = 'a'*64
        with self.assertRaises(ValueError):
            descriptor.resolve_options(changed, 'fixture', 'config')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            experiment = yaml.safe_load((ROOT/'projects/wasm-memory/'
                'r12-crun-wasmedge-pods010.yaml').read_bytes())
            experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            software = yaml.safe_load((root/'software.yaml').read_bytes())
            software['software']['modules'].append({'id': 'wasmedge', 'type': 'wasm_runtime',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': pins})
            (root/'software.yaml').write_text(yaml.safe_dump(software))
            (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
            locked = prepare_lock(resolve_experiment(root/'experiment.yaml'))
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            stage, prefix = root/'stage', root/'private-wasmedge'
            stage.mkdir()
            for name in ('crun', 'libwasmedge.so.0', 'libyajl.so.2'):
                (stage/name).write_bytes(b'checked synthetic regular member')
            for name in ('yajl.LICENSE', 'wasmedge.LICENSE'):
                (stage/name).write_bytes((ROOT/'modules/software/wasm_runtime'/name).read_bytes())
            config = root/'config.toml'
            before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
            config.write_bytes(before)
            original_stat = Path.lstat
            def metadata(path):
                info = original_stat(path)
                if path == config or path in prefix.parents:
                    return SimpleNamespace(st_mode=info.st_mode & ~0o022,
                                           st_nlink=info.st_nlink, st_uid=0)
                return info
            selected_symbols, missing, calls = [], [True], []
            class Library:  # pylint: disable=too-few-public-methods
                def __getattr__(self, symbol):
                    selected_symbols.append(symbol)
                    if missing[0] and symbol == 'WasmEdge_PluginLoadFromPath':
                        raise AttributeError(symbol)
                    return object()
            def binary(path, digest, **kwargs):
                calls.append((path.name, kwargs))
                return {'sha256': digest, 'bytes': 85256016
                        if path.name == 'libwasmedge.so.0' else 1}
            def probe(argv, _environment):
                if argv[0] == '/usr/bin/ldd':
                    library = prefix/'lib' if Path(argv[-1]).parent.name == 'bin' else stage
                    return {'stdout': 'libyajl.so.2 => '+str(library/'libyajl.so.2')+' (0x123)\n'}
                return {'stdout': 'crun version '
                    '0+candidate.wasmedge0.14.0.bd480d8e2415.p0c3665aadcc7\n'
                    'commit: bd480d8e2415102292a6484f76b6ed17e744d683'
                    '+patch.0c3665aadcc7\n+WASM:wasmedge\n'}
            with patch.object(checker, 'WASMEDGE_PREFIX', str(prefix)), \
                    patch.object(Path, 'lstat', metadata), \
                    patch.object(checker, 'binary', side_effect=binary), \
                    patch.object(checker, 'checked', side_effect=probe), \
                    patch.object(checker.ctypes, 'CDLL', return_value=Library()):
                with self.assertRaises(AttributeError):
                    checker.install(stage, config, arm='crun-wasmedge')
                self.assertFalse(prefix.exists())
                self.assertEqual(config.read_bytes(), before)
                missing[0] = False
                selected_symbols.clear()
                checker.install(stage, config, arm='crun-wasmedge')
            self.assertEqual(len(selected_symbols), 14)
            self.assertIn('WasmEdge_ModuleInstanceInitWASI', selected_symbols)
            self.assertTrue(all(kwargs == {'exact_size': 85256016} for name, kwargs in calls
                                if name == 'libwasmedge.so.0'))
            self.assertTrue(all(not kwargs for name, kwargs in calls
                                if name != 'libwasmedge.so.0'))
            self.assertFalse((prefix/'lib/libwasmedge.so.0').is_symlink())
            provenance = json.loads((prefix/'receipt.json').read_bytes())['wasmedge_provenance']
            self.assertEqual(provenance['library_member'], 'lib/libwasmedge.so.0.1.0')
            self.assertEqual(provenance['installed_library'], 'libwasmedge.so.0')
            self.assertFalse(provenance['archive_bundled_notice'])
            self.assertFalse(provenance['redistribution_qualified'])
            self.assertFalse(provenance['guest_runtime_qualified'])

    def test_crun_wasmer435_corrected_source_pins_and_private_closure(self):
        # pylint: disable=too-many-locals
        from modules.software.wasm_runtime import descriptor, runtime, check_runtime as checker
        pins = {'crun_wasmer': {'path': '/private/crun',
                               'sha256': descriptor.WASMER_CRUN_SHA256},
                'libwasmer': {'path': '/private/libwasmer.so',
                             'sha256': descriptor.WASMER_LIBRARY_SHA256},
                'libyajl': {'path': '/private/libyajl.so.2', 'sha256': descriptor.YAJL_SHA256}}
        self.assertEqual(descriptor.resolve_options(pins, 'fixture', 'config'), pins)
        for key in ('crun_wasmer', 'libwasmer'):
            changed = deepcopy(pins)
            changed[key]['sha256'] = 'a'*64
            with self.assertRaises(ValueError):
                descriptor.resolve_options(changed, 'fixture', 'config')
        superseded = deepcopy(pins)
        superseded['crun_wasmer']['sha256'] = (
            '107ae3fd8faaca372571d5c160bff9033ba08314457e0ac5b27cbab6bb6d3732')
        with self.assertRaises(ValueError):
            descriptor.resolve_options(superseded, 'fixture', 'config')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            experiment = yaml.safe_load((ROOT/'projects/wasm-memory/'
                'r12-crun-wasmer-pods010.yaml').read_bytes())
            experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            software = yaml.safe_load((root/'software.yaml').read_bytes())
            software['software']['modules'].append({'id': 'wasmer', 'type': 'wasm_runtime',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': pins})
            (root/'software.yaml').write_text(yaml.safe_dump(software))
            (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
            locked = prepare_lock(resolve_experiment(root/'experiment.yaml'))
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            annotations = runtime.runtime_class('owned', arm='crun-wasmer')[
                'metadata']['annotations']
            self.assertEqual(annotations['io.continuum.patch'], descriptor.WASMER_PATCH)
            self.assertEqual(annotations['io.continuum.environment-patch'],
                             descriptor.WASMER_ENV_PATCH)
            stage, prefix = root/'stage', root/'private-wasmer'
            stage.mkdir()
            for name in ('crun', 'libwasmer.so', 'libyajl.so.2'):
                (stage/name).write_bytes(b'checked synthetic artifact')
            for name in ('yajl.LICENSE', 'wasmer.LICENSE'):
                (stage/name).write_bytes((ROOT/'modules/software/wasm_runtime'/name).read_bytes())
            config = root/'config.toml'
            before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
            config.write_bytes(before)
            original_stat = Path.lstat
            def metadata(path):
                info = original_stat(path)
                if path == config or path in prefix.parents:
                    return SimpleNamespace(st_mode=info.st_mode & ~0o022,
                                           st_nlink=info.st_nlink, st_uid=0)
                return info
            selected_symbols, missing, calls = [], [True], []
            class Library:  # pylint: disable=too-few-public-methods
                def __getattr__(self, symbol):
                    selected_symbols.append(symbol)
                    if missing[0] and symbol == 'wasi_env_initialize_instance':
                        raise AttributeError(symbol)
                    return object()
            def binary(path, digest, **kwargs):
                calls.append((path.name, kwargs))
                return {'sha256': digest, 'bytes': 42564312 if path.name == 'libwasmer.so' else 1}
            correct_version = ('crun version '
                '0+candidate.wasmer4.3.5.bd480d8e2415.pf04aafc91f13.ea49e78a68512\n'
                'commit: bd480d8e2415102292a6484f76b6ed17e744d683'
                '+patch.f04aafc91f13+env.a49e78a68512\n+WASM:wasmer\n')
            version = [correct_version]
            def probe(argv, _environment):
                if argv[0] == '/usr/bin/ldd':
                    library = prefix/'lib' if Path(argv[-1]).parent.name == 'bin' else stage
                    return {'stdout': 'libyajl.so.2 => '+str(library/'libyajl.so.2')+' (0x123)\n'}
                return {'stdout': version[0]}
            with patch.object(checker, 'WASMER_PREFIX', str(prefix)), \
                    patch.object(Path, 'lstat', metadata), \
                    patch.object(checker, 'binary', side_effect=binary), \
                    patch.object(checker, 'checked', side_effect=probe), \
                    patch.object(checker.ctypes, 'CDLL', return_value=Library()):
                for changed_version in (
                        correct_version.replace('a49e78a68512', '7714cd6ee629'),
                        correct_version.replace('+env.a49e78a68512', ''),
                        correct_version.replace('+WASM:wasmer', '+WASM:other')):
                    version[0] = changed_version
                    with self.assertRaises(ValueError):
                        checker.install(stage, config, arm='crun-wasmer')
                    self.assertFalse(prefix.exists())
                    self.assertEqual(config.read_bytes(), before)
                version[0] = correct_version
                with self.assertRaises(AttributeError):
                    checker.install(stage, config, arm='crun-wasmer')
                self.assertFalse(prefix.exists())
                self.assertEqual(config.read_bytes(), before)
                missing[0] = False
                selected_symbols.clear()
                checker.install(stage, config, arm='crun-wasmer')
            self.assertEqual(len(selected_symbols), 31)
            self.assertIn('wasi_config_env', selected_symbols)
            self.assertTrue(all(kwargs == {'exact_size': 42564312} for name, kwargs in calls
                                if name == 'libwasmer.so'))
            self.assertTrue(all(not kwargs for name, kwargs in calls if name != 'libwasmer.so'))
            provenance = json.loads((prefix/'receipt.json').read_bytes())['wasmer_provenance']
            self.assertEqual(provenance['environment_patch_sha256'], descriptor.WASMER_ENV_PATCH)
            self.assertEqual(provenance['notice_sha256'], hashlib.sha256(
                (prefix/'lib/wasmer.LICENSE').read_bytes()).hexdigest())
            self.assertFalse(provenance['guest_runtime_qualified'])

    def test_crun_wasmtime_v23_closed_pins_and_private_installed_closure(self):
        from modules.software.wasm_runtime import descriptor, runtime, check_runtime as checker
        pins = {'crun_wasmtime': {'path': '/private/crun',
                                 'sha256': descriptor.WASMTIME_CRUN_SHA256},
                'libwasmtime': {'path': '/private/libwasmtime.so',
                               'sha256': descriptor.WASMTIME_LIBRARY_SHA256},
                'libyajl': {'path': '/private/libyajl.so.2', 'sha256': descriptor.YAJL_SHA256}}
        self.assertEqual(descriptor.resolve_options(pins, 'fixture', 'config'), pins)
        for digest in ('f05bd26fe1ec7c37bd70edde6e4a2b94af7303c47e0ad309c014347e26f95cf9',
                       'a'*64):
            changed = deepcopy(pins)
            changed['libwasmtime']['sha256'] = digest
            with self.assertRaises(ValueError):
                descriptor.resolve_options(changed, 'fixture', 'config')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            experiment = yaml.safe_load((ROOT/'projects/wasm-memory/'
                'r12-crun-wasmtime-pods010.yaml').read_bytes())
            experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            software = yaml.safe_load((root/'software.yaml').read_bytes())
            software['software']['modules'].append({'id': 'wasmtime', 'type': 'wasm_runtime',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': pins})
            (root/'software.yaml').write_text(yaml.safe_dump(software))
            (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
            locked = prepare_lock(resolve_experiment(root/'experiment.yaml'))
            self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id,
                             'wasm_memory')
            stage, prefix = root/'stage', root/'private-v23'
            stage.mkdir()
            for name in ('crun', 'libwasmtime.so', 'libyajl.so.2'):
                (stage/name).write_bytes(b'checked synthetic artifact')
            for name in ('yajl.LICENSE', 'wasmtime.LICENSE'):
                (stage/name).write_bytes((ROOT/'modules/software/wasm_runtime'/name).read_bytes())
            config = root/'config.toml'
            before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
            config.write_bytes(before)
            original_stat = Path.lstat
            def metadata(path):
                info = original_stat(path)
                if path == config or path in prefix.parents:
                    return SimpleNamespace(st_mode=info.st_mode & ~0o022,
                                           st_nlink=info.st_nlink, st_uid=0)
                return info
            selected_symbols, missing, calls = [], [True], []
            class Library:  # pylint: disable=too-few-public-methods
                def __getattr__(self, symbol):
                    selected_symbols.append(symbol)
                    if missing[0] and symbol == 'wasmtime_store_context':
                        raise AttributeError(symbol)
                    return object()
            def binary(path, digest, **kwargs):
                calls.append((path.name, kwargs))
                return {'sha256': digest, 'bytes': 15371208 if path.name == 'libwasmtime.so' else 1}
            def probe(argv, _environment):
                if argv[0] == '/usr/bin/ldd':
                    target = Path(argv[-1])
                    library = prefix/'lib' if target.parent.name == 'bin' else stage
                    return {'stdout': 'libyajl.so.2 => '+str(library/'libyajl.so.2')+' (0x123)\n'}
                return {'stdout': 'crun version '
                    '0+candidate.wasmtime23.0.1.bd480d8e2415.p4ed3258eefd2\n'
                    'commit: bd480d8e2415102292a6484f76b6ed17e744d683+patch.4ed3258eefd2\n'
                    '+WASM:wasmtime\n'}
            with patch.object(checker, 'WASMTIME_PREFIX', str(prefix)), \
                    patch.object(Path, 'lstat', metadata), \
                    patch.object(checker, 'binary', side_effect=binary), \
                    patch.object(checker, 'checked', side_effect=probe), \
                    patch.object(checker.ctypes, 'CDLL', return_value=Library()):
                with self.assertRaises(AttributeError):
                    checker.install(stage, config, arm='crun-wasmtime')
                self.assertFalse(prefix.exists())
                self.assertEqual(config.read_bytes(), before)
                missing[0] = False
                selected_symbols.clear()
                checker.install(stage, config, arm='crun-wasmtime')
            self.assertEqual(len(selected_symbols), 26)
            self.assertIn('wasi_config_preopen_dir', selected_symbols)
            self.assertTrue(all(kwargs == {'exact_size': 15371208} for name, kwargs in calls
                                if name == 'libwasmtime.so'))
            self.assertTrue(all(not kwargs for name, kwargs in calls if name != 'libwasmtime.so'))
            receipt = json.loads((prefix/'receipt.json').read_bytes())
            provenance = receipt['wasmtime_provenance']
            self.assertEqual(provenance['library_member'], 'lib/libwasmtime.so')
            self.assertEqual(provenance['notice_sha256'], hashlib.sha256(
                (prefix/'lib/wasmtime.LICENSE').read_bytes()).hexdigest())
            self.assertFalse(provenance['guest_runtime_qualified'])
            with patch.object(checker, 'WASMTIME_PREFIX', str(prefix)):
                runtime.check_loaded({'config': {'containerd': {'defaultRuntimeName': 'runc',
                    'snapshotter': 'overlayfs', 'runtimes': {'crun-wasmtime': {
                        'runtimeType': 'io.containerd.runc.v2',
                        'PodAnnotations': ['module.wasm.image/variant'], 'ContainerAnnotations': [],
                        'options': {'BinaryName': str(prefix/'bin/crun-wasmtime'),
                                    'SystemdCgroup': True}}}}}}, arm='crun-wasmtime')

    def test_closed_wasmer_and_wasmedge_cases_and_additive_routes(self):
        for arm in ('shim-wasmer', 'shim-wasmedge'):
            with self.subTest(arm=arm):
                self._closed_shim_case(arm)

    def _closed_shim_case(self, arm):
        from modules.software.wasm_runtime import descriptor, runtime, check_runtime
        spec = check_runtime.shim_spec(arm)
        handler = spec['handler']
        key = 'shim_'+handler
        expected = {
            'shim-wasmer': ('c7c69af80c9389c99b222e94e568d57e11726beb947bb24ba8e7b761bba77fb9',
                            26176888, '/opt/continuum/wasmer-shim-c7c69af80c93',
                            'Wasmer 4.1.2 / Wasix 0.12.0'),
            'shim-wasmedge': ('5e488477e058c2fe738176dae24deaf6fe94bf967bca2e75900b0dfc8f59f34f',
                             108898368, '/opt/continuum/wasmedge-shim-5e488477e058',
                             'WasmEdge SDK 0.13.2 / sys 0.17.5 '
                             '(embedded observations; native version unqualified)')}[arm]
        self.assertEqual((spec['sha256'], spec['bytes'], spec['prefix'], spec['engine']), expected)
        self.assertEqual(getattr(descriptor, handler.upper()+'_SHIM_SHA256'), spec['sha256'])
        self.assertEqual(getattr(descriptor, handler.upper()+'_SHIM_BYTES'), spec['bytes'])
        pins = {key: {'path': '/private/'+handler, 'sha256': spec['sha256']}}
        self.assertEqual(descriptor.resolve_options(pins, 'fixture', 'config'), pins)
        for bad in ({**pins, 'shim_wasmtime': pins[key]},
                    {key: {'path': 'relative', 'sha256': spec['sha256']}},
                    {key: {'path': '/private/'+handler, 'sha256': 'a'*64}}):
            with self.assertRaises(ValueError):
                descriptor.resolve_options(bad, 'fixture', 'config')
        before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
        rendered = check_runtime.render(before, arm=arm)
        import tomllib
        observed = tomllib.loads(rendered.decode())
        original = tomllib.loads(before.decode())
        route = observed['plugins']['io.containerd.grpc.v1.cri']['containerd']['runtimes'].pop(
            handler)
        self.assertEqual(route, {'runtime_type': spec['runtime_type'],
            'runtime_path': spec['path'], 'pod_annotations': [], 'container_annotations': []})
        self.assertEqual(observed, original)
        with self.assertRaisesRegex(ValueError, 'preexisting'):
            check_runtime.render(rendered, arm=arm)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            experiment = yaml.safe_load((ROOT/'projects/wasm-memory'/
                                        ('r12-shim-'+handler+'-pods010.yaml')).read_bytes())
            experiment['use'] = {'environment': './environment.yaml', 'software': './software.yaml'}
            software = yaml.safe_load((root/'software.yaml').read_bytes())
            software['software']['modules'].append({'id': handler, 'type': 'wasm_runtime',
                'assign_to': {'match': {'tier': 'cloud'}}, 'config': pins})
            (root/'software.yaml').write_text(yaml.safe_dump(software))
            (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
            locked = prepare_lock(resolve_experiment(root/'experiment.yaml'))
            self.assertEqual(locked.experiment.benchmark.id, 'r12-'+handler+'-shim')
            with patch.object(runtime, 'verify_artifacts', return_value={}):
                selection, = (row for row in locked.experiment.software if row.id == handler)
                phase, = (row for row in locked.plan.phases if row.phase == 'software')
                actions = tuple(row for row in phase.actions if row.owner.id == handler)
                self.assertIsNone(runtime.preflight(
                    locked.experiment, locked.plan, selection, actions))
                self.assertEqual(load_benchmark_runtime(locked, repo_root=ROOT).procedure_id,
                                 'wasm_memory')

    def test_final_wamr_pin_has_one_versioned_scope_and_rejects_prior_derivative(self):
        from modules.software.wasm_runtime import descriptor, runtime, check_runtime
        self.assertEqual(descriptor.CRUN_SHA256,
                         'c5d174c56019c73ba32dfedb6b7d6219ac7fdaeefa35f89fd8d43c7cc0c4e3ae')
        self.assertEqual(descriptor.CRUN_BYTES, 3501848)
        self.assertEqual(descriptor.PATCH,
                         '0375d5e169e7f15cd686300a3a3068f9e52044d189eb0c16060075b2cdae5830')
        self.assertEqual(runtime.PREFIX, '/opt/continuum/wamr-0375d5e169e7')
        self.assertEqual(check_runtime.CRUN_SHA256, descriptor.CRUN_SHA256)
        options = {'crun': {'path': '/private/crun', 'sha256':
                           '7ba407dd3bb64ff67eaee7c4ed39dba62cca367897b0df0bd5102751a3848e8f'},
                   'libiwasm': {'path': '/private/lib', 'sha256': descriptor.LIBRARY_SHA256},
                   'libyajl': {'path': '/private/yajl', 'sha256': descriptor.YAJL_SHA256}}
        with self.assertRaises(ValueError):
            descriptor.resolve_options(options, 'fixture', 'config')

    def test_embedded_crun_pins_match_guest_and_exclude_temporary_handler_builds(self):
        from modules.software.wasm_runtime import check_runtime, descriptor
        previous = {
            'wamr': 'df652f9185eac00f8875977c0976e491e8c71cf222759b8be5a24d4e5c83eadb',
            'wasmedge': 'db430d8c47100120afea7cf787673e9ad1233591e1c857471e90a0b08f65049d',
            'wasmer': 'd7ad7c918776eb8d01726c0fb83abbff044350c8a55b565016ec2c43c8fff697',
            'wasmtime': '74f78585adc09c7dfe0e00fe9280ef94052e931e3c7dcc0dc5d87be9c2cf851a',
        }
        for engine, old in previous.items():
            with self.subTest(engine=engine):
                spec = check_runtime.crun_spec('crun-'+engine)
                program = 'crun' if engine == 'wamr' else 'crun_'+engine
                library = spec['library'].split('.')[0]
                files = descriptor.ARTIFACTS['crun-'+engine]
                self.assertEqual(files[program], ('crun', spec['bytes'], spec['sha256']))
                self.assertEqual(files[library], (spec['library'], spec['library_bytes'],
                                                  spec['library_sha256']))
                self.assertEqual(files['libyajl'],
                                 ('libyajl.so.2', 51528, check_runtime.YAJL_SHA256))
                pins = {program: spec['sha256'], library: spec['library_sha256'],
                        'libyajl': descriptor.YAJL_SHA256}
                options = {k: {'path': '/private/'+k, 'sha256': v} for k, v in pins.items()}
                self.assertEqual(descriptor.resolve_options(options, '', ''), options)
                options[program]['sha256'] = old
                with self.assertRaisesRegex(ValueError, 'exact pinned'):
                    descriptor.resolve_options(options, '', '')

    def test_guest_rejects_untrusted_paths_before_native_probes(self):
        from modules.software.wasm_runtime import check_runtime as checker
        cases = (('crun-wamr', checker.install, Path(checker.PREFIX)),
                 ('crun-python', checker.install, Path('/usr/local/lib/crun/handlers')),
                 ('shim-wasmtime', checker.install_shim, Path(checker.SHIM_PREFIX)))
        directory = stat.S_IFDIR | 0o755
        for arm, install, target in cases:
            parent = target.parents[1]
            for fault in ('owner', 'writable', 'symlink', 'denied', 'exists'):
                def metadata(path, parent=parent, fault=fault, target=target):
                    if path == Path(checker.PYTHON_PREFIX):
                        raise FileNotFoundError(path)
                    self.assertTrue(path in target.parents or path == target
                                    or path in Path(checker.PYTHON_PREFIX).parents)
                    if path == parent:
                        if fault == 'denied':
                            raise PermissionError(path)
                        if fault == 'owner':
                            return SimpleNamespace(st_mode=directory, st_uid=1000)
                        if fault == 'writable':
                            return SimpleNamespace(st_mode=directory | 0o020, st_uid=0)
                        if fault == 'symlink':
                            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o755, st_uid=0)
                    if path == target:
                        self.assertEqual(fault, 'exists')
                        return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=0)
                    return SimpleNamespace(st_mode=directory, st_uid=0)

                with (self.subTest(arm=arm, fault=fault),
                      patch.object(Path, 'lstat', metadata),
                      patch.object(checker, 'checked') as probe,
                      patch.object(checker.ctypes, 'CDLL') as engine,
                      patch.object(checker, 'binary') as binary):
                    if fault == 'denied':
                        with self.assertRaises(PermissionError):
                            install(Path('/stage'), arm=arm)
                    else:
                        reason = 'already exists' if fault == 'exists' else 'untrusted'
                        with self.assertRaisesRegex(ValueError, reason):
                            install(Path('/stage'), arm=arm)
                    binary.assert_not_called()
                    probe.assert_not_called()
                    engine.assert_not_called()

    def test_guest_requires_final_package_and_full_source_patch_identity_before_activation(self):
        from modules.software.wasm_runtime import check_runtime as checker
        expected = ('crun version 0+candidate.wamr2.1.0.bd480d8e2415.p0375d5e169e7\n'
                    'commit: bd480d8e2415102292a6484f76b6ed17e744d683+patch.0375d5e169e7\n'
                    'rundir: /run/crun\nspec: 1.0.0\n+WASM:wamr\n')
        for fault in (None, 'old-patch', 'package', 'commit', 'feature'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = root/'config.toml'
                before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
                config.write_bytes(before)
                (root/'yajl.LICENSE').write_bytes((ROOT/
                    'modules/software/wasm_runtime/yajl.LICENSE').read_bytes())
                prefix = root/'installed'
                version = expected
                if fault == 'old-patch':
                    version = version.replace('0375d5e169e7', '863055080839')
                elif fault == 'package':
                    version = version.replace('crun version 0+', 'crun version 1+')
                elif fault == 'commit':
                    version = version.replace('commit: bd480d8e241510', 'commit: bd480d8e241511')
                elif fault == 'feature':
                    version = version.replace('+WASM:wamr', '+WASM:other')
                original_stat = Path.lstat
                def metadata(path, config=config, prefix=prefix,
                             original_stat=original_stat):
                    if path == config:
                        return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_uid=0)
                    if path in prefix.parents:
                        return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
                    return original_stat(path)
                def probe(argv, _environment, version=version, root=root):
                    return {'stdout': version if argv[-1] == '--version' else
                            f'libyajl.so.2 => {root}/libyajl.so.2 (0x00007fff)\n'}
                reached = RuntimeError('valid version reached engine closure')
                with patch.object(checker, 'PREFIX', str(prefix)), \
                        patch.object(checker.Path, 'lstat', metadata), \
                        patch.object(checker, 'binary', return_value={'sha256': 'a'*64}), \
                        patch.object(checker, 'checked', side_effect=probe), \
                        patch.object(checker.ctypes, 'CDLL', side_effect=reached) as load:
                    with self.assertRaises(RuntimeError if fault is None else ValueError):
                        checker.install(root, config)
                    self.assertEqual(load.call_count, int(fault is None))
                self.assertFalse(prefix.exists())
                self.assertEqual(config.read_bytes(), before)

    def test_software_only_shim_resolves_two_owned_actions_and_exact_artifact_size(self):
        from modules.software.wasm_runtime import descriptor, runtime
        from modules.benchmarks.wasm_memory.descriptor import WAMR_PIN
        for arm, key, size in (
                ('shim-wasmtime', 'shim_wasmtime', 22964168),
                ('shim-wasmer', 'shim_wasmer', 26176888),
                ('shim-wasmedge', 'shim_wasmedge', 108898368)):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                prepared(root)
                path = root/'shim'
                raw = b'x'*size
                path.write_bytes(raw)
                digest = hashlib.sha256(raw).hexdigest()
                pins = {key: {'path': str(path), 'sha256': digest}}
                software = yaml.safe_load((root/'software.yaml').read_text())
                software['software']['modules'].append({
                    'id': arm.removeprefix('shim-'), 'type': 'wasm_runtime',
                    'assign_to': {'match': {'tier': 'cloud'}}, 'config': pins})
                (root/'software.yaml').write_text(yaml.safe_dump(software))
                experiment = yaml.safe_load((root/'experiment.yaml').read_text())
                experiment['run']['targets'] = ['infrastructure', 'software']
                benchmark = experiment.pop('benchmark')
                (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
                descriptors = discover_modules()
                namespace = descriptors[(ModuleKind.SOFTWARE,
                                         'wasm_runtime')].resolve_options.__globals__
                files = {key: descriptor.ARTIFACTS[arm][key]._replace(sha256=digest)}
                with patch.dict(descriptor.ARTIFACTS, {arm: files}), \
                        patch.dict(namespace, {'ARTIFACTS': descriptor.ARTIFACTS}):
                    locked = prepare_lock(resolve_experiment(root/'experiment.yaml',
                                                             descriptors=descriptors))
                    self.assertEqual(len(load_software_runtimes(
                        locked.experiment, locked.plan, repo_root=ROOT)), 2)
                    self.assertIsNone(locked.experiment.benchmark)
                    actions = locked.plan.phases[1].actions[-2:]
                    self.assertEqual([entry.action.vm_ids for entry in actions], [(2,), (1,)])
                    self.assertEqual(runtime.verify_artifacts(pins), {key: raw})
                    experiment['run']['targets'].append('benchmark')
                    benchmark['config'].update(arm='crun-wamr', image_pins={'worker': WAMR_PIN})
                    experiment['benchmark'] = benchmark
                    (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
                    switched = prepare_lock(resolve_experiment(root/'experiment.yaml',
                                                               descriptors=descriptors))
                    with self.assertRaisesRegex(ValueError, 'addon arm'):
                        load_benchmark_runtime(switched, repo_root=ROOT)
                    original_open = Path.open
                    def refuse_artifact_read(selected, *args, path=path,
                                             original_open=original_open, **kwargs):
                        if selected == path:
                            raise AssertionError('benchmark must reject before shim artifact reads')
                        return original_open(selected, *args, **kwargs)
                    with patch.object(Path, 'open', refuse_artifact_read), \
                            self.assertRaisesRegex(ValueError, 'matching runtime addon arm'):
                        load_software_runtimes(switched.experiment, switched.plan, repo_root=ROOT)
                    benchmark['config']['arm'] = arm
                    (root/'experiment.yaml').write_text(yaml.safe_dump(experiment))
                    matched = prepare_lock(resolve_experiment(root/'experiment.yaml',
                                                              descriptors=descriptors))
                    self.assertEqual(load_benchmark_runtime(matched, repo_root=ROOT).procedure_id,
                                     'wasm_memory')
                    self.assertEqual(len(load_software_runtimes(
                        matched.experiment, matched.plan, repo_root=ROOT)), 2)
                    for wrong_size in (size-1, size+1):
                        path.write_bytes(b'x'*wrong_size)
                        with self.subTest(size=wrong_size), self.assertRaisesRegex(
                                ValueError, 'bounded'):
                            runtime.verify_artifacts(pins)

    def test_static_shim_elf_requires_exact_size_executable_and_no_dynamic_dependencies(self):
        from modules.software.wasm_runtime import check_runtime as checker
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/checker.SHIM_NAME
            raw = bytearray(checker.SHIM_BYTES)
            raw[:6] = b'\x7fELF\x02\x01'
            struct.pack_into('<H', raw, 18, 62)
            struct.pack_into('<Q', raw, 32, 64)
            struct.pack_into('<HH', raw, 54, 56, 1)
            struct.pack_into('<I', raw, 64, 1)
            path.write_bytes(raw)
            path.chmod(0o755)
            checker.binary(path, hashlib.sha256(raw).hexdigest(),
                           exact_size=checker.SHIM_BYTES, static=True)
            for kind in ('interpreter', 'needed', 'not-executable', 'size'):
                changed = bytearray(raw)
                path.chmod(0o755)
                if kind == 'interpreter':
                    struct.pack_into('<I', changed, 64, 3)
                elif kind == 'needed':
                    struct.pack_into('<I', changed, 64, 2)
                    struct.pack_into('<Q', changed, 72, 120)
                    struct.pack_into('<Q', changed, 96, 32)
                    struct.pack_into('<qQ', changed, 120, 1, 0)
                elif kind == 'not-executable':
                    path.chmod(0o644)
                else:
                    changed.pop()
                path.write_bytes(changed)
                with self.subTest(kind=kind), self.assertRaises(ValueError):
                    checker.binary(path, hashlib.sha256(changed).hexdigest(),
                                   exact_size=checker.SHIM_BYTES, static=True)

    def test_wasmtime_shim_options_are_exact_and_exclude_wamr_artifacts(self):
        from modules.software.wasm_runtime import descriptor
        digest = '8445d5e4c8ccaf5331aba3408e25889beed2b5630f5fec065250ad9b32ae4cf6'
        options = {'shim_wasmtime': {'path': '/private/containerd-shim-wasmtime-v1',
                                    'sha256': digest}}
        self.assertEqual(descriptor.resolve_options(options, 'fixture', 'config'), options)
        for invalid in (
            {'shim_wasmtime': {'path': 'relative', 'sha256': digest}},
            {'shim_wasmtime': {'path': '/private/shim', 'sha256': 'a'*64}},
            {**options, 'crun': {'path': '/private/crun', 'sha256': descriptor.CRUN_SHA256}},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                descriptor.resolve_options(invalid, 'fixture', 'config')

    def test_shim_installer_publishes_only_new_private_files_and_refuses_reuse(self):
        from modules.software.wasm_runtime import check_runtime as checker
        for arm, prefix_name in (('shim-wasmtime', 'SHIM_PREFIX'),
                                 ('shim-wasmer', 'WASMER_SHIM_PREFIX'),
                                 ('shim-wasmedge', 'WASMEDGE_SHIM_PREFIX')):
            spec = checker.shim_spec(arm)
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                stage = root/'stage'
                stage.mkdir()
                (stage/spec['name']).write_bytes(b'synthetic checked executable')
                prefix = root/'new-private-prefix'
                config = root/'config.toml'
                before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
                config.write_bytes(before)
                original_stat = Path.lstat
                def metadata(path, original_stat=original_stat, config=config, prefix=prefix):
                    info = original_stat(path)
                    if path == config or path in prefix.parents:
                        return SimpleNamespace(st_mode=info.st_mode & ~0o022,
                                               st_nlink=info.st_nlink, st_uid=0)
                    return info
                artifact = {'sha256': spec['sha256'], 'bytes': spec['bytes'], 'mode': 0o755}
                with patch.object(checker, prefix_name, str(prefix)), \
                        patch.object(checker.Path, 'lstat', metadata), \
                        patch.object(checker, 'binary', return_value=artifact), \
                        patch.object(checker.subprocess, 'run', side_effect=AssertionError(
                            'the software-only installer must not execute the recovered shim')):
                    with patch.object(checker, 'binary',
                                      return_value={**artifact, 'mode': 0o777}), \
                            self.assertRaisesRegex(ValueError, 'mode differs'):
                        checker.install_shim(stage, config, arm=arm)
                    self.assertFalse(prefix.exists())
                    self.assertEqual(config.read_bytes(), before)
                    checker.install_shim(stage, config, arm=arm)
                    with self.assertRaisesRegex(ValueError, 'prefix already exists'):
                        checker.install_shim(stage, config, arm=arm)
                self.assertEqual((prefix/'bin'/spec['name']).read_bytes(),
                                 b'synthetic checked executable')
                self.assertEqual((prefix/'bin'/spec['name']).stat().st_mode & 0o777, 0o755)
                receipt = json.loads((prefix/'receipt.json').read_text())
                self.assertEqual(receipt['before'], before.decode())
                self.assertEqual(receipt['after'].encode(), config.read_bytes())
                self.assertEqual(receipt['installed'], artifact)
                self.assertEqual(receipt['engine_observation'], spec['engine'])
                self.assertFalse((prefix/'lib').exists())
                self.assertFalse(config.with_name(
                    '.continuum-'+spec['handler']+'-shim-config.tmp').exists())

    def test_wasmtime_shim_adds_only_explicit_private_runtime_path(self):
        import tomllib
        from modules.software.wasm_runtime import check_runtime as checker, runtime
        before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
        rendered = checker.render(before, arm='shim-wasmtime')
        document = tomllib.loads(rendered.decode())
        route = document['plugins']['io.containerd.grpc.v1.cri']['containerd']['runtimes'].pop(
            'wasmtime')
        self.assertEqual(route, {
            'runtime_type': 'io.containerd.wasmtime.v1',
            'runtime_path': '/opt/continuum/wasmtime-shim-8445d5e4c8cc/bin/'
                            'containerd-shim-wasmtime-v1',
            'pod_annotations': [], 'container_annotations': [],
        })
        self.assertEqual(document, tomllib.loads(before.decode()))
        with self.assertRaises(ValueError):
            checker.render(rendered, arm='shim-wasmtime')
        expected = runtime.runtime_class('software.module:wasmtime', arm='shim-wasmtime')
        self.assertEqual((expected['metadata']['name'], expected['handler']),
                         ('wasmtime-rc', 'wasmtime'))

    def test_shim_after_actions_verify_file_loaded_path_pause_and_runtime_class(self):
        for arm in ('shim-wasmtime', 'shim-wasmer', 'shim-wasmedge'):
            with self.subTest(arm=arm):
                self._shim_after_actions(arm)

    def _shim_after_actions(self, arm):
        from modules.software.wasm_runtime import descriptor, runtime, check_runtime
        spec = check_runtime.shim_spec(arm)
        key = 'shim_'+spec['handler']
        source, _backend, context = kata_context(self, 'runc', metrics=True)
        selection = replace(context.selection, id=spec['handler'], descriptor=descriptor.DESCRIPTOR,
                            config={key: {'path': '/private/shim',
                                                     'sha256': spec['sha256']}})
        context = replace(context, selection=selection)
        with patch.object(runtime, 'verify_artifacts', return_value={key: b'fixed'}):
            addon = runtime.prepare(context)
        variables = addon.inventories[0]['all']['vars']
        self.assertEqual(variables['wasm_runtime_files'], [
            {'name': spec['name'], 'mode': '0755'}])
        self.assertEqual(variables['wasm_runtime_arm'], arm)
        before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
        after = check_runtime.render(before, arm=arm).decode()
        mode = ['good']
        def query(_context, guest, arguments, **_options):
            if guest.vm_id == 1:
                expected = runtime.runtime_class('software.module:'+spec['handler'], arm=arm)
                expected['metadata']['uid'] = 'a0000000-0000-0000-0000-000000000001'
                if mode[0] == 'class':
                    expected['handler'] = 'runc'
                return [json.dumps(expected)]
            self.assertEqual(guest.vm_id, 2)
            if arguments[-1].endswith('/receipt.json'):
                artifact = {'sha256': spec['sha256'], 'bytes': spec['bytes'], 'mode': 0o755}
                if mode[0] == 'mode':
                    artifact['mode'] = 0o777
                selected_after = after.replace(spec['path'], '/foreign/shim') \
                    if mode[0] == 'receipt-path' else after
                return [json.dumps({'before': before.decode(), 'after': selected_after,
                    'artifacts': {spec['name']: artifact}, 'installed': artifact,
                    'engine_observation': 'foreign' if mode[0] == 'engine' else spec['engine']})]
            if arguments[-1] == '/etc/containerd/config.toml':
                return after.splitlines()
            if arguments[:3] == ['sudo', '-n', 'sha256sum']:
                digest = 'a'*64 if mode[0] == 'hash' else spec['sha256']
                return [digest+'  '+spec['path']]
            if arguments[:4] == ['sudo', '-n', 'test', '-x']:
                if mode[0] == 'executable':
                    raise ValueError('not executable')
                return []
            self.assertEqual(arguments, ['sudo', '-n', 'crictl', 'info'])
            route = {'runtimeType': spec['runtime_type'],
                     'runtimePath': spec['path'], 'options': {},
                     'PodAnnotations': [], 'ContainerAnnotations': []}
            if mode[0] == 'path':
                route['runtimePath'] = '/usr/bin/foreign-shim'
            elif mode[0] == 'runtime-engine':
                route['runtimeEngine'] = '/usr/bin/other'
            elif mode[0] == 'snapshotter':
                route['snapshotter'] = 'devmapper'
            elif mode[0] == 'options':
                route['options'] = {'BinaryName': '/usr/bin/crun', 'SystemdCgroup': True}
            elif mode[0] == 'annotation':
                route['ContainerAnnotations'] = ['module.wasm.image/variant']
            return [json.dumps({'config': {
                'sandboxImage': 'wrong' if mode[0] == 'pause' else source.images['pause'][1],
                'registry': {'mirrors': {source.authority: {
                    'endpoint': ['http://'+source.authority]}}},
                'containerd': {'defaultRuntimeName': 'runc', 'snapshotter': 'overlayfs',
                               'runtimes': {spec['handler']: route}}}})]
        with patch.object(runtime, 'retained_query', side_effect=query):
            addon.after_action(0)
            addon.after_action(1)
            for fault in ('hash', 'executable', 'path', 'options', 'annotation', 'pause',
                          'snapshotter', 'class', 'runtime-engine', 'engine', 'mode',
                          'receipt-path'):
                mode[0] = fault
                with self.subTest(fault=fault), self.assertRaises(ValueError):
                    addon.after_action(1 if fault == 'class' else 0)
        self.assertTrue((context.evidence_root/'runtime.json').is_file())

    def test_closed_inputs_and_exact_pod_annotation_allowance(self):
        from modules.software.wasm_runtime import descriptor, runtime
        options = {'crun': {'path': '/private/crun', 'sha256': descriptor.CRUN_SHA256},
                   'libiwasm': {'path': '/private/libiwasm.so',
                               'sha256': descriptor.LIBRARY_SHA256},
                   'libyajl': {'path': '/private/libyajl.so.2',
                              'sha256': descriptor.YAJL_SHA256}}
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
        self.assertEqual(runtime.HANDLER['pod_annotations'],
                         ['module.wasm.image/variant'])
        self.assertEqual(runtime.HANDLER['container_annotations'], [])
        with self.assertRaisesRegex(ValueError, 'exactly'):
            descriptor.resolve_options({key: value for key, value in options.items()
                                        if key != 'libyajl'}, 'fixture', 'config')

    def test_actual_frozen_resolver_and_both_runtime_dispatchers(self):
        from modules.software.wasm_runtime import descriptor, runtime
        from modules.benchmarks.wasm_memory.descriptor import WAMR_PIN
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prepared(root)
            pins = {}
            for name, size in (('crun', descriptor.CRUN_BYTES),
                               ('libiwasm', 599896), ('libyajl', 51528)):
                path = root/name
                raw = b'x'*size
                path.write_bytes(raw)
                digest = hashlib.sha256(raw).hexdigest()
                pins[name] = {'path': str(path), 'sha256': digest}
            files = {key: item._replace(sha256=pins[key]['sha256'])
                     for key, item in descriptor.ARTIFACTS['crun-wamr'].items()}
            self.enterContext(patch.dict(descriptor.ARTIFACTS, {'crun-wamr': files}))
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
            with patch.dict(namespace, {'ARTIFACTS': descriptor.ARTIFACTS}):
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
            (root/'crun').write_bytes(b'y'*descriptor.CRUN_BYTES)
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                _base_recipes(locked.experiment, locked, None, repo_root=ROOT)
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                runtime.prepare(SimpleNamespace(selection=addon))
            for size in (descriptor.CRUN_BYTES-1, descriptor.CRUN_BYTES+1, 3499664):
                (root/'crun').write_bytes(b'x'*size)
                with self.subTest(size=size), self.assertRaisesRegex(ValueError, 'bounded'):
                    runtime.verify_artifacts(pins)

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
        self.assertIn(b'pod_annotations = ["module.wasm.image/variant"]', result)
        self.assertIn(b'container_annotations = []', result)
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
            (root/'yajl.LICENSE').write_bytes((ROOT/
                'modules/software/wasm_runtime/yajl.LICENSE').read_bytes())
            prefix = root/'installed'
            original_stat = Path.lstat
            def metadata(path):
                if path == config:
                    return SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_nlink=1, st_uid=0)
                if path in prefix.parents:
                    return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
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

    def _wamr_addon(self):
        from modules.software.wasm_runtime import descriptor, runtime
        source, _backend, context = kata_context(self, 'runc', metrics=True)
        config = {key: {'path': '/private/'+key, 'sha256': item.sha256}
                  for key, item in descriptor.ARTIFACTS['crun-wamr'].items()}
        selection = replace(context.selection, id='wamr', descriptor=descriptor.DESCRIPTOR,
                            config=config)
        context = replace(context, selection=selection)
        artifacts = dict.fromkeys(config, b'fixed')
        with patch.object(runtime, 'verify_artifacts', return_value=artifacts):
            return source, context, runtime.prepare(context)

    def test_addon_inventories_preserve_shared_transport_admission(self):
        from modules.software.wasm_runtime import runtime
        from modules.software.phase_execution import _admit_inventory
        original, context, result = self._wamr_addon()
        targets = {guest.vm_id: guest for _resource, guest in context.targets}
        for inventory, vm_id in zip(result.inventories, (2, 1)):
            action = SimpleNamespace(vm_ids=(vm_id,))
            _admit_inventory(inventory, action, targets, original.key)
        self.assertIsNone(runtime.RUNTIME.verify_retained)

    def test_private_yajl_resolution_refuses_system_path_and_ambiguous_or_bad_closure(self):
        from modules.software.wasm_runtime import check_runtime as checker
        private = Path(checker.PREFIX)/'lib/libyajl.so.2'
        line = f'\tlibyajl.so.2 => {private} (0x00007ffff00)\n'
        checker.private_yajl(line, private)
        for raw in ('', line.replace(str(private), '/usr/lib/libyajl.so.2'), line+line,
                    line+'undefined symbol: missing\n'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                checker.private_yajl(raw, private)
        notice = ROOT/'modules/software/wasm_runtime/yajl.LICENSE'
        self.assertEqual(hashlib.sha256(notice.read_bytes()).hexdigest(),
                         checker.YAJL_NOTICE_SHA256)

    def test_actual_after_action_requires_current_private_yajl_hash_and_relocation(self):
        from modules.software.wasm_runtime import descriptor, runtime, check_runtime
        source, _context, prepared_addon = self._wamr_addon()
        before = (ROOT/'resource_manager/kubernetes/cloud/config.toml').read_bytes()
        after = check_runtime.render(before).decode()
        mode, calls = ['good'], []
        def query(_context, guest, arguments, **_options):
            calls.append(arguments)
            self.assertEqual(guest.vm_id, 2)
            if arguments[-1].endswith('/receipt.json'):
                return [json.dumps({'before': before.decode(), 'after': after})]
            if arguments[-1] == '/etc/containerd/config.toml':
                return after.splitlines()
            if arguments[:3] == ['sudo', '-n', 'sha256sum']:
                digest = {'crun': descriptor.CRUN_SHA256, 'libiwasm.so': descriptor.LIBRARY_SHA256,
                          'libyajl.so.2': descriptor.YAJL_SHA256}[Path(arguments[-1]).name]
                if mode[0] == 'hash' and arguments[-1].endswith('/libyajl.so.2'):
                    digest = 'a'*64
                return [digest+'  '+arguments[-1]]
            if arguments[0] == '/usr/bin/env':
                self.assertIn('LD_BIND_NOW=1', arguments)
                self.assertIn('LD_LIBRARY_PATH='+runtime.PREFIX+'/lib', arguments)
                path = (runtime.PREFIX+'/lib/libyajl.so.2' if mode[0] != 'path'
                        else '/usr/lib/libyajl.so.2')
                return ['libyajl.so.2 => '+path+' (0x00007fff)']
            self.assertEqual(arguments, ['sudo', '-n', 'crictl', 'info'])
            return [json.dumps({'config': {'sandboxImage': source.images['pause'][1],
                'registry': {'mirrors': {source.authority: {
                    'endpoint': ['http://'+source.authority]}}}, 'containerd': {
                    'defaultRuntimeName': 'runc', 'snapshotter': 'overlayfs', 'runtimes': {
                        'crun-wamr': {'runtimeType': 'io.containerd.runc.v2',
                            'PodAnnotations': ['module.wasm.image/variant'],
                            'ContainerAnnotations': [], 'options': {
                                    'BinaryName': runtime.WRAPPER, 'SystemdCgroup': True}}}}}})]
        with patch.object(runtime, 'retained_query', side_effect=query):
            prepared_addon.after_action(0)
            for fault in ('hash', 'path'):
                mode[0] = fault
                with self.subTest(fault=fault), self.assertRaises(ValueError):
                    prepared_addon.after_action(0)
        self.assertTrue(any(row[0] == '/usr/bin/env' for row in calls))
