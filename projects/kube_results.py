"""Shared offline analysis for local Kubernetes runs on QEMU."""

import argparse
from copy import deepcopy
from pathlib import Path
import re

from input.configuration.image_requirements import local_oci_archive_path
from input.configuration.resolve_experiment import resolve_documents
from input.configuration.resolved_lock import prepare_lock
from modules.benchmarks.analysis import require


def named_profiles(sources, use, label):
    """Match both named profiles beside the experiment or under one profile root."""
    experiment, environment, software = sources
    root = environment.path.parent.parent
    env, sw = use['environment']+'.yaml', use['software']+'.yaml'
    paths = environment.path, software.path
    require(paths == (experiment.path.with_name(env), experiment.path.with_name(sw))
            or (root.parts[-3:] == ('.continuum', 'configs', 'profiles')
                and paths == (root/'environment'/env, root/'software'/sw)),
            f'{label} profile paths differ')


def verified_modules(inputs, document, sources, label):
    """Rebuild the exact saved lock from reviewed intent and the recorded profile settings."""
    settings = inputs.document('experiment.lock')['payload']['settings']
    modules = [{k: module[k] for k in ('id', 'type', 'assign_to', 'config')}
               for module in settings['software']['modules']]
    resolved = resolve_documents(document, {'provider': settings['provider']},
                                 {'software': {'modules': modules}}, sources)
    require(prepare_lock(resolved).serialized == inputs.read('experiment.lock'),
            f'{label} experiment and resolved settings differ')
    return modules


def portable_software(config):
    """Omit owner-local archive locations, retaining the pinned content identities."""
    common = deepcopy(config)
    node = common['node_artifact']
    del node['archive'], node['manifest']
    for image in common['image_pins'].values():
        ref = image['source_ref']
        if local_oci_archive_path(ref):
            image['source_ref'] = 'oci-archive@'+ref.partition('@')[2]
    return common


def guest_versions(builds, release, kube, label):
    """Require one reported build compatible with the specified guest and Kubernetes versions."""
    versions = builds[0]
    require(all(v == versions for v in builds)
            and all(isinstance(v, str) and v and v == v.strip() and v.isprintable()
                    for v in versions.values()), f'{label} guest versions differ')
    release = re.escape(release)
    kube = re.escape(kube)
    suffix = r'[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*'
    build = rf'{kube}(?:-{suffix})?(?:\+{suffix})?'
    require(versions['architecture'] == 'amd64' and versions['operatingSystem'] == 'linux'
            and re.fullmatch(rf'Ubuntu {release}(?:\.[0-9]+)? LTS', versions['osImage'])
            and versions['containerRuntimeVersion'] == 'containerd://1.7.27'
            and all(re.fullmatch(build, versions[field])
                    for field in ('kubeletVersion', 'kubeProxyVersion')),
            f'{label} guest versions conflict with the declared platform')
    return versions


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
    """Read portable result directories and a new output path for the study."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('directories', nargs=count, type=Path, metavar='RESULT')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        render(args.directories, args.output_dir)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, RecursionError,
            ArithmeticError) as error:
        parser.error(str(error))
