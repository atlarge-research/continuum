"""Import the pinned, sealed stock course seed into one private normal cache.

This is an explicit offline preparation command, not a deployment or an exporter.
Run from the repository with ``python -m projects.course.prepare_seed --help``.
"""

# The course adapter intentionally uses the same private preparation seams as the CLI.
# pylint: disable=protected-access,unidiomatic-typecheck

import argparse
import base64
from copy import deepcopy
import ctypes
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import uuid

from infrastructure.qemu import host_cache_helper, qemu
from input.configuration.resolve_experiment import resolve_experiment
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from modules import pilot_execution as pilot
from modules.infrastructure.qemu import host_workspace, runtime


STOCK_SOURCE_SHA256 = 'c27a4c593e42a741b87f12f0430ade47c9ecaac1ac77f16bd403b1d47c514ff2'
ORIGINAL = {
    'source_revision': '8d19e4a62db64d9fdda8d1ee7eaf1a2d4fc282d7',
    'os_sha256': '6bcc82f93e12e1307022ad876bb254e529c8e5df52ab08ea0cc02f113c8579ea',
    'base_sha256': 'abd405863e01635642dd195ed7585b7a55b60de11b9606151789910c5820c58b',
    'ready_marker_sha256': '719b67d47034aab5ad5985074f15e9c6b289fd461bbb3178d77b253ba313260f',
}
SEALING_PROOF_SHA256 = '92af82cf4d507b70ee84eeb85f03f0b25521a5129686660a55ffaff13895b99e'
_NAMES = {'os': 'ubuntu2004.qcow2', 'base': 'course-base.qcow2',
          'marker': 'original-ready.meta.json'}
_LIMIT = 65536


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError('Duplicate JSON field')
        result[key] = value
    return result


def _json(raw):
    return json.loads(raw, object_pairs_hook=_pairs)


def _absolute(path):
    path = Path(path)
    if (not path.is_absolute() or '..' in path.parts
        or path.parent.resolve(strict=True) != path.parent):
        raise ValueError('Donor requires canonical absolute file locators')
    return path


def _file(path, *, limit=None):
    """Hash a stable regular file without following a final symlink."""
    path = _absolute(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
            or before.st_mode & 0o022 or limit is not None and before.st_size > limit):
            raise ValueError('Unsafe or oversized donor file')
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = os.fstat(stream.fileno())
        if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError('Donor changed during hashing')
        stream.seek(0)
        raw = stream.read() if limit is not None else None
        if raw is not None and _sha(raw) != digest:
            raise ValueError('Donor changed before JSON readback')
    return {'bytes': before.st_size, 'sha256': digest}, raw


def _keys(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError('Unexpected course donor fields')


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError('Expected lowercase SHA-256')


def donor_inputs(receipt, receipt_sha256, *, os_image, base_image, ready_marker):
    """Validate the closed, explicitly pinned donor without changing its files."""
    _digest(receipt_sha256)
    receipt = _absolute(receipt)
    receipt_pin, raw = _file(receipt, limit=_LIMIT)
    if receipt.name != 'course-donor.json' or receipt_pin['sha256'] != receipt_sha256:
        raise ValueError('Course donor receipt pin differs')
    document = _json(raw)
    _keys(document, ('kind', 'schema_version', 'original', 'files', 'backing',
                     'sealing_proof_sha256', 'comparison'))
    # pylint: disable-next=too-many-boolean-expressions
    if (document['kind'] != 'ContinuumCoursePortableSeed'
        or type(document['schema_version']) is not int or document['schema_version'] != 1
        or canonical_json(document['original']) != canonical_json(ORIGINAL)
        or document['sealing_proof_sha256'] != SEALING_PROOF_SHA256
        or document['backing'] != _NAMES['os']):
        raise ValueError('Donor does not describe the reviewed sealed stock cohort')
    _keys(document['files'], _NAMES)
    paths = {'os': _absolute(os_image), 'base': _absolute(base_image),
             'marker': _absolute(ready_marker)}
    for role, path in paths.items():
        row = document['files'][role]
        _keys(row, ('name', 'bytes', 'sha256'))
        _digest(row['sha256'])
        if (path.parent != receipt.parent or path.name != _NAMES[role]
            or row['name'] != path.name or type(row['bytes']) is not int or row['bytes'] <= 0):
            raise ValueError('Donor files must share the fixed portable directory')
        pin, _raw = _file(path, limit=_LIMIT if role == 'marker' else None)
        if pin != {key: row[key] for key in ('bytes', 'sha256')}:
            raise ValueError(f'Donor {role} bytes differ from receipt')
    if (document['files']['os']['sha256'] != ORIGINAL['os_sha256']
        or document['files']['marker']['sha256'] != ORIGINAL['ready_marker_sha256']):
        raise ValueError('Original OS or ready marker differs')
    expected_comparison = {
        'tool': 'qemu-img compare', 'original_sha256': ORIGINAL['base_sha256'],
        'portable_sha256': document['files']['base']['sha256'], 'returncode': 0,
        'stdout': 'Images are identical.\n', 'stderr': '',
    }
    if canonical_json(document['comparison']) != canonical_json(expected_comparison):
        raise ValueError('Portable donor lacks the exact original equivalence record')
    _disk_info(paths['os'], None)
    _disk_info(paths['base'], paths['os'])
    return document, paths, raw


def _source_digest(metadata):
    return _sha(canonical_json(metadata['base_install_fingerprints']))


def compatible_metadata(original, expected):
    """Permit only four reviewed transport fields, keeping every baked input exact."""
    keys = ('schema_version', 'status', 'guest_user', 'base_install_playbooks',
            'base_install_fingerprints', 'base_recipe_inputs')
    _keys(original, keys)
    _keys(expected, keys)
    for marker in (original, expected):
        if (type(marker['schema_version']) is not int or marker['schema_version'] != 1
            or marker['status'] != 'ready' or _source_digest(marker) != STOCK_SOURCE_SHA256):
            raise ValueError('Unsupported course stock source footprint')
        variables = marker['base_recipe_inputs']['canonical_variables']
        values = (marker['guest_user'], *(variables.get(key) for key in (
            'username', 'continuum_username', 'continuum_repo_root')))
        if any(not isinstance(value, str) or not value for value in values):
            raise ValueError('Missing course transport metadata')
        if any(token in canonical_json(variables).decode() for token in ('{{', '{%', '{#')):
            raise ValueError('Unresolved recipe template')
    projected = deepcopy(original)
    projected['guest_user'] = expected['guest_user']
    for key in ('username', 'continuum_username', 'continuum_repo_root'):
        projected['base_recipe_inputs']['canonical_variables'][key] = (
            expected['base_recipe_inputs']['canonical_variables'][key])
    if canonical_json(projected) != canonical_json(expected):
        raise ValueError('Destination has different baked course inputs')


def _command(arguments):
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=300, check=False)
    if result.returncode != 0 or result.stderr:
        raise ValueError(f'Course image command failed: {arguments[1]}: {result.stderr[:1024]}')
    return result.stdout


def _disk_info(path, backing):
    info = _json(_command(['qemu-img', 'info', '--output=json', '-f', 'qcow2', str(path)]))
    data = info.get('format-specific', {}).get('data', {})
    if (info.get('format') != 'qcow2' or not isinstance(data, dict) or 'data-file' in data
        or info.get('encrypted', False) or info.get('corrupt', False)):
        raise ValueError('Unsupported course qcow2 format')
    if backing is None:
        if 'backing-filename' in info:
            raise ValueError('Course OS must have no backing file')
    elif (info.get('backing-filename') != backing.name
          or info.get('backing-filename-format') != 'qcow2'
          or (path.parent / backing.name).resolve(strict=True) != backing):
        raise ValueError('Course base requires its same-directory relative OS backing')
    return info


def _destination(config, output_dir, repo_root):
    experiment = resolve_experiment(Path(config))
    prepared = prepare_lock(experiment)
    resources = experiment.infrastructure.resources
    # pylint: disable-next=too-many-boolean-expressions
    if (experiment.provider.descriptor.name != 'qemu'
        or experiment.provider.config.get('guest_release', '20.04') != '20.04'
        or experiment.run.required_prior_phase is not None
        or experiment.run.targets not in (('infrastructure',), ('infrastructure', 'software'))
        or len(resources) != 2 or any(vm.tier != 'cloud' for vm in resources)
        or len(experiment.software) != 1
        or experiment.software[0].descriptor.name != 'kubernetes'
        or experiment.software[0].config['kube_version'] != 'v1.27.0'):
        raise ValueError('Course import requires a fresh two-cloud stock Focal Kubernetes case')
    admission = pilot.prepare_invocation(experiment, output_dir=output_dir,
                                         repo_root=repo_root, prepared=prepared)
    launch = runtime.plan(
        experiment, pilot._admitted_capacities(experiment, admission), repo_root=repo_root,
        username=pwd.getpwuid(os.geteuid()).pw_name,
        base_recipes=pilot._base_recipes(experiment, prepared, admission, repo_root=repo_root))
    if launch.workers or not launch.owner.is_local or len(launch.owner.base_names) != 1:
        raise ValueError('Course import requires exactly one local owner and one cache slot')
    launch = replace(launch, local_admission=admission.local_host)
    # Normal deploy sets this core-owned policy immediately before qemu.start.
    launch.config['ssh_pinned_host_keys'] = True
    name = launch.owner.base_names[0]
    expected = qemu._expected_base_image_metadata(launch.config, [launch.owner], name)
    return prepared, admission, launch, name, expected


def _copy(source, destination, pin):
    # Exclusive target and full post-copy pin also detect a changed donor during copy.
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, 'rb') as incoming, destination.open('xb') as outgoing:
        shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    destination.chmod(0o644)
    if _file(destination)[0] != pin or _file(source)[0] != pin:
        raise ValueError('Course donor or staged copy changed')


def _publish(source, destination):
    """Linux no-replace rename keeps a newly appeared cache untouched."""
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                       ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def import_seed(config, *, receipt, receipt_sha256, os_image, base_image, ready_marker,
                output_dir=None, repo_root=None):
    """Verify, copy and publish one private cache under the normal owner guard."""
    # pylint: disable=too-many-locals
    document, paths, receipt_raw = donor_inputs(
        receipt, receipt_sha256, os_image=os_image, base_image=base_image,
        ready_marker=ready_marker)
    repo_root = Path(repo_root or Path(__file__).resolve().parents[2])
    prepared, admission, launch, name, expected = _destination(config, output_dir, repo_root)
    original = _json(_file(paths['marker'], limit=_LIMIT)[1])
    compatible_metadata(original, expected)
    base = admission.base_path
    with runtime._owner_guards(launch) as check:
        pilot._invocation(admission)
        if any(base.iterdir()):
            raise ValueError('Course destination workspace must be empty')
        directory = admission.evidence_root / uuid.uuid4().hex
        directory.mkdir(mode=0o700)
        pilot._record_invocation(directory, admission)
        write_private_receipt(directory/'experiment_lock.json', prepared.serialized, 'course lock')
        write_private_receipt(directory/'course-donor.json', receipt_raw, 'course donor')
        required = max(guest.placement.resource.spec.cores for guest in launch.guests)
        before = qemu.inspect_fresh_start(launch.config, launch.owner, required_vcpus=required)
        total = sum(document['files'][role]['bytes'] for role in ('os', 'base'))
        if shutil.disk_usage(base).free < total + 1024 ** 3:
            raise ValueError('Insufficient free space for the private course cache')
        published = False
        try:
            with tempfile.TemporaryDirectory(prefix='.course-seed-', dir=base.parent) as temporary:
                staging = Path(temporary)
                if staging.stat().st_dev != base.stat().st_dev:
                    raise ValueError('Course cache publication requires the same filesystem')
                host_workspace.create_layout(staging, admission.libvirt_uid)
                images = staging/'.continuum/images'
                for role, target in (('os', _NAMES['os']), ('base', name+'.qcow2')):
                    _copy(paths[role], images/target,
                          {key: document['files'][role][key] for key in ('bytes', 'sha256')})
                _disk_info(images/_NAMES['os'], None)
                _disk_info(images/(name+'.qcow2'), images/_NAMES['os'])
                compared = _command(['qemu-img', 'compare', '-f', 'qcow2', '-F', 'qcow2',
                                     str(paths['base']), str(images/(name+'.qcow2'))])
                if compared != 'Images are identical.\n':
                    raise ValueError('Course copy equivalence was not confirmed')
                (images/('.'+_NAMES['os']+'_resized')).touch(mode=0o644)
                payload = qemu._canonical_base_image_metadata(
                    launch.config, [launch.owner], name, expected=expected)
                host_cache_helper.publish(str(images/(name+'.meta.json')),
                                          base64.b64encode(payload).decode('ascii'))
                host_workspace.inspect_cache(staging, admission.libvirt_uid,
                                             (_NAMES['os'], False, (name,)))
                # Re-admit all donor pins before publishing; no file is rewritten.
                donor_inputs(receipt, receipt_sha256, os_image=os_image, base_image=base_image,
                             ready_marker=ready_marker)
                if canonical_json(qemu._expected_base_image_metadata(
                        launch.config, [launch.owner], name)) != canonical_json(expected):
                    raise ValueError('Destination recipe changed during course import')
                host_cache_helper._fsync_parent(str(images))
                host_cache_helper._fsync_parent(str(staging/'.continuum'))
                check()
                pilot._validate_host(admission)
                if (any(base.iterdir()) or qemu.inspect_fresh_start(
                        launch.config, launch.owner, required_vcpus=required) != before):
                    raise ValueError('Course workspace or system domain inventory changed')
                _publish(staging/'.continuum', base/'.continuum')
                published = True
                host_cache_helper._fsync_parent(str(base/'.continuum'))
            result = {'kind': 'ContinuumCourseSeedImport', 'schema_version': 1,
                      'status': 'cache_published', 'workspace': str(base), 'base_name': name,
                      'donor_receipt_sha256': receipt_sha256,
                      'lock_sha256': _sha(prepared.serialized),
                      'ready_marker_sha256': _sha(payload),
                      'guest_user': expected['guest_user'], 'protected_uuids': sorted(before),
                      'comparison': {'returncode': 0, 'stdout': compared, 'stderr': ''},
                      'deployment_completed': False, 'guest_login_verified': False}
            write_private_receipt(directory/'course-import.json', canonical_json(result)+b'\n',
                                  'course import')
        except BaseException as error:
            # A publication whose final evidence failed remains visible for inspection.
            failure = {'status': 'failed', 'cache_published': published,
                       'error': type(error).__name__, 'message': str(error)}
            try:
                write_private_receipt(directory/'course-import-failure.json',
                                      canonical_json(failure)+b'\n', 'course import failure')
            except Exception as recording_error:  # Preserve the primary failure.
                error.add_note(f'Could not retain import failure: {recording_error}')
            raise
    return directory/'course-import.json'


def main():
    """Prepare a course cache using an ordinary composed experiment."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path)
    parser.add_argument('--donor-receipt', required=True, type=Path)
    parser.add_argument('--donor-receipt-sha256', required=True)
    parser.add_argument('--os-image', required=True, type=Path)
    parser.add_argument('--base-image', required=True, type=Path)
    parser.add_argument('--ready-marker', required=True, type=Path)
    parser.add_argument('--output-dir', type=Path)
    options = parser.parse_args()
    result = import_seed(options.config, receipt=options.donor_receipt,
                         receipt_sha256=options.donor_receipt_sha256, os_image=options.os_image,
                         base_image=options.base_image, ready_marker=options.ready_marker,
                         output_dir=options.output_dir)
    print(result)


if __name__ == '__main__':
    main()
