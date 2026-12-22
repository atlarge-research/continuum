"""Rebuild the three pinned R12 Metrics Server instruments from local inputs."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
from typing import NamedTuple
import zlib

from infrastructure.oci_image_archive import verify_oci_archive
from modules.software.kube_kata import metrics


SOURCE = '096960107da4a1b2e2ec83b2ac3424248cfc0ad5'
SOURCE_TAR = '18e92674824cf302e68b036ad45f74405a7c83b5748d789ac20017bc11d90321'
GO_TAR = '904b924d435eaea086515bc63235b192ea441bd8c9b198c507e85009e6e4c7f0'


class Instrument(NamedTuple):
    """Pinned executable, full OCI archive and runnable image for one density."""

    history: str
    tag: str
    binary: str
    archive: str
    manifest: str
    config: str


# Each patch applies to the preceding tree.
VARIANTS = {
    10: Instrument(
        'storage', 'r12-private-selection-observer',
        '6ac7ca387c9975cf633bd80baa18310112a86eee2bf24d85bca001b70c9db66d',
        'cf91e0177bd0588154b2fa007865852b8671fd2d10e48874a322ae8ac69b6a7b',
        metrics.CAPTURE_LEAF, metrics.CAPTURE_CONFIG,
    ),
    100: Instrument(
        'hundred-Pod', 'r12-private-dense-selection-observer',
        '31bf39b35ca5e03eaa485c3d35186af419d34d3657d9126b8f1b105a889be5ac',
        '4fd2ea61146a907eeec8cfa9662268286a4417818e490cd3c4e420f2fd891503',
        metrics.R12_DENSE_CAPTURE_LEAF, metrics.R12_DENSE_CAPTURE_CONFIG,
    ),
    400: Instrument(
        'four-hundred-Pod', 'r12-private-dense400-selection-observer',
        '7a5fea9eadb19a59be0fadfa7cbb3622a089b9372994ed626dbca269561864c0',
        '48ed3c82d5ef5b197a3a651716b8b8805065df2c88f13f772d1b3667d3af21db',
        metrics.R12_DENSE_400_CAPTURE_LEAF, metrics.R12_DENSE_400_CAPTURE_CONFIG,
    ),
}


def require(condition, message):
    """Reject inputs and outputs that differ from the pinned build."""
    if not condition:
        raise ValueError(message)


def digest(raw):
    """Return the OCI digest for a blob."""
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


def unpack(path, pin, directory):
    """Verify the archive before extracting any tools or source."""
    with path.open('rb') as stream:
        require(hashlib.file_digest(stream, 'sha256').hexdigest() == pin, f'Wrong input {path}')
        stream.seek(0)
        with tarfile.open(fileobj=stream) as archive:
            archive.extractall(directory, filter='data')


def prepare(root, source, compiler, modules):
    """Use a fresh module cache and only a local Go module proxy."""
    work = root / 'source'
    unpack(source, SOURCE_TAR, work)
    unpack(compiler, GO_TAR, root)
    env = {
        'PATH': '/usr/bin:/bin', 'HOME': str(root), 'TMPDIR': str(root),
        'GOPATH': str(root / 'gopath'), 'GOCACHE': str(root / 'cache'),
        'GOTOOLCHAIN': 'local', 'GOENV': 'off', 'GOWORK': 'off', 'GOMAXPROCS': '4',
        'GOAMD64': 'v1', 'CGO_ENABLED': '0', 'GOPROXY': 'off', 'GOSUMDB': 'off',
    }
    go = root / 'go/bin/go'
    sums = (work / 'go.sum').read_bytes()
    subprocess.run([go, 'mod', 'download'], env=dict(env, GOPROXY=modules.resolve().as_uri()),
                   cwd=work, check=True)
    require(sums == (work / 'go.sum').read_bytes(), 'Dependencies changed go.sum')
    return work, go, env


def compile_program(work, go, env, pods):
    """Apply the next patch and verify the tested Linux executable."""
    patch = 'metrics-server.patch' if pods == 10 else f'metrics-server-{pods}.patch'
    delta = Path(__file__).with_name(patch).read_bytes()
    subprocess.run(['/usr/bin/patch', '--batch', '--forward', '--fuzz=0', '-p1'], input=delta,
                   cwd=work, env=env, check=True)
    subprocess.run([go, 'mod', 'verify'], env=env, cwd=work, check=True)
    subprocess.run([go, 'test', '-mod=readonly', '-count=1', '-p', '4',
                    './pkg/scraper/client/resource', './pkg/storage'],
                   cwd=work, env=env, check=True)
    subprocess.run([go, 'build', '-p', '4', '-trimpath', '-buildvcs=false',
                    './cmd/metrics-server'], cwd=work, env=env, check=True)
    program = (work / 'metrics-server').read_bytes()
    require(hashlib.sha256(program).hexdigest() == VARIANTS[pods].binary,
            f'{pods}-Pod executable differs')
    return program


def stock_image(path):
    """Read the stock Docker v2 manifest and its pinned blobs in an OCI layout."""
    with tarfile.open(path, 'r:') as archive:
        def read(name, limit):
            matches = [item for item in archive if item.name == name]
            require(len(matches) == 1, f'Missing or duplicate member {name}')
            member, = matches
            require(member.isfile() and member.size <= limit, f'Invalid member {name}')
            return archive.extractfile(member).read()

        def blob(row):
            pin = row['digest']
            data = read('blobs/' + pin.replace(':', '/', 1), 64 * 1024**2)
            require(digest(data) == pin and len(data) == row['size'], f'Invalid blob {pin}')
            return data

        root, = json.loads(read('index.json', 1024**2))['manifests']
        require(root['digest'] == metrics.SOURCE.split('@')[1], 'Unexpected base manifest')
        manifest = json.loads(blob(root))
        require(manifest['config']['digest'] == metrics.CONFIG, 'Unexpected base config')
        return blob(manifest['config']), [blob(layer) for layer in manifest['layers']]


def encode(document):
    """Use the same JSON bytes as the deployed instrument."""
    return json.dumps(document, sort_keys=True, separators=(',', ':')).encode() + b'\n'


def add_file(archive, name, data, mode=0o644):
    """Give every archive member a fixed mode, owner and timestamp."""
    member = tarfile.TarInfo(name)
    member.mode = mode
    member.size = len(data)
    archive.addfile(member, io.BytesIO(data))


def package(path, stock, program, pods):
    """Recreate the reviewed layer, history, labels and archive order."""
    instrument = VARIANTS[pods]
    stock_config, base_layers = stock
    config = json.loads(stock_config)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w', format=tarfile.USTAR_FORMAT) as layer:
        add_file(layer, 'metrics-server', program, 0o755)
    raw = buffer.getvalue()
    config['rootfs']['diff_ids'].append(digest(raw))
    label = f'Continuum private R12 {instrument.history} selection observer overlay'
    config['history'].append({'created_by': label})
    labels = config['config'].get('Labels') or {}
    labels.update({'io.continuum.diagnostic.source': SOURCE,
                   'io.continuum.diagnostic.binary': digest(program),
                   'io.continuum.diagnostic.base': metrics.SOURCE.split('@')[1]})
    if pods == 400:
        labels['io.continuum.diagnostic.variant'] = instrument.tag
    config['config']['Labels'] = labels
    blobs = {}

    def add(data, kind):
        key = digest(data)
        blobs['blobs/' + key.replace(':', '/', 1)] = data
        return {'digest': key, 'size': len(data), 'mediaType': 'application/vnd.oci.image.' + kind}

    # A gzip stream with zero timestamp and Unix OS byte, independent of Python's gzip header.
    layers = [*base_layers, zlib.compress(raw, level=6, wbits=31)]
    image = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
             'config': add(encode(config), 'config.v1+json'),
             'layers': [add(layer, 'layer.v1.tar+gzip') for layer in layers]}
    descriptor = add(encode(image), 'manifest.v1+json')
    descriptor['platform'] = {'architecture': 'amd64', 'os': 'linux'}
    descriptor['annotations'] = {'org.opencontainers.image.ref.name': instrument.tag}
    index = {'schemaVersion': 2, 'manifests': [descriptor]}
    with path.open('xb') as stream, tarfile.open(fileobj=stream, mode='w') as archive:
        add_file(archive, 'oci-layout', encode({'imageLayoutVersion': '1.0.0'}))
        add_file(archive, 'index.json', encode(index))
        for key, data in sorted(blobs.items()):
            add_file(archive, key, data)


def verify(path, instrument):
    """Check the complete tar and verify the image through ordinary archive admission."""
    with path.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    require(actual == instrument.archive, 'Archive bytes differ')
    verified = verify_oci_archive(path)
    require(verified['manifest_digest'] == instrument.manifest
            and verified['config_digest'] == instrument.config,
            'Instrument identity differs from the runtime pins')


def build(source, compiler, modules, base, output):
    """Expose outputs in a new private directory once all three archives verify."""
    stock = stock_image(base)
    output = output.absolute()
    output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        root = Path(temp)
        work, go, env = prepare(root, source, compiler, modules)
        for pods, instrument in VARIANTS.items():
            program = compile_program(work, go, env, pods)
            path = root / (instrument.tag + '.oci.tar')
            package(path, stock, program, pods)
            verify(path, instrument)
        for pods, instrument in VARIANTS.items():
            path = root / (instrument.tag + '.oci.tar')
            path.chmod(0o600)
            os.link(path, output / path.name)
            print(pods, instrument.archive, output / path.name)


def main():
    """Build the instruments from explicit local paths."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path, help='Pinned Metrics Server Git tar')
    parser.add_argument('--compiler', required=True, type=Path, help='Go 1.22.5 Linux amd64 tar.gz')
    parser.add_argument('--modules', required=True, type=Path, help='Local Go proxy directory')
    parser.add_argument('--base', required=True, type=Path, help='Stock Metrics Server layout tar')
    parser.add_argument('--output', required=True, type=Path, help='New private output directory')
    args = parser.parse_args()
    os.umask(0o077)
    build(args.source, args.compiler, args.modules, args.base, args.output)


if __name__ == '__main__':
    main()
