"""Read the current Kata guest pool and join printed mounts to kernel thin mappings."""

import re
import shlex
from string import Template
import uuid

from input.configuration.runtime_receipt import decode_json
from modules.benchmarks.empty_kata import trace
from modules.benchmarks.empty.trace import require
from modules.software.kube_kata.storage import POOL_HELPER, verify_pool


MOUNT_TARGET = '/run/continuum-empty-kata-mount'
_INFO = ('dmsetup', 'info', '-c', '--noheadings', '--separator', '|', '-o')


def batch_program(owner, guest_uuid, *, runtime='kata-fc'):
    """Use only the current software module and canonical libvirt guest identity."""
    require(isinstance(owner, str) and re.fullmatch(r'software[.]module:[A-Za-z0-9_-]+', owner)
            and str(uuid.UUID(guest_uuid)) == guest_uuid, 'Invalid devmapper batch identity')
    require(runtime in ('kata-fc', 'kata-qemu'), 'Invalid devmapper handler')
    return (QEMU_BINDINGS if runtime == 'kata-qemu' else BINDINGS), owner, guest_uuid


def mount(raw, pool):
    """Parse one ctr printMounts record without executing a mount."""
    text = raw.decode('ascii')
    require(text.endswith('\n') and len(text.splitlines()) == 1 and len(raw) <= 4096,
            'Devmapper mount record differs')
    fields = shlex.split(text)
    require(len(fields) in (6, 7) and fields[:3] == ['mount', '-t', 'ext4']
            and fields[4:6] == [MOUNT_TARGET, '-o']
            and (len(fields) == 6 or re.fullmatch(r'[a-zA-Z0-9_=,.-]+', fields[6])),
            'Devmapper mount shape differs')
    match = re.fullmatch(re.escape('/dev/mapper/'+pool)+r'-snap-([1-9][0-9]*)', fields[3])
    require(match is not None, 'Devmapper mount source differs')
    return pool+'-snap-'+match[1]


def _number(fields):
    require(re.fullmatch(r'[1-9][0-9]*', fields[1])
            and re.fullmatch(r'0|[1-9][0-9]*', fields[2]), 'Devmapper device number differs')
    return fields[1]+':'+fields[2]


def inspect_pool(read, guest_uuid, owner):
    """Verify the inspected guest pool against its live kernel name, number and table."""
    observed = decode_json(read(('/usr/bin/python3', POOL_HELPER, 'inspect', '--owner', owner,
                                 '--guest-uuid', guest_uuid)))
    verify_pool(observed, guest_uuid, owner)
    pool = observed['pool_name']
    info = read(_INFO+('name,major,minor,uuid', pool)).decode().strip().split('|')
    require(len(info) == 4 and info[0] == pool and info[3] == observed['pool_uuid'],
            'Current devmapper pool device differs')
    number = _number(info)
    for name in ('data', 'meta'):
        holders = observed['holders'][name]
        holder, = holders['holders']
        require(holders['device'] == observed['loops'][name]['device']
                and holder['name'] == pool+'\n' and holder['uuid'] == info[3]+'\n'
                and holder['device'] == number+'\n', 'Devmapper pool holder differs')
    table = read(('dmsetup', 'table', pool)).decode().strip()
    require(table == observed['table'], 'Current devmapper pool table differs')
    return observed, number


def mapping(read, device, pool_device):
    """Join one printed ext4 source and its 10 GiB thin device to the selected pool."""
    thin = read(('dmsetup', 'table', device)).decode().split()
    require(len(thin) == 5 and thin[:4] == ['0', str(10*1024**3//512), 'thin', pool_device]
            and re.fullmatch(r'[1-9][0-9]*', thin[4]), 'Current devmapper thin mapping differs')
    fields = read(_INFO+('name,major,minor', device)).decode().strip().split('|')
    require(len(fields) == 3 and fields[0] == device, 'Current devmapper snapshot device differs')
    number = _number(fields)
    source = '/dev/mapper/'+device
    stat = read(('/usr/bin/stat', '-L', '--format=%F:%t:%T', source)).decode().strip().split(':')
    require(number != pool_device and len(stat) == 3 and stat[0] == 'block special file'
            and all(re.fullmatch(r'[0-9a-f]+', item) for item in stat[1:])
            and [int(item, 16) for item in stat[1:]] == [int(item) for item in fields[1:]],
            'Current devmapper source block identity differs')
    return {'device': source, 'thin_id': thin[4], 'thin_table': thin,
            'device_number': number, 'pool_device': pool_device}


# The response must fit a 2 MiB CPU receipt including base64, argv and configuration.
# Only inspect the pool. ctr prints a mount command which must never be executed.
_BATCH = Template(trace.BINDING_CAPTURE + r''' return bytes(buffers['stdout'])
import shlex,uuid
owner,guest=sys.argv[1:]
assert re.fullmatch(r'software[.]module:[A-Za-z0-9_-]+',owner)
assert str(uuid.UUID(guest))==guest and len(q['cids'])<=8
remaining=1280*1024
pool='continuum-kata-'+uuid.UUID(guest).hex
prefix=['ctr','--address','/run/containerd/containerd.sock','-n','k8s.io']
snapshots=prefix+['snapshots','--snapshotter','devmapper']
info=['dmsetup','info','-c','--noheadings','--separator','|','-o']
def query(commands,args):
 record={};commands.append(record);return read(args,record)
try:
 with pathlib.Path('/opt/kata/share/defaults/kata-containers/configuration-${handler}.toml').open('rb') as stream:
  config=stream.read(65537)
 assert len(config)<=65536, 'Kata configuration cap'
 out['configuration']=base64.b64encode(config).decode()
 out['pool']=[]
 query(out['pool'],['/usr/bin/python3','/usr/local/libexec/continuum-kata-devmapper.py',
                    'inspect','--owner',owner,'--guest-uuid',guest])
 query(out['pool'],info+['name,major,minor,uuid',pool])
 query(out['pool'],['dmsetup','table',pool])
 for cid in q['cids']:
  commands=[]
  row={'cid':cid,'commands':commands};out['containers'].append(row)
  inspect=json.loads(query(commands,['crictl','inspect','-o','json',cid]))
  sid=inspect['info']['sandboxID'];assert re.fullmatch('[0-9a-f]{64}',sid)
  row['sid']=sid
  query(commands,['crictl','inspectp','-o','json',sid])
  for identifier in (sid,cid):
   container=json.loads(query(commands,prefix+['containers','info',identifier]))
   assert container['SnapshotKey']==identifier
   query(commands,snapshots+['info',identifier])
   mount=query(commands,snapshots+['mounts','/run/continuum-empty-kata-mount',identifier])
   assert len(mount)<=4096
   path=shlex.split(mount.decode('ascii'))[3]
   assert re.fullmatch('/dev/mapper/'+pool+'-snap-[1-9][0-9]*',path)
   device=path.removeprefix('/dev/mapper/')
   query(commands,['dmsetup','table',device])
   query(commands,info+['name,major,minor',device])
   query(commands,['/usr/bin/stat','-L','--format=%F:%t:%T',path])
 assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==out['boot_id']
except BaseException as error:
 out['error_type']=type(error).__name__
 out['error_detail']=str(error)[:256]
json.dump(out,sys.stdout,sort_keys=True)
''')
BINDINGS = _BATCH.substitute(handler='fc')
QEMU_BINDINGS = _BATCH.substitute(handler='qemu')
