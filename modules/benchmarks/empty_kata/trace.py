"""Pure current-identity Kata evidence checks; no clock alignment or host application PID."""

import hashlib
import json
import re

from modules.benchmarks.empty.trace import require

CID = re.compile(r'[0-9a-f]{64}')


def task_pid(raw, cid, sid):
    """Kata State.Pid is the host VMM, including the application task row."""
    rows = raw.decode().splitlines()
    require(rows and rows[0].split() == ['TASK', 'PID', 'STATUS'], 'Unexpected task listing')
    selected = {}
    for line in rows[1:]:
        fields = line.split()
        require(len(fields) == 3, 'Malformed task listing row')
        if fields[0] in (cid, sid):
            require(fields[0] not in selected and fields[1].isdigit()
                    and int(fields[1]) > 1 and fields[2] == 'RUNNING', 'Current task differs')
            selected[fields[0]] = int(fields[1])
    require(set(selected) == {cid, sid} and selected[cid] == selected[sid],
            'Current sandbox/application VMM task binding differs')
    return selected[cid]


def anchor(document, cid, sid):
    """Select exactly by current string tags, then validate typed span references."""
    require(isinstance(document.get('data'), list) and len(document['data']) <= 100,
            'Kata trace response bound exceeded')
    found = []
    for record in document['data']:
        spans = record['spans']
        require(len(spans) <= 10000, 'Kata span bound exceeded')
        identities = {}
        for span in spans:
            key = (span['traceID'], span['spanID'])
            require(re.fullmatch(r'(?:[0-9a-f]{16}|[0-9a-f]{32})', key[0])
                    and re.fullmatch(r'[0-9a-f]{16}', key[1]) and key not in identities,
                    'Invalid/duplicate Kata span identity')
            require(key[0] == record['traceID'], 'Mixed Kata trace IDs')
            identities[key] = span
        for span in spans:
            tags = {}
            for tag in span.get('tags', []):
                if tag['key'] in ('container_id', 'sandbox_id', 'source', 'package', 'subsystem'):
                    require(tag['key'] not in tags and tag['type'] == 'string'
                            and isinstance(tag['value'], str), 'Ambiguous Kata identity tag')
                    tags[tag['key']] = tag['value']
            if span['operationName'] != 'CreateContainer' or tags.get('container_id') != cid:
                continue
            require(tags == {'container_id': cid, 'sandbox_id': sid, 'source': 'runtime',
                             'package': 'katautils', 'subsystem': 'sandbox'},
                    'Current Kata anchor tags differ')
            require(record['processes'][span['processID']]['serviceName'] == 'kata',
                    'Kata anchor service differs')
            for current in spans:
                for ref in current.get('references', []):
                    require(ref['refType'] in ('CHILD_OF', 'FOLLOWS_FROM')
                            and (ref['traceID'], ref['spanID']) in identities,
                            'Missing/foreign Kata span reference')
            # Each traversal is completed synchronously within this exact trace.
            # pylint: disable=cell-var-from-loop
            def ancestors(key, pending):
                require(key not in pending, 'Cyclic Kata span reference')
                for ref in identities[key].get('references', []):
                    ancestors((ref['traceID'], ref['spanID']), pending | {key})
            ancestors((span['traceID'], span['spanID']), set())
            found.append({'trace_id': span['traceID'], 'span_id': span['spanID'],
                          'container_id': cid, 'sandbox_id': sid,
                          'trace_sha256': hashlib.sha256(
                              json.dumps(record, sort_keys=True).encode()).hexdigest()})
    require(len(found) == 1, 'Missing/ambiguous current Kata CreateContainer anchor')
    return found[0]


# Fixed guest observation through the existing bounded SSH capture. No PID scan or pidfile guess.
NATIVE = r'''
import hashlib,json,os,pathlib,sys
q=json.load(sys.stdin)
boot=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
if q.get('action')=='gone':
 assert boot==q['processes']['boot_id']
 absent=True
 for role in ('vmm','shim'):
  old=q['processes'][role];p=pathlib.Path('/proc')/str(old['pid'])/'stat'
  try: raw=p.read_bytes()
  except FileNotFoundError:continue
  fields=raw[raw.rfind(b')')+2:].split()
  if int(fields[19])==old['start_ticks']:absent=False
 json.dump({'boot_id':boot,'absent':absent},sys.stdout)
 sys.exit(0)
def process(pid):
 assert type(pid) is int and pid>1
 p=pathlib.Path('/proc')/str(pid)
 raw=(p/'stat').read_bytes(); fields=raw[raw.rfind(b')')+2:].split()
 with (p/'exe').open('rb') as f:
  s=os.fstat(f.fileno());assert 0<s.st_size<=256*1024*1024
  h=hashlib.sha256()
  for chunk in iter(lambda:f.read(65536),b''):h.update(chunk)
  e=os.fstat(f.fileno());assert (s.st_ino,s.st_dev,s.st_size,s.st_mtime_ns)==(e.st_ino,e.st_dev,e.st_size,e.st_mtime_ns)
 assert (p/'stat').read_bytes()[raw.rfind(b')')+2:].split()[19]==fields[19]
 args=(p/'cmdline').read_bytes();assert len(args)<=65536
 return {'pid':pid,'ppid':int(fields[1]),'start_ticks':int(fields[19]),
         'executable':os.readlink(p/'exe'),'executable_sha256':h.hexdigest(),
         'argv':[a.decode() for a in args.rstrip(b'\0').split(b'\0')]}
vmm=process(q['pid']);shim=process(vmm['ppid'])
environment=(pathlib.Path('/proc')/str(shim['pid'])/'environ').read_bytes()
assert len(environment)<=1024*1024
configuration=[row.split(b'=',1)[1].decode() for row in environment.split(b'\0')
               if row.startswith(b'KATA_CONF_FILE=')]
assert len(configuration)==1
fds=[]
for f in (pathlib.Path('/proc')/str(vmm['pid'])/'fd').iterdir():
 try: value=os.readlink(f)
 except FileNotFoundError:continue
 if value=='/dev/kvm' or 'kvm-vm' in value or 'kvm-vcpu' in value:fds.append(value)
assert process(vmm['pid'])==vmm and process(shim['pid'])==shim
assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boot
json.dump({'boot_id':boot,'vmm':vmm,'shim':shim,'kvm_fds':fds,
           'shim_configuration':configuration[0]},sys.stdout)
'''
