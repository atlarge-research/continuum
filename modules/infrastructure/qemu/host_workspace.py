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
    if not isinstance(request, dict) or set(request) != keys:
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


def inspect(request, *, fresh):
    """Verify a private root and its admitted disk alias on this physical host."""
    observed = identity(request)
    root = Path(request['root'])
    real = root.resolve(strict=True)
    if real != Path(request['real_root']):
        raise ValueError('QEMU owner resolved root differs from admission')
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
            or not metadata.st_mode & stat.S_IXOTH):
            raise ValueError(f'Untrusted or untraversable QEMU owner parent: {parent}')
    if fresh and any(root.iterdir()):
        raise ValueError('QEMU owner fresh root must be empty')
    return {**observed, 'root': str(root), 'real_root': str(real),
            'device': info.st_dev, 'inode': info.st_ino, 'mode': stat.S_IMODE(info.st_mode)}


def create(request):
    """Create only fresh owner-local directories; the caller holds its account guard."""
    observed = inspect(request, fresh=True)
    workspace = Path(request['root']) / '.continuum'
    workspace.mkdir(mode=0o700)
    subprocess.run(['setfacl', '-k', '--', str(workspace)], check=True, timeout=10)
    acl = f"u::rwx,u:{request['libvirt_uid']}:--x,g::---,m::--x,o::---"
    subprocess.run(['setfacl', '--set', acl, '--', str(workspace)], check=True, timeout=10)
    images = workspace / 'images'
    images.mkdir(mode=0o755)
    images.chmod(0o755)
    (workspace / 'tmp').mkdir(mode=0o700)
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
