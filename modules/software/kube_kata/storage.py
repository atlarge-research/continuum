"""Check the Kata worker's configured routes, guest pool and backing files."""

import hashlib
import os
from pathlib import Path
import re


POOL_HELPER = '/usr/local/libexec/continuum-kata-devmapper.py'


def _require(value, message):
    if not value:
        raise ValueError(message)


def verify_snapshotters(routes, selected, filesystem, *, live):
    """Check selected and default routes, including aliases to the guest's owned pool."""
    users = {name for name, route in routes.items() if route.get('snapshotter') == 'devmapper'}
    expected = {selected} if filesystem == 'devmapper' else set()
    overlay = ('', 'overlayfs') if live else ('overlayfs',)
    _require(users == expected and all(
        routes.get(name, {}).get('snapshotter', 'overlayfs') in overlay
        for name in ('kata-fc', 'kata-qemu', 'runc') if name not in users),
        'Selected or ordinary handler snapshotter differs')


def _pool_status(observed, pool):
    """Match the helper's counters to the final read of this pool, including in moved results."""
    commands, status = observed.get('commands'), observed.get('status')
    _require(isinstance(status, dict) and isinstance(commands, list) and 1 <= len(commands) <= 48
             and all(isinstance(c, dict) and isinstance(c.get('argv', []), list) for c in commands)
             and not any('status' in c.get('argv', []) for c in commands[:-1]),
             'Missing or repeated devmapper status')
    query = commands[-1]
    argv, code, output = query.get('argv'), query.get('returncode'), query.get('stdout')
    _require(argv and argv[0] in ('/usr/sbin/dmsetup', '/sbin/dmsetup')
             and argv[1:] == ['status', pool]
             and isinstance(code, int) and not isinstance(code, bool) and code == 0
             and query.get('stderr') == '' and isinstance(output, str)
             and len(output.splitlines()) == 1 and output.strip() == status.get('raw'),
             'Devmapper status query differs')
    fields = output.split()
    _require(len(fields) >= 10 and fields[:3] == ['0', str(20*1024**3//512), 'thin-pool']
             and fields[7] == 'rw' and not {'Fail', 'Error', 'ro', 'needs_check',
                                           'out_of_data_space'}.intersection(fields),
             'Devmapper pool is not healthy and writable')
    files = observed['receipt']['files']
    for name, pair, size, backing in (('metadata', fields[4], 4096, files['meta']),
                                      ('data', fields[5], 65536, files['data'])):
        _require(re.fullmatch(r'[0-9]{1,16}/[0-9]{1,16}', pair), 'Devmapper counter differs')
        used, total = map(int, pair.split('/'))
        counters = status.get(name)
        expected = {'used_blocks': used, 'total_blocks': total, 'block_bytes': size}
        _require(used < total and total*size <= backing['bytes'] and counters == expected
                 and all(isinstance(v, int) and not isinstance(v, bool) for v in counters.values()),
                 'Devmapper capacity exhausted or counters differ')


def verify_pool(observed, guest_uuid, owner):
    """Match the inspected guest pool and both backing files before trusting its devices."""
    pool = 'continuum-kata-'+guest_uuid.replace('-', '')
    root = '/var/lib/continuum-kata-devmapper/'+guest_uuid
    source = (Path(__file__).resolve().parents[3]
              /'roles/resource_manager/kata_containers/files/devmapper.py')
    pool_uuid = ('CONTINUUM-KATA-'+guest_uuid.replace('-', '')+'-'+
                 hashlib.sha256(owner.encode()).hexdigest()[:16])
    _require(observed['pool_uuid'] == pool_uuid
             and observed['status_result'] == 'verified' and observed['owner'] == owner
             and observed['guest_uuid'] == guest_uuid and observed['pool_name'] == pool
             and observed['root_path'] == root
             and observed['source_sha256'] == hashlib.sha256(source.read_bytes()).hexdigest(),
             'Devmapper helper, guest or pool identity differs')
    receipt = observed['receipt']
    _require(isinstance(receipt['uid'], int) and not isinstance(receipt['uid'], bool)
             and receipt['uid'] == 0 and receipt['schema_version'] == 1
             and isinstance(receipt['schema_version'], int)
             and not isinstance(receipt['schema_version'], bool)
             and receipt['pool_name'] == pool
             and receipt['owner'] == owner and receipt['guest_uuid'] == guest_uuid
             and set(receipt['files']) == {'data', 'meta'}, 'Devmapper root receipt differs')
    files, loops = receipt['files'], observed['loops']
    _require(set(loops) == {'data', 'meta'}
             and loops['data']['device'] != loops['meta']['device']
             and len({(f['device'], f['inode']) for f in files.values()}) == 2,
             'Devmapper backing identities overlap')
    for name, size in (('data', 20*1024**3), ('meta', 10*1024**3)):
        _require(files[name]['name'] == name
                 and files[name]['bytes'] == size
                 and loops[name]['bytes'] == size
                 and loops[name]['backing'] == root+'/'+name
                 and loops[name]['backing_inode'] == files[name]['inode']
                 and loops[name]['backing_device'] == (
                     f"{os.major(files[name]['device'])}:"
                     f"{os.minor(files[name]['device'])}")
                 and re.fullmatch(r'[1-9][0-9]*:(?:0|[1-9][0-9]*)', loops[name]['device'])
                 and all(isinstance(files[name][key], int)
                         and not isinstance(files[name][key], bool)
                         and files[name][key] > 0 for key in ('device', 'inode')),
                 'Devmapper backing identity or logical shape differs')
    _pool_status(observed, pool)
    table = ['0', str(20*1024**3//512), 'thin-pool', loops['meta']['device'],
             loops['data']['device'], '128', '32768']
    _require(observed['table'].split() in (table, table+['0']),
             'Inspected devmapper pool table differs')
    physical = observed['physical']
    values = [physical[key] for key in ('filesystem_available_before_bytes',
                                      'filesystem_available_bytes')]
    values.extend(physical['backing_allocated_bytes'][key] for key in ('data', 'meta'))
    _require(all(isinstance(value, int) and not isinstance(value, bool) and value >= 0
                 for value in values), 'Devmapper physical allocation observation differs')
