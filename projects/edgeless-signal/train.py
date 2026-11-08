"""Source-bound R06 training and reference evidence. Native imports require exact admission."""
import argparse
import hashlib
import importlib
import importlib.metadata
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import stat
import struct
import sys

# Exact numeric types reject bool values in admitted metadata.
# pylint: disable=unidiomatic-typecheck


PROJECT = Path(__file__).resolve().parent
RECIPE_SHA = 'bd68b1d0ccb8b7541c1d7336bce54a1e4c98686acf1ea7eb938722e7ae68070f'
PREPARATION_SHA = 'c8010e2c203e03de86d70f17e90fc8c4dd8fb6cc70038e6a6fefcff8af898b74'
SOURCE_SHA = '276e96a9757254516c19c5f1cd4f5845d1204c891b74c221b30e0ab014deef17'
CORE_MODULES = ('tensorflow', 'keras', 'numpy', 'sklearn', 'scipy', 'h5py', 'ml_dtypes')
CAP = 1024**2


def require(condition, message):
    """Reject an unmet fixed contract before further work."""
    if not condition:
        raise ValueError(message)


def sha(raw):
    """Digest exact input or artifact bytes."""
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    """Encode deterministic JSON with a final newline and finite values."""
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return (raw + '\n').encode()


def decode(raw):
    """Read strict JSON while rejecting duplicate keys and nonfinite constants."""
    def unique(pairs):
        """Reject duplicate keys before constructing a mapping."""
        result = {}
        for key, value in pairs:
            require(key not in result, 'Duplicate JSON key')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique,
                      parse_constant=lambda value: require(False, 'Nonfinite JSON ' + value))


def stable(info):
    """Return the metadata compared across a held file read."""
    return tuple(getattr(info, key) for key in ('st_dev', 'st_ino', 'st_uid', 'st_gid',
        'st_mode', 'st_nlink', 'st_size', 'st_mtime_ns', 'st_ctime_ns'))


def finish(primary, actions):
    """Attempt independent finalizers and preserve the first exception object."""
    for action in actions:
        try:
            action()
        except BaseException as error:
            if primary is None:
                primary = error
            else:
                primary.add_note('R06 finalization ' + repr(error))
    if primary is not None:
        raise primary


def checked_file(path, cap, digest=None, private=False):
    """Read one canonical unchanged owned regular file within its byte cap."""
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path, 'Canonical file required')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    primary, raw = None, bytearray()
    try:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
                and before.st_nlink == 1 and 0 < before.st_size <= cap
                and (not private or not before.st_mode & 0o077), 'Unsafe input file')
        while chunk := os.read(fd, min(65536, cap + 1 - len(raw))):
            raw.extend(chunk)
            require(len(raw) <= cap, 'Input byte cap')
        require(stable(before) == stable(os.fstat(fd)) == stable(path.lstat()), 'Input changed')
        require(digest is None or sha(raw) == digest, 'Input SHA differs')
    except BaseException as error:
        primary = error
    finish(primary, [lambda: os.close(fd)])
    return bytes(raw)


def directory(path):
    """Admit a canonical private directory and return its stable identity."""
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path,
            'Canonical directory required')
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o700, 'Private owned directory required')
    return stable(info)[:6]


def publish(root, name, value):
    """Publish exclusive metadata after exact readback and file sync."""
    before = directory(root)
    require(re.fullmatch('[a-zA-Z0-9_.-]+', name), 'Fixed metadata name required')
    temporary = Path(root) / ('.' + name + '.partial')
    fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    primary = None
    try:
        raw = canonical(value)
        require(len(raw) <= CAP, 'Metadata byte cap')
        offset = 0
        while offset < len(raw):
            count = os.write(fd, raw[offset:])
            require(count > 0, 'Short metadata write')
            offset += count
        os.fsync(fd)
        require(os.pread(fd, len(raw) + 1, 0) == raw and directory(root) == before,
                'Metadata readback or directory changed')
        os.link(temporary, Path(root) / name, follow_symlinks=False)
        os.unlink(temporary)
    except BaseException as error:
        primary = error
    def sync():
        """Check the named output and sync its directory entry."""
        require(directory(root) == before, 'Output directory changed')
        held = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        error = None
        try:
            os.fsync(held)
        except BaseException as caught:
            error = caught
        finish(error, [lambda: os.close(held)])
    finish(primary, [lambda: os.close(fd), sync])


def recipe():
    """Load the exact reviewed training and reference recipe."""
    return decode(checked_file(PROJECT / 'training_recipe.json', CAP, RECIPE_SHA))


def cached_inputs(cache, code):
    """Verify the frozen Stage A cache and expose each distinct split."""
    directory(cache)
    source = checked_file(code, 2389, SOURCE_SHA)
    preparation = decode(checked_file(Path(cache) / 'preparation.json', CAP, PREPARATION_SHA, True))
    require(set(os.listdir(cache)) == set(preparation['files']) | {'preparation.json'},
            'Incomplete or extra Stage A cache files')
    contents = {name: checked_file(Path(cache) / name, 16 * CAP, row['sha256'], True)
                for name, row in preparation['files'].items()}
    require(all(len(contents[name]) == row['bytes'] for name, row in preparation['files'].items()),
            'Stage A file length differs')
    matrices = decode(contents['matrices.json'])['splits']
    split = decode(contents['split_manifest.json'])['samples']
    groups = {name: [row for row in split if row['disposition'] == name]
              for name in ('training', 'validation', 'fixture')}
    fixture = decode(contents['fixture_manifest.json'])['samples']
    groups['fixture'] = fixture
    plants = {name: {row['plant_id'] for row in rows} for name, rows in groups.items()}
    require(not (plants['training'] & plants['validation'] or plants['training'] & plants['fixture']
                 or plants['validation'] & plants['fixture']), 'Plant leakage')
    result = {'source': source, 'rows': groups, 'binding': {
        name: sha(contents[name]) for name in (
            'fixture_recipe.json', 'fixture_manifest.json', 'split_manifest.json',
            'matrices.json')}}
    for name, count in (('training', 1265), ('validation', 539), ('fixture', 32)):
        tensor, labels = contents[name + '.f32le'], contents[name + '.u8']
        require(len(groups[name]) == count and len(tensor) == count * 4004 and len(labels) == count
                and matrices[name]['row_ids'] == [r['sample_id'] for r in groups[name]]
                and list(labels) == [r['label'] for r in groups[name]],
                'Frozen matrix identity differs')
        result[name] = {'tensor': tensor, 'labels': labels, 'shape': [count, 1001, 1]}
    require(list(result['training']['labels']).count(0) == 875, 'Training balance differs')
    return result


def environment(path):
    """Admit the separately qualified complete CPU lock and environment receipt."""
    raw = checked_file(path, CAP, private=True)
    proof = decode(raw)
    require(proof['kind'] == 'R06CPUEnvironment' and proof['schema_version'] == 1
            and proof['qualified'] is True and proof['abi_imports_verified'] is True
            and proof['cpu_only'] is True and re.fullmatch('[0-9a-f]{64}', proof['review_sha256']),
            'Qualified complete CPU environment required')
    lock = decode(checked_file(proof['lock']['path'], CAP, proof['lock']['sha256'], True))
    require(lock['kind'] == 'R06CPUWheelLock' and lock['complete'] is True
            and lock['python'] == '3.12.16' and lock['platform'] == 'linux/amd64'
            and 7 <= len(lock['wheels']) <= 48, 'Complete wheel-only CPU lock required')
    versions = {}
    for wheel in lock['wheels']:
        name = wheel['distribution']
        require(name not in versions and re.fullmatch('[a-z0-9]+(?:-[a-z0-9]+)*', name)
                and isinstance(wheel['version'], str) and wheel['version']
                and re.fullmatch('[A-Za-z0-9_.+-]+\\.whl', wheel['filename'])
                and type(wheel['bytes']) is int and wheel['bytes'] > 0
                and re.fullmatch('[0-9a-f]{64}', wheel['sha256']), 'Invalid wheel identity')
        versions[name] = wheel['version']
    require(sum(w['bytes'] for w in lock['wheels']) <= 768 * CAP
            and {'keras', 'numpy', 'scikit-learn', 'scipy', 'h5py', 'ml-dtypes'} <= set(versions)
            and len({'tensorflow', 'tensorflow-cpu'} & set(versions)) == 1
            and all(set(w['requires']) <= set(versions) for w in lock['wheels'])
            and versions == proof['distributions'] and set(proof['modules']) == set(CORE_MODULES),
            'Environment and complete transitive lock differ')
    require(proof['interpreter']['version'] == [3, 12, 16], 'Qualified Python3.12.16 required')
    checked_file(proof['interpreter']['path'], 64 * CAP, proof['interpreter']['sha256'])
    prefix = Path(proof['interpreter']['prefix'])
    directory(prefix)
    for binding in proof['modules'].values():
        require(Path(binding['path']).is_relative_to(prefix), 'Foreign module origin')
        checked_file(binding['path'], 64 * CAP, binding['sha256'])
    return proof, sha(raw)


def prepare(cache, code, env, output):
    """Allocate an exclusive job only after all static inputs are admitted."""
    recipe()
    cached_inputs(cache, code)
    _, digest = environment(env)
    request = {'kind': 'R06TrainingRequest', 'cache': str(cache), 'code': str(code),
               'environment': str(env), 'environment_sha256': digest, 'recipe_sha256': RECIPE_SHA}
    output = Path(output)
    directory(output.parent)
    os.mkdir(output, 0o700)
    try:
        publish(output, 'request.json', request)
    except BaseException as primary:
        failure(output, primary)
        raise
    return request


def prediction_rows(rows, values):
    """Bind finite float32 scores and the fixed threshold to ordered sample IDs."""
    require(len(rows) == len(values), 'Prediction count differs')
    result, seen = [], set()
    for row, value in zip(rows, values):
        require(isinstance(row['sample_id'], str) and re.fullmatch(
            r'tomato:(0|[1-9][0-9]*):(0|[1-9][0-9]*)', row['sample_id'])
            and row['sample_id'] not in seen and type(row['label']) is int
            and row['label'] in (0, 1), 'Invalid or repeated sample identity')
        seen.add(row['sample_id'])
        require(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1,
                'Invalid prediction probability')
        packed = struct.pack('<f', value)
        probability = struct.unpack('<f', packed)[0]
        result.append({'sample_id': row['sample_id'], 'request_id': row['sample_id'],
            'dataset_label': row['label'], 'probability': probability,
            'probability_f32le': packed.hex(), 'predicted_label': int(probability >= 0.5),
            **{key: row[key] for key in ('wav_sha256', 'pcm_sha256', 'tensor_sha256')
               if key in row}})
    return result


def compare_predictions(reference, observed, exact=False):
    """Compare identity, class and scores using the frozen comparison rule."""
    require(len(reference) == len(observed), 'Reference count differs')
    for wanted, actual in zip(reference, observed):
        for row in (wanted, actual):
            require(type(row['predicted_label']) is int, 'Invalid class value')
            source = {'sample_id': row['sample_id'], 'label': row['dataset_label'],
                      **{k: row[k] for k in ('wav_sha256', 'pcm_sha256', 'tensor_sha256')
                         if k in row}}
            checked = prediction_rows([source],
                                      [row['probability']])[0]
            require(row == checked, 'Malformed prediction identity or float32 bytes')
        require(all(wanted[k] == actual[k] for k in (
            'sample_id', 'request_id', 'dataset_label', 'predicted_label')),
            'Prediction identity differs')
        require(all(wanted.get(k) == actual.get(k) for k in (
            'wav_sha256', 'pcm_sha256', 'tensor_sha256')), 'Prediction source identity differs')
        require((wanted['probability_f32le'] == actual['probability_f32le']) if exact else
                abs(wanted['probability'] - actual['probability']) <=
                1e-6 + 1e-5 * abs(wanted['probability']), 'Prediction tolerance differs')


def training_complete(description, expected_steps=1000):
    """Require the fixed architecture and one complete fifty-epoch history."""
    fixed = recipe()
    require(all(description[key] == fixed[key] for key in (
        'layers', 'input_shape', 'output_shape', 'dtype', 'optimizer', 'loss')),
        'Published model architecture differs')
    require(description['steps'] == expected_steps == 1000, 'Incomplete optimizer steps')
    for metric in ('loss', 'binary_accuracy'):
        values = description['history'][metric]
        require(len(values) == 50 and all(type(v) in (int, float) and math.isfinite(v)
                                         for v in values),
                'Incomplete or nonfinite training history')


def fit_once(inputs, backend, expected_steps=1000):
    """Expose only training inputs to one fit and reject partial completion."""
    model = backend.fit({'source': inputs['source'], 'training': inputs['training']})
    training_complete(backend.describe(model), expected_steps)
    return model


def process_identity():
    """Record this process start and boot identity for fresh-process checks."""
    stat_text = Path('/proc/self/stat').read_text(encoding='utf-8').rsplit(')', 1)[1].split()
    return {'pid': os.getpid(), 'start_ticks': int(stat_text[19]),
            'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text(encoding='utf-8').strip()}


class NativeBackend:
    """The qualified source executes only after request, environment and Root release admission."""
    def __init__(self, proof, job):
        """Admit the native process before importing qualified CPU dependencies."""
        require(sys.version_info[:3] == (3, 12, 16)
                and Path(sys.executable).resolve() == Path(proof['interpreter']['path']).resolve()
                and os.environ.get('PYTHONHASHSEED') == '20261107'
                and not sys.flags.ignore_environment and sys.flags.no_user_site,
                'Fresh seeded interpreter with user site disabled required')
        require(not any(name in sys.modules for name in CORE_MODULES),
                'Fresh native process required')
        for key in ('HOME', 'TMPDIR', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'KERAS_HOME'):
            target = Path(os.environ.get(key, ''))
            require(target.is_absolute() and target.is_relative_to(job),
                    'Private job runtime environment required')
            directory(target)
        settings = {'CUDA_VISIBLE_DEVICES': '-1', 'KERAS_BACKEND': 'tensorflow',
            'TF_DETERMINISTIC_OPS': '1', 'TF_ENABLE_ONEDNN_OPTS': '0', 'OMP_NUM_THREADS': '1',
            'OPENBLAS_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1',
            'TF_NUM_INTRAOP_THREADS': '1', 'TF_NUM_INTEROP_THREADS': '1'}
        os.environ.update(settings)
        for name, version in proof['distributions'].items():
            require(importlib.metadata.version(name) == version, 'Installed distribution differs')
        for name in CORE_MODULES:
            spec = importlib.util.find_spec(name)
            require(spec is not None and spec.origin is not None
                    and Path(spec.origin).resolve() == Path(proof['modules'][name]['path']),
                    'Unadmitted native import origin')
            checked_file(spec.origin, 64 * CAP, proof['modules'][name]['sha256'])
        modules = {name: importlib.import_module(name) for name in CORE_MODULES}
        for name, module in modules.items():
            require(Path(module.__file__).resolve() == Path(proof['modules'][name]['path']),
                    'Actual native module origin differs')
            checked_file(module.__file__, 64 * CAP, proof['modules'][name]['sha256'])
        self.np, self.tf = modules['numpy'], modules['tensorflow']
        self.tf.config.threading.set_intra_op_parallelism_threads(1)
        self.tf.config.threading.set_inter_op_parallelism_threads(1)
        require(not self.tf.config.list_physical_devices('GPU'), 'CPU-only environment required')
        self.tf.keras.backend.clear_session()
        self.tf.keras.backend.set_floatx('float32')
        self.tf.keras.utils.set_random_seed(20261107)
        self.tf.config.experimental.enable_op_determinism()

    def runtime_facts(self):
        """Record actual configured threads and affinity for later native review."""
        intra = self.tf.config.threading.get_intra_op_parallelism_threads()
        inter = self.tf.config.threading.get_inter_op_parallelism_threads()
        require(intra == inter == 1, 'Actual TensorFlow thread settings differ')
        return {'intra_threads': intra, 'inter_threads': inter,
                'affinity': sorted(os.sched_getaffinity(0)), 'hash_seed': 20261107,
                'user_site_disabled': bool(sys.flags.no_user_site), 'CPU_only': True}

    def tensor(self, data):
        """Decode an admitted matrix using the frozen float32 layout."""
        return self.np.frombuffer(data['tensor'], dtype='<f4').reshape(data['shape'])

    def fit(self, inputs):
        """Execute the exact published training function on the training split."""
        namespace = {'__name__': 'r06_published_companion'}
        code = compile(inputs['source'], '<sha256:' + SOURCE_SHA + '>', 'exec')
        exec(code, namespace)  # pylint: disable=exec-used
        data = inputs['training']
        return namespace['train_model'](self.tensor(data), self.np.frombuffer(data['labels'],
                                       dtype='uint8'), vb=1)

    def layers(self, model):
        """Describe the finite standard layer configuration for comparison."""
        result = []
        for layer in model.layers:
            config = layer.get_config()
            name = type(layer).__name__
            keys = {'Conv1D': ('filters', 'kernel_size', 'padding', 'activation',
                              'strides', 'dilation_rate', 'groups', 'use_bias', 'data_format'),
                    'MaxPooling1D': ('pool_size', 'strides', 'padding', 'data_format'),
                    'Dropout': ('rate',), 'Flatten': ('data_format',),
                    'Dense': ('units', 'activation', 'use_bias')}
            require(name in keys, 'Unsupported model layer')
            result.append({'class': name, **{
                key: list(config[key]) if isinstance(config[key], tuple) else config[key]
                for key in keys[name]}})
        return result

    def describe(self, model):
        """Record actual architecture, optimizer steps and fit history."""
        return {'layers': self.layers(model), 'input_shape': list(model.input_shape),
            'output_shape': list(model.output_shape), 'dtype': model.compute_dtype,
            'optimizer': type(model.optimizer).__name__, 'loss': model.loss,
            'steps': int(model.optimizer.iterations.numpy()), 'history': model.history.history}

    def weights(self, model):
        """Hash each ordered float32 weight tensor without publishing its bytes."""
        rows = []
        for weight in model.weights:
            value = weight.numpy()
            require(str(value.dtype) == 'float32', 'Unexpected weight dtype')
            rows.append({'shape': list(value.shape), 'dtype': 'float32',
                         'sha256': sha(value.astype('<f4', copy=False).tobytes(order='C'))})
        return rows

    def predict(self, model, data):
        """Infer admitted inputs or publish one fresh reference process receipt."""
        values = self.np.asarray(model.predict(self.tensor(data), verbose=0))
        require(list(values.shape) == [data['shape'][0], 1] and str(values.dtype) == 'float32',
                'Model prediction shape/dtype differs')
        return [float(row[0]) for row in values]

    def save(self, model, path):
        """Write the first private model artifact at an absent path."""
        require(not os.path.lexists(path), 'Model output already exists')
        model.save(path)
        Path(path).chmod(0o600)

    def reload(self, path):
        """Reload standard Keras objects with safe mode and compilation disabled."""
        return self.tf.keras.models.load_model(path, compile=False, safe_mode=True)


def admitted_job(job, release_path, release_sha):
    """Recheck all job inputs and the exact supervised native release."""
    directory(job)
    raw = checked_file(Path(job) / 'request.json', CAP, private=True)
    request = decode(raw)
    release = decode(checked_file(release_path, CAP, release_sha, True))
    require(release['operation'] == 'r06-one-fit-and-reference' and release['released'] is True
            and release['request_sha256'] == sha(raw)
            and release['train_source_sha256'] == sha(checked_file(Path(__file__).resolve(), CAP))
            and re.fullmatch('[0-9a-f]{64}', release['environment_review_sha256'])
            and re.fullmatch('[0-9a-f]{64}', release['allocation_review_sha256'])
            and release['supervised'] is True, 'Exact native Root release required')
    require(request['recipe_sha256'] == RECIPE_SHA, 'Training recipe changed')
    recipe()
    inputs = cached_inputs(Path(request['cache']), Path(request['code']))
    proof, digest = environment(Path(request['environment']))
    require(digest == request['environment_sha256'], 'Environment receipt changed')
    return request, inputs, proof


def failure(job, primary):
    """Preserve a failed job marker without masking its primary exception."""
    try:
        publish(job, 'failure.json', {'status': 'failed', 'type': type(primary).__name__})
    except BaseException as secondary:
        primary.add_note('Preserve R06 partial output at ' + str(job) + '. ' + repr(secondary))


def trained_record(job, request, inputs):
    """Validate a provisional model receipt against current frozen inputs."""
    record = decode(checked_file(Path(job) / 'training.json', CAP, private=True))
    require(record['kind'] == 'R06TrainedModel'
            and record['status'] == 'provisional-references-pending'
            and record['request_sha256'] == sha(canonical(request))
            and record['environment_sha256'] == request['environment_sha256']
            and record['recipe_sha256'] == RECIPE_SHA and record['source_sha256'] == SOURCE_SHA
            and record['input_metadata_sha256'] == inputs['binding'],
            'Training record provenance differs')
    training_complete(record['training'])
    for name in ('fixture', 'validation'):
        expected = prediction_rows(inputs['rows'][name], [r['probability'] for r in record[name]])
        compare_predictions(expected, record[name], exact=True)
    return record


def train(job, release, release_sha, backend=None):
    """Perform one fit, private export and safe reload with provisional evidence."""
    request, inputs, proof = admitted_job(job, release, release_sha)
    publish(job, 'attempt.json', {'kind': 'R06OneFitAttempt',
                                 'request_sha256': sha(canonical(request))})
    try:
        native = NativeBackend(proof, job) if backend is None else backend
        model = fit_once(inputs, native)
        description, weights = native.describe(model), native.weights(model)
        validation = prediction_rows(inputs['rows']['validation'],
                                     native.predict(model, inputs['validation']))
        reference = prediction_rows(inputs['rows']['fixture'],
                                    native.predict(model, inputs['fixture']))
        path = Path(job) / 'model.keras'
        native.save(model, path)
        model_raw = checked_file(path, 64 * CAP, private=True)
        reloaded = native.reload(path)
        require(native.layers(reloaded) == recipe()['layers']
                and native.weights(reloaded) == weights,
                'Reloaded standard model/weights differ')
        compare_predictions(reference, prediction_rows(inputs['rows']['fixture'],
                            native.predict(reloaded, inputs['fixture'])), exact=True)
        record = {'kind': 'R06TrainedModel', 'status': 'provisional-references-pending',
            'request_sha256': sha(canonical(request)),
            'environment_sha256': request['environment_sha256'],
            'dependency_lock_sha256': proof['lock']['sha256'],
            'input_metadata_sha256': inputs['binding'],
            'recipe_sha256': RECIPE_SHA, 'source_sha256': SOURCE_SHA, 'process': process_identity(),
            'model_sha256': sha(model_raw), 'weights': weights, 'training': description,
            'balanced_class_weights': [1265 / 1750, 1265 / 780],
            'runtime': native.runtime_facts(),
            'validation': validation, 'fixture': reference, 'native_outcome_reviewed': False}
        publish(job, 'training.json', record)
        return record
    except BaseException as primary:
        failure(job, primary)
        raise


def predict(job, release, release_sha, slot):
    """Infer admitted inputs or publish one fresh reference process receipt."""
    require(slot in (1, 2), 'Exactly two fresh reference process slots')
    request, inputs, proof = admitted_job(job, release, release_sha)
    require(not (Path(job) / 'failure.json').exists(), 'Failed training job')
    record = trained_record(job, request, inputs)
    require(record['dependency_lock_sha256'] == proof['lock']['sha256'],
            'Model dependency lock differs')
    publish(job, 'reference-attempt-' + str(slot) + '.json', {'slot': slot})
    path = Path(job) / 'model.keras'
    checked_file(path, 64 * CAP, record['model_sha256'], True)
    try:
        native = NativeBackend(proof, job)
        model = native.reload(path)
        require(native.layers(model) == recipe()['layers']
                and native.weights(model) == record['weights'],
                'Unsafe or changed reloaded model')
        observed = prediction_rows(inputs['rows']['fixture'],
                                   native.predict(model, inputs['fixture']))
        compare_predictions(record['fixture'], observed, exact=True)
        checked_file(path, 64 * CAP, record['model_sha256'], True)
        value = {'kind': 'R06FreshReference', 'model_sha256': record['model_sha256'],
                 'request_sha256': sha(canonical(request)),
                 'environment_sha256': request['environment_sha256'],
                 'process': process_identity(), 'predictions': observed}
        publish(job, 'reference-' + str(slot) + '.json', value)
        return value
    except BaseException as primary:
        failure(job, primary)
        raise


def finalize(job):
    """Complete reference metadata after two matching fresh-process receipts."""
    directory(job)
    require(not (Path(job) / 'failure.json').exists(), 'Failed job cannot complete')
    recipe()
    request = decode(checked_file(Path(job) / 'request.json', CAP, private=True))
    require(request['recipe_sha256'] == RECIPE_SHA, 'Recipe provenance differs')
    inputs = cached_inputs(Path(request['cache']), Path(request['code']))
    proof, digest = environment(Path(request['environment']))
    require(digest == request['environment_sha256'], 'Reference environment changed')
    trained = trained_record(job, request, inputs)
    require(trained['dependency_lock_sha256'] == proof['lock']['sha256'], 'Reference lock differs')
    refs = [decode(checked_file(Path(job) / ('reference-' + str(n) + '.json'), CAP, private=True))
            for n in (1, 2)]
    require(len(trained['fixture']) == 32, 'Exactly32 fixture references required')
    identities = [trained['process']] + [r['process'] for r in refs]
    require(all(type(p['pid']) is int and p['pid'] > 0
                and type(p['start_ticks']) is int and p['start_ticks'] > 0 for p in identities)
            and len({(p['pid'], p['start_ticks']) for p in identities}) == 3
            and len({p['boot_id'] for p in identities}) == 1,
            'Three fresh processes on one host required')
    for ref in refs:
        require(all(ref[key] == trained[key] for key in (
            'model_sha256', 'request_sha256', 'environment_sha256')),
            'Reference provenance differs')
        compare_predictions(trained['fixture'], ref['predictions'], exact=True)
    checked_file(Path(job) / 'model.keras', 64 * CAP, trained['model_sha256'], True)
    result = {'kind': 'R06OfflineReferences',
        'status': 'complete-awaiting-independent-native-review',
        'model_sha256': trained['model_sha256'], 'request_sha256': trained['request_sha256'],
        'environment_sha256': trained['environment_sha256'], 'recipe_sha256': RECIPE_SHA,
        'dependency_lock_sha256': trained['dependency_lock_sha256'],
        'input_metadata_sha256': trained['input_metadata_sha256'],
        'source_sha256': SOURCE_SHA, 'fixture': trained['fixture'],
        'fixture_accuracy': sum(r['dataset_label'] == r['predicted_label']
                                for r in trained['fixture']) / 32,
        'validation_accuracy': sum(r['dataset_label'] == r['predicted_label']
                                   for r in trained['validation']) / 539,
        'function_tolerance': {'absolute': 1e-6, 'relative': 1e-5},
        'native_outcome_reviewed': False, 'function_image_or_route_qualified': False}
    try:
        publish(job, 'completion.json', result)
    except BaseException as primary:
        failure(job, primary)
        raise
    return result


def main(argv=None):
    """Dispatch the project entry point while preserving native cancellations."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    prepare_parser = sub.add_parser('prepare')
    for name in ('cache', 'code', 'environment', 'output'):
        prepare_parser.add_argument('--' + name, type=Path, required=True)
    for command in ('train', 'predict'):
        child = sub.add_parser(command)
        for name in ('job', 'release'):
            child.add_argument('--' + name, type=Path, required=True)
        child.add_argument('--release-sha256', required=True)
        if command == 'predict':
            child.add_argument('--slot', type=int, choices=(1, 2), required=True)
    sub.add_parser('finalize').add_argument('--job', type=Path, required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as result:
        return int(result.code)
    try:
        if args.command == 'prepare':
            prepare(args.cache, args.code, args.environment, args.output)
        elif args.command == 'train':
            train(args.job, args.release, args.release_sha256)
        elif args.command == 'predict':
            predict(args.job, args.release, args.release_sha256, args.slot)
        else:
            finalize(args.job)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print('R06 Stage B rejected. ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
