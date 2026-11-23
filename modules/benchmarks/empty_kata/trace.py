"""Pure current-identity Kata evidence checks; no clock alignment or host application PID."""

import hashlib
import json
import re

from modules.benchmarks.empty.trace import require

CID = re.compile(r'[0-9a-f]{64}')

# Fixed local collector reads keep a hundred identity queries inside one SSH
# deadline. Every response remains raw evidence for controller-side validation.
TRACES = r'''
import base64,json,re,sys,time,urllib.request
q=json.load(sys.stdin)
assert set(q)=={'paths'} and type(q['paths']) is list and 1<=len(q['paths'])<=100
assert all(type(p)is str and len(p)<=2048 and re.fullmatch(
 '/api/traces(?:/(?:[0-9a-f]{16}|[0-9a-f]{32})|\\?[A-Za-z0-9%_.~=&+-]+)',p) for p in q['paths'])
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs):return None
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
out={'responses':[]};deadline=time.monotonic()+25;remaining=16*1024*1024
try:
 for path in q['paths']:
  budget=deadline-time.monotonic();assert budget>0,'trace read deadline'
  response=None;primary=None;raw=b''
  try:
   response=opener.open('http://127.0.0.1:16686'+path,timeout=min(5,budget))
   assert response.getcode()==200,'collector status differs'
   raw=response.read(min(1024*1024,remaining)+1)
   remaining-=len(raw)
   assert len(raw)<=1024*1024 and remaining>=0,'trace read byte cap'
  except BaseException as error:primary=error
  finally:
   out['responses'].append({'path':path,'body':base64.b64encode(raw).decode()})
   if response is not None:
    try:response.close()
    except BaseException as error:
     if primary is None:primary=error
     else:primary.add_note('collector close: '+type(error).__name__)
  if primary is not None:raise primary
 assert time.monotonic()<deadline,'trace read deadline'
except BaseException as error:out['error_type']=type(error).__name__
print(json.dumps(out))
'''

# One finite read batch, run as the existing guest root observer. The caller still
# validates every native response and retains this exact complete response.
BINDINGS = r'''
import base64,json,os,pathlib,re,selectors,subprocess,sys,time
q=json.load(sys.stdin)
assert set(q)=={'cids'} and type(q['cids']) is list and 1<=len(q['cids'])<=16
assert len(set(q['cids']))==len(q['cids'])
assert all(type(cid)is str and re.fullmatch('[0-9a-f]{64}',cid) for cid in q['cids'])
out={'boot_id':pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
     'containers':[]}
deadline=time.monotonic()+30
remaining=4*1024*1024
def read(args, record):
 global remaining
 record.update(argv=args,returncode=None,stdout='',stderr='')
 buffers={'stdout':bytearray(),'stderr':bytearray()}
 process=None; primary=None; selected=selectors.DefaultSelector()
 try:
  assert deadline>time.monotonic(), 'binding batch deadline'
  process=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
  for name in buffers:
   selected.register(getattr(process,name),selectors.EVENT_READ,name)
  while selected.get_map():
   budget=deadline-time.monotonic()
   assert budget>0, 'binding batch deadline'
   for key,_ in selected.select(min(budget,.2)):
    raw=os.read(key.fileobj.fileno(),min(65536,remaining+1))
    if not raw: selected.unregister(key.fileobj);continue
    remaining-=len(raw)
    assert remaining>=0, 'binding batch byte cap'
    buffers[key.data].extend(raw)
  record['returncode']=process.wait(timeout=max(.001,deadline-time.monotonic()))
 except BaseException as error:
  primary=error
 finally:
  errors=[]
  if process is not None:
   running=True
   try:running=process.poll() is None
   except BaseException as error:errors.append(('poll',error))
   if running:
    try: process.kill()
    except BaseException as error:errors.append(('kill',error))
    try: process.wait(timeout=5)
    except BaseException as error:errors.append(('reap',error))
   for name in buffers:
    try:getattr(process,name).close()
    except BaseException as error:errors.append((name+' close',error))
  try:selected.close()
  except BaseException as error:errors.append(('selector close',error))
  for operation,error in errors:
   record.setdefault('cleanup_errors',[]).append({'operation':operation,'type':type(error).__name__})
   if primary is None:primary=error
   elif error is not primary:primary.add_note(operation+': '+type(error).__name__)
  record.update({name:base64.b64encode(raw).decode() for name,raw in buffers.items()})
 if primary is not None:raise primary
 assert record['returncode']==0, 'native binding command failed'
 return json.loads(buffers['stdout'])
try:
 prefix=['ctr','--address','/run/containerd/containerd.sock','-n','k8s.io']
 with pathlib.Path('/opt/kata/share/defaults/kata-containers/configuration-qemu.toml').open('rb') as stream:
  config=stream.read(65537)
 assert len(config)<=65536, 'Kata configuration cap'
 out['configuration']=base64.b64encode(config).decode()
 for cid in q['cids']:
  row={'cid':cid,'commands':[]};out['containers'].append(row)
  def query(args):
   record={};row['commands'].append(record);return read(args,record)
  inspect=query(['crictl','inspect','-o','json',cid])
  sid=inspect['info']['sandboxID'];assert re.fullmatch('[0-9a-f]{64}',sid)
  row['sid']=sid
  query(['crictl','inspectp','-o','json',sid])
  for identifier in (sid,cid):
   container=query(prefix+['containers','info',identifier])
   key=container['SnapshotKey'];assert type(key)is str and 0<len(key)<=4096
   query(prefix+['snapshots','--snapshotter','overlayfs','info',key])
 assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==out['boot_id']
except BaseException as error:
 out['error_type']=type(error).__name__
 out['error_detail']=str(error)[:256]
json.dump(out,sys.stdout,sort_keys=True)
'''


def cri_vmm_pid(container, sandbox):
    """Bind the two selected, live Kata CRI records to the same host VMM."""
    pid = container['info'].get('pid')
    sandbox_pid = sandbox['info'].get('pid')
    require(container['status'].get('state') == 'CONTAINER_RUNNING'
            and sandbox['status'].get('state') == 'SANDBOX_READY'
            and type(pid) is int and type(sandbox_pid) is int and pid > 1
            and sandbox_pid == pid, 'Current Kata CRI VMM task differs')
    return pid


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
if q.get('action') in ('gone','gone_many'):
 records=q['processes'] if q['action']=='gone_many' else [q['processes']]
 assert type(records)is list and 1<=len(records)<=100
 absent=True
 for record in records:
  assert boot==record['boot_id']
  for role in ('vmm','shim'):
   old=record[role];p=pathlib.Path('/proc')/str(old['pid'])/'stat'
   try: raw=p.read_bytes()
   except FileNotFoundError:continue
   fields=raw[raw.rfind(b')')+2:].split()
   if int(fields[19])==old['start_ticks']:absent=False
 json.dump({'boot_id':boot,'absent':absent},sys.stdout)
 sys.exit(0)
hashes={}
def process(pid):
 assert type(pid) is int and pid>1
 p=pathlib.Path('/proc')/str(pid)
 raw=(p/'stat').read_bytes(); fields=raw[raw.rfind(b')')+2:].split()
 with (p/'exe').open('rb') as f:
  s=os.fstat(f.fileno());assert 0<s.st_size<=256*1024*1024
  key=(s.st_ino,s.st_dev,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
  if key not in hashes:
   h=hashlib.sha256()
   for chunk in iter(lambda:f.read(65536),b''):h.update(chunk)
   hashes[key]=h.hexdigest()
  e=os.fstat(f.fileno());assert key==(e.st_ino,e.st_dev,e.st_size,e.st_mtime_ns,e.st_ctime_ns)
 assert (p/'stat').read_bytes()[raw.rfind(b')')+2:].split()[19]==fields[19]
 args=(p/'cmdline').read_bytes();assert len(args)<=65536
 return {'pid':pid,'ppid':int(fields[1]),'start_ticks':int(fields[19]),
         'executable':os.readlink(p/'exe'),'executable_sha256':hashes[key],
         'argv':[a.decode() for a in args.rstrip(b'\0').split(b'\0')]}
def observe(pid):
 vmm=process(pid);shim=process(vmm['ppid'])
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
 return {'boot_id':boot,'vmm':vmm,'shim':shim,'kvm_fds':fds,
         'shim_configuration':configuration[0]}
if 'pids' in q:
 pids=q['pids'];assert type(pids)is list and 1<=len(pids)<=16 and len(set(pids))==len(pids)
 result=[observe(pid) for pid in pids]
else:result=observe(q['pid'])
assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boot
json.dump(result,sys.stdout)
'''
