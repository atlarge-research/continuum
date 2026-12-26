"""Offline course admission, normal planning and guarded cache publication."""

# Fixtures intentionally exercise the adapter's private, non-public seams.
# pylint: disable=protected-access
from contextlib import contextmanager, ExitStack
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from input.configuration.runtime_receipt import canonical_json
from modules.infrastructure.qemu.placement import HostCapacity
from projects.course import prepare_seed as seed


_ROOT = Path(__file__).resolve().parents[3]


def _metadata():
    return {'schema_version': 1, 'status': 'ready', 'guest_user': 'new_login',
            'base_install_playbooks': ['stock'], 'base_install_fingerprints': [],
            'base_recipe_inputs': {'registry': '127.0.0.1:5000', 'pinned_guest_seed_policy': 3,
                                  'canonical_variables': {
                'username': 'new_login', 'continuum_username': 'student',
                'continuum_repo_root': '.', 'package': '1.27.0-2.1'}}}


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def _guard(_launch):
    yield lambda: None


class CoursePrepareSeedTests(unittest.TestCase):
    """Keep native host commands inert while exercising actual files and planners."""

    def setUp(self):
        # pylint: disable-next=consider-using-with
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.donor = self.root/'donor'
        self.donor.mkdir()
        self.workspace = self.root/'workspace'
        self.workspace.mkdir(mode=0o755)
        self.evidence = self.root/'results'
        self.evidence.mkdir(mode=0o700)
        self.expected = _metadata()
        original = deepcopy(self.expected)
        original['guest_user'] = 'old_login'
        original['base_recipe_inputs']['canonical_variables'].update(
            username='old_login', continuum_username='instructor', continuum_repo_root='/old')
        payloads = {'os': b'fixed OS', 'base': b'portable base',
                    'marker': canonical_json(original)+b'\n'}
        self.paths = {}
        for role, raw in payloads.items():
            path = self.donor/seed._NAMES[role]
            path.write_bytes(raw)
            path.chmod(0o600)
            self.paths[role] = path
        self.pins = {role: _hash(raw) for role, raw in payloads.items()}
        self.document = {
            'kind': 'ContinuumCoursePortableSeed', 'schema_version': 2,
            'source_revision': seed.SOURCE_REVISION,
            'sealing_proof_sha256': seed.SEALING_PROOF_SHA256,
            'files': {role: {'name': self.paths[role].name, 'bytes': len(raw),
                             'sha256': _hash(raw)} for role, raw in payloads.items()},
        }
        self.receipt = self.donor/'course-donor.json'
        self._receipt()
        self.options = {'receipt': self.receipt, 'receipt_sha256': self.receipt_sha,
                        'os_image': self.paths['os'], 'base_image': self.paths['base'],
                        'ready_marker': self.paths['marker']}
        self.commands = []
        self.backing = 'ubuntu2004.qcow2'
        self.extra_data = False

    def _receipt(self):
        self.receipt.write_bytes(canonical_json(self.document)+b'\n')
        self.receipt.chmod(0o600)
        self.receipt_sha = _hash(self.receipt.read_bytes())

    def _native(self, arguments, **_kwargs):
        self.commands.append(arguments)
        stdout = ''
        if arguments[:2] == ['qemu-img', 'info']:
            info = {'format': 'qcow2', 'format-specific': {'data': {}}}
            if Path(arguments[-1]).name != 'ubuntu2004.qcow2':
                info.update({'backing-filename': self.backing,
                             'backing-filename-format': 'qcow2'})
            if self.extra_data:
                info['format-specific']['data']['data-file'] = 'foreign'
            stdout = json.dumps(info)
        elif arguments[:2] == ['setfacl', '--set']:
            for target in map(Path, arguments[4:]):
                target.chmod(0o710 if target.is_dir() else 0o440)
        elif arguments[:2] == ['setfacl', '-k']:
            pass
        elif arguments[0] == 'getfacl':
            name = Path(arguments[-1]).name
            acl = (('user::rwx', 'group::---', 'other::---') if name == 'tmp' else
                   ('user::rwx', 'user:999:--x', 'group::---', 'mask::--x', 'other::---'))
            stdout = '\n'.join(acl)+'\n'
        else:
            self.fail(f'Unexpected native command: {arguments}')
        return SimpleNamespace(returncode=0, stdout=stdout, stderr='')

    @contextmanager
    def _patches(self):
        with ExitStack() as stack:
            stack.enter_context(patch.object(seed, 'DONOR_SHA256', self.pins))
            stack.enter_context(patch.object(seed.subprocess, 'run', side_effect=self._native))
            yield stack

    def _admit(self):
        return seed.donor_inputs(**self.options)

    @contextmanager
    def _import(self):
        with self._patches() as stack:
            admission = SimpleNamespace(base_path=self.workspace, evidence_root=self.evidence,
                                        libvirt_uid=999)
            resource = SimpleNamespace(spec=SimpleNamespace(cores=2))
            guest = SimpleNamespace(placement=SimpleNamespace(resource=resource))
            launch = SimpleNamespace(owner=SimpleNamespace(), config={}, guests=(guest,))
            stack.enter_context(patch.object(seed, '_destination', return_value=(
                SimpleNamespace(serialized=b'normal lock', experiment=None), admission, launch,
                'base', self.expected)))
            stack.enter_context(patch.object(seed.runtime, '_owner_guards', _guard))
            stack.enter_context(patch.object(seed.pilot, '_invocation'))
            stack.enter_context(patch.object(seed.pilot, '_validate_host'))
            stack.enter_context(patch.object(seed.pilot, '_record_invocation'))
            inventory = stack.enter_context(patch.object(
                seed.qemu, 'inspect_fresh_start', return_value=frozenset({'protected'})))
            stack.enter_context(patch.object(seed.qemu, '_expected_base_image_metadata',
                                             return_value=self.expected))
            yield inventory

    def test_only_four_reviewed_transport_fields_can_change(self):
        """Projection cannot hide packages, extra scalars, templates or bool/int aliases."""
        original = json.loads(self.paths['marker'].read_bytes())
        with self._patches():
            seed.compatible_metadata(original, self.expected)
            for field, value in (('package', 'different'), ('extra', False), ('username', '{{x}}')):
                bad = deepcopy(self.expected)
                bad['base_recipe_inputs']['canonical_variables'][field] = value
                with self.subTest(field=field), self.assertRaises(ValueError):
                    seed.compatible_metadata(original, bad)
            bad = deepcopy(self.expected)
            bad['schema_version'] = True
            with self.assertRaises(ValueError):
                seed.compatible_metadata(original, bad)

    def test_changed_install_fingerprint_is_refused(self):
        """Neither a different destination recipe nor a rehashed donor can change sources."""
        changed = deepcopy(self.expected)
        changed['base_install_fingerprints'] = [{'path': 'role.yml', 'sha256': 'a'*64}]
        original = json.loads(self.paths['marker'].read_bytes())
        with self.assertRaisesRegex(ValueError, 'different baked course inputs'):
            seed.compatible_metadata(original, changed)

        raw = canonical_json(changed)
        self.paths['marker'].write_bytes(raw)
        self.document['files']['marker'].update(bytes=len(raw), sha256=_hash(raw))
        self._receipt()
        self.options['receipt_sha256'] = self.receipt_sha
        with self._patches(), self.assertRaisesRegex(ValueError, 'marker bytes differ'):
            self._admit()

    def test_donor_pins_and_duplicate_or_unknown_fields_are_strict(self):
        """Caller hash, original provenance and exact receipt shape are required."""
        with self._patches():
            self._admit()
            with self.assertRaisesRegex(ValueError, 'receipt pin'):
                seed.donor_inputs(**{**self.options, 'receipt_sha256': '0'*64})
            for mutate in (lambda d: d.update(extra=1),
                           lambda d: d.update(schema_version=True),
                           lambda d: d.update(sealing_proof_sha256='0'*64),
                           lambda d: d.update(schema_version=1),
                           lambda d: d.update(source_revision='0'*40),
                           lambda d: d['files']['base'].update(bytes=True)):
                before = deepcopy(self.document)
                mutate(self.document)
                self._receipt()
                self.options['receipt_sha256'] = self.receipt_sha
                with self.assertRaises(ValueError):
                    self._admit()
                self.document = before
            self.receipt.write_text('{"kind":1,"kind":2}')
            self.options['receipt_sha256'] = _hash(self.receipt.read_bytes())
            with self.assertRaisesRegex(ValueError, 'Duplicate'):
                self._admit()

    def test_changed_file_symlink_and_foreign_backing_are_refused(self):
        """External data, absolute backing and final symlinks cannot enter the cache."""
        with self._patches():
            for backing in ('/foreign/ubuntu2004.qcow2', '../ubuntu2004.qcow2'):
                self.backing = backing
                with self.assertRaisesRegex(ValueError, 'backing'):
                    self._admit()
            self.backing = 'ubuntu2004.qcow2'
            self.extra_data = True
            with self.assertRaisesRegex(ValueError, 'format'):
                self._admit()
            self.extra_data = False
            self.paths['base'].write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'bytes differ'):
                self._admit()
            self.paths['base'].unlink()
            self.paths['base'].symlink_to(self.paths['os'])
            with self.assertRaises(OSError):
                self._admit()

    def test_import_preserves_donor_and_publishes_normal_cache_only(self):
        """Full filesystem path retains donor bytes and builds a destination ready marker."""
        before = {path: path.read_bytes() for path in (*self.paths.values(), self.receipt)}
        with self._import():
            result_path = seed.import_seed('fixture', **self.options)
        result = json.loads(result_path.read_bytes())
        self.assertEqual(result['schema_version'], 2)
        self.assertEqual(result['status'], 'cache_published')
        self.assertFalse(result['deployment_completed'])
        self.assertFalse(result['guest_login_verified'])
        images = self.workspace/'.continuum/images'
        self.assertEqual(json.loads((images/'base.meta.json').read_bytes()), self.expected)
        self.assertEqual((images/'base.qcow2').read_bytes(), before[self.paths['base']])
        self.assertEqual((images/'.ubuntu2004.qcow2_resized').stat().st_mode & 0o777, 0o600)
        acl = f'u::r--,u:{os.geteuid()}:r--,u:999:r--,g::---,m::r--,o::---'
        grants = [cmd[4:] for cmd in self.commands if cmd[:4] == ['setfacl', '--set', acl, '--']]
        self.assertEqual([[Path(p).name for p in paths] for paths in grants],
                         [['ubuntu2004.qcow2', 'base.qcow2']])
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual(list(self.workspace.iterdir()), [self.workspace/'.continuum'])
        self.assertFalse(list(self.evidence.rglob('phase_leg.json')))
        self.assertFalse(list(self.root.glob('.course-seed-*')))

    def test_inventory_drift_refuses_publication_and_preserves_failure(self):
        """Changed inventory stops the import without reclaim or a partial cache."""
        with self._import() as inventory:
            inventory.side_effect = [frozenset({'protected'}), frozenset({'other'})]
            with self.assertRaisesRegex(ValueError, 'inventory changed'):
                seed.import_seed('fixture', **self.options)
        self.assertFalse(list(self.workspace.iterdir()))
        failure = json.loads(next(self.evidence.rglob('course-import-failure.json')).read_bytes())
        self.assertFalse(failure['cache_published'])

    def test_rehashed_base_cannot_replace_the_sealed_original(self):
        """A consistent local receipt still has to match the reviewed disk bytes."""
        raw = b'unreviewed base'
        self.paths['base'].write_bytes(raw)
        self.document['files']['base'].update(bytes=len(raw), sha256=_hash(raw))
        self._receipt()
        self.options['receipt_sha256'] = self.receipt_sha
        with self._patches(), self.assertRaisesRegex(ValueError, 'base bytes differ'):
            self._admit()

    def test_inspection_warning_stops_import(self):
        """Never publish after a warning from qemu-img."""
        warned = SimpleNamespace(returncode=0, stdout='{}', stderr='unexpected warning')
        with self._import(), patch.object(seed.subprocess, 'run', return_value=warned):
            with self.assertRaisesRegex(ValueError, 'command failed'):
                seed.import_seed('fixture', **self.options)
        self.assertFalse(list(self.workspace.iterdir()))

    def test_corrupt_copy_and_late_donor_drift_prevent_publication(self):
        """Cover both the staged bytes and the original files at the end of preparation."""
        def corrupt(_source, target, _length):
            target.write(b'corrupt')

        with self._import(), patch.object(seed.shutil, 'copyfileobj', side_effect=corrupt):
            with self.assertRaisesRegex(ValueError, 'Staged course copy changed'):
                seed.import_seed('fixture', **self.options)
        self.assertFalse(list(self.workspace.iterdir()))

        inspect = seed.host_workspace.inspect_cache

        def change_donor(*args, **kwargs):
            inspect(*args, **kwargs)
            self.paths['marker'].write_bytes(b'changed')

        with self._import(), patch.object(seed.host_workspace, 'inspect_cache',
                                          side_effect=change_donor):
            with self.assertRaisesRegex(ValueError, 'marker bytes differ'):
                seed.import_seed('fixture', **self.options)
        self.assertFalse(list(self.workspace.iterdir()))

    def test_existing_cache_is_never_overwritten(self):
        """Import only creates a new cache and has no repair or replacement mode."""
        existing = self.workspace/'.continuum'
        existing.mkdir()
        sentinel = existing/'unrelated'
        sentinel.write_bytes(b'preserve')
        with self._import(), self.assertRaisesRegex(ValueError, 'must be empty'):
            seed.import_seed('fixture', **self.options)
        self.assertEqual(sentinel.read_bytes(), b'preserve')

    def test_destination_recipe_change_before_publication_is_refused(self):
        """Rehash the actual source closure again after copying the donor disks."""
        changed = deepcopy(self.expected)
        changed['base_recipe_inputs']['canonical_variables']['package'] = 'changed'
        with self._import(), patch.object(seed.qemu, '_expected_base_image_metadata',
                                         return_value=changed):
            with self.assertRaisesRegex(ValueError, 'recipe changed'):
                seed.import_seed('fixture', **self.options)
        self.assertFalse(list(self.workspace.iterdir()))

    def test_no_replace_publication_preserves_raced_destination(self):
        """Even an empty directory appearing at publication cannot be overwritten."""
        source, destination = self.root/'stage', self.root/'raced'
        source.mkdir()
        destination.mkdir()
        with self.assertRaises(FileExistsError):
            seed._publish(source, destination)
        self.assertTrue(source.is_dir())
        self.assertTrue(destination.is_dir())

    def test_failed_final_receipt_preserves_cache_and_reports_publication(self):
        """Post-publication evidence failure cannot claim rollback or delete the cache."""
        write = seed.write_private_receipt

        def fail_result(path, raw, label):
            if path.name == 'course-import.json':
                raise OSError('simulated evidence failure')
            return write(path, raw, label)

        with self._import(), patch.object(seed, 'write_private_receipt', side_effect=fail_result):
            with self.assertRaisesRegex(OSError, 'evidence failure'):
                seed.import_seed('fixture', **self.options)
        self.assertTrue((self.workspace/'.continuum/images/base.meta.json').is_file())
        failure = json.loads(next(self.evidence.rglob('course-import-failure.json')).read_bytes())
        self.assertTrue(failure['cache_published'])

    def test_actual_resolver_lock_dispatch_and_plan_compute_destination_marker(self):
        """Only native preparation is stubbed through the real composed input path."""
        environment = yaml.safe_load((_ROOT/'configs/profiles/environment/local-qemu.yaml')
                                     .read_bytes())
        environment['provider']['config']['base_path'] = str(self.workspace)
        software = yaml.safe_load((_ROOT/'configs/profiles/software/k8s.yaml').read_bytes())
        experiment = {'schema_version': 1, 'kind': 'ContinuumExperiment',
                      'use': {'environment': str(self.root/'environment.yaml'),
                              'software': str(self.root/'software.yaml')},
                      'run': {'targets': ['infrastructure', 'software'],
                              'registry_refresh': 'missing'},
                      'infrastructure': {'clusters': [{
                          'id': 'cloud-1', 'tier': 'cloud', 'resources': {'vms': {
                              'count': 2, 'spec': {'cores': 2, 'memory_gb': 4,
                                                  'cpu_quota': 1.0}}}}],
                          'network': {'emulation': False, 'wireless_preset': '4g',
                                      'overrides': {}}}}
        for name, value in (('environment', environment), ('software', software),
                            ('experiment', experiment)):
            (self.root/(name+'.yaml')).write_text(yaml.safe_dump(value))
        def admit(experiment, *, prepared, repo_root, **_options):
            recipes = seed.pilot._base_recipes(experiment, prepared, repo_root=repo_root)
            return SimpleNamespace(base_recipes=recipes, local_host=None, physical_hosts=())

        with patch.object(seed.pilot, 'prepare_invocation', side_effect=admit), \
                patch.object(seed.pilot, '_admitted_capacities',
                             return_value=(HostCapacity('local', tuple(range(8))),)):
            prepared, _admission, launch, name, marker = seed._destination(
                self.root/'experiment.yaml', self.evidence, _ROOT)
        self.assertEqual(len(launch.guests), 2)
        self.assertEqual(len(launch.owner.base_names), 1)
        self.assertEqual(prepared.experiment.software[0].descriptor.name, 'kubernetes')
        self.assertEqual(marker['guest_user'],
                         seed.qemu.orchestration_schema.guest_login_name(name))
        variables = marker['base_recipe_inputs']['canonical_variables']
        self.assertEqual(variables['continuum_repo_root'], '.')
        self.assertEqual(marker['base_recipe_inputs']['pinned_guest_seed_policy'], 3)
        donor = deepcopy(marker)
        seed.compatible_metadata(donor, marker)
        donor['base_recipe_inputs']['pinned_guest_seed_policy'] = 2
        with self.assertRaisesRegex(ValueError, 'different baked course inputs'):
            seed.compatible_metadata(donor, marker)
