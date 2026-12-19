"""Common inputs, cohort checks and private output handling for the R07 analyses."""

import argparse
from copy import deepcopy
from pathlib import Path
import re

from input.configuration.image_requirements import local_oci_archive_path
from input.configuration.resolve_experiment import resolve_documents
from input.configuration.resolved_lock import prepare_lock
from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.analysis import require, sha


def resolve_settings(inputs, document, study):
    """Rebuild the exact saved lock from a trusted experiment and the recorded settings."""
    settings = inputs.document('experiment.lock')['payload']['settings']
    module, = settings['software']['modules']
    profile = {k: module[k] for k in ('id', 'type', 'assign_to', 'config')}
    resolved = resolve_documents(document, {'provider': settings['provider']},
                                 {'software': {'modules': [profile]}}, inputs.experiment.sources)
    require(prepare_lock(resolved).serialized == inputs.read('experiment.lock'),
            f'R07 {study} experiment and resolved settings differ')
    return profile['config']


def _software(config):
    """Keep immutable inputs comparable when archive locations move."""
    common = deepcopy(config)
    runtime = common.pop('runtime')
    common.pop('runtime_filesystem')
    node = common['node_artifact']
    del node['archive'], node['manifest']
    kata = common.pop('kata_artifact', None)
    collector = common['image_pins'].pop('jaeger', None)
    for image in common['image_pins'].values():
        ref = image['source_ref']
        if local_oci_archive_path(ref):
            image['source_ref'] = 'oci-archive@'+ref.partition('@')[2]
    if runtime == 'runc':
        require(kata is None and collector is None, 'unexpected runc collector or archive')
        return sha(canonical_json(common)), None
    require(kata and collector, 'missing Kata archive or collector')
    return sha(canonical_json(common)), sha(canonical_json([kata['sha256'], collector]))


def provenance(inputs, report, config, builds):
    """Keep the original result, effective software and observed guest versions comparable."""
    shared, kata = _software(config)
    versions = builds[0]
    require(all(v == versions for v in builds)
            and all(isinstance(v, str) and v and v == v.strip() and v.isprintable()
                    for v in versions.values()), 'R07 guest versions differ')
    release = re.escape(inputs.experiment.provider.config['guest_release'])
    kube = re.escape(config['kube_version'])
    suffix = r'[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*'
    build = rf'{kube}(?:-{suffix})?(?:\+{suffix})?'
    require(versions['architecture'] == 'amd64' and versions['operatingSystem'] == 'linux'
            and re.fullmatch(rf'Ubuntu {release}(?:\.[0-9]+)? LTS', versions['osImage'])
            and versions['containerRuntimeVersion'] == 'containerd://1.7.27'
            and all(re.fullmatch(build, versions[field])
                    for field in ('kubeletVersion', 'kubeProxyVersion')),
            'R07 guest versions conflict with the declared platform')
    return {
        'run_id': report['run_id'], 'lock_sha256': report['lock_sha256'],
        'canonical_result_sha256': sha(canonical_json(inputs.result)+b'\n'),
        'experiment_sha256': inputs.experiment.sources[0].sha256,
        'common_software_sha256': shared, 'kata_inputs_sha256': kata,
        'guest_versions': versions,
        'native_commands': report['native_commands'],
    }


def match_software(rows):
    """Compare common settings across all runs and Kata-only pins across both hypervisors."""
    require(len({canonical_json(r['guest_versions']) for r in rows}) == 1,
            'R07 guest versions differ across runs')
    require(len({r['common_software_sha256'] for r in rows}) == 1
            and len({r['kata_inputs_sha256'] for r in rows
                     if r['runtime'] != 'runc'}) == 1, 'R07 software inputs differ')


def output_directory(paths, output_dir):
    """Keep the new output directory outside every input, including through symlinks."""
    output = Path(output_dir)
    target = output.parent.resolve(strict=True)/output.name
    require(all(not target.is_relative_to(path.resolve(strict=True)) for path in paths),
            'Choose an output directory outside every result')
    return target


def write_files(target, files):
    """Create the entire set in a new private directory or remove partial output on error."""
    target.mkdir(mode=0o700)
    created = []
    try:
        for name, raw in files.items():
            path = target/name
            with path.open('xb') as stream:
                created.append(path)
                stream.write(raw)
    except OSError:
        for path in created:
            path.unlink()
        target.rmdir()
        raise


def run_cli(description, count, render):
    """Accept the exact number of moved result directories for this study."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('directories', nargs=count, type=Path, metavar='RESULT')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        render(args.directories, args.output_dir)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            ArithmeticError) as error:
        parser.error(str(error))
