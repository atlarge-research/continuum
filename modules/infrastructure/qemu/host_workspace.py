"""Owner-local QEMU workspace checks and the shared account-lock policy.

This standard-library source also runs through the existing physical-host SSH
transport. It changes only an admitted fresh workspace or its account lock.
"""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys


def _request(request):
    keys = {'uid', 'machine_id', 'login', 'root', 'real_root', 'libvirt_uid'}
    if not isinstance(request, dict) or set(request) not in (keys, keys | {'cache'}):
        raise ValueError('Unexpected QEMU owner request fields')
    # The wire boundary admits one exact normal-user and libvirt service identity.
    # pylint: disable-next=too-many-boolean-expressions
    if (any(not isinstance(request[key], int) or isinstance(request[key], bool)
            or request[key] <= 0 for key in ('uid', 'libvirt_uid'))
        or request['uid'] == request['libvirt_uid']
        or not isinstance(request['machine_id'], str)
        or not re.fullmatch(r'[0-9a-f]{32}', request['machine_id'])
        or not isinstance(request['login'], str)
        or not re.fullmatch(r'[a-z_][a-z0-9_-]*', request['login'])):
        raise ValueError('Invalid QEMU physical owner identity')
    for key in ('root', 'real_root'):
        value = request[key]
        if (not isinstance(value, str) or '\0' in value or not Path(value).is_absolute()
            or str(Path(value)) != value or '..' in Path(value).parts):
            raise ValueError('QEMU owner root must have an absolute canonical spelling')


def identity(request):
    """Read identity on the actual owner, rather than interpreting it on the controller."""
    _request(request)
    account = pwd.getpwuid(os.geteuid())
    machine = Path('/etc/machine-id').read_text(encoding='ascii').strip()
    if (request['uid'] != os.geteuid() or request['login'] != account.pw_name
        or request['machine_id'] != machine
        or request['libvirt_uid'] != pwd.getpwnam('libvirt-qemu').pw_uid):
        raise ValueError('QEMU physical owner UID, login or machine identity differs')
    return {'uid': os.geteuid(), 'login': account.pw_name, 'machine_id': machine}


def observe(root):
    """Observe one configured owner through its authenticated foreground transport."""
    account = pwd.getpwuid(os.geteuid())
    request = {'uid': os.geteuid(), 'login': account.pw_name,
               'machine_id': Path('/etc/machine-id').read_text(encoding='ascii').strip(),
               'root': root, 'real_root': str(Path(root).resolve(strict=True)),
               'libvirt_uid': pwd.getpwnam('libvirt-qemu').pw_uid}
    inspect(request, fresh=False)
    return request


def traversable(path, info, libvirt_uid):
    """Allow ordinary traversal or a dedicated directory with only QEMU traversal."""
    if info.st_mode & stat.S_IXOTH:
        return True
    return (stat.S_IMODE(info.st_mode) == 0o710
            and libvirt_uid == pwd.getpwnam('libvirt-qemu').pw_uid
            and path.resolve(strict=True) != Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve()
            and _acl(path) == _workspace_acl(libvirt_uid))


def _check_alias(root, real):
    # Check every parent on both sides below. A chain can hide an unchecked directory.
    links = [path for path in (root, *root.parents) if path.is_symlink()]
    if len(links) != 1:
        raise ValueError('QEMU owner requires a direct disk alias')
    link = links[0]
    if (link.lstat().st_uid not in {0, os.geteuid()}
        or link.parent / os.readlink(link) / root.relative_to(link) != real):
        raise ValueError('Untrusted or indirect QEMU owner disk alias')


def inspect(request, *, fresh):
    """Verify a private root and its admitted disk alias on this physical host."""
    observed = identity(request)
    root = Path(request['root'])
    real = root.resolve(strict=True)
    if real != Path(request['real_root']):
        raise ValueError('QEMU owner resolved root differs from admission')
    if root != real:
        _check_alias(root, real)
    account = pwd.getpwuid(os.geteuid())
    info = root.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
        or info.st_mode & 0o022 or real == Path(account.pw_dir).resolve()
        or not os.access(root, os.W_OK)):
        raise ValueError('QEMU owner root ownership or permissions differ')
    # Check both the configured namespace and actual target. Existing mount aliases
    # are allowed, but neither path may pass through another user's writable parent.
    for parent in {root, *root.parents, real, *real.parents}:
        metadata = parent.stat()
        if (metadata.st_uid not in {0, os.geteuid()}
            or metadata.st_mode & 0o022 and not metadata.st_mode & stat.S_ISVTX
            or not traversable(parent, metadata, request['libvirt_uid'])):
            raise ValueError(f'Untrusted or untraversable QEMU owner parent: {parent}')
    if fresh:
        if 'cache' in request:
            inspect_cache(root, request['libvirt_uid'], request['cache'])
        elif any(root.iterdir()):
            raise ValueError('QEMU owner fresh root must be empty')
    return {**observed, 'root': str(root), 'real_root': str(real),
            'device': info.st_dev, 'inode': info.st_ino, 'mode': stat.S_IMODE(info.st_mode)}


def fresh_layout(root):
    """Read a dedicated root's cache layout without following any child symlinks."""
    entries = {entry.name for entry in root.iterdir()}
    if not entries:
        return None
    workspace = root / '.continuum'
    if entries != {workspace.name}:
        raise ValueError('QEMU fresh root must be empty or contain only an image cache')
    _cache_directory(workspace, 0o710)
    images, temporary = workspace / 'images', workspace / 'tmp'
    if {entry.name for entry in workspace.iterdir()} not in ({'images'}, {'images', 'tmp'}):
        raise ValueError('QEMU fresh workspace must contain only an image cache and empty tmp')
    _cache_directory(images, 0o710, 0o755)
    if os.path.lexists(temporary):
        _cache_directory(temporary, 0o700)
        if any(temporary.iterdir()):
            raise ValueError('QEMU cache workspace tmp directory must be empty')
    return images


def _cache_directory(path, *modes):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) not in modes):
        raise ValueError(f'QEMU cache directory has unexpected ownership or mode: {path}')


def _acl(path):
    env = os.environ.copy()
    env.pop('POSIXLY_CORRECT', None)
    result = subprocess.run(['getfacl', '-c', '-n', '-p', '--', str(path)],
                            check=True, capture_output=True, text=True, timeout=10, env=env)
    return tuple(line for line in result.stdout.splitlines() if line)


def _workspace_acl(libvirt_uid):
    return ('user::rwx', f'user:{libvirt_uid}:--x', 'group::---', 'mask::--x', 'other::---')


def _cache_files(images, cache):
    source_name, pinned, bases = cache
    source_files = {source_name, f'.{source_name}_resized'}
    if pinned:
        source_files.add(f'{source_name}.source.json')
    base_files = [{f'{base}.qcow2', f'{base}.meta.json'} for base in bases]
    entries = {entry.name for entry in images.iterdir()}
    expected = source_files.union(*base_files)
    if (not source_files <= entries <= expected
        or any(pair & entries and not pair <= entries for pair in base_files)):
        raise ValueError('QEMU workspace has unexpected or incomplete image cache files')
    return entries


def _inspect_qcow2(path, source):
    result = subprocess.run(['qemu-img', 'info', '--output=json', '-f', 'qcow2', str(path)],
                            check=True, capture_output=True, text=True, timeout=10)
    info = json.loads(result.stdout)
    data = info['format-specific']['data']
    backing = info.get('backing-filename')
    if (info.get('format') != 'qcow2' or 'data-file' in data
        or (path == source and backing is not None)
        or (path != source and (not isinstance(backing, str)
            or Path(backing) not in {Path(source.name), source, source.resolve()}
            or info.get('backing-filename-format') != 'qcow2'))):
        raise ValueError(f'QEMU cache disk has an unexpected backing or data file: {path}')


def inspect_cache(root, libvirt_uid, cache):
    """Verify only exact owner-local cache slots before they enter the normal cache path."""
    images = fresh_layout(root)
    if images is None:
        return
    temporary = images.parent / 'tmp'
    # Existing owner-local caches used 0755 inside the protected workspace.
    traversal = _workspace_acl(libvirt_uid)
    if (_acl(images.parent) != traversal
        or _acl(images) not in (traversal, ('user::rwx', 'group::r-x', 'other::r-x'))
        or (temporary.exists() and _acl(temporary) != ('user::rwx', 'group::---', 'other::---'))):
        raise ValueError('QEMU cache workspace has unexpected access ACLs')
    entries = _cache_files(images, cache)
    source = images / cache[0]
    disks = []
    for name in sorted(entries):
        path = images / name
        info = path.lstat()
        disk = path.suffix == '.qcow2'
        allowed_owners = {os.geteuid(), libvirt_uid} if disk else {os.geteuid()}
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid not in allowed_owners or info.st_mode & (0o002 if disk else 0o022)):
            raise ValueError(f'QEMU cache file has unexpected ownership or mode: {path}')
        if disk:
            disks.append(path)
    for path in disks:
        _inspect_qcow2(path, source)


def create_layout(root, libvirt_uid):
    """Prepare empty-run directories after the caller's guarded cache inspection."""
    workspace = root / '.continuum'
    if fresh_layout(root) is not None:
        (workspace / 'tmp').mkdir(mode=0o700, exist_ok=True)
        return
    workspace.mkdir(mode=0o700)
    subprocess.run(['setfacl', '-k', '--', str(workspace)], check=True, timeout=10)
    images = workspace / 'images'
    images.mkdir(mode=0o700)
    acl = ','.join(_workspace_acl(libvirt_uid))
    subprocess.run(['setfacl', '--set', acl, '--', str(workspace), str(images)],
                   check=True, timeout=10)
    (workspace / 'tmp').mkdir(mode=0o700)


def create(request):
    """Prepare directories on the owner while its account guard is held."""
    observed = inspect(request, fresh=True)
    create_layout(Path(request['root']), request['libvirt_uid'])
    return {**observed, 'created': True}


@contextmanager
def account_guard(home=None):
    """Exclude concurrent canonical runs for this effective UID across run roots."""
    if home is None:
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    path = home / '.continuum-qemu-account.lock'
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
            raise RuntimeError(f'Invalid QEMU account guard file {path}')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('This account already has an active QEMU run') from error
        yield
    finally:
        os.close(descriptor)


def guard(request):
    """Hold the normal lock only in this foreground SSH command's lifetime."""
    observed = identity(request)
    with account_guard():
        pid = os.getpid()
        start = Path(f'/proc/{pid}/stat').read_text(encoding='ascii').rsplit(')', 1)[1].split()[19]
        print(json.dumps({**observed, 'held': True, 'pid': pid, 'start_ticks': start}), flush=True)
        if sys.stdin.readline() != 'release\n':
            raise RuntimeError('QEMU account-lock SSH connection disconnected')
    print(json.dumps({'released': True}), flush=True)


if __name__ == '__main__':
    operation, payload = sys.argv[1], json.loads(sys.argv[2])
    if operation == 'observe':
        if not isinstance(payload, dict) or set(payload) != {'root'}:
            raise ValueError('Unexpected owner observation request')
        print(json.dumps(observe(payload['root']), sort_keys=True, separators=(',', ':')))
    elif operation == 'guard':
        guard(payload)
    elif operation in {'inspect', 'retained', 'create'}:
        result = create(payload) if operation == 'create' else inspect(
            payload, fresh=operation == 'inspect')
        print(json.dumps(result, sort_keys=True, separators=(',', ':')))
    else:
        raise ValueError('Unknown QEMU owner workspace operation')
