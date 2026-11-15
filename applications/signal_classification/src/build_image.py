"""Prepare pinned signal inputs and observe OCI exports through the existing private builder."""
# The standalone workload entry point uses existing repository build primitives.
# pylint: disable=wrong-import-position,protected-access,unidiomatic-typecheck
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

sys.dont_write_bytecode = True
_SRC = Path(__file__).resolve().parent
_REPO = _SRC.parents[2]
sys.path.insert(0, str(_REPO))
from applications.signal_classification.src import protocol
from infrastructure.oci_image_archive import verify_oci_archive
from infrastructure.oci_image_build import (
    _admit_builder, _copy, _invoke, _private, _regular, _snapshot, _unique,
)
from input.configuration.runtime_receipt import (
    canonical_json, read_json_object, write_private_receipt,
)

_MAX_INPUT = 320 * 1024**2
_MAX_WHEELS = 48
_MAX_WHEEL_BYTES = 768 * 1024**2
_BASE_REF = ('docker.io/library/python@sha256:'
             '0f086103b026048cc50cb5da25ec435c023c5241a83fc44daea593377abc61c4')
_BASE_CONFIG = 'sha256:313cf8f190a1abab00472c1f0c950c10486c22114bcd8aef2a8198fb587a6d18'
_NAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*\Z')
_WHEEL = re.compile(r'[A-Za-z0-9_.+-]+\.whl\Z')
_HASH = re.compile(r'[0-9a-f]{64}\Z')


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _file_sha(path):
    hashed = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1024**2):
            hashed.update(chunk)
    return hashed.hexdigest()


def _fresh(path):
    path = Path(path)
    _require(path.is_absolute(), 'Absolute output required')
    _private(path.parent)
    path.mkdir(mode=0o700)
    return _private(path)


def _publish(path, value):
    if path.exists():
        raise FileExistsError(path)
    write_private_receipt(path, canonical_json(value) + b'\n', 'signal image receipt')
    return path


def _manifest(role='function'):
    _require(role in ('function', 'publisher'), 'Unknown signal image role')
    filename = 'image_inputs.json' if role == 'function' else 'publisher_inputs.json'
    raw = _regular(_SRC / filename, 1024**2)
    value = json.loads(raw, object_pairs_hook=_unique)
    _require(value['kind'] == 'ContinuumSignalImageInputs' and value['schema_version'] == 1
             and value.get('role', 'function') == role
             and value['platform'] == 'linux/amd64' and value['input_set'] == 'r06-tomato-v1'
             and value['base'] == {'reference': _BASE_REF, 'config_digest': _BASE_CONFIG,
                                    'python': '3.12.16'}, 'Unexpected signal recipe/base')
    sources = ({'Dockerfile', 'protocol.py', 'knative_function.py', 'requirements.txt'}
               if role == 'function' else
               {'Dockerfile.publisher', 'protocol.py', 'knative_publisher.py'})
    _require(set(value['sources']) == sources, 'Unexpected source selection')
    _require(value['training_recipe']['sha256'] == protocol.RECIPE_SHA256,
             'Training recipe differs')
    _require(value['distribution']['publication_authorized'] is False,
             'Private image preparation grants no publication authority')
    notices = value['notices']
    _require(type(notices) is list and len(notices) == 2 and {
        (item['source'], item['context']) for item in notices
    } == {('projects/edgeless-signal/NOTICE.md', 'src/notices/R06-NOTICE.md'),
          ('LICENSE', 'src/notices/Continuum-MIT.txt')}, 'Required notice selection differs')
    return value, raw


def _checked(path, record, limit=_MAX_INPUT):
    _require(type(record['bytes']) is int and 0 < record['bytes'] <= limit
             and type(record['sha256']) is str and _HASH.fullmatch(record['sha256']),
             'Invalid file pin')
    raw = _regular(Path(path), limit)
    _require(len(raw) == record['bytes'] and _sha(raw) == record['sha256'],
             f'Changed pinned input: {path}')
    return raw


def _repo_file(relative):
    path = PurePosixPath(relative)
    _require(not path.is_absolute() and '..' not in path.parts and str(path) == relative,
             'Invalid repository source path')
    return _REPO / relative


def _source_git():
    relevant = [str(_SRC), str(_REPO / 'projects/edgeless-signal'), str(_REPO / 'LICENSE'),
                str(_REPO / 'infrastructure/oci_image_build.py'),
                str(_REPO / 'infrastructure/oci_image_archive.py')]

    def git(*args):
        return subprocess.check_output(['git', '-C', str(_REPO), *args],
                                       env={'PATH': '/usr/bin:/bin'}, timeout=10)

    return {'revision': git('rev-parse', 'HEAD').decode().strip(),
            'epoch': int(git('show', '-s', '--format=%ct', 'HEAD')),
            'full_status': git('status', '--porcelain=v1', '--untracked-files=all').decode(),
            'relevant_status': git('status', '--porcelain=v1', '--untracked-files=all',
                                   '--', *relevant).decode(),
            'relevant_diff_sha256': _sha(git('diff', '--binary', 'HEAD', '--', *relevant))}


def _wheels(lock_path, wheelhouse, manifest, requirements):
    raw = _checked(lock_path, manifest['cpu_lock'], 1024**2)
    lock = json.loads(raw, object_pairs_hook=_unique)
    _require(lock['kind'] == 'R06CPUWheelLock' and lock['complete'] is True
             and lock['python'] == '3.12.16' and lock['platform'] == 'linux/amd64',
             'Complete pinned CPU lock required')
    rows = lock['wheels']
    _require(type(rows) is list and len(rows) == manifest['cpu_lock']['wheels']
             and 1 <= len(rows) <= _MAX_WHEELS, 'Wheel count differs')
    names, filenames, hashes = set(), set(), set()
    for row in rows:
        _require(type(row['distribution']) is str and _NAME.fullmatch(row['distribution'])
                 and row['distribution'] not in names and type(row['version']) is str
                 and re.fullmatch(r'[A-Za-z0-9_.+!-]+', row['version'])
                 and type(row['filename']) is str and _WHEEL.fullmatch(row['filename'])
                 and row['filename'] not in filenames and type(row['sha256']) is str
                 and _HASH.fullmatch(row['sha256']) and row['sha256'] not in hashes
                 and type(row['bytes']) is int and 0 < row['bytes'] <= _MAX_INPUT,
                 'Invalid or duplicate wheel identity')
        names.add(row['distribution'])
        filenames.add(row['filename'])
        hashes.add(row['sha256'])
    _require(sum(row['bytes'] for row in rows) == manifest['cpu_lock']['wheel_bytes']
             and sum(row['bytes'] for row in rows) <= _MAX_WHEEL_BYTES
             and all(type(row['requires']) is list and all(
                 type(name) is str and name in names for name in row['requires']) for row in rows),
             'Incomplete or oversized CPU lock')
    rendered = ''.join(row['distribution'] + '==' + row['version'] + ' --hash=sha256:'
                       + row['sha256'] + '\n' for row in rows).encode()
    _require(rendered == requirements, 'Requirements and complete CPU lock differ')
    wheelhouse = _private(Path(wheelhouse))
    selected = {row['filename']: _checked(wheelhouse / row['filename'], row) for row in rows}
    return selected, raw


def _dockerfile(raw, reference_sha):
    text = raw.decode()
    lines = text.splitlines()
    joined = re.sub(r'\\\r?\n', '', text)
    _require(lines and lines[0] == 'FROM ' + _BASE_REF
             and len(re.findall(r'^\s*FROM(?:\s|$)', joined, re.I | re.M)) == 1
             and not re.search(r'^\s*#\s*(syntax|escape)\s*=', text, re.I | re.M)
             and reference_sha in text, 'Unexpected pinned signal Dockerfile')


def _prepared_inputs(directory, inputs, source, manifest, manifest_raw, *, role):
    """Normalize either small, explicit signal context through the same receipt format."""
    context = directory / 'context'
    context.mkdir(mode=0o700)
    files = {name: _copy(data, context / name, source['epoch'])
             for name, data in sorted(inputs.items())}
    for folder in sorted((p for p in context.rglob('*') if p.is_dir()), reverse=True):
        folder.chmod(0o755)
        os.utime(folder, (source['epoch'], source['epoch']))
    return _publish(directory / 'expected.json', {
        'kind': 'R06SignalBuildInputs', 'schema_version': 1, 'platform': 'linux/amd64',
        'role': role, 'producer_git': source, 'consumer_git': None,
        'base': manifest['base'], 'input_set': manifest['input_set'],
        'asset_manifest_sha256': _sha(manifest_raw),
        'driver_sha256': _sha(_regular(Path(__file__).resolve())),
        'files': files, 'distribution': manifest['distribution']})


def prepare(model, references, lock, wheelhouse, output):
    """Prepare only already acquired, exact inputs; no network or native ML executes."""
    directory = _fresh(output)
    try:
        manifest, manifest_raw = _manifest()
        source = _source_git()
        inputs = {'Dockerfile': _checked(_SRC / 'Dockerfile', manifest['sources']['Dockerfile'])}
        _dockerfile(inputs['Dockerfile'], manifest['references']['sha256'])
        for name in ('protocol.py', 'knative_function.py', 'requirements.txt'):
            inputs['src/' + name] = _checked(_SRC / name, manifest['sources'][name])
        inputs['src/model.keras'] = _checked(model, manifest['model'], 64 * 1024**2)
        inputs['src/completion.json'] = _checked(references, manifest['references'], 1024**2)
        fixture = protocol.load_fixture(references, manifest['references']['sha256'])
        _require(fixture.model_sha256 == manifest['model']['sha256'], 'Model/reference mismatch')
        inputs['src/training_recipe.json'] = _checked(
            _repo_file(manifest['training_recipe']['source']), manifest['training_recipe'], 65536)
        _require(manifest['notices'] and len(manifest['notices']) <= 8, 'Missing notices')
        for notice in manifest['notices']:
            name = PurePosixPath(notice['context'])
            _require(str(name).startswith('src/notices/') and not name.is_absolute()
                     and '..' not in name.parts and str(name) == notice['context']
                     and notice['context'] not in inputs, 'Invalid notice destination')
            inputs[notice['context']] = _checked(_repo_file(notice['source']), notice, 65536)
        wheels, lock_raw = _wheels(lock, wheelhouse, manifest, inputs['src/requirements.txt'])
        inputs.update({'wheels/' + name: data for name, data in wheels.items()})
        inputs['src/cpu-lock.json'] = lock_raw
        inputs['src/image_inputs.json'] = manifest_raw
        return _prepared_inputs(directory, inputs, source, manifest, manifest_raw, role='function')
    except BaseException as error:
        try:
            path = _publish(directory / 'failure.json', {
                'stage': 'prepare', 'failure_type': type(error).__name__, 'detail': str(error)})
            error.add_note(f'Preparation receipt: {path}')
        except BaseException as secondary:
            error.add_note(f'Preparation receipt failed: {secondary}')
        raise


def prepare_publisher(references, tensors, output):
    """Prepare only the frozen 32-tensor client and notices; no native ML or downloads."""
    directory = _fresh(output)
    try:
        manifest, manifest_raw = _manifest('publisher')
        source = _source_git()
        inputs = {'Dockerfile': _checked(_SRC / 'Dockerfile.publisher',
                                         manifest['sources']['Dockerfile.publisher'])}
        _dockerfile(inputs['Dockerfile'], manifest['references']['sha256'])
        for name in ('protocol.py', 'knative_publisher.py'):
            inputs['src/' + name] = _checked(_SRC / name, manifest['sources'][name])
        inputs['src/completion.json'] = _checked(references, manifest['references'], 1024**2)
        raw = _checked(tensors, manifest['tensors'], 32 * protocol.TENSOR_BYTES)
        fixture = protocol.load_fixture(references, manifest['references']['sha256'])
        _require(len(raw) == len(fixture.samples) * protocol.TENSOR_BYTES,
                 'Complete ordered tensor fixture required')
        for index, sample in enumerate(fixture.samples):
            start = index * protocol.TENSOR_BYTES
            _require(_sha(raw[start:start + protocol.TENSOR_BYTES]) == sample.tensor_sha256,
                     'Fixture tensor hash or order differs')
        inputs['src/fixture.f32le'] = raw
        inputs['src/publisher_inputs.json'] = manifest_raw
        for notice in manifest['notices']:
            inputs[notice['context']] = _checked(_repo_file(notice['source']), notice, 65536)
        return _prepared_inputs(directory, inputs, source, manifest, manifest_raw, role='publisher')
    except BaseException as error:
        try:
            path = _publish(directory / 'failure.json', {'stage': 'prepare-publisher',
                'failure_type': type(error).__name__, 'detail': str(error)})
            error.add_note(f'Preparation receipt: {path}')
        except BaseException as secondary:
            error.add_note(f'Preparation receipt failed: {secondary}')
        raise


class BuildFailure(RuntimeError):
    """An observed failed build retains its receipt locator."""
    def __init__(self, detail, receipt):
        super().__init__(detail)
        self.receipt = receipt


def build(prepared, expected_sha, admission, admission_sha, output, timeout=1800):
    # pylint: disable=too-many-positional-arguments
    """Use the existing private builder binding, bounded invocation and OCI verification."""
    directory = _fresh(output)
    observation = {'kind': 'R06SignalBuildObservation', 'schema_version': 1,
        'role': 'function', 'expected_sha256': expected_sha,
        'builder_admission_sha256': admission_sha,
        'status': 'failed', 'image': None,
        'qualification': {'container_cpu_http': False, 'two_clean_builds': False,
                          'distribution': False}}
    primary = None
    try:
        _require(type(timeout) is int and 1 <= timeout <= 3600, 'Invalid build timeout')
        prepared = _private(Path(prepared))
        raw = _regular(prepared / 'expected.json', 2 * 1024**2)
        _require(_sha(raw) == expected_sha, 'Expected receipt SHA differs')
        expected = json.loads(raw, object_pairs_hook=_unique)
        role = expected['role']
        manifest, manifest_raw = _manifest(role)
        observation['role'] = role
        _require(expected['kind'] == 'R06SignalBuildInputs' and expected['schema_version'] == 1
                 and expected['platform'] == 'linux/amd64'
                 and expected['base'] == manifest['base']
                 and expected['asset_manifest_sha256'] == _sha(manifest_raw),
                 'Prepared signal identity differs')
        context = _snapshot(prepared, expected, directory, max_file_bytes=_MAX_INPUT)
        manifest_name = 'image_inputs.json' if role == 'function' else 'publisher_inputs.json'
        _require(_sha(_regular(context / 'src' / manifest_name, 1024**2)) == _sha(manifest_raw),
                 'Prepared manifest differs')
        _dockerfile(_regular(context / 'Dockerfile'), manifest['references']['sha256'])
        write_private_receipt(directory / 'expected.json', raw, 'signal build inputs')
        binding = _admit_builder(admission, admission_sha, directory)
        argv = [binding['client'], '--addr', binding['address'], 'build',
            '--frontend', 'dockerfile.v0', '--local', 'context=' + str(context),
            '--local', 'dockerfile=' + str(context), '--opt', 'platform=linux/amd64',
            '--opt', 'attest:provenance=mode=max', '--opt',
            'build-arg:SOURCE_DATE_EPOCH=' + str(expected['producer_git']['epoch']),
            '--output', 'type=oci,compression=gzip,rewrite-timestamp=true,dest='
            + str(directory / 'image.oci.tar'), '--metadata-file',
            str(directory / 'buildkit-metadata.json'), '--progress', 'plain']
        observation['argv'] = argv
        _invoke(argv, directory, timeout)
        _regular(directory / 'buildkit-metadata.json', 4 * 1024**2)
        read_json_object(directory / 'buildkit-metadata.json', 'BuildKit metadata')
        observation['image'] = verify_oci_archive(directory / 'image.oci.tar')
        observation.update(status='observed', input_set=manifest['input_set'],
                           asset_manifest_sha256=_sha(manifest_raw))
    except BaseException as error:
        primary = error
        observation['detail'] = str(error) or type(error).__name__
        if not isinstance(error, Exception):
            observation['detail'] += '; build cancelled; builder effects remain uncertain'
    path = directory / 'observed.json'
    try:
        observation['artifacts'] = {file.name: {'sha256': _file_sha(file),
            'size': file.stat().st_size} for file in directory.iterdir()
            if file.is_file() and file.name != 'buildctl'}
        _publish(path, observation)
    except BaseException as secondary:
        if primary is None:
            raise
        primary.add_note(f'Build receipt failed: {secondary}')
    if primary is not None:
        if not isinstance(primary, Exception):
            primary.add_note(f'Build receipt: {path}; builder effects uncertain')
            raise primary.with_traceback(primary.__traceback__)
        raise BuildFailure(observation['detail'], path) from primary
    return path


def main(argv=None):
    """Expose normal prepare/build commands; lifecycle and publication stay with the caller."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    inputs = commands.add_parser('prepare')
    for name in ('model', 'references', 'lock', 'wheelhouse', 'output'):
        inputs.add_argument('--' + name, required=True, type=Path)
    publisher = commands.add_parser('prepare-publisher')
    for name in ('references', 'tensors', 'output'):
        publisher.add_argument('--' + name, required=True, type=Path)
    execution = commands.add_parser('build')
    for name in ('prepared', 'builder-admission', 'output'):
        execution.add_argument('--' + name, required=True, type=Path)
    execution.add_argument('--expected-sha256', required=True)
    execution.add_argument('--builder-admission-sha256', required=True)
    execution.add_argument('--timeout-seconds', type=int, default=1800)
    args = parser.parse_args(argv)
    try:
        if args.command == 'prepare':
            path = prepare(args.model, args.references, args.lock, args.wheelhouse, args.output)
        elif args.command == 'prepare-publisher':
            path = prepare_publisher(args.references, args.tensors, args.output)
        else:
            path = build(args.prepared, args.expected_sha256, args.builder_admission,
                         args.builder_admission_sha256, args.output, args.timeout_seconds)
    except BuildFailure as error:
        print(error.receipt, file=sys.stderr)
        return 1
    print(path)
    print(_sha(path.read_bytes()))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
