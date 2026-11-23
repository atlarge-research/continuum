"""Restore one explicitly owned guest thin pool; never reset existing storage."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import uuid

BASE = Path('/var/lib/continuum-kata-devmapper')
LOCK = Path('/run/lock/continuum-kata-devmapper.lock')
SYS_DEV_BLOCK = Path('/sys/dev/block')
DATA_BYTES, META_BYTES = 20*1024**3, 10*1024**3
COMMANDS = []


def require(condition, detail):
    """An ownership or device mismatch is fatal, never a request to initialize again."""
    if not condition:
        raise ValueError(detail)


def identity(owner, guest):
    """Only the concrete software owner and canonical libvirt UUID are accepted."""
    require(isinstance(owner, str) and re.fullmatch(r'software[.]module:[A-Za-z0-9_-]+', owner),
            'invalid software owner')
    require(isinstance(guest, str) and str(uuid.UUID(guest)) == guest, 'invalid guest UUID')
    suffix = hashlib.sha256(owner.encode()).hexdigest()[:16]
    return ('continuum-kata-'+uuid.UUID(guest).hex,
            'CONTINUUM-KATA-'+uuid.UUID(guest).hex+'-'+suffix)


def directory(path, *, create=False):
    """Require private, canonical, caller-owned directories, including existing ancestors."""
    require(path.is_absolute() and path.parent.resolve(strict=True) == path.parent,
            'noncanonical directory parent')
    if create and not os.path.lexists(path):
        path.mkdir(mode=0o700)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o700, 'unsafe owned directory')


def regular(path):
    """Reject aliases, symlinks, writable modes and changed file identities."""
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600, 'unsafe owned file')
    return {'name': path.name, 'bytes': info.st_size, 'device': info.st_dev, 'inode': info.st_ino}


def fsync_directory(path):
    """Persist ownership publication before any device is attached to its files."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def unique_pairs(pairs):
    """Duplicate receipt keys cannot conceal a different owner or backing identity."""
    document = {}
    for key, value in pairs:
        require(key not in document, 'duplicate receipt field')
        document[key] = value
    return document


def receipt(owner, guest, *, create):
    """Create sparse files only once, then require the exact sealed root receipt."""
    pool, _pool_uuid = identity(owner, guest)
    directory(BASE, create=create)
    require(all(path.name == guest for path in BASE.iterdir()), 'foreign guest pool directory')
    root = BASE/guest
    if create and not os.path.lexists(root):
        root.mkdir(mode=0o700)
        for name, size in (('data', DATA_BYTES), ('meta', META_BYTES)):
            descriptor = os.open(root/name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600)
            with os.fdopen(descriptor, 'wb') as stream:
                os.ftruncate(stream.fileno(), size)
                os.fsync(stream.fileno())
        document = {'schema_version': 1, 'owner': owner, 'guest_uuid': guest,
            'uid': os.geteuid(), 'pool_name': pool,
            'files': {name: regular(root/name) for name in ('data', 'meta')}}
        raw = (json.dumps(document, sort_keys=True, separators=(',', ':'))+'\n').encode()
        descriptor = os.open(root/'owner.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(root)
        fsync_directory(BASE)
    directory(root)
    path = root/'owner.json'
    require(regular(path)['bytes'] <= 8192, 'owner receipt cap')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as stream:
        raw = stream.read(8193)
    require(len(raw) <= 8192, 'owner receipt cap')
    document = json.loads(raw, object_pairs_hook=unique_pairs)
    expected = {'schema_version': 1, 'owner': owner, 'guest_uuid': guest,
        'uid': os.geteuid(), 'pool_name': pool,
        'files': {name: regular(root/name) for name in ('data', 'meta')}}
    # Canonical JSON equality preserves exact scalar types, including bool/int distinctions.
    require(json.dumps(document, sort_keys=True) == json.dumps(expected, sort_keys=True),
            'owner receipt or backing identity differs')
    require(expected['files']['data']['bytes'] == DATA_BYTES
            and expected['files']['meta']['bytes'] == META_BYTES, 'backing logical size differs')
    return root, document


@contextmanager
def serialized():
    """Serialize both restoration and inspection without an unbounded lock wait."""
    descriptor = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600, 'unsafe pool lock')
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def command(arguments):
    """Use only existing root-owned tools; retain bounded native streams and status."""
    require(arguments[0] in ('losetup', 'dmsetup', 'blockdev', 'modprobe'), 'unknown device tool')
    path = shutil.which(arguments[0])
    require(path is not None, 'missing guest tool: '+arguments[0])
    info = Path(path).resolve(strict=True).stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            'unsafe guest device tool')
    require(len(COMMANDS) < 48, 'device command count cap')
    result = subprocess.run([path, *arguments[1:]], capture_output=True, text=True,
                            encoding='utf-8', timeout=20, check=False)
    require(len(result.stdout)+len(result.stderr) <= 1024*1024, 'device output cap')
    COMMANDS.append({'argv': [path, *arguments[1:]], 'returncode': result.returncode,
                     'stdout': result.stdout, 'stderr': result.stderr})
    require(result.returncode == 0 and not result.stderr,
            'device command failed: '+arguments[0])
    return result.stdout


def loop_inventory():
    """Read full backing paths and offsets without detaching or renaming any loop."""
    result = json.loads(command(['losetup', '--list', '--json', '--output',
                                 'NAME,BACK-FILE,BACK-INO,BACK-MAJ:MIN,OFFSET,SIZELIMIT']))
    require(isinstance(result.get('loopdevices'), list)
            and len(result['loopdevices']) <= 256, 'loop inventory shape/cap')
    return result['loopdevices']


def loop_for(path, *, backing, create):
    """Re-admit current loop identities after reboot, without persisting loop numbers."""
    rows = [row for row in loop_inventory() if row.get('back-file') == str(path)]
    if not rows and create:
        allocated = command(['losetup', '--find', '--show', '--nooverlap', str(path)]).strip()
        rows = [row for row in loop_inventory() if row.get('back-file') == str(path)]
        require(len(rows) == 1 and rows[0]['name'] == allocated, 'new loop association differs')
    require(len(rows) == 1, 'missing or ambiguous owned loop')
    row, = rows
    require(isinstance(row.get('name'), str) and re.fullmatch('/dev/loop[0-9]+', row['name'])
            and str(row.get('offset')) == '0' and str(row.get('sizelimit')) == '0',
            'loop offset/limit/name differs')
    backing_device = f"{os.major(backing['device'])}:{os.minor(backing['device'])}"
    raw_backing_device = row.get('back-maj:min')
    # util-linux 2.37.2 publishes its %8u:%-3u column padding inside the JSON string.
    parsed = re.fullmatch(r' {0,7}([0-9]{1,10}):([0-9]{1,10}) {0,2}', raw_backing_device) \
        if isinstance(raw_backing_device, str) else None
    require(regular(path) == backing and str(row.get('back-ino')) == str(backing['inode'])
            and parsed is not None
            and tuple(map(int, parsed.groups())) == (
                os.major(backing['device']), os.minor(backing['device'])),
            'kernel loop backing inode/device differs from receipt')
    device = Path(row['name']).lstat()
    require(stat.S_ISBLK(device.st_mode), 'loop is not a native block device')
    size = command(['blockdev', '--getsize64', row['name']]).strip()
    require(size == str(path.stat().st_size), 'loop device size differs')
    return {'path': row['name'], 'device': f'{os.major(device.st_rdev)}:{os.minor(device.st_rdev)}',
            'backing': str(path), 'backing_inode': backing['inode'],
            'backing_device': backing_device, 'backing_device_raw': raw_backing_device,
            'bytes': int(size)}


def pool_holders(loops, pool, pool_uuid, *, selected):
    """Only the already validated live pool may hold either backing loop."""
    observed = {}
    require(len(COMMANDS) < 48, 'device observation count cap')
    COMMANDS.append({'kernel_loop_holders': observed})
    for name, loop in loops.items():
        paths = list((SYS_DEV_BLOCK/loop['device']/'holders').iterdir())
        record = {'device': loop['device'], 'holders': []}
        observed[name] = record
        require(len(paths) <= 16, 'loop holder count cap')
        for path in paths:
            row = {'kernel_name': path.name}
            record['holders'].append(row)
            require(re.fullmatch(r'dm-[0-9]+', path.name), 'foreign loop holder kind')
            for key, source in (('name', path/'dm'/'name'), ('uuid', path/'dm'/'uuid'),
                                ('device', path/'dev')):
                with source.open('r', encoding='ascii') as stream:
                    row[key] = stream.read(513)
                require(len(row[key]) <= 512, 'loop holder identity cap')
            require(selected and row['name'] == pool+'\n' and row['uuid'] == pool_uuid+'\n'
                    and re.fullmatch(r'[0-9]+:[0-9]+\n', row['device']),
                    'foreign loop holder identity')
        require(len(paths) == int(bool(selected)), 'owned loop holder membership differs')
    require(not selected or observed['data']['holders'] == observed['meta']['holders'],
            'owned loop holders differ')
    return observed


def pool_status(pool):
    """Retain native counters; sparse logical lengths are not physical headroom."""
    raw = command(['dmsetup', 'status', pool]).strip()
    fields = raw.split()
    require(len(fields) >= 10 and fields[:3] == ['0', str(DATA_BYTES//512), 'thin-pool']
            and 'rw' in fields and not {'Fail', 'Error', 'ro', 'needs_check',
                                        'out_of_data_space'}.intersection(fields),
            'thin pool is not healthy/read-write')
    counters = {}
    for name, text, block_size in (('metadata', fields[4], 4096), ('data', fields[5], 65536)):
        require(re.fullmatch(r'[0-9]{1,16}/[0-9]{1,16}', text), 'pool counter format')
        used, total = map(int, text.split('/'))
        require(0 <= used < total, 'thin pool capacity exhausted')
        counters[name] = {'used_blocks': used, 'total_blocks': total, 'block_bytes': block_size}
    return {'raw': raw, **counters}


def pool_inventory(pool, pool_uuid):
    """Read actual pool UUIDs before mutations and again after a successful create."""
    names = []
    output = command(['dmsetup', 'info', '-c', '--noheadings', '-o', 'name,uuid',
                      '--separator', '|'])
    # dmsetup's successful all-device query prints this exact line for an empty kernel list.
    if output == 'No devices found\n':
        return []
    for line in output.splitlines():
        fields = [item.strip() for item in line.split('|')]
        require(len(fields) == 2 and bool(fields[0]), 'device inventory shape')
        names.append(fields)
    require(not any(name != pool and uid == pool_uuid for name, uid in names),
            'owned pool UUID has an unexpected name')
    selected = [uid for name, uid in names if name == pool]
    require(not selected or selected == [pool_uuid], 'foreign thin pool')
    return selected


def observe(owner, guest, *, create=False):
    """Validate first; only create missing mappings for the exact owned sparse files."""
    pool, pool_uuid = identity(owner, guest)
    if create:
        # This is guest-only kernel setup; no physical-host module or service is touched.
        command(['modprobe', 'dm_thin_pool'])
    targets = command(['dmsetup', 'targets'])
    require(any(line.split()[0] == 'thin-pool' for line in targets.splitlines() if line.split()),
            'guest kernel thin-pool target unavailable')
    selected = pool_inventory(pool, pool_uuid)
    before = os.statvfs(BASE.parent)
    root, document = receipt(owner, guest, create=create and not selected)
    loops = {name: loop_for(root/name, backing=document['files'][name], create=create)
             for name in ('data', 'meta')}
    expected = ['0', str(DATA_BYTES//512), 'thin-pool', loops['meta']['device'],
                loops['data']['device'], '128', '32768']
    if selected:
        require(command(['dmsetup', 'table', pool]).split() in (expected, expected+['0']),
                'pool table/backing devices differ')
    # Reject live foreign consumers before any new thin-pool activation.
    pool_holders(loops, pool, pool_uuid, selected=selected)
    require(receipt(owner, guest, create=False)[1] == document, 'backing identity changed')
    require(all(loop_for(root/name, backing=document['files'][name], create=False) == row
                for name, row in loops.items()), 'loop identity changed')
    require(pool_inventory(pool, pool_uuid) == selected, 'pool identity changed')
    pool_holders(loops, pool, pool_uuid, selected=selected)
    if not selected and create:
        command(['dmsetup', 'create', pool, '--uuid', pool_uuid, '--table', ' '.join(expected)])
        selected = pool_inventory(pool, pool_uuid)
    require(selected == [pool_uuid], 'foreign or missing thin pool')
    table = command(['dmsetup', 'table', pool]).strip()
    require(table.split() in (expected, expected+['0']), 'pool table/backing devices differ')
    # Repeat the backing and loop admissions immediately before returning authority.
    require(receipt(owner, guest, create=False)[1] == document, 'backing identity changed')
    require(all(loop_for(root/name, backing=document['files'][name], create=False) == row
                for name, row in loops.items()),
            'loop identity changed')
    require(pool_inventory(pool, pool_uuid) == selected, 'pool identity changed')
    require(command(['dmsetup', 'table', pool]).strip() == table, 'pool table changed')
    holders = pool_holders(loops, pool, pool_uuid, selected=selected)
    status = pool_status(pool)
    space = os.statvfs(root)
    return {'owner': owner, 'guest_uuid': guest, 'pool_name': pool, 'pool_uuid': pool_uuid,
        'root_path': str(root), 'receipt': document, 'loops': loops, 'holders': holders,
        'table': table,
        'status': status, 'physical': {
            'filesystem_available_before_bytes': before.f_bavail*before.f_frsize,
            'filesystem_available_bytes': space.f_bavail*space.f_frsize,
            'backing_allocated_bytes': {name: (root/name).stat().st_blocks*512
                                        for name in ('data', 'meta')}},
        'source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}


def main():
    """The normal guest-root role and ordered boot unit use this same finite command."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('ensure', 'inspect'))
    parser.add_argument('--owner', required=True)
    parser.add_argument('--guest-uuid', required=True)
    args = parser.parse_args()
    try:
        require(os.geteuid() == 0, 'requires guest root')
        identity(args.owner, args.guest_uuid)
        require(Path('/sys/class/dmi/id/product_uuid').read_text(encoding='ascii').strip().lower()
                == args.guest_uuid, 'guest hardware UUID differs')
        with serialized():
            result = observe(args.owner, args.guest_uuid, create=args.action == 'ensure')
        result.update(status_result='verified', commands=COMMANDS)
        print(json.dumps(result, sort_keys=True))
    except Exception as error:
        print(json.dumps({'status_result': 'failed', 'error_type': type(error).__name__,
                          'detail': str(error)[:1024], 'commands': COMMANDS}, sort_keys=True))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
