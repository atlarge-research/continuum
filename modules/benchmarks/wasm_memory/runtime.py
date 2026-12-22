"""Run pinned R12 startup controls and discrete memory measurements."""

# Concrete benchmark siblings share their established identity/transport primitives.
# pylint: disable=protected-access
# Dense batching stays in the existing procedure and validator implementation.
# pylint: disable=too-many-lines,unidiomatic-typecheck
import base64
import copy
from dataclasses import dataclass, field
import hashlib
import ipaddress
from pathlib import Path
import re
import shlex
import stat
import time
from typing import Optional

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.runtime_receipt import canonical_json
from input.configuration.descriptor_discovery import ModuleKind
from modules.benchmarks import analysis, execution
from modules.benchmarks.kubernetes_metrics import positive_quantity, read_worker_metrics
from modules.benchmarks.empty import trace as raw_trace
from modules.benchmarks.empty.clock import owner_boot
from modules.benchmarks.empty_kata import runtime as kata
from modules.benchmarks.image_classification import runtime as shared

from modules.benchmarks.wasm_memory import dense_capacity, memory_clock, memory_membership
from modules.benchmarks.wasm_memory import metrics_producer, startup_clock
from modules.benchmarks.wasm_memory.descriptor import (
    DENSE_ARMS, DENSE_STARTUP_100_ARMS, MAPPED_CRUN_ARMS, OPTIONS, SHIM_ARMS,
    STARTUP_ARMS, WARMUP_MEMORY_ARMS,
    addon_keys, memory_densities, private_memory_supported, resolve_options, startup_densities,
)
from modules.runtime_dispatch import BenchmarkRuntime
from modules.infrastructure.qemu.runtime import Deployment
from modules.infrastructure.qemu.deployment_state import GuestBinding
from modules.software.kubecontrol.runtime import accept_kubectl_trace_stderr
from modules.software.kube_kata.metrics import (
    R12_DENSE_400_OPTION, capture_path, r12_capture_pods,
)
from modules.software.kubernetes.runtime_assets import check_cri_image
from modules.software.wasm_runtime import runtime as wamr
from resource_manager.owned_plan import ModuleInvocation

CONTAINERD = '/run/containerd/containerd.sock'
ROLES = ('protocol.json', 'qualification.json', 'commands.jsonl', 'baseline.json', 'loaded.json',
         'running.json', 'runtime-proof.json', 'completed.json', 'cleanup.json')
DENSE_ROLES = ('protocol.json', 'qualification.json', 'commands.jsonl', 'baseline.json',
               'dense-capacity.json', 'dense-concurrency.json', 'dense-proofs.json',
               'submission.json', 'completed.json', 'cleanup.json')
STARTUP_ROLES = (*ROLES, 'submission.json', startup_clock.ROLE)
DENSE_400_STARTUP_ROLES = (*DENSE_ROLES, 'dense-worker-headroom.json', startup_clock.ROLE)
STARTUP_ROLES_BY_COUNT = {10: STARTUP_ROLES, 100: DENSE_ROLES, 400: DENSE_400_STARTUP_ROLES}
MEMORY_ROLES = (*ROLES, 'memory-window.json', 'after.runtime-proof.json')
DENSE_MEMORY_ROLES = (*MEMORY_ROLES, 'dense-capacity.json', 'dense-proofs.json',
                      'dense-memory-checkpoints.json')
DENSE_400_ROLES = (*DENSE_MEMORY_ROLES, 'dense-worker-headroom.json')
MEMORY_ROLES_BY_COUNT = {10: MEMORY_ROLES, 100: DENSE_MEMORY_ROLES, 400: DENSE_400_ROLES}
NATIVE_COMMAND_LIMIT = 512
NATIVE_BYTE_LIMIT = 32 * 1024 * 1024
NATIVE_STREAM_LIMIT = 2 * 1024 * 1024
DENSE_MEMORY_BYTE_LIMIT = 96 * 1024 * 1024
DENSE_MEMORY_CLEANUP_RESERVE = 12 * 1024 * 1024
DENSE_MEMORY_SAMPLE_LIMIT = 64 * 1024 * 1024
DENSE_MEMORY_JOB_SECONDS = 480
# At 100 Pods reserve 150 s for the second binding. A 160 s private load and
# 50 s to close the phase leave up to 120 s for readiness and the first binding.
DENSE_MEMORY_RECHECK_SECONDS = 150
DENSE_MEMORY_PHASE_CLOSE_SECONDS = 30
DENSE_400_COMMANDS = 1024
DENSE_400_CLEANUP_COMMANDS = 256
ADDON_400_CLEANUP_COMMANDS = 384
DENSE_400_PORTABLE_LIMIT = 256 * 1024 * 1024
DENSE_400_NATIVE_LIMIT = 248 * 1024 * 1024
DENSE_400_CLEANUP_BYTES = 40 * 1024 * 1024
DENSE_400_STARTUP_SUMMARY_BYTES = 4 * 1024 * 1024
DENSE_400_SAMPLE_LIMIT = 176 * 1024 * 1024
DENSE_400_LIST_LIMIT = 8 * 1024 * 1024
DENSE_400_METRICS_LIMIT = 512 * 1024
DENSE_400_LEDGER_LIMIT = 4 * 1024 * 1024
DENSE_400_JOB_SECONDS = 900
DENSE_400_EXECUTION_SECONDS = 1200
DENSE_400_RECHECK_SECONDS = 360
CLEANUP_SECONDS = 120
DENSE_400_CLEANUP_SECONDS = 180
ADDON_400_CLEANUP_SECONDS = 240
ADDON_400_TASKS_PER_POD = 16
DENSE_400_READY_POLLS = 96
# A loaded attempt has two Job/Pod pairs and four resource reads. The d79bf0a
# pilot used 231 more commands after its last attempt to verify and clean up.
WORKER_METRICS_WARMUP_SECONDS = 45
WORKER_METRICS_POLL_SECONDS = 3
MEMORY_ATTEMPT_SECONDS = 12
MEMORY_MIN_REMAINING_SECONDS = 5
NODE_METRICS_RETRY_SECONDS = 1
LOADED_ATTEMPT_COMMANDS = 8
LOADED_COMMAND_RESERVE = 240

# Fixed, read-only guest observation. No package/configuration changes or persistent observer.
NATIVE = r'''
import hashlib,json,os,pathlib,re,shutil,subprocess,sys
q=json.load(sys.stdin)
boot=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
def ticks(pid):
    raw=(pathlib.Path('/proc')/str(pid)/'stat').read_bytes()
    return int(raw[raw.rfind(b')')+2:].split()[19])
def process(pid):
    base=pathlib.Path('/proc')/str(pid)
    start=ticks(pid)
    with (base/'exe').open('rb') as stream:
        before=os.fstat(stream.fileno())
        assert 0 < before.st_size <= 256*1024*1024
        h=hashlib.sha256()
        for chunk in iter(lambda:stream.read(65536),b''): h.update(chunk)
        digest=h.hexdigest()
        after=os.fstat(stream.fileno())
        assert (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)==(
            after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns)
    argv=(base/'cmdline').read_bytes()
    assert len(argv)<=16384
    result=dict(pid=pid,start_ticks=start,executable=os.readlink(base/'exe'),sha256=digest,
                argv=[x.decode() for x in argv.split(b'\0') if x])
    if q.get('arm') in ('shim-wasmtime','shim-wasmer','shim-wasmedge'):
        result['host_pid_namespace']=os.readlink(base/'ns/pid')==os.readlink('/proc/1/ns/pid')
    assert ticks(pid)==start
    return result
if q['action']=='gone':
    assert len(q['processes'])<=30
    alive=[]
    for row in q['processes']:
        assert type(row['pid']) is int and row['pid']>0
        try:
            if ticks(row['pid'])==row['start_ticks']: alive.append(row['pid'])
        except FileNotFoundError: pass
    json.dump(dict(boot_id=boot,absent=not alive,alive=alive),sys.stdout)
else:
    assert q['action'] in ('runtime','stress-runtime-terminal')
    assert 1<=len(q['sandboxes'])<=10
    assert len(set(q['sandboxes']))==len(q['sandboxes'])
    assert all(re.fullmatch('[0-9a-f]{64}',x) for x in q['sandboxes'])
    paths=list(pathlib.Path('/proc').iterdir());assert len(paths)<=16384
    daemons=[];shims={};candidates=[];duplicates=set();truncated=False
    for base in paths:
        if not base.name.isdecimal(): continue
        try:
            comm=(base/'comm').read_text().strip()
            if comm=='containerd': daemons.append(process(int(base.name)))
            elif q.get('arm') in ('shim-wasmtime','shim-wasmer','shim-wasmedge'):
                pid=int(base.name);executable=os.readlink(base/'exe')
                bound=pid in q['task_pids']
                if (not bound and executable!=q['shim_path'] and
                    pathlib.Path(executable).name!=pathlib.Path(q['shim_path']).name): continue
                if len(candidates)>=32:
                    truncated=True
                    continue
                namespace=os.readlink(base/'ns/pid')
                host=namespace==os.readlink('/proc/1/ns/pid')
                row=dict(pid=pid,start_ticks=ticks(pid),executable=executable,
                         pid_namespace=namespace,host_pid_namespace=host,bound_task_pid=bound)
                candidates.append(row)
                with (base/'cmdline').open('rb') as stream: raw=stream.read(16385)
                row['argv']=[x.decode(errors='backslashreplace') for x in raw[:16384].split(b'\0')
                             if x]
                row['argv_truncated']=len(raw)>16384
                args=row['argv']
                sid=(args[args.index('-id')+1] if args.count('-id')==1 and
                     args.index('-id')+1<len(args) else None)
                row['sandbox_id']=sid
                if bound: row['reason']='bound-task-pid'
                elif not host: row['reason']='task-pid-namespace'
                elif executable!=q['shim_path']: row['reason']='executable-path'
                elif row['argv_truncated']: row['reason']='argv-cap'
                elif sid not in q['sandboxes']: row['reason']='foreign-or-missing-sid'
                elif sid in shims:
                    row['reason']='duplicate-sandbox'
                    duplicates.add(sid)
                else:
                    row['reason']='selected'
                    shims[sid]=process(pid)
            elif comm.startswith('containerd-shim'):
                if int(base.name) in q.get('task_pids',[]): continue
                with (base/'cmdline').open('rb') as stream: argv=stream.read(16385)
                assert len(argv)<=16384
                argv=argv.split(b'\0')
                if b'-id' not in argv: continue
                sid=argv[argv.index(b'-id')+1].decode()
                if sid not in q['sandboxes']: continue
                assert sid not in shims
                shims[sid]=process(int(base.name))
        except FileNotFoundError: continue
    assert len(daemons)==1
    daemon=daemons[0]
    if q.get('arm') in ('shim-wasmtime','shim-wasmer','shim-wasmedge'):
        census=dict(candidates=candidates,accepted_sandboxes=sorted(shims),
                    missing_sandboxes=sorted(set(q['sandboxes'])-set(shims)),
                    duplicate_sandboxes=sorted(duplicates),truncated=truncated)
        json.dump(dict(boot_id=boot,containerd=daemon,shims=shims,shim_census=census),
                  sys.stdout,sort_keys=True)
        sys.exit(0)
    assert (q['action']=='stress-runtime-terminal' or set(shims)==set(q['sandboxes']))
    environment=(pathlib.Path('/proc')/str(daemon['pid'])/'environ').read_bytes()
    assert len(environment)<=65536
    path=next(x[5:].decode() for x in environment.split(b'\0') if x.startswith(b'PATH='))
    binary=q['binary']
    assert binary in ('','runc','/usr/bin/runc','/usr/local/sbin/runc')
    resolved=shutil.which(binary or 'runc',path=path);assert resolved
    resolved=os.path.realpath(resolved)
    with open(resolved,'rb') as stream:
        assert 0<os.fstat(stream.fileno()).st_size<=256*1024*1024
        h=hashlib.sha256()
        for chunk in iter(lambda:stream.read(65536),b''): h.update(chunk)
        digest=h.hexdigest()
    version=subprocess.run([resolved,'--version'],capture_output=True,timeout=5,
                           env={'PATH':path,'LANG':'C','LC_ALL':'C'},check=False)
    assert version.returncode==0 and not version.stderr and len(version.stdout)<=4096
    assert ticks(daemon['pid'])==daemon['start_ticks']
    json.dump(dict(boot_id=boot,containerd=daemon,shims=shims,runc=dict(path=resolved,
        sha256=digest,version=version.stdout.decode(),configured_binary=binary,
        service_path=path,scope='configured command resolution; not transient exec tracing')),
        sys.stdout,sort_keys=True)
'''

# Read actual mapped inodes through procfs, rather than hashing a similarly named library.
WAMR_EXECUTABLE = r'''
import hashlib,json,os,pathlib,stat,sys,time
q=json.load(sys.stdin)
assert q['action']=='process' and type(q['pid']) is int and q['pid']>0
pid=q['pid'];base=pathlib.Path('/proc')/str(pid)
installed=pathlib.Path('/opt/continuum/wamr-0375d5e169e7/bin/crun')
def stamp():
    raw=(base/'stat').read_bytes()
    ns=next(line.split()[1:] for line in (base/'status').read_text().splitlines()
            if line.startswith('NSpid:'))
    cgroup=(base/'cgroup').read_text();assert len(cgroup)<=8192
    return dict(boot_id=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
        host_pid=pid,namespace_pid=int(ns[-1]),
        start_ticks=int(raw[raw.rfind(b')')+2:].split()[19]),cgroup=cgroup,
        cmdline_sha256=hashlib.sha256((base/'cmdline').read_bytes()).hexdigest())
def metadata(info):
    assert stat.S_ISREG(info.st_mode) and 0<info.st_size<=8*1024*1024
    return dict(device=info.st_dev,inode=info.st_ino,bytes=info.st_size,mode=info.st_mode,
                mtime_ns=info.st_mtime_ns,ctime_ns=info.st_ctime_ns)
def digest(stream):
    h=hashlib.sha256()
    for chunk in iter(lambda:stream.read(65536),b''): h.update(chunk)
    return h.hexdigest()
before=stamp()
fd=os.open(installed,os.O_RDONLY|os.O_NOFOLLOW)
with os.fdopen(fd,'rb') as expected,(base/'exe').open('rb') as actual:
    expected_before=metadata(os.fstat(expected.fileno()))
    actual_before=metadata(os.fstat(actual.fileno()))
    expected_hash=digest(expected);actual_hash=digest(actual)
    link=os.readlink(base/'exe')
    expected_after=metadata(os.fstat(expected.fileno()))
    actual_after=metadata(os.fstat(actual.fileno()))
    expected_current=metadata(os.stat(installed,follow_symlinks=False))
    actual_current=metadata(os.stat(base/'exe'))
    link_after=os.readlink(base/'exe')
after=stamp()
json.dump(dict(before,wall_ns=time.time_ns(),executable=link,executable_sha256=actual_hash,
    executable_file=dict(installed_path=str(installed),installed_sha256=expected_hash,
        actual_before=actual_before,actual_after=actual_after,
        installed_before=expected_before,installed_after=expected_after,
        actual_current=actual_current,installed_current=expected_current,
        readlink_after=link_after,process_before=before,process_after=after)),
    sys.stdout,sort_keys=True)
'''

WAMR_PROCESS = r'''
import hashlib,json,os,pathlib,sys
q=json.load(sys.stdin)
assert set(q)=={'processes'} and len(q['processes'])==10
def ticks(base):
    raw=(base/'stat').read_bytes()
    return int(raw[raw.rfind(b')')+2:].split()[19])
result={}
for cid,row in q['processes'].items():
    assert len(cid)==64 and type(row['pid']) is int and row['pid']>0
    base=pathlib.Path('/proc')/str(row['pid'])
    assert ticks(base)==row['start_ticks']
    maps=(base/'maps').read_text();assert len(maps)<=1024*1024
    selected=[line.split(maxsplit=5) for line in maps.splitlines()
              if len(line.split(maxsplit=5))==6 and 'libiwasm.so' in line]
    assert selected and all(line[5]=='/opt/continuum/wamr-0375d5e169e7/lib/libiwasm.so'
                            for line in selected)
    assert len({(line[3],line[4]) for line in selected})==1
    line=selected[0]
    with (base/'map_files'/line[0]).open('rb') as stream:
        info=os.fstat(stream.fileno());assert 0<info.st_size<=8*1024*1024
        assert info.st_ino==int(line[4])
        assert (os.major(info.st_dev),os.minor(info.st_dev))==tuple(
            int(part,16) for part in line[3].split(':'))
        digest=hashlib.sha256(stream.read(8*1024*1024+1)).hexdigest()
    assert ticks(base)==row['start_ticks']
    result[cid]=dict(pid=row['pid'],start_ticks=row['start_ticks'],library_sha256=digest,
        library_path=line[5],mapped_inode=info.st_ino,mapped_device=info.st_dev,maps=maps)
json.dump(dict(boot_id=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
               processes=result),sys.stdout,sort_keys=True)
'''

# Closed v23 derivative only: the WAMR observer bytes and its original 8-MiB bound stay intact.
WASMTIME_EXECUTABLE = WAMR_EXECUTABLE.replace(wamr.PREFIX, wamr.check_runtime.WASMTIME_PREFIX)
WASMTIME_PROCESS = WAMR_PROCESS.replace(wamr.PREFIX, wamr.check_runtime.WASMTIME_PREFIX).replace(
    'libiwasm.so', 'libwasmtime.so').replace(
    'assert 0<info.st_size<=8*1024*1024', 'assert info.st_size==15371208').replace(
    'stream.read(8*1024*1024+1)', 'stream.read(15371208+1)')
WASMER_EXECUTABLE = WAMR_EXECUTABLE.replace(wamr.PREFIX, wamr.check_runtime.WASMER_PREFIX)
WASMER_PROCESS = WAMR_PROCESS.replace(wamr.PREFIX, wamr.check_runtime.WASMER_PREFIX).replace(
    'libiwasm.so', 'libwasmer.so').replace(
    'assert 0<info.st_size<=8*1024*1024', 'assert info.st_size==42564312').replace(
    'stream.read(8*1024*1024+1)', 'stream.read(42564312+1)')
WASMEDGE_EXECUTABLE = WAMR_EXECUTABLE.replace(
    wamr.PREFIX, wamr.check_runtime.WASMEDGE_PREFIX).replace(
    'before=stamp()', "before=stamp()\n"
    "with (base/'environ').open('rb') as stream: environment=stream.read(65537)\n"
    "assert len(environment)<=65536\n"
    "assert all(not field.startswith((b'WASMEDGE_PLUGIN_PATH=',b'WASMEDGE_WASINN_PRELOAD='))\n"
    "           for field in environment.split(b'\\0'))").replace(
    'executable=link,', 'executable=link,plugin_environment_absent=True,')
WASMEDGE_PROCESS = WAMR_PROCESS.replace(wamr.PREFIX, wamr.check_runtime.WASMEDGE_PREFIX).replace(
    'libiwasm.so', 'libwasmedge.so.0').replace(
    'assert 0<info.st_size<=8*1024*1024', 'assert info.st_size==85256016').replace(
    'stream.read(8*1024*1024+1)', 'stream.read(85256016+1)')

# Only code-owned observer programs and verb vectors enter the foreground batch.
# Retain their original response shapes; tighten only the dense application log bound.
DENSE_READER = raw_trace.NATIVE.replace('0 <= s.st_size <= 4*1024*1024',
                                       '0 <= s.st_size <= 65536')
DENSE_WAMR_PROCESS = WAMR_PROCESS.replace("len(q['processes'])==10",
                                        "1<=len(q['processes'])<=8")
DENSE_NATIVE = ('READER='+repr(DENSE_READER)+'\nRUNTIME='+repr(NATIVE)+
                '\nWAMR_EXEC='+repr(WAMR_EXECUTABLE)+
                '\nWAMR_MAP='+repr(DENSE_WAMR_PROCESS)+'\n'+r'''
import base64,contextlib,io,json,os,pathlib,re,selectors,subprocess,sys,time
q=json.load(sys.stdin)
assert set(q)=={'action','pods','arm'} and q['action'] in ('bind','logs')
assert q['arm'] in ('runc-python','crun-wamr')
assert type(q['pods'])is list and 1<=len(q['pods'])<=8
assert all(type(p)is dict and set(p)=={'pod_uid','pod_name','container_id'} for p in q['pods'])
assert len({p['pod_uid'] for p in q['pods']})==len(q['pods'])
assert len({p['container_id'] for p in q['pods']})==len(q['pods'])
assert len({p['pod_name'] for p in q['pods']})==len(q['pods'])
for p in q['pods']:
 assert all(type(v)is str for v in p.values())
 assert re.fullmatch('[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}',p['pod_uid'])
 assert re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,251}[a-z0-9])?',p['pod_name'])
 assert re.fullmatch('[0-9a-f]{64}',p['container_id'])
out={'records':[]};deadline=time.monotonic()+15;remaining=1024*1024
def retain(row,stdout,stderr):
 global remaining
 row.update(stdout=base64.b64encode(stdout).decode(),stderr=base64.b64encode(stderr).decode())
 remaining-=len(stdout)+len(stderr);assert remaining>=0,'dense batch byte cap'
def external(args):
 row={'argv':['sudo','-n',*args],'input':None};out['records'].append(row)
 buffers={'stdout':bytearray(),'stderr':bytearray()};child=None;selector=selectors.DefaultSelector()
 primary=None
 try:
  assert deadline>time.monotonic() and remaining>0,'dense batch deadline/byte cap'
  child=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
   env={'PATH':'/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
        'LANG':'C','LC_ALL':'C'})
  for name in buffers:selector.register(getattr(child,name),selectors.EVENT_READ,name)
  while selector.get_map():
   budget=deadline-time.monotonic();assert budget>0,'dense batch deadline'
   for key,_ in selector.select(min(budget,.1)):
    raw=os.read(key.fileobj.fileno(),min(65536,remaining-sum(map(len,buffers.values()))+1))
    if not raw:selector.unregister(key.fileobj);continue
    buffers[key.data].extend(raw)
    assert sum(map(len,buffers.values()))<=remaining,'dense batch byte cap'
  row['returncode']=child.wait(timeout=max(.001,deadline-time.monotonic()))
 except BaseException as error:primary=error
 finally:
  errors=[]
  if child is not None:
   running=True
   try:running=child.poll()is None
   except BaseException as error:errors.append(('poll',error))
   if running:
    try:child.kill()
    except BaseException as error:errors.append(('kill',error))
    try:child.wait(timeout=3)
    except BaseException as error:errors.append(('reap',error))
   for name in buffers:
    try:getattr(child,name).close()
    except BaseException as error:errors.append((name+' close',error))
  try:selector.close()
  except BaseException as error:errors.append(('selector close',error))
  try:retain(row,bytes(buffers['stdout']),bytes(buffers['stderr']))
  except BaseException as error:errors.append(('retain',error))
  for operation,error in errors:
   row.setdefault('cleanup_errors',[]).append({'operation':operation,'type':type(error).__name__})
   if primary is None:primary=error
  if primary is not None:raise primary
 assert row['returncode']==0,'dense native command failed'
 return json.loads(buffers['stdout']) if args[-1]!='list' else None
def observe(program,request):
 assert time.monotonic()<deadline and remaining>0,'dense batch deadline/byte cap'
 row={'argv':['sudo','-n','/usr/bin/python3','-I','-B','-c',program],'input':request}
 out['records'].append(row);output=io.StringIO();previous=sys.stdin
 try:
  sys.stdin=io.StringIO(json.dumps(request))
  with contextlib.redirect_stdout(output):exec(program,{})
  row['returncode']=0
 finally:
  sys.stdin=previous;retain(row,output.getvalue().encode(),b'')
 assert time.monotonic()<deadline,'dense batch deadline'
 return json.loads(output.getvalue())
try:
 sandboxes=[];pids=[];processes={}
 if q['action']=='bind':external(['crictl','info'])
 for p in q['pods']:
  cid=p['container_id']
  if q['action']=='bind':
   container=external(['crictl','inspect','-o','json',cid]);sid=container['info']['sandboxID']
   assert re.fullmatch('[0-9a-f]{64}',sid)
   sandbox=external(['crictl','inspectp','-o','json',sid]);sandboxes.append(sid)
   for identifier in (sid,cid):external(['ctr','--address','/run/containerd/containerd.sock',
    '-n','k8s.io','containers','info',identifier])
   pid=container['info']['pid'];pids.append(pid)
   process=observe(WAMR_EXEC if q['arm']=='crun-wamr' else READER,
    {'action':'process','pid':pid})
   processes[cid]={'pid':pid,'start_ticks':process['start_ticks']}
   observe(READER,{'action':'process','pid':sandbox['info']['pid']})
  path='/var/log/pods/default_'+p['pod_name']+'_'+p['pod_uid']+'/empty/0.log'
  observe(READER,{'action':'log','path':path})
 if q['action']=='bind':
  external(['ctr','--address','/run/containerd/containerd.sock','-n','k8s.io','tasks','list'])
  observe(RUNTIME,{'action':'runtime','sandboxes':sorted(sandboxes),'binary':'','arm':q['arm'],
   'task_pids':sorted(pids),'shim_path':''})
  if q['arm']=='crun-wamr':observe(WAMR_MAP,{'processes':processes})
except BaseException as error:out['error_type']=type(error).__name__;out['detail']=str(error)[:512]
print(json.dumps(out,sort_keys=True))
''')


# Only independent, read-only CRI and ctr queries run in parallel.
_WAVE_CAPTURE = r'''
def retain(row, stdout, stderr):
    global remaining
    kept_stdout = stdout[:remaining]
    kept_stderr = stderr[:remaining - len(kept_stdout)]
    row.update(stdout=base64.b64encode(kept_stdout).decode(),
               stderr=base64.b64encode(kept_stderr).decode())
    remaining -= len(kept_stdout) + len(kept_stderr)
    if len(kept_stdout) != len(stdout) or len(kept_stderr) != len(stderr):
        row['output_truncated'] = True
        raise AssertionError('dense batch byte cap')

def external_wave(calls):
    assert 1 <= len(calls) <= 4, 'dense query wave width'
    entries = []
    selector = selectors.DefaultSelector()
    primary = None
    try:
        for index, args in enumerate(calls):
            assert deadline > time.monotonic() and remaining > 0, 'dense batch deadline/byte cap'
            row = {'argv': RECORD_ARGV, 'input': None}
            out['records'].append(row)
            buffers = {'stdout': bytearray(), 'stderr': bytearray()}
            entries.append((args, row, buffers, None))
            child = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                     'LANG': 'C', 'LC_ALL': 'C'})
            entries[index] = (args, row, buffers, child)
            for name in buffers:
                selector.register(getattr(child, name), selectors.EVENT_READ, (index, name))
        pending = 0
        while selector.get_map():
            budget = deadline - time.monotonic()
            assert budget > 0, 'dense batch deadline'
            for key, _ in selector.select(min(budget, .1)):
                index, name = key.data
                _, row, buffers, _ = entries[index]
                left = remaining - pending
                raw = os.read(key.fileobj.fileno(), min(65536, left + 1))
                if not raw:
                    selector.unregister(key.fileobj)
                    continue
                accepted = raw[:left]
                buffers[name].extend(accepted)
                pending += len(accepted)
                if len(accepted) != len(raw):
                    row['output_truncated'] = True
                    raise AssertionError('dense batch byte cap')
            receiving = {key.data[0] for key in selector.get_map().values()}
            for index, (_, row, _, child) in enumerate(entries):
                if index not in receiving:
                    status = child.poll()
                    if status not in (None, 0):
                        row['returncode'] = status
                        raise AssertionError('dense native command failed')
        for _, row, _, child in entries:
            row['returncode'] = child.wait(timeout=max(.001, deadline - time.monotonic()))
            assert row['returncode'] == 0, 'dense native command failed'
    except BaseException as error:
        primary = error
    finally:
        def failed(row, operation, error):
            nonlocal primary
            row.setdefault('cleanup_errors', []).append({
                'operation': operation, 'type': type(error).__name__})
            if primary is None:
                primary = error

        # Stop all owned children before waiting for any. One grace covers the set.
        for _, row, _, child in entries:
            if child is None:
                continue
            running = True
            try:
                running = child.poll() is None
            except BaseException as error:
                failed(row, 'poll', error)
            if running:
                try:
                    child.kill()
                except BaseException as error:
                    failed(row, 'kill', error)
        grace = time.monotonic() + 3
        for _, row, buffers, child in entries:
            if child is not None:
                try:
                    row['returncode'] = child.wait(timeout=max(.001, grace - time.monotonic()))
                except BaseException as error:
                    failed(row, 'reap', error)
                for name in buffers:
                    try:
                        getattr(child, name).close()
                    except BaseException as error:
                        failed(row, name + ' close', error)
            try:
                retain(row, bytes(buffers['stdout']), bytes(buffers['stderr']))
            except BaseException as error:
                failed(row, 'retain', error)
        try:
            selector.close()
        except BaseException as error:
            if entries:
                failed(entries[-1][1], 'selector close', error)
            elif primary is None:
                primary = error
    if primary is not None:
        raise primary'''


_STARTUP_WAVES = _WAVE_CAPTURE.replace('RECORD_ARGV', "['sudo', '-n', *args]") + r'''
    return [json.loads(buffers['stdout']) if args[-1] != 'list' else None
            for args, _, buffers, _ in entries]

def external(args):
    return external_wave([args])[0]
'''


# Wasmer may report a live task while its attempt-zero log is still empty.
# All start reads share the time left after the group's final task census.
_WASMER_START_LOG = r'''
import base64, hashlib, json, os, re, stat, sys, time
q = json.load(sys.stdin)
path = q['path']
assert q['action'] == 'log' and path.startswith('/var/log/pods/default_')
assert path.endswith('/empty/0.log') and os.path.realpath(path) == path
first = rb'\S+ stdout F Hello, World!\n'
raw = b''
fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
try:
    while True:
        s = os.fstat(fd)
        assert stat.S_ISREG(s.st_mode) and len(raw) <= s.st_size <= 65536
        current = os.pread(fd, s.st_size, 0)
        assert len(current) == s.st_size and current.startswith(raw), 'CRI log changed'
        linked = os.stat(path, follow_symlinks=False)
        assert (s.st_dev, s.st_ino) == (linked.st_dev, linked.st_ino)
        assert s.st_size <= linked.st_size <= 65536 and os.path.realpath(path) == path
        assert os.listdir(os.path.dirname(path)) == ['0.log'], 'rotated log window'
        raw = current
        left = log_deadline - time.monotonic()
        if left <= 0 or raw and not re.fullmatch(first, raw):
            assert (s.st_size, s.st_mtime_ns, s.st_ctime_ns) == (
                linked.st_size, linked.st_mtime_ns, linked.st_ctime_ns), 'unstable CRI log'
            break
        if linked.st_size == s.st_size:
            time.sleep(min(.05, left))
finally:
    os.close(fd)
# Even on expiry, retain the incomplete read. The owner requires both exact frames.
out = dict(path=path, device=s.st_dev, inode=s.st_ino, wall_ns=time.time_ns(),
           bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
           data=base64.b64encode(raw).decode())
with open('/proc/sys/kernel/random/boot_id') as f:
    out['boot_id'] = f.read().strip()
json.dump(out, sys.stdout, sort_keys=True)
'''


_STARTUP_TASKS = r'''
    sandboxes, pids = [], []
    if q['action'] == 'bind':
        external(['crictl', 'info'])
    for offset in range(0, len(q['pods']), 4):
        pods = q['pods'][offset:offset+4]
        if q['action'] == 'bind':
            cids = [pod['container_id'] for pod in pods]
            containers = external_wave([['crictl', 'inspect', '-o', 'json', cid] for cid in cids])
            sids = [row['info']['sandboxID'] for row in containers]
            assert all(re.fullmatch('[0-9a-f]{64}', sid) for sid in sids)
            assert len(set(sids)) == len(sids) and not set(sids).intersection(sandboxes)
            pauses = external_wave([['crictl', 'inspectp', '-o', 'json', sid] for sid in sids])
            calls = [['ctr', '--address', '/run/containerd/containerd.sock', '-n', 'k8s.io',
                      'containers', 'info', identifier]
                     for sid, cid in zip(sids, cids) for identifier in (sid, cid)]
            for index in range(0, len(calls), 4):
                external_wave(calls[index:index+4])
            sandboxes.extend(sids)
        for index, pod in enumerate(pods):
            if q['action'] == 'bind':
                pid = containers[index]['info']['pid']
                pids.append(pid)
                observe(READER, {'action': 'process', 'pid': pid})
                observe(READER, {'action': 'process', 'pid': pauses[index]['info']['pid']})
'''
_STARTUP_LOG = (
    "            path = '/var/log/pods/default_' + pod['pod_name'] + '_' + "
    "pod['pod_uid'] + '/empty/0.log'\n"
    "            observe(READER, {'action': 'log', 'path': path})\n"
)
_STARTUP_CENSUS = '''\
    if q['action'] == 'bind':
        external(['ctr', '--address', '/run/containerd/containerd.sock', '-n', 'k8s.io', 'tasks', 'list'])
        observe(RUNTIME, {'action': 'runtime', 'sandboxes': sorted(sandboxes), 'binary': '',
                          'arm': q['arm'], 'task_pids': sorted(pids), 'shim_path': ''})
'''


def _startup_wave_program(arm='runc-python'):
    # Keep the existing observer bytes for prior portable bundles.
    program = DENSE_NATIVE.replace("q['arm'] in ('runc-python','crun-wamr')", f"q['arm']=={arm!r}")
    start = program.index('def retain(')
    stop = program.index('def observe(', start)
    program = program[:start]+_STARTUP_WAVES+program[stop:]
    start = program.index(' sandboxes=[];pids=[];processes={}')
    stop = program.index('\nexcept BaseException as error:out[', start)
    tasks = _STARTUP_TASKS+_STARTUP_LOG+_STARTUP_CENSUS
    if arm in SHIM_ARMS:
        path = wamr.check_runtime.shim_spec(arm)['path']
        census = _STARTUP_CENSUS.replace("'shim_path': ''", f"'shim_path': {path!r}")
        tasks = _STARTUP_TASKS+census+"    for pod in q['pods']:\n"+_STARTUP_LOG
    elif arm == 'crun-wamr':
        tasks = tasks.replace('    sandboxes, pids = [], []',
                              '    sandboxes, pids, processes = [], [], {}')
        tasks = tasks.replace(
            "                observe(READER, {'action': 'process', 'pid': pid})",
            "                process = observe(WAMR_EXEC, {'action': 'process', 'pid': pid})\n"
            "                processes[cids[index]] = {'pid': pid, "
            "'start_ticks': process['start_ticks']}",
        )
        tasks += "        observe(WAMR_MAP, {'processes': processes})\n"
    program = program[:start]+tasks+program[stop:]
    if arm == 'shim-wasmer':
        # Leave one second for final digest checks, including on an incomplete read.
        program = 'START_LOG='+repr(_WASMER_START_LOG)+'\n'+program
        program = program.replace(_STARTUP_LOG, _STARTUP_LOG.replace('READER', 'START_LOG'))
        program = program.replace('exec(program,{})',
            "exec(program,{'group_digest':group_digest,'log_deadline':deadline-1})")
    return program


DENSE_STARTUP_400_NATIVE = _startup_wave_program()
DENSE_STARTUP_400_WAMR_NATIVE = _startup_wave_program('crun-wamr')


def _timed_startup_400_program():
    """Instrument the archived wave observer without changing its command records."""
    program = DENSE_STARTUP_400_NATIVE.replace(
        "q['action'] in ('bind','logs')", "q['action']=='bind'")
    program = program.replace(
        "out={'records':[]};deadline=time.monotonic()+15;remaining=1024*1024",
        "out={'records':[],'worker_monotonic_ns':[]}\n"
        "def stamp(stage): out['worker_monotonic_ns'].append([stage,time.monotonic_ns()])\n"
        "stamp('entry');deadline=time.monotonic()+15;remaining=1024*1024")
    for operand, stamp in (
            ("        external(['crictl', 'info'])", "        stamp('cri-info')"),
            ("            sandboxes.extend(sids)", "            stamp('native-'+str(offset//4))"),
            ("            observe(READER, {'action': 'log', 'path': path})",
             "        stamp('inline-'+str(offset//4))"),
            ("        external(['ctr', '--address', '/run/containerd/containerd.sock', "
             "'-n', 'k8s.io', 'tasks', 'list'])", "        stamp('tasks')"),
            ("                          'arm': q['arm'], 'task_pids': sorted(pids), "
             "'shim_path': ''})", "        stamp('runtime')")):
        program = program.replace(operand+'\n', operand+'\n'+stamp+'\n')
    return program.replace('\nprint(json.dumps(out,sort_keys=True))',
                           "\nstamp('pre-serialize')\nprint(json.dumps(out,sort_keys=True))")


DENSE_STARTUP_400_TIMED_NATIVE = _timed_startup_400_program()
DENSE_CRUN_PYTHON_NATIVE = DENSE_NATIVE.replace(
    "q['arm'] in ('runc-python','crun-wamr')", "q['arm']=='crun-python'")


def _dense_crun_native(arm, executable, mapping, template=DENSE_NATIVE):
    """Generate an exact single-arm batch while preserving historical command bytes."""
    engine = arm.removeprefix('crun-').upper()
    return (template.replace(repr(WAMR_EXECUTABLE), repr(executable))
            .replace(repr(DENSE_WAMR_PROCESS), repr(mapping))
            .replace("q['arm'] in ('runc-python','crun-wamr')", "q['arm']=='crun-wamr'")
            .replace('crun-wamr', arm)
            .replace('WAMR_EXEC', engine+'_EXEC')
            .replace('WAMR_MAP', engine+'_MAP'))


DENSE_WASMEDGE_PROCESS = WASMEDGE_PROCESS.replace("len(q['processes'])==10",
                                                "1<=len(q['processes'])<=8")
DENSE_WASMTIME_PROCESS = WASMTIME_PROCESS.replace("len(q['processes'])==10",
                                                "1<=len(q['processes'])<=8")
DENSE_WASMER_PROCESS = WASMER_PROCESS.replace("len(q['processes'])==10",
                                            "1<=len(q['processes'])<=8")
DENSE_WASMEDGE_NATIVE = _dense_crun_native(
    'crun-wasmedge', WASMEDGE_EXECUTABLE, DENSE_WASMEDGE_PROCESS)
DENSE_WASMTIME_NATIVE = _dense_crun_native(
    'crun-wasmtime', WASMTIME_EXECUTABLE, DENSE_WASMTIME_PROCESS)
DENSE_STARTUP_400_WASMTIME_NATIVE = _dense_crun_native(
    'crun-wasmtime', WASMTIME_EXECUTABLE, DENSE_WASMTIME_PROCESS,
    DENSE_STARTUP_400_WAMR_NATIVE)
DENSE_WASMER_NATIVE = _dense_crun_native('crun-wasmer', WASMER_EXECUTABLE, DENSE_WASMER_PROCESS)


# Share one task and daemon census across several four-Pod query waves. Read each
# wave's mapped inodes while the matching executable observations are still fresh.
DENSE_GROUP_RUNTIME = NATIVE.replace(
    "1<=len(q['sandboxes'])<=10", "9<=len(q['sandboxes'])<=24").replace(
    "len(q['processes'])<=30", "len(q['processes'])<=72")


# A group can reopen the same crun, library, daemon and shim many times. Keep
# each original inode open until the end of this one worker request. A second
# complete hash guards the interval. Positional reads leave shared offsets alone.
DENSE_GROUP_DIGESTS = r'''
import hashlib,stat
descriptors = contextlib.ExitStack()
held = {}
digest_reads = 0

def file_stamp(fd):
    info = os.fstat(fd)
    assert stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 256*1024*1024
    return (info.st_dev, info.st_ino, info.st_size, info.st_mode, info.st_mtime_ns, info.st_ctime_ns)

def hash_open(fd, stamp):
    assert file_stamp(fd) == stamp
    digest = hashlib.sha256()
    offset, size = 0, stamp[2]
    while offset < size:
        assert time.monotonic() < deadline, 'group hash deadline'
        block = os.pread(fd, min(65536, size-offset), offset)
        assert block, 'group file ended early'
        digest.update(block)
        offset += len(block)
    assert offset == size and not os.pread(fd, 1, size) and file_stamp(fd) == stamp
    return digest.hexdigest()

def group_digest(stream):
    global digest_reads
    assert time.monotonic() < deadline, 'group digest deadline'
    fd = stream.fileno()
    stamp = file_stamp(fd)
    key = stamp[:2]
    if key not in held:
        assert len(held) < 4, 'group file count exceeded'
        pinned = os.dup(fd)
        descriptors.callback(os.close, pinned)
        held[key] = (pinned, stamp, hash_open(pinned, stamp))
    pinned, original, digest = held[key]
    assert stamp == original == file_stamp(pinned) == file_stamp(fd), 'group file changed'
    digest_reads += 1
    return digest

def verify_group():
    for pinned, original, digest in held.values():
        assert hash_open(pinned, original) == digest, 'group digest changed'
    return digest_reads
'''


def _group_executable(program):
    return program.replace(
        'expected_hash=digest(expected);actual_hash=digest(actual)',
        'expected_hash=group_digest(expected);actual_hash=group_digest(actual)')


DENSE_GROUP_EXECUTABLE = _group_executable(WASMTIME_EXECUTABLE)
DENSE_GROUP_WAMR_EXECUTABLE = _group_executable(WAMR_EXECUTABLE)
DENSE_GROUP_WASMER_EXECUTABLE = _group_executable(WASMER_EXECUTABLE)
DENSE_GROUP_WASMEDGE_EXECUTABLE = _group_executable(WASMEDGE_EXECUTABLE)
DENSE_GROUP_WAMR_PROCESS = DENSE_WAMR_PROCESS.replace(
    'digest=hashlib.sha256(stream.read(8*1024*1024+1)).hexdigest()', 'digest=group_digest(stream)')
DENSE_GROUP_WASMTIME_PROCESS = DENSE_WASMTIME_PROCESS.replace(
    'digest=hashlib.sha256(stream.read(15371208+1)).hexdigest()', 'digest=group_digest(stream)')
DENSE_GROUP_WASMER_PROCESS = DENSE_WASMER_PROCESS.replace(
    'digest=hashlib.sha256(stream.read(42564312+1)).hexdigest()', 'digest=group_digest(stream)')
DENSE_GROUP_WASMEDGE_PROCESS = DENSE_WASMEDGE_PROCESS.replace(
    'digest=hashlib.sha256(stream.read(85256016+1)).hexdigest()', 'digest=group_digest(stream)')


def _cached_census(program):
    """Reuse daemon and shim digests within one request. Hash configured runc separately."""
    return program.replace(
        'h=hashlib.sha256()\n'
        "        for chunk in iter(lambda:stream.read(65536),b''): h.update(chunk)\n"
        '        digest=h.hexdigest()', 'digest=group_digest(stream)', 1)


DENSE_GROUP_CENSUS = _cached_census(DENSE_GROUP_RUNTIME)
DENSE_CACHED_CENSUS = _cached_census(NATIVE)


def _cached_bind(program, census):
    """Pin each observed file until the bind request has verified its contents again."""
    program = program.replace(repr(NATIVE), repr(census))
    program = program.replace('exec(program,{})', "exec(program,{'group_digest':group_digest})")
    program = program.replace("q['action'] in ('bind','logs')", "q['action']=='bind'")
    start = program.index('\ntry:\n', program.index('def observe('))
    stop = program.index('\nexcept BaseException as error:out[', start)
    body = program[start+len('\ntry:\n'):stop]
    nested = '\n'.join('    '+line for line in body.splitlines() if line)
    return (program[:start]+DENSE_GROUP_DIGESTS+"\ntry:\n    with descriptors:\n"+nested+
            "\n        reads = verify_group()\n"
            "    assert time.monotonic() < deadline, 'group close deadline'\n"
            "    out['digest_reads'] = reads"+program[stop:])


def _startup_group(program, census=DENSE_GROUP_CENSUS):
    """Apply the larger startup budget only to groups of 9–24 Pods."""
    program = program.replace("1<=len(q['pods'])<=8", "9<=len(q['pods'])<=24")
    program = program.replace("deadline=time.monotonic()+15;remaining=1024*1024",
                              "deadline=time.monotonic()+30;remaining=3*1024*1024")
    return _cached_bind(program, census)


def _mapped_startup_waves(arm, executable, process):
    """Collect each wave's mappings while its application identities are fresh."""
    program = _dense_crun_native(arm, executable, process, DENSE_STARTUP_400_WAMR_NATIVE)
    engine = arm.removeprefix('crun-').upper()
    mapping = f"        observe({engine}_MAP, {{'processes': processes}})\n"
    program = program.replace(mapping, '')
    census = "    if q['action'] == 'bind':\n        external(['ctr',"
    return program.replace(census, mapping+"        processes = {}\n"+census)


_WASMER_WAVES = _mapped_startup_waves(
    'crun-wasmer', DENSE_GROUP_WASMER_EXECUTABLE, DENSE_GROUP_WASMER_PROCESS)
_WASMEDGE_WAVES = _mapped_startup_waves(
    'crun-wasmedge', DENSE_GROUP_WASMEDGE_EXECUTABLE, DENSE_GROUP_WASMEDGE_PROCESS)
DENSE_WASMER_BIND_NATIVE = _cached_bind(_WASMER_WAVES, DENSE_CACHED_CENSUS)
DENSE_WASMEDGE_BIND_NATIVE = _cached_bind(_WASMEDGE_WAVES, DENSE_CACHED_CENSUS)
DENSE_STARTUP_400_WASMER_GROUP = _startup_group(_WASMER_WAVES)
DENSE_STARTUP_400_WASMEDGE_GROUP = _startup_group(_WASMEDGE_WAVES)
DENSE_STARTUP_400_WAMR_GROUP = _startup_group(_mapped_startup_waves(
    'crun-wamr', DENSE_GROUP_WAMR_EXECUTABLE, DENSE_GROUP_WAMR_PROCESS))
DENSE_STARTUP_400_WASMTIME_GROUP = _startup_group(_mapped_startup_waves(
    'crun-wasmtime', DENSE_GROUP_EXECUTABLE, DENSE_GROUP_WASMTIME_PROCESS))
DENSE_STARTUP_400_PYTHON_GROUP = _startup_group(DENSE_STARTUP_400_TIMED_NATIVE)
DENSE_CRUN_PYTHON_BIND_NATIVE = _startup_wave_program('crun-python').replace(
    "q['action'] in ('bind','logs')", "q['action']=='bind'")


def _dense_shim_runtime(arm, shim_path):
    """Keep the original host-shim checks, charging only relevant candidate rows."""
    program = NATIVE[:NATIVE.index('        sys.exit(0)')]
    admission = (
        "assert set(q)=={'action','arm','sandboxes','binary','task_pids','shim_path'}\n"
        f"assert q['action']=='runtime' and q['arm']=={arm!r} and q['binary']==''\n"
        f"assert q['shim_path']=={shim_path!r}\n"
        "assert type(q['sandboxes']) is list and type(q['task_pids']) is list\n"
        "assert len(q['task_pids'])==len(q['sandboxes'])\n"
        "assert all(type(pid) is int and pid>0 for pid in q['task_pids'])\n"
        "assert len(set(q['task_pids']))==len(q['task_pids'])"
    )
    program = program.replace('q=json.load(sys.stdin)', 'q=json.load(sys.stdin)\n'+admission)
    program = program.replace("1<=len(q['sandboxes'])<=10", "1<=len(q['sandboxes'])<=8")
    start = program.index('                if len(candidates)>=32:')
    end = program.index("                if bound: row['reason']", start)
    return program[:start]+'''                namespace=os.readlink(base/'ns/pid')
                host=namespace==os.readlink('/proc/1/ns/pid')
                with (base/'cmdline').open('rb') as stream: raw=stream.read(16385)
                args=[x.decode(errors='backslashreplace') for x in raw[:16384].split(b'\\0') if x]
                sid=(args[args.index('-id')+1] if args.count('-id')==1 and
                     args.index('-id')+1<len(args) else None)
                ambiguous=(host and executable==q['shim_path'] and not bound and
                           (len(raw)>16384 or not sid or not re.fullmatch('[0-9a-f]{64}',sid)))
                if not bound and sid not in q['sandboxes'] and not ambiguous: continue
                if ambiguous or len(candidates)>=32: truncated=True
                if len(candidates)>=32: continue
                row=dict(pid=pid,start_ticks=ticks(pid),executable=executable,
                         pid_namespace=namespace,host_pid_namespace=host,bound_task_pid=bound,
                         argv=args,argv_truncated=len(raw)>16384,sandbox_id=sid)
                candidates.append(row)
'''+program[end:]


def _dense_shim_observers(arm):
    """Use one exact shim route and bound retained output even on failure."""
    path = wamr.check_runtime.shim_spec(arm)['path']
    native_runtime = _dense_shim_runtime(arm, path)
    program = (DENSE_NATIVE.replace("q['arm'] in ('runc-python','crun-wamr')",
                                    f"q['arm']=={arm!r}")
        .replace(repr(NATIVE), repr(native_runtime))
        .replace("'shim_path':''", f"'shim_path':{path!r}"))
    start = program.index('def retain(')
    stop = program.index('def external(', start)
    retain = _STARTUP_WAVES.split('def external_wave(', 1)[0]
    return native_runtime, program[:start]+retain+program[stop:]


DENSE_SHIM_WASMTIME_RUNTIME, DENSE_SHIM_WASMTIME_NATIVE = _dense_shim_observers('shim-wasmtime')
DENSE_SHIM_WASMER_RUNTIME, DENSE_SHIM_WASMER_NATIVE = _dense_shim_observers('shim-wasmer')
DENSE_SHIM_WASMEDGE_RUNTIME, DENSE_SHIM_WASMEDGE_NATIVE = _dense_shim_observers('shim-wasmedge')

# A shim and its application share the executable, but each task keeps its
# own process identity. Read the CRI logs after the final live census.
DENSE_SHIM_READER = DENSE_READER.replace(
    "h = hashlib.sha256()\n"
    "        for chunk in iter(lambda: f.read(65536), b''):\n"
    "            h.update(chunk)", "digest = group_digest(f)"
).replace("executable_sha256=h.hexdigest()", "executable_sha256=digest")
_SHIM_RUNTIMES = {'shim-wasmtime': DENSE_SHIM_WASMTIME_RUNTIME,
                  'shim-wasmer': DENSE_SHIM_WASMER_RUNTIME,
                  'shim-wasmedge': DENSE_SHIM_WASMEDGE_RUNTIME}
_SHIM_WAVES = {arm: _startup_wave_program(arm).replace(repr(DENSE_READER),
                                                      repr(DENSE_SHIM_READER))
               for arm in SHIM_ARMS}
_SHIM_CENSUS = {arm: _cached_census(program) for arm, program in _SHIM_RUNTIMES.items()}
_SHIM_GROUP_CENSUS = {
    arm: program.replace("1<=len(q['sandboxes'])<=8", "9<=len(q['sandboxes'])<=24")
                .replace("len(candidates)>=32", "len(candidates)>=48")
    for arm, program in _SHIM_CENSUS.items()}
_CACHED_BIND = {'crun-wasmer': DENSE_WASMER_BIND_NATIVE,
                'crun-wasmedge': DENSE_WASMEDGE_BIND_NATIVE,
                **{arm: _cached_bind(_SHIM_WAVES[arm], _SHIM_CENSUS[arm]) for arm in SHIM_ARMS}}
_STARTUP_GROUPS = {
    'crun-wamr': DENSE_STARTUP_400_WAMR_GROUP,
    'crun-wasmtime': DENSE_STARTUP_400_WASMTIME_GROUP,
    'crun-wasmer': DENSE_STARTUP_400_WASMER_GROUP,
    'crun-wasmedge': DENSE_STARTUP_400_WASMEDGE_GROUP,
    'runc-python': DENSE_STARTUP_400_PYTHON_GROUP,
    'crun-python': _startup_group(DENSE_CRUN_PYTHON_BIND_NATIVE),
    **{arm: _startup_group(_SHIM_WAVES[arm], _SHIM_GROUP_CENSUS[arm]) for arm in SHIM_ARMS}}

# A live shim task can precede its application's first CRI frames. Observe all
# current task identities first and retain the same one exact log read per Pod.
_DENSE_CRI_LOG = ("  path='/var/log/pods/default_'+p['pod_name']+'_'+p['pod_uid']+'/empty/0.log'\n"
                  "  observe(READER,{'action':'log','path':path})\n")
DENSE_SHIM_WASMER_BIND_NATIVE = (
    DENSE_SHIM_WASMER_NATIVE
    .replace("q['action'] in ('bind','logs')", "q['action']=='bind'")
    .replace(_DENSE_CRI_LOG, '')
    .replace("except BaseException as error:out['error_type']",
             " for p in q['pods']:\n"+_DENSE_CRI_LOG+"except BaseException as error:out['error_type']")
)
# Only the first memory binding can wait for output. The post-window check
# must find the original file and both frames immediately.
DENSE_SHIM_WASMER_MEMORY_BIND_NATIVE = (
    'START_LOG='+repr(_WASMER_START_LOG)+'\n'+DENSE_SHIM_WASMER_BIND_NATIVE
    .replace(_DENSE_CRI_LOG, _DENSE_CRI_LOG.replace('READER', 'START_LOG'))
    .replace('exec(program,{})', "exec(program,{'log_deadline':deadline-1})")
)


def require(condition, message):
    """Fail closed while retaining raw native evidence through the caller."""
    if not condition:
        raise ValueError('R12 control: '+message)


def worker_metrics(kube, exact_worker, deadline, *, baseline,
                   poll_seconds=NODE_METRICS_RETRY_SECONDS, pause=None):
    """Keep the one-worker R12 cadence and return its raw NodeMetrics row."""
    return read_worker_metrics(kube, (exact_worker,), deadline, retry_missing=baseline,
                               poll_seconds=poll_seconds, pause=pause)[exact_worker]


def planned_scope(experiment, plan):
    """Admit the reviewed first control before deployment or workload effects."""
    selection = experiment.benchmark
    require(selection is not None and selection.descriptor.name == 'wasm_memory',
            'expected wasm_memory benchmark')
    resolve_options(selection.config, 'wasm_memory', 'config')
    provider = experiment.provider.config
    require(experiment.provider.descriptor.name == 'qemu' and provider.get('cpu_pin') is True
            and provider.get('delete_on_exit') is True and provider.get('guest_release') == '22.04'
            and not provider.get('netperf', False)
            and not experiment.infrastructure.network.emulation
            and experiment.run.required_prior_phase is None
            and not experiment.run.prepare_for_resume,
            'requires fresh pinned Jammy QEMU without emulation/netperf')
    resources = experiment.infrastructure.resources
    require(len(resources) == 2 and all(vm.tier == 'cloud' and vm.spec.cores == 8
            and vm.spec.memory_gb == 100 and vm.spec.cpu_quota == 1 for vm in resources),
            'requires two 8-core/100-GiB cloud guests')
    controller, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'controller')
    worker, = (vm.vm_id for vm in resources if vm.tags.get('role') == 'worker')
    software, = (row for row in experiment.software if row.descriptor.name == 'kube_kata')
    addon_arm = selection.config['arm'] != 'runc-python'
    wasm_arm = selection.config['arm'] not in ('runc-python', 'crun-python')
    addons = tuple(row for row in experiment.software if row.descriptor.name == 'wasm_runtime')
    require(len(experiment.software) == (2 if addon_arm else 1)
            and len(addons) == (1 if addon_arm else 0), 'selected runtime addon differs')
    if addon_arm:
        expected = addon_keys(selection.config['arm'])
        require(addons[0].assigned_vm_ids == software.assigned_vm_ids
                and set(addons[0].config) == expected,
                'Wasm addon arm or exact provider assignment differs')
    require(software.descriptor.name == 'kube_kata' and software.config['runtime'] == 'runc'
            and software.config['runtime_filesystem'] == 'overlayfs'
            and software.config['kube_version'] == 'v1.27.0'
            and software.config['kube_deployment'] == 'pod'
            and software.config['cache_worker'] is True
            and 'resource_metrics' in software.config
            and set(software.assigned_vm_ids) == set(selection.assigned_vm_ids)
            == {controller, worker},
            'requires the maintained runc/overlayfs cohort and explicit resource metrics')
    metrics_option = software.config['resource_metrics']
    arm = selection.config['arm']
    count = selection.config['pods']
    memory = selection.config['pass'] == 'memory'
    dense_memory = memory and count in (100, 400)
    scoped_startup_100 = not memory and count == 100 and arm in DENSE_STARTUP_100_ARMS
    capture_count = r12_capture_pods(metrics_option)
    metrics_error = f'{arm} requires stock Metrics Server or exact private capture for this case'
    if memory and (count == 100 or arm in WARMUP_MEMORY_ARMS):
        expected_metrics = {'kubelet_insecure_tls': True}
        if count == 10 and capture_count == 10:
            expected_metrics['r12_selection_capture'] = True
        if count == 100 and capture_count == 100:
            expected_metrics[metrics_producer.DENSE_OPTION] = True
        require(canonical_json(metrics_option) == canonical_json(expected_metrics), metrics_error)
    if not memory and (count == 400 or scoped_startup_100):
        require(metrics_option == {'kubelet_insecure_tls': True},
                f'{count}-Pod startup requires the exact stock Metrics Server scope')
    if capture_path(metrics_option) is not None:
        require(memory and count == capture_count and private_memory_supported(arm, count),
                metrics_error)
    if dense_memory or count == 400 or scoped_startup_100:
        require(software.config.get('pod_capacity') == {'max_pods': 500, 'node_cidr_prefix': 22}
                and not metrics_option.get('r12_selection_capture'),
                'dense workload requires the 500-Pod /22 cohort and its admitted Metrics Server')
    phase, = (phase for phase in plan.phases if phase.phase == 'benchmark')
    entry, = phase.actions
    require(plan.targets == experiment.run.targets and 'benchmark' in plan.targets
            and entry.owner.kind == ModuleKind.BENCHMARK and entry.owner.id == selection.id
            and entry.owner_type == 'wasm_memory'
            and isinstance(entry.action, ModuleInvocation)
            and entry.action.participant_capability is None
            and set(entry.action.vm_ids) == {controller, worker}, 'unexpected invocation ownership')
    image, = phase.images
    owner = 'benchmark.stage:'+selection.id
    pin = selection.config['image_pins']['worker']
    require(image.owner == owner and image.role == 'worker' and image.target_vm_ids == (worker,)
            and image.platform == ('wasi/wasm' if wasm_arm else 'linux/amd64')
            and image.source_ref == pin['source_ref']
            and image.expected_config_digest == pin['config_digest'], 'unexpected image binding')
    return owner, controller, worker, {'worker': image}


def preflight(prepared):
    """Use the normal trusted runtime dispatcher."""
    planned_scope(prepared.experiment, prepared.plan)


def job(name, labels, worker, reference, *, arm='runc-python', count=10, memory=False):
    """Preserve the startup requests/hold; bound the maintained exact-count Job."""
    counts = (memory_densities if memory else startup_densities)(arm)
    require(type(count) is int and count in counts, 'unsupported Job density')
    request = {'apiVersion': 'batch/v1', 'kind': 'Job',
        'metadata': {'name': name, 'namespace': 'default', 'labels': labels},
        'spec': {'parallelism': count, 'completions': count, 'backoffLimit': 0,
            'activeDeadlineSeconds': 300, 'template': {'metadata': {'labels': labels}, 'spec': {
                'restartPolicy': 'Never', 'affinity': {'nodeAffinity': {
                    'requiredDuringSchedulingIgnoredDuringExecution': {'nodeSelectorTerms': [{
                        'matchFields': [{'key': 'metadata.name', 'operator': 'In',
                                         'values': [worker]}]}]}}},
                'containers': [{'name': 'empty', 'image': reference, 'imagePullPolicy': 'Never',
                    'resources': {'requests': {'cpu': '15m', 'memory': '200Mi'}},
                    'env': [{'name': 'SLEEP_TIME', 'value': '60'}]}]}}}}
    require(arm in STARTUP_ARMS, 'unknown startup arm')
    if arm in SHIM_ARMS:
        request['spec']['template']['spec']['runtimeClassName'] = wamr.check_runtime.shim_spec(
            arm)['class']
    if arm in MAPPED_CRUN_ARMS:
        template = request['spec']['template']
        template['metadata']['annotations'] = {'module.wasm.image/variant': 'compat-smart'}
        template['spec']['runtimeClassName'] = arm
    if arm == 'crun-python':
        request['spec']['template']['spec']['runtimeClassName'] = arm
    if memory:
        if count != 10:
            request['spec']['activeDeadlineSeconds'] = (
                DENSE_400_JOB_SECONDS if count == 400 else DENSE_MEMORY_JOB_SECONDS)
        container = request['spec']['template']['spec']['containers'][0]
        container.pop('resources')
        container['env'][0]['value'] = '6000'
    return request


def check_oci_hold(environment, seconds, label):
    """Match the exact hold on the launched task, including duplicate assignments."""
    require(isinstance(environment, list) and all(isinstance(value, str) for value in environment)
            and [value for value in environment if value.partition('=')[0] == 'SLEEP_TIME']
            == [f'SLEEP_TIME={seconds}'], label+' OCI hold differs')


def check_crun_options(info, arm):
    """Match the saved runc options against the selected crun wrapper."""
    wrapper = wamr.check_runtime.crun_spec(arm)['wrapper'].encode()
    options = info['Runtime']['Options']
    require(isinstance(options, dict) and set(options) == {'type_url', 'value'}
            and options['type_url'] == 'containerd.runc.v1.Options'
            and isinstance(options['value'], str) and len(options['value']) <= 256,
            'native crun Runtime.Options framing differs')
    # Field 6, wire 2: BinaryName. Field 9, wire 0: SystemdCgroup=true. No other fields.
    require(len(wrapper) < 128 and base64.b64decode(options['value'], validate=True)
            == b'\x32'+bytes([len(wrapper)])+wrapper+b'\x48\x01',
            'native crun saved BinaryName/SystemdCgroup differs')


def cri_lifetime(record, sandbox, handler):
    """Keep the original CRI generation distinct from application log timing."""
    app, pod = record['status'], sandbox['status']
    created = analysis.timestamp(app['createdAt'])
    started = analysis.timestamp(app['startedAt'])
    ready = analysis.timestamp(pod['createdAt'])
    require(pod['runtimeHandler'] == sandbox['info']['runtimeHandler'] == handler,
            'sandbox runtime handler differs')
    require(0 < ready <= created <= started and app['finishedAt'] == '0001-01-01T00:00:00Z'
            and type(app['exitCode']) is int and app['exitCode'] == 0,
            'active CRI application lifetime differs')
    return {'sandbox_created_ns': ready, 'created_ns': created, 'started_ns': started}

def _python_route_commands(selected):
    """Keep the saved native route probes on their original privilege paths."""
    binary = selected['prefix']+'/bin/crun'
    environment = ('/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', 'LANG=C', 'LC_ALL=C',
                   'LD_BIND_NOW=1', 'LD_LIBRARY_PATH='+selected['prefix']+'/lib')
    return (('sudo', '-n', 'cat', selected['wrapper']),
            ('sudo', '-n', 'sha256sum', binary),
            (*environment, selected['wrapper'], '--version'),
            (*environment, '/usr/bin/ldd', '-r', binary))


_ROUTE_LIMIT = 64*1024


def _python_route_pins(selected):
    """Use the same wrapper bytes and version prefix on worker and owner."""
    wrapper = wamr.check_runtime.WRAPPER_BYTES.replace(
        wamr.PREFIX.encode(), selected['prefix'].encode())
    version = 'crun version '+selected['version']+'\ncommit: '+selected['commit']+'\n'
    return wrapper, version


def _python_route_program():
    """Launch as the guest login user. Only wrapper and digest reads use sudo."""
    selected = wamr.check_runtime.crun_spec('crun-python')
    commands = _python_route_commands(selected)
    wrapper, version = _python_route_pins(selected)
    return f'''
import base64, json, os, re, selectors, subprocess, sys, time
commands = {commands!r}
deadline = time.monotonic()+15
remaining = {_ROUTE_LIMIT}
out = {{'records': []}}
''' + _WAVE_CAPTURE.replace('RECORD_ARGV', 'list(args)') + f'''
def read(args):
    external_wave([args])
    row = out['records'][-1]
    assert not row['stderr'], 'unexpected route probe stderr'
    return base64.b64decode(row['stdout'], validate=True)

try:
    assert os.geteuid() != 0 and os.getuid() != 0, 'route probes require a normal user'
    request = json.load(sys.stdin)
    assert set(request) == {{'bind_sha256'}}
    assert re.fullmatch('[0-9a-f]{{64}}', request['bind_sha256'])
    out.update(request)
    wrapper = read(commands[0])
    assert wrapper == {wrapper!r}, 'native crun wrapper differs'
    binary = read(commands[1]).decode().split()
    assert binary == {[selected['sha256'], commands[1][-1]]!r}, 'native crun binary differs'
    version = read(commands[2]).decode()
    assert version.startswith({version!r}) and '+WASM:wamr' in version, 'crun version differs'
    read(commands[3])
    assert time.monotonic() < deadline, 'route probe deadline'
except BaseException as error:
    out['error_type'] = type(error).__name__
    out['detail'] = str(error)[:256]
print(json.dumps(out, sort_keys=True))
'''


CRUN_PYTHON_ROUTE = _python_route_program()


def check_live_tasks(tasks, processes, sandbox_processes):
    """Match each observed process to exactly one current running containerd task."""
    require(tasks and tasks[0].split() == ['TASK', 'PID', 'STATUS'], 'task list header differs')
    task_rows = [row.split() for row in tasks[1:] if row.strip()]
    require(not set(processes) & set(sandbox_processes), 'application/sandbox task ID overlap')
    all_tasks = {**processes, **sandbox_processes}
    require(len({row['host_pid'] for row in all_tasks.values()}) == len(all_tasks),
            'duplicate application/sandbox task PID')
    for cid, process in all_tasks.items():
        matches = [row for row in task_rows if row[0] == cid]
        require(matches, 'current containerd task missing')
        require(len(matches) == 1, 'duplicate current containerd task')
        task = matches[0]
        require(len(task) == 3, 'current containerd task row malformed')
        require(task[1] == str(process['host_pid']), 'current containerd task PID differs')
        require(task[2] == 'RUNNING', 'current containerd task is not running')
    return all_tasks


def check_runtime(record, boot, sandboxes, *, arm='runc-python', task_pids=frozenset(),
                  sandbox_processes=None):
    """Bind current runtime daemons and the selected shim's shared sandbox task handles."""
    label = {'shim-wasmer': 'Wasmer', 'shim-wasmedge': 'WasmEdge'}.get(arm, 'Wasmtime')
    if arm in SHIM_ARMS:
        census = record.get('shim_census', {})
        require(set(record['shims']) == sandboxes
                and not census.get('missing_sandboxes')
                and not census.get('duplicate_sandboxes') and not census.get('truncated'),
                f'{label} shim census incomplete, duplicate or truncated; '
                'see retained native stdout candidates')
    require(record['boot_id'] == boot and set(record['shims']) == sandboxes,
            'runtime boot/sandbox set differs')
    require(arm in SHIM_ARMS or (
            Path(record['runc']['path']).is_absolute()
            and re.fullmatch('[0-9a-f]{64}', record['runc']['sha256'])
            and record['runc']['version'].startswith('runc version ')), 'runc binary differs')
    processes = [record['containerd'], *record['shims'].values()]
    require(len({row['pid'] for row in processes}) == len(processes), 'duplicate runtime PID')
    require(not {row['pid'] for row in processes} & task_pids, 'runtime/task PID overlap')
    for row in processes:
        require(isinstance(row['pid'], int) and not isinstance(row['pid'], bool) and row['pid'] > 0
                and isinstance(row['start_ticks'], int) and not isinstance(row['start_ticks'], bool)
                and row['start_ticks'] > 0
                and re.fullmatch('[0-9a-f]{64}', row['sha256']), 'invalid runtime process')
    require(Path(record['containerd']['executable']).name == 'containerd', 'containerd differs')
    for sid, shim in record['shims'].items():
        argv = shim['argv']
        spec = (wamr.check_runtime.shim_spec(arm)
                if arm in SHIM_ARMS else None)
        binary_matches = (shim['executable'] == spec['path']
                          and shim['sha256'] == spec['sha256']
                          and shim.get('host_pid_namespace') is True
                          if arm in SHIM_ARMS else
                          Path(shim['executable']).name == 'containerd-shim-runc-v2')
        require(binary_matches
                and argv.count('-id') == 1 and argv.count('-namespace') == 1
                and argv[argv.index('-id')+1] == sid
                and argv[argv.index('-namespace')+1] == 'k8s.io', 'shim runtime/SID differs')
        if arm in SHIM_ARMS:
            require(sandbox_processes is not None and set(sandbox_processes) == sandboxes,
                    f'{label} sandbox task handle set differs')
            task = sandbox_processes[sid]
            require(task['boot_id'] == boot and task['host_pid'] == shim['pid']
                    and task['start_ticks'] == shim['start_ticks']
                    and task['executable_sha256'] == shim['sha256']
                    and task['executable'] == shim['executable'],
                    f'{label} shim does not match the current sandbox task handle')


def check_shim_candidates(native, pods, applications, sandboxes):
    """Match both sides of each shim sandbox to the final live process census."""
    expected = {}
    for pod in pods.values():
        sid = pod['sandbox_id']
        shim = native['shims'][sid]
        task = applications[pod['container_id']]
        argv = [shim['executable'], '-namespace', 'k8s.io', '-id', sid, '-address', CONTAINERD]
        command = ('\0'.join(argv)+'\0').encode()
        require(shim['argv'] == argv
                and task['cmdline_sha256'] == sandboxes[sid]['cmdline_sha256']
                == hashlib.sha256(command).hexdigest(), 'Wasm shim command line differs')
        expected['selected', sid] = (shim['pid'], shim['start_ticks'])
        expected['bound-task-pid', sid] = (task['host_pid'], task['start_ticks'])
    for row in native['shim_census']['candidates']:
        sid = row['sandbox_id']
        reason = row['reason']
        generation = expected.pop((reason, sid), None)
        require(type(row['pid']) is int and type(row['start_ticks']) is int
                and generation == (row['pid'], row['start_ticks']),
                'Wasm shim candidate generation differs')
        shim = native['shims'][sid]
        require(row['host_pid_namespace'] is (reason == 'selected')
                and row['bound_task_pid'] is (reason == 'bound-task-pid')
                and row['executable'] == shim['executable']
                and row['argv_truncated'] is False and row['argv'] == shim['argv'],
                'Wasm shim candidate identity differs')
    require(not expected, 'Wasm shim candidate missing')


def check_wamr_executable(record, *, arm='crun-wamr'):
    """Bind the observed executable, including a detached bind root, to the pinned inode."""
    selected = wamr.check_runtime.crun_spec(arm)
    if arm == 'crun-wasmedge':
        require(record.get('plugin_environment_absent') is True,
                'WasmEdge current process plugin override differs')
    path = selected['prefix']+'/bin/crun'
    proof = record['executable_file']
    require(record['executable'] in (path, '/') and proof['readlink_after'] == record['executable']
            and proof['installed_path'] == path
            and record['executable_sha256'] == proof['installed_sha256']
            == selected['sha256'], 'Wasm crun process executable differs')
    stamp = {key: record[key] for key in ('boot_id', 'host_pid', 'namespace_pid',
                                        'start_ticks', 'cgroup', 'cmdline_sha256')}
    require(proof['process_before'] == stamp == proof['process_after'],
            'WAMR process identity changed during executable observation')
    files = [proof[key] for key in ('actual_before', 'actual_after',
                                    'installed_before', 'installed_after',
                                    'actual_current', 'installed_current')]
    require(all(row == files[0] for row in files), 'WAMR executable file identity changed')
    info = files[0]
    fields = ('device', 'inode', 'bytes', 'mode', 'mtime_ns', 'ctime_ns')
    require(all(isinstance(info[key], int) and not isinstance(info[key], bool) and info[key] >= 0
                for key in fields)
        and info['inode'] > 0 and info['bytes'] == selected['bytes']
        and stat.S_ISREG(info['mode']), 'WAMR executable file identity differs')


def check_wamr_processes(record, processes, boot, *, arm='crun-wamr'):
    """Require the pinned engine inode for every exact live workload process."""
    selected = wamr.check_runtime.crun_spec(arm)
    require(record['boot_id'] == boot and set(record['processes']) == set(processes),
            'WAMR mapped process set/boot differs')
    for cid, row in record['processes'].items():
        process = processes[cid]
        require(type(row['pid']) is int and type(row['start_ticks']) is int
                and row['pid'] == process['host_pid']
                and row['start_ticks'] == process['start_ticks']
                and row['library_sha256'] == selected['library_sha256']
                and row['library_path'] == selected['prefix']+'/lib/'+selected['library']
                and isinstance(row['mapped_inode'], int)
                and not isinstance(row['mapped_inode'], bool) and row['mapped_inode'] > 0
                and isinstance(row['mapped_device'], int)
                and not isinstance(row['mapped_device'], bool) and row['mapped_device'] >= 0,
                'WAMR mapped library/process identity differs')


def resource_observation(node, pods, free, worker, names):
    """Preserve quantity strings and scrape windows; these are discrete query observations."""
    require(node['metadata']['name'] == worker, 'metrics worker differs')
    selected = {}
    def usage(record):
        values = record['usage']
        require(set(values) == {'cpu', 'memory'}
                and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:n|u|m)?', values['cpu'])
                and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:Ki|Mi|Gi|Ti|K|M|G|T)?',
                                 values['memory']), 'invalid native metrics quantity')
    usage(node)
    require(isinstance(node['timestamp'], str) and bool(node['timestamp'])
            and isinstance(node['window'], str) and bool(node['window']), 'metrics window missing')
    for row in pods['items']:
        name = row['metadata']['name']
        if name not in names:
            continue
        require(name not in selected and row['metadata']['namespace'] == 'default'
                and bool(row['timestamp']) and bool(row['window']), 'duplicate/invalid Pod metrics')
        container, = row['containers']
        require(container['name'] == 'empty', 'metrics container differs')
        usage(container)
        selected[name] = row
    require(set(selected) == names, 'current Pod metrics coverage missing')
    memory, = (line.split()[1:] for line in free.decode('ascii').splitlines()
               if line.startswith('Mem:'))
    require(len(memory) == 6 and all(value.isdecimal() for value in memory),
            'invalid free byte output')
    return {'node_metrics': node, 'pod_metrics': selected, 'free_memory_bytes': int(memory[2]),
            'continuous_coverage': False, 'clock_qualified': False,
            'scope': ('discrete queries; scrape windows may precede collection; '
                      'no per-Pod memory claim')}


def advancing_metrics(observations, names):
    """Require distinct advancing producer samples without assuming wall-clock alignment."""
    for name in [None, *sorted(names)]:
        records = [row['node_metrics'] if name is None else row['pod_metrics'][name]
                   for row in observations]
        stamps = [analysis.timestamp(row['timestamp']) for row in records]
        require(len(set(stamps)) >= 2 and stamps == sorted(stamps),
                'missing advancing Node/Pod Metrics samples')
        identities = {}
        for stamp, record in zip(stamps, records):
            # Metrics can wrap an unchanged scrape in a newly created response.
            identity = memory_clock.metric_identity(record)
            require(stamp not in identities or identities[stamp] == identity,
                    'conflicting duplicate Metrics source identity')
            identities[stamp] = identity


def dense_start(file, raw):
    """Bind the first application marker to its exact CRI file, line and timestamp."""
    markers = [(number, line) for number, line in enumerate(raw.splitlines(), 1)
               if line.split(b' ', 3)[-1] == b'Hello, World!']
    require(len(markers) == 1, 'dense application Start is ambiguous')
    number, line = markers[0]
    return {'file': file, 'file_sha256': analysis.sha(raw),
            'line': number, 'raw_sha256': analysis.sha(line),
            'cri_start_ns': analysis.timestamp(line.split(b' ', 1)[0].decode()),
            'clock_qualified': False}


def running_container(pod):
    """Distinguish a live application from a Pod whose phase still lags termination."""
    states = pod['status'].get('containerStatuses', [])
    return (pod['status']['phase'] == 'Running' and len(states) == 1
            and set(states[0]['state']) == {'running'}
            and isinstance(states[0]['state']['running'], dict))


@dataclass
class _Run:  # pylint: disable=too-many-instance-attributes,too-many-public-methods,method-hidden
    directory: Path
    deployment: Deployment
    controller: GuestBinding
    worker: GuestBinding
    reference: str
    config_digest: str
    arm: str = 'runc-python'
    runtime_owner: str | None = None
    count: int = 10
    memory: bool = False
    membership: memory_membership.Capture | None = None
    artifacts: dict = field(default_factory=dict)
    uid: str | None = None
    attempted: bool = False
    pod_uids: dict = field(default_factory=dict)
    cri: dict = field(default_factory=dict)
    nodes: dict = field(default_factory=dict)
    proof: dict | None = None
    cleanup_rebind: dict | None = None
    cleanup_rebind_incomplete: bool = False
    cleanup_rebind_artifact: Optional[str] = None
    serial: int = 0
    completed: int = 0
    started: int = 0
    native_bytes: int = 0
    native_byte_limit: int = NATIVE_BYTE_LIMIT
    producer_serial: int = 0
    producer_bytes: int = 0
    dense_producer: bool = False
    dense_batches: list = field(default_factory=list)
    startup_400_timings: list = field(default_factory=list)
    dense_starts: dict = field(default_factory=dict)
    startup_logs: dict = field(default_factory=dict)
    observed_containers: dict = field(default_factory=dict)
    terminated_pods: set = field(default_factory=set)
    dense_processes: set = field(default_factory=set)
    dense_idle_empty: int | None = None
    dense_cleanup_started: bool = False
    dense_cleanup_deadline: Optional[float] = None
    command_ledger_bytes: int = 0
    deadline: float = field(default_factory=lambda: time.monotonic()+600)

    @property
    def name(self):
        """One invocation, one exact Job name."""
        return 'r12-'+self.directory.name

    @property
    def labels(self):
        """Select only the unique invocation, never a latest/name-prefix scan."""
        return {'io.continuum.run': self.directory.name, 'io.continuum.procedure': 'wasm-memory'}

    @property
    def dense_memory(self):
        """Select the bounded development memory path for the exact dense case."""
        return (self.memory and self.count in (100, 400)
                and self.count in memory_densities(self.arm))

    @property
    def dense_with_warmup(self):
        """Select the seven arms with the original warmup and native binding protocol."""
        return self.dense_memory and self.arm in WARMUP_MEMORY_ARMS

    @property
    def worker_metrics_warmup(self):
        """Require worker presence before starting the idle clock."""
        return self.memory and (self.count == 100 or self.arm in WARMUP_MEMORY_ARMS)

    @property
    def paced_dense_cleanup(self):
        """Bound full worker inventory and process sweeps within the cleanup reserve."""
        return self.dense_with_warmup or (self.dense_memory and self.count == 100)

    @property
    def dense_startup_400(self):
        """Select the bounded 400-Pod startup development routes."""
        return not self.memory and self.count == 400 and self.arm in STARTUP_ARMS

    @property
    def scoped_startup_100(self):
        """Select a 100-Pod startup cohort with exact route and cleanup custody."""
        return not self.memory and self.count == 100 and self.arm in DENSE_STARTUP_100_ARMS

    @property
    def wasmedge_startup_100(self):
        """Use four-Pod waves within the ordinary eight-Pod binding budget."""
        return self.scoped_startup_100 and self.arm in ('crun-wasmedge', 'shim-wasmedge')

    @property
    def cached_bind_waves(self):
        """Share file reads even on short batches for the larger runtimes."""
        return (self.wasmedge_startup_100
                or self.dense_with_warmup and self.arm.endswith('-wasmedge')
                or self.dense_startup_400 and self.arm in _CACHED_BIND)

    @property
    def scoped_startup_native(self):
        """Require complete native ownership for these exact startup cohorts."""
        return self.scoped_startup_100 or (
            self.dense_startup_400 and self.arm != 'runc-python')

    @property
    def startup_bind_limit(self):
        """Keep larger live groups confined to the arm's exact startup400 observer."""
        return 24 if self.dense_startup_400 else 8

    @property
    def dense_400(self):
        """Apply the separate native bounds for the admitted 400-Pod workloads."""
        return self.dense_startup_400 or (self.dense_memory and self.count == 400)

    @property
    def native_command_limit(self):
        """Leave the 400-Pod route enough native calls to prove guarded cleanup."""
        if self.dense_400:
            reserve = (ADDON_400_CLEANUP_COMMANDS if self.arm != 'runc-python'
                       else DENSE_400_CLEANUP_COMMANDS)
            return DENSE_400_COMMANDS - (0 if self.dense_cleanup_started else reserve)
        return NATIVE_COMMAND_LIMIT

    @property
    def dense_recheck_seconds(self):
        """Allow both native passes to scale without changing the sampled interval."""
        return DENSE_400_RECHECK_SECONDS if self.dense_400 else DENSE_MEMORY_RECHECK_SECONDS

    @property
    def request(self):
        """Use the same immutable request for apply and every continuity check."""
        return job(self.name, self.labels, shared._hostname(self.worker), self.reference,
                   arm=self.arm, count=self.count, memory=self.memory)

    def _write(self, path, raw, *, append=False):
        with (self.directory/path).open('ab' if append else 'wb') as stream:
            stream.write(raw)

    def _read(self, path):
        return (self.directory/path).read_bytes()

    def _capture(self, guest, arguments, payload, timeout, **transport):
        argv = ['/usr/bin/ssh', *scoped_ssh_options(self.deployment.known_hosts), '-T', '-i',
                str(self.deployment.ssh_key), '--',
                guest_login_name(guest.name)+'@'+guest.ip, shlex.join(arguments)]
        return execution.capture(argv, payload, timeout, **transport)

    def _pause(self, seconds):
        time.sleep(seconds)

    def _stamp(self):
        return time.monotonic_ns()

    def _submission_clock(self, *, closing):
        if closing:
            stamp = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            return owner_boot(), stamp
        return owner_boot(), time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)

    def record_protocol(self, options):
        """Pin the selected procedure and its qualification limits."""
        label = {'crun-wamr': 'Wamr', 'shim-wasmtime': 'Wasmtime',
                 'crun-wasmtime': 'CrunWasmtime', 'crun-wasmer': 'CrunWasmer',
                 'crun-wasmedge': 'CrunWasmEdge', 'crun-python': 'CrunPython',
                 'shim-wasmer': 'Wasmer', 'shim-wasmedge': 'WasmEdge',
                 'runc-python': 'PythonRunc'}[self.arm]
        prefix = 'R12Dense' if self.dense_memory else 'R12'
        procedure = 'MemoryDevelopmentPilot' if self.memory else 'StartupControl'
        self.save('protocol.json', canonical_json({'kind': prefix+label+procedure,
            'options': options, 'preparation': 'verified pre-pull only; no warmup workload',
            'job_change': (f'explicit completions={self.count}/backoffLimit=0; '
                           'no historical workqueue equivalence'),
            'cohort': ('maintained corrected Kubernetes derivative; '
                       'not historical runtime binaries')}))
        self.save('qualification.json', canonical_json({'functional_control_only': True,
            'clock_qualified': False, 'scientific_qualified': False, 'matrix_qualified': False,
            'memory_window_qualified': False, 'historical_equivalence': False,
            'continuous_coverage': False}))

    def pre_pull(self):
        """Check the selected worker image before taking a baseline."""
        self.command(self.worker, ('sudo', '-n', 'crictl', 'pull', self.reference), timeout=120)
        inspected = analysis.decode(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'inspecti', '-o', 'json', self.reference)))
        check_cri_image(inspected, self.reference, self.config_digest)
        return inspected

    def save(self, name, raw, *, producer=False, stream_limit=NATIVE_STREAM_LIMIT):
        """Retain bounded original bytes before interpreting native responses."""
        if self.dense_400 and name in ('running.json', 'loaded.json'):
            stream_limit = DENSE_400_LIST_LIMIT
        require(name not in self.artifacts and len(raw) <= stream_limit,
                'native receipt bound exceeded')
        if producer:
            self.account_producer_bytes(len(raw), summary=name == metrics_producer.DENSE_ROLE)
        else:
            require(self.native_bytes+len(raw) <= self.native_byte_limit,
                    'native receipt bound exceeded')
            self.native_bytes += len(raw)
        self._write('benchmark/'+name, raw)
        self.artifacts[name] = 'benchmark/'+name
        return raw

    def account_producer_bytes(self, size, *, summary=False):
        """Reserve producer-only artifact capacity before storing private bytes."""
        limit = metrics_producer.BYTE_LIMIT
        if self.dense_producer:
            limit = (metrics_producer.DENSE_400_BYTE_LIMIT if self.dense_400
                     else metrics_producer.DENSE_BYTE_LIMIT)
            if not summary:
                limit -= metrics_producer.DENSE_RESERVE
        require(self.producer_bytes+size <= limit,
                'Metrics producer receipt bound exceeded')
        self.producer_bytes += size

    def command(self, guest, arguments, *, payload=None, timeout=30, producer=False):
        """Use existing capture and preserve raw streams/status before strict validation."""
        if producer:
            require(self.producer_serial < metrics_producer.COMMAND_LIMIT,
                    'producer command count exceeded')
            self.producer_serial += 1
            name, ledger = f'producer-command-{self.producer_serial:04d}', 'producer-commands.jsonl'
        else:
            require(self.serial < self.native_command_limit, 'command count exceeded')
            self.serial += 1
            name, ledger = f'command-{self.serial:04d}', 'commands.jsonl'

        def record_result(code, failure=None):
            row = {'receipt': name, 'vm_id': guest.vm_id, 'argv': list(arguments),
                   'returncode': code}
            if failure is not None:
                row['capture_failure'] = str(failure)[:256]
                if not producer:
                    row['timeout_seconds'] = limit_seconds
            record = canonical_json(row)+b'\n'
            if producer:
                self.account_producer_bytes(len(record))
            elif self.dense_400:
                require(self.command_ledger_bytes+len(record) <= DENSE_400_LEDGER_LIMIT
                        and self.native_bytes+len(record) <= self.native_byte_limit,
                        'dense command ledger bound exceeded')
                self.command_ledger_bytes += len(record)
                self.native_bytes += len(record)
            path = 'benchmark/'+ledger
            self._write(path, record, append=True)
            self.artifacts[ledger] = path

        remaining = self.deadline-time.monotonic()
        require(remaining > 0, 'native work deadline expired')
        if payload is not None:
            self.save(name+'.stdin', payload, producer=producer)
        transport = {}
        stdout = {'producer': producer}
        if producer and self.dense_producer:
            transport['stream_limit'] = NATIVE_STREAM_LIMIT
            if (tuple(arguments) == metrics_producer.PREFIX_COMMAND and payload is not None
                    and (not self.dense_400 or guest == self.worker)):
                prefix_limit = (metrics_producer.DENSE_400_PREFIX_LIMIT if self.dense_400
                                else metrics_producer.DENSE_PREFIX_LIMIT)
                limit = prefix_limit+4097
                transport['stdout_limit'] = limit
                stdout['stream_limit'] = limit
        elif self.dense_400:
            transport['stream_limit'] = NATIVE_STREAM_LIMIT
            owned = ','.join(key+'='+value for key, value in sorted(self.labels.items()))
            grouped = (self.startup_bind_limit > 8 and guest == self.worker and tuple(
                arguments) == ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                               _STARTUP_GROUPS[self.arm]))
            if grouped or (guest == self.controller and tuple(arguments) == (*memory_clock.KUBE,
                    'get', 'pods', '-l', owned, '-o', 'json')):
                transport['stdout_limit'] = DENSE_400_LIST_LIMIT
                stdout['stream_limit'] = DENSE_400_LIST_LIMIT
            if (guest == self.controller and tuple(arguments) == (*memory_clock.KUBE,
                    'get', '--raw', memory_clock.METRICS_PODS)):
                transport['stdout_limit'] = DENSE_400_METRICS_LIMIT
                stdout['stream_limit'] = DENSE_400_METRICS_LIMIT
        limit_seconds = min(timeout, remaining)
        timing = None
        timed_python = (self.dense_startup_400 and self.arm == 'runc-python'
                        and tuple(arguments[:-1]) == (
                            'sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c')
                        and arguments[-1] in (DENSE_STARTUP_400_TIMED_NATIVE,
                                              DENSE_STARTUP_400_PYTHON_GROUP))
        if self.startup_400_timings and not producer and guest == self.worker and timed_python:
            timing = self.startup_400_timings[-1]
            timing.update(receipt=name, capture_failure=False, capture_begin_ns=self._stamp())
        try:
            try:
                code, output, error = self._capture(
                    guest, arguments, payload, limit_seconds, **transport)
            finally:
                if timing is not None:
                    timing['capture_end_ns'] = self._stamp()
        except execution.CaptureFailure as failure:
            if timing is not None:
                timing['capture_failure'] = True
            # Keep each available stream and the original failure, even at a receipt limit.
            try:
                record_result(None, failure)
            except (OSError, ValueError) as error:
                failure.add_note(f'{ledger} unavailable: {error}')
            for suffix, raw, options in (('.stdout', failure.stdout, stdout),
                                          ('.stderr', failure.stderr, {'producer': producer})):
                try:
                    self.save(name+suffix, raw, **options)
                except (OSError, ValueError) as error:
                    failure.add_note(f'{name}{suffix} unavailable: {error}')
            if timing is not None:
                timing['post_capture_receipts_end_ns'] = self._stamp()
            raise
        if producer:
            record_result(code)
        self.save(name+'.stdout', output, **stdout)
        self.save(name+'.stderr', error, producer=producer)
        if not producer:
            record_result(code)
        if timing is not None:
            timing['post_capture_receipts_end_ns'] = self._stamp()
        require(type(code) is int and code == 0, 'native command failed')
        if error:
            if guest.vm_id == self.controller.vm_id and arguments[0] == '/usr/bin/kubectl':
                accepted = accept_kubectl_trace_stderr(error)
            else:
                accepted = guest.vm_id == self.worker.vm_id and kata._ctr_registry_warnings(
                    arguments, error)
            require(accepted, 'unexpected native stderr')
        return output

    def kube(self, *arguments, payload=None, timeout=30):
        """Controller API calls share the current guest binding and bounded capture."""
        return self.command(self.controller, ('/usr/bin/kubectl', '--namespace=default',
                            '--request-timeout=10s', *arguments), payload=payload, timeout=timeout)

    def check_job(self, record):
        """Bind the successful create UID before accepting any readback or deletion."""
        metadata, wanted = record['metadata'], self.request['spec']
        require(shared._uid(metadata.get('uid')) and metadata['name'] == self.name
                and metadata.get('namespace') == 'default'
                and shared._matches_labels(metadata, self.labels)
                and self.uid in (None, metadata['uid']), 'foreign Job UID')
        for key in ('completions', 'parallelism', 'backoffLimit', 'activeDeadlineSeconds'):
            require(type(record['spec'].get(key)) is int and record['spec'][key] == wanted[key],
                    'Job protocol differs')
        actual, expected = record['spec']['template']['spec'], wanted['template']['spec']
        require(not any(actual.get(key) for key in ('nodeName',
                    'initContainers', 'volumes', 'hostNetwork', 'hostPID', 'hostIPC'))
                and actual.get('runtimeClassName') == expected.get('runtimeClassName')
                and record['spec']['template']['metadata'].get('annotations', {})
                == self.request['spec']['template']['metadata'].get('annotations', {})
                and not actual.get('securityContext') and actual['restartPolicy'] == 'Never'
                and actual['affinity'] == expected['affinity'] and len(actual['containers']) == 1,
                'Job scheduling differs')
        container = actual['containers'][0]
        require(all(container.get(key) == value for key, value in expected['containers'][0].items())
                and (not self.memory or not container.get('resources'))
                and not any(container.get(key) for key in
                            ('command', 'args', 'envFrom', 'lifecycle', 'volumeMounts',
                             'securityContext')),
                'Job workload differs')
        return record

    def get_job(self):
        """Read only this exact name and refuse replacement."""
        raw = self.kube('get', 'job', self.name, '--ignore-not-found', '-o', 'json')
        return self.check_job(analysis.decode(raw)) if raw.strip() else None

    def job_completions(self, record, *, active=None):
        """Accept controller lag, never a failure or completion before live binding."""
        require(record is not None and not record['metadata'].get('deletionTimestamp'),
                'owned Job disappeared/deleting')
        state = record.get('status', {})
        require(isinstance(state, dict), 'invalid Job status')
        succeeded = state.get('succeeded', 0)
        running = state.get('active', 0)
        failed = state.get('failed', 0)
        conditions = state.get('conditions', [])
        require(type(failed) is int and failed == 0, 'owned Job disappeared/failed')
        require(type(running) is int and 0 <= running <= self.count
                and (active is None or running == active), 'Job active count differs')
        require(isinstance(conditions, list), 'invalid Job conditions')
        for row in conditions:
            require(isinstance(row, dict) and isinstance(row.get('type'), str)
                    and row.get('status') in ('True', 'False', 'Unknown'),
                    'invalid Job condition')
            if row['status'] == 'True':
                require(row['type'] not in ('Failed', 'FailureTarget'),
                        'owned Job disappeared/failed')
                if row['type'] in ('Complete', 'SuccessCriteriaMet'):
                    require(not self.memory and len(self.cri) == self.count,
                            'Job finished before live binding')
        require(type(succeeded) is int and 0 <= succeeded <= (0 if self.memory else len(self.cri)),
                'Job completions exceed live bindings or have invalid type')
        require(running + succeeded <= self.count, 'Job counts exceed requested Pods')
        return succeeded

    def _active_state(self, pod, states):
        uid = pod['metadata']['uid']
        phase = pod['status']['phase']
        if phase == 'Pending':
            require(uid not in self.observed_containers and uid not in self.cri
                    and all(set(row.get('state', {})) <= {'waiting'} for row in states),
                    'Pending Pod already ran')
        if phase not in ('Running', 'Succeeded'):
            return
        require(pod['spec'].get('nodeName') == shared._hostname(self.worker)
                and len(states) == 1 and re.fullmatch('containerd://[0-9a-f]{64}',
                                                       states[0].get('containerID', '')),
                'container or worker differs')
        container = states[0]['containerID']
        require(self.observed_containers.setdefault(uid, container) == container,
                'first container ID changed')
        if self.memory:
            require(running_container(pod), 'memory application left Running')
        elif running_container(pod):
            require(uid not in self.terminated_pods, 'terminated startup container ran again')
        else:
            # Pod phase can lag a clean termination while the final Job count catches up.
            self.check_completion(pod)
            self.terminated_pods.add(uid)

    def check_pods(self, rows, *, deleting=False):
        """Retain all first-observed UIDs and reject replacement or additional attempts."""
        require(isinstance(rows, list) and len(rows) <= self.count and self.uid is not None,
                'unexpected Pod set')
        observed = {}
        wanted = self.request['spec']['template']['spec']
        for pod in rows:
            metadata, spec = pod['metadata'], pod['spec']
            name, uid = metadata['name'], metadata['uid']
            controllers = [ref for ref in metadata.get('ownerReferences', [])
                           if ref.get('controller') is True]
            require(shared._uid(uid) and uid not in observed.values()
                    and name not in observed and shared._matches_labels(metadata, self.labels)
                    and metadata.get('namespace') == 'default' and len(controllers) == 1
                    and controllers[0].get('kind') == 'Job'
                    and controllers[0].get('name') == self.name
                    and controllers[0].get('uid') == self.uid
                    and self.pod_uids.get(name) in (None, uid), 'foreign/replaced Pod UID')
            require(spec.get('nodeName') in (None, shared._hostname(self.worker))
                    and spec.get('runtimeClassName') == wanted.get('runtimeClassName')
                    and metadata.get('annotations', {}).get('module.wasm.image/variant')
                    == ('compat-smart' if self.arm in MAPPED_CRUN_ARMS else None)
                    and (self.arm == 'runc-python'
                         or 'run.oci.handler' not in metadata.get('annotations', {}))
                    and spec.get('restartPolicy') == 'Never'
                    and spec.get('affinity') == wanted['affinity'] and len(spec['containers']) == 1
                    and not spec.get('initContainers') and kata.service_account_projection(spec),
                    'Pod scheduling differs')
            if self.arm == 'crun-python':
                require('module.wasm.image/variant' not in metadata.get('annotations', {}),
                        'native crun Pod has a Wasm annotation')
            require(not any(spec.get(key) for key in
                            ('hostNetwork', 'hostPID', 'hostIPC', 'securityContext')),
                    'Pod isolation differs')
            container = spec['containers'][0]
            require(all(container.get(key) == value
                        for key, value in wanted['containers'][0].items())
                    and (not self.memory or not container.get('resources'))
                    and not any(container.get(key) for key in ('command', 'args', 'envFrom',
                                     'lifecycle', 'securityContext')), 'Pod workload differs')
            states = pod.get('status', {}).get('containerStatuses', [])
            require(isinstance(states, list) and len(states) <= 1, 'extra container status')
            if states:
                state, = states
                require(state['name'] == 'empty' and type(state['restartCount']) is int
                        and state['restartCount'] == 0,
                        'container restart or name differs')
                waiting = state.get('state', {}).get('waiting')
                require(not waiting or waiting.get('reason') in
                        ('ContainerCreating', 'PodInitializing'), 'container waiting error')
                bound = self.cri.get(uid)
                require(bound is None or state.get('containerID') ==
                        'containerd://'+bound['container_id'], 'current container ID changed')
            if not deleting:
                require(not metadata.get('deletionTimestamp'), 'owned Pod deleting')
                require(not states or not states[0].get('lastState'), 'prior container state')
                self._active_state(pod, states)
            observed[name] = uid
        if not deleting:
            require(set(self.pod_uids.items()) <= set(observed.items()), 'owned Pod disappeared')
        require(len(set(self.pod_uids) | set(observed)) <= self.count,
                'additional Pod attempts')
        self.pod_uids.update(observed)
        if not deleting and any(pod.get('status', {}).get('phase') not in
                                ('Pending', 'Running', 'Succeeded') for pod in rows):
            primary = ValueError('R12 control: Pod failed or unknown')
            try:
                self.failed_pod_diagnostics(rows)
            except Exception as error:  # pylint: disable=broad-exception-caught
                primary.add_note('Failed Pod diagnostic persistence: '+str(error)[:1024])
            raise primary
        return rows

    def failed_pod_diagnostics(self, rows):
        """Observe one admitted failed attempt; each outcome stays independent of the fatal."""
        if 'failed-pod-diagnostics.json' in self.artifacts:
            return
        selected = None
        for pod in sorted(rows, key=lambda row: (row['metadata']['name'], row['metadata']['uid'])):
            states = pod.get('status', {}).get('containerStatuses', [])
            if (pod['status'].get('phase') != 'Failed' or len(states) != 1
                or pod['spec'].get('nodeName') != shared._hostname(self.worker)):
                continue
            state, = states
            cid = state.get('containerID')
            terminal = state.get('state', {}).get('terminated')
            if (isinstance(cid, str) and re.fullmatch('containerd://[0-9a-f]{64}', cid)
                and isinstance(terminal, dict) and terminal
                and terminal.get('containerID', cid) == cid):
                selected = pod, cid.removeprefix('containerd://')
                break
        if selected is None:
            return
        pod, cid = selected
        uid, name = pod['metadata']['uid'], pod['metadata']['name']
        path = '/var/log/pods/default_'+name+'_'+uid+'/empty/0.log'
        diagnostic = {'pod_uid': uid, 'pod_name': name, 'api_container_id': cid,
                      'inspect': {'verified': False},
                      'log': {'captured': False, 'path': path,
                              'binding': 'worker boot, admitted Pod UID and attempt-zero path'}}
        deadline = self.deadline
        self.deadline = min(deadline, time.monotonic()+12)
        try:
            try:
                record = analysis.decode(self.command(self.worker,
                    ('sudo', '-n', 'crictl', 'inspect', '-o', 'json', cid)))['status']
                require(record['id'] == cid and record['state'] == 'CONTAINER_EXITED'
                        and record['metadata'] == {'name': 'empty', 'attempt': 0}
                        and isinstance(record['metadata']['attempt'], int)
                        and not isinstance(record['metadata']['attempt'], bool)
                        and record['labels'].get('io.kubernetes.pod.uid') == uid
                        and record['labels'].get('io.kubernetes.pod.namespace') == 'default'
                        and record['imageRef'] in (self.reference, self.config_digest)
                        and record['logPath'] == path, 'failed CRI application identity differs')
                diagnostic['inspect']['verified'] = True
            except Exception as error:  # pylint: disable=broad-exception-caught
                diagnostic['inspect']['error'] = type(error).__name__+': '+str(error)[:1024]
            try:
                self.application_log(pod, stage='failed')
                diagnostic['log']['captured'] = True
            except Exception as error:  # pylint: disable=broad-exception-caught
                diagnostic['log']['error'] = type(error).__name__+': '+str(error)[:1024]
        finally:
            self.deadline = deadline
        self.save('failed-pod-diagnostics.json', canonical_json(diagnostic))

    def pods(self, *, deleting=False):
        """The label query is followed by exact ownership/spec/attempt checks."""
        selector = ','.join(key+'='+value for key, value in sorted(self.labels.items()))
        rows = analysis.decode(self.kube('get', 'pods', '-l', selector, '-o', 'json'))['items']
        return self.check_pods(rows, deleting=deleting)

    def application_log(self, pod, *, stage='completed'):
        """Read the exact current UID/attempt-zero CRI log, preserving its framing."""
        path = '/var/log/pods/default_'+pod['metadata']['name']+'_'+pod['metadata']['uid']
        path += '/empty/0.log'
        wasmer_start = (self.arm == 'shim-wasmer' and stage == 'started'
                        and (self.dense_startup_400 or self.dense_with_warmup))
        reader = _WASMER_START_LOG if wasmer_start else raw_trace.NATIVE
        row = analysis.decode(self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', reader),
            payload=canonical_json({'action': 'log', 'path': path})))
        raw = base64.b64decode(row['data'], validate=True)
        require(row['boot_id'] == self.nodes[self.worker.vm_id]['boot_id'] and row['path'] == path
                and type(row['bytes']) is int and row['bytes'] == len(raw)
                and row['sha256'] == hashlib.sha256(raw).hexdigest(),
                'application CRI log identity differs')
        self.save(pod['metadata']['uid']+'.'+stage+'.application.cri', raw)
        messages = raw_trace.cri_messages(raw)
        self.save(pod['metadata']['uid']+'.'+stage+'.application.log', messages)
        if stage in ('started', 'completed', 'after'):
            self.check_startup_log(pod['metadata']['uid'], stage, row, raw)
            return messages.decode().split('\n')[:-1]
        return messages.decode().splitlines()

    def check_startup_log(self, uid, stage, row, raw):
        """The two original stdout frames must survive in the same attempt-zero file."""
        lines = raw.splitlines(keepends=True)
        require(len(lines) == (3 if stage == 'completed' else 2)
                and all(line.split(b' ', 3)[1:3] == [b'stdout', b'F'] for line in lines),
                'startup CRI frames differ')
        device, inode = analysis.integer(row.get('device')), analysis.integer(row.get('inode'))
        require(device > 0 and inode > 0, 'startup log file identity differs')
        identity = (device, inode, analysis.sha(b''.join(lines[:2])))
        if stage == 'started':
            require(uid not in self.startup_logs and all(
                prior[:2] != identity[:2] for prior in self.startup_logs.values()),
                'duplicate startup log')
            self.startup_logs[uid] = identity
        else:
            require(self.startup_logs.get(uid) == identity, 'startup log file or prefix changed')

    def create_job(self):
        """Keep a confirmed UID for cleanup even when the closing clock read fails."""
        payload = canonical_json(self.request)
        if not self.memory:
            boot, before = self._submission_clock(closing=False)
        self.attempted = True
        raw = self.owned_job_command('create', 'create', '-f', '-', '-o', 'json', payload=payload)
        created = self.check_job(analysis.decode(raw))
        self.uid = created['metadata']['uid']
        self.job_completions(created)
        if not self.memory:
            current, after = self._submission_clock(closing=True)
            require(current == boot, 'submission owner boot changed')
            receipt = {'job_uid': self.uid, 'owner_before_ns': before, 'owner_after_ns': after,
                       'clock': 'CLOCK_MONOTONIC_RAW', 'owner_boot_id': boot,
                       'clock_qualified': False, 'request_sha256': analysis.sha(payload)}
            if self.count in startup_clock.DENSITIES:
                receipt['command'] = f'command-{self.serial:04d}'
            self.save('submission.json', canonical_json(receipt))
        return created

    def execute(self):
        """Require all ten current containers concurrently Running before native binding."""
        if self.dense_memory:
            self.execute_dense_memory()
            return
        if self.count != 10:
            self.execute_dense()
            return
        require(self.get_job() is None, 'Job already exists')
        selector = ','.join(key+'='+value for key, value in sorted(self.labels.items()))
        prior = analysis.decode(self.kube('get', 'pods', '-l', selector, '-o', 'json'))
        require(prior['items'] == [], 'preexisting labelled Pods')
        self.create_job()
        self.deadline = min(self.deadline, time.monotonic()+300)
        deadline = self.deadline
        while time.monotonic() < deadline:
            self.job_completions(self.get_job())
            rows = self.pods()
            if len(rows) == 10 and all(map(running_container, rows)):
                break
            require(not any(pod['status']['phase'] == 'Succeeded' for pod in rows),
                    'container finished before ten concurrent Running Pods')
            self._pause(1)
        else:
            raise TimeoutError('Ten concurrent Running Pods were not observed')
        self.save('running.json', canonical_json(rows))
        self.bind(rows)
        if self.memory:
            self.started = 10
            self.execute_memory()
            return
        loaded = self.pods()
        require(len(loaded) == 10 and all(map(running_container, loaded)),
                'loaded Pod membership/concurrency differs')
        self.snapshot('loaded')
        loaded = self.pods()
        require(len(loaded) == 10 and all(map(running_container, loaded)),
                'loaded observation straddled container completion')
        while time.monotonic() < deadline:
            record = self.get_job()
            succeeded = self.job_completions(record)
            rows = self.pods()
            if (succeeded == len(rows) == self.count
                    and all(pod['status']['phase'] == 'Succeeded' for pod in rows)):
                break
            self._pause(1)
        else:
            raise TimeoutError('Ten initial containers did not complete')
        for pod in rows:
            goodbye = ('Goodbye, World! #WASM-RUST'
                       if self.arm not in ('runc-python', 'crun-python')
                       else 'Goodbye, World!')
            require(self.application_log(pod) == ['Hello, World!', 'Sleeping for 60 seconds',
                                                 goodbye], 'application markers differ')
        final = self.pods()
        require(len(final) == self.count and all(pod['status']['phase'] == 'Succeeded'
                for pod in final), 'terminal Pod set changed after reading logs')
        self.completed = 10
        self.save('completed.json', canonical_json({'job': record, 'pods': rows}))

    def dense_capacity(self):
        """Admit the capacity allowance and current IPv4/slot allocation before create."""
        name = shared._hostname(self.worker)
        nodes = (self.node_identities() if self.dense_memory else
                 analysis.decode(self.kube('get', 'nodes', '-o', 'json'))['items'])
        node, = (row for row in nodes if row['metadata']['name'] == name)
        assigned = [row for row in analysis.decode(self.kube('get', 'pods', '--all-namespaces',
                    '-o', 'json'))['items'] if row['spec'].get('nodeName') == name]
        memory = self.command(self.worker, ('cat', '/proc/meminfo')).decode()
        basis = ({'conservative_per_pod_allowance': {'cpu': '15m', 'memory': '200Mi'},
                  'declared_workload_requests': {}} if self.dense_memory
                 else {'cpu_per_pod': '15m', 'memory_per_pod': '200Mi'})
        self.save('dense-capacity.json', canonical_json({'node': node, 'assigned_pods': assigned,
            'meminfo': memory, 'requested_pods': self.count, **basis,
            'scope': 'admission headroom; no memory-window claim'}))
        require(self.nodes[self.worker.vm_id] == {'node_uid': node['metadata']['uid'],
            'boot_id': node['status']['nodeInfo']['bootID']}, 'capacity Node/boot changed')
        active = [row for row in assigned if row.get('status', {}).get('phase')
                  not in ('Succeeded', 'Failed')]
        require(any(row['metadata'].get('labels', {}).get('app') == 'flannel'
                and row['status'].get('phase') == 'Running' and any(
                    condition['type'] == 'Ready' and condition['status'] == 'True'
                    for condition in row['status'].get('conditions', [])) for row in active),
                'current worker Ready Flannel is missing')
        pool = ipaddress.IPv4Network(node['spec']['podCIDR'], strict=True)
        require(node['spec'].get('podCIDRs', [str(pool)]) == [str(pool)],
                'dense worker requires one current IPv4 pool')
        consumers = [row for row in assigned if not row['spec'].get('hostNetwork', False)]
        for pod in consumers:
            addresses = pod.get('status', {}).get('podIPs', [])
            if not addresses and pod.get('status', {}).get('podIP'):
                addresses = [{'ip': pod['status']['podIP']}]
            require(len(addresses) <= 1 and all(ipaddress.IPv4Address(row['ip']) in pool
                    for row in addresses), 'current worker Pod IP is outside its pool')
        require(pool.num_addresses-3-len(consumers) >= self.count,
                'insufficient current IPv4 PodCIDR headroom')
        allocated = node['status']['allocatable']
        if self.dense_startup_400 or self.scoped_startup_100:
            require(int(allocated['pods']) == 500 and pool.prefixlen == 22,
                    'dense worker does not expose the admitted 500-Pod /22 capacity')
        require(int(allocated['pods'])-len(active) >= self.count,
                'insufficient current worker Pod slots')
        totals = {'cpu': positive_quantity('15m')*self.count,
                  'memory': positive_quantity('200Mi')*self.count}
        def quantity(value):
            return 0 if str(value) == '0' else positive_quantity(str(value))
        for pod in active:
            spec = pod['spec']
            for resource in totals:
                regular = sum(quantity(container.get('resources', {}).get('requests', {}).get(
                    resource, '0')) for container in spec['containers'])
                initial = max([quantity(container.get('resources', {}).get('requests', {}).get(
                    resource, '0')) for container in spec.get('initContainers', [])] or [0])
                totals[resource] += max(regular, initial)+quantity(
                    spec.get('overhead', {}).get(resource, '0'))
        require(all(positive_quantity(allocated[key]) >= value for key, value in totals.items()),
                'insufficient current allocatable CPU/memory request headroom')
        available, = re.findall(r'^MemAvailable:\s+([0-9]+) kB$', memory, re.MULTILINE)
        require(int(available)*1024 >= positive_quantity('200Mi')*self.count,
                'insufficient current available memory for dense requests')
        if self.dense_400:
            conditions = {row['type']: row['status'] for row in node['status']['conditions']}
            require(all(conditions.get(key) == value for key, value in
                        {'Ready': 'True', 'DiskPressure': 'False', 'PIDPressure': 'False'}.items()),
                    '400-Pod worker Ready/disk/PID pressure differs')
            raw = self.command(self.worker, dense_capacity.COMMAND)
            self.save('dense-worker-headroom.json', raw)
            task_floor = ({'tasks_per_pod': ADDON_400_TASKS_PER_POD}
                          if self.arm != 'runc-python' else {})
            dense_capacity.validate(analysis.decode(raw), self.count, **task_floor)

    def dense_capture(self, rows, action, *, after=False):
        """One bounded physical command; validators consume its retained replies exactly once."""
        require((self.scoped_startup_native or self.dense_with_warmup
                 or self.arm in DENSE_ARMS and (self.count == 100 or self.dense_400))
                and 1 <= len(rows) <= (self.startup_bind_limit if action == 'bind' else 8),
                'dense native batch outside selected scope')
        grouped = len(rows) > 8
        require(action in ('bind', 'logs'), 'unknown dense batch action')
        pods = []
        for row in rows:
            states = row['status'].get('containerStatuses', [])
            require(len(states) == 1, 'dense current container status missing')
            identifier = states[0].get('containerID')
            require(isinstance(identifier, str) and re.fullmatch(
                'containerd://[0-9a-f]{64}', identifier), 'dense current container ID missing')
            pods.append({'pod_uid': row['metadata']['uid'], 'pod_name': row['metadata']['name'],
                         'container_id': identifier.removeprefix('containerd://')})
        observer = {
            'crun-python': DENSE_CRUN_PYTHON_NATIVE,
            'shim-wasmtime': DENSE_SHIM_WASMTIME_NATIVE,
            'shim-wasmer': (DENSE_SHIM_WASMER_BIND_NATIVE if action == 'bind'
                            else DENSE_SHIM_WASMER_NATIVE),
            'shim-wasmedge': DENSE_SHIM_WASMEDGE_NATIVE,
            'crun-wasmedge': DENSE_WASMEDGE_NATIVE,
            'crun-wasmtime': DENSE_WASMTIME_NATIVE,
            'crun-wasmer': DENSE_WASMER_NATIVE}.get(self.arm, DENSE_NATIVE)
        cached = grouped or self.cached_bind_waves and action == 'bind'
        if grouped:
            observer = _STARTUP_GROUPS[self.arm]
        elif cached:
            observer = _CACHED_BIND[self.arm]
        elif (self.dense_with_warmup and self.arm == 'shim-wasmer'
              and action == 'bind' and not after):
            observer = DENSE_SHIM_WASMER_MEMORY_BIND_NATIVE
        elif self.dense_startup_400:
            if self.arm == 'crun-wamr':
                observer = DENSE_STARTUP_400_WAMR_NATIVE
            elif self.arm == 'crun-wasmtime':
                observer = DENSE_STARTUP_400_WASMTIME_NATIVE
            elif self.arm == 'runc-python':
                observer = (DENSE_STARTUP_400_TIMED_NATIVE if action == 'bind'
                            else DENSE_STARTUP_400_NATIVE)
            elif self.arm == 'crun-python' and action == 'bind':
                observer = DENSE_CRUN_PYTHON_BIND_NATIVE
        raw = self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', observer),
            payload=canonical_json({'action': action, 'pods': pods, 'arm': self.arm}),
            timeout=35 if grouped else 20)
        serial = self.serial
        document = analysis.decode(raw)
        require('error_type' not in document and isinstance(document['records'], list)
                and 1 <= len(document['records']) <= (192 if grouped else 64),
                'dense native batch incomplete')
        records, consumed = document['records'], set()
        observers = {raw_trace.NATIVE: DENSE_READER, WAMR_PROCESS: DENSE_WAMR_PROCESS,
                     WASMEDGE_PROCESS: DENSE_WASMEDGE_PROCESS,
                     WASMTIME_PROCESS: DENSE_WASMTIME_PROCESS,
                     WASMER_PROCESS: DENSE_WASMER_PROCESS}
        shim_runtime = _SHIM_RUNTIMES.get(self.arm)
        if cached:
            # One daemon plus each shim. Mapped arms also read two crun paths and
            # one library per task. The Wasm shims read both task executables.
            per_pod = 4 if self.arm in MAPPED_CRUN_ARMS else 3 if shim_runtime else 1
            require(type(document.get('digest_reads')) is int
                    and document['digest_reads'] == 1+len(rows)*per_pod,
                    'group digest coverage differs')
            observers[NATIVE] = DENSE_GROUP_CENSUS if grouped else DENSE_CACHED_CENSUS
            if self.arm == 'crun-wamr':
                observers[WAMR_EXECUTABLE] = DENSE_GROUP_WAMR_EXECUTABLE
                observers[WAMR_PROCESS] = DENSE_GROUP_WAMR_PROCESS
            elif self.arm == 'crun-wasmtime':
                observers[WASMTIME_EXECUTABLE] = DENSE_GROUP_EXECUTABLE
                observers[WASMTIME_PROCESS] = DENSE_GROUP_WASMTIME_PROCESS
            elif self.arm == 'crun-wasmer':
                observers[WASMER_EXECUTABLE] = DENSE_GROUP_WASMER_EXECUTABLE
                observers[WASMER_PROCESS] = DENSE_GROUP_WASMER_PROCESS
            elif self.arm == 'crun-wasmedge':
                observers[WASMEDGE_EXECUTABLE] = DENSE_GROUP_WASMEDGE_EXECUTABLE
                observers[WASMEDGE_PROCESS] = DENSE_GROUP_WASMEDGE_PROCESS
            elif shim_runtime:
                observers[NATIVE] = (_SHIM_GROUP_CENSUS if grouped else _SHIM_CENSUS)[self.arm]
                observers[raw_trace.NATIVE] = DENSE_SHIM_READER
        elif shim_runtime:
            observers[NATIVE] = shim_runtime
        remaining = (3 if grouped else 1)*1024*1024
        def command(guest, arguments, *, payload=None, **_kwargs):
            nonlocal remaining
            expected = list(arguments)
            expected[-1] = observers.get(expected[-1], expected[-1])
            request = canonical_json(analysis.decode(payload) if payload is not None else None)
            matches = [index for index, row in enumerate(records)
                       if row['argv'] == expected and canonical_json(row['input']) == request]
            require(guest == self.worker and len(matches) == 1 and matches[0] not in consumed,
                    'dense native command identity missing/ambiguous/reused')
            consumed.add(matches[0])
            row = records[matches[0]]
            require(set(row) == {'argv', 'input', 'returncode', 'stdout', 'stderr'}
                    and type(row['returncode']) is int and row['returncode'] == 0,
                    'dense native command failed')
            output = base64.b64decode(row['stdout'], validate=True)
            error = base64.b64decode(row['stderr'], validate=True)
            remaining -= len(output)+len(error)
            require(remaining >= 0, 'dense batch byte cap exceeded')
            require(not error or kata._ctr_registry_warnings(arguments, error),
                    'unexpected dense native command stderr')
            return output
        return command, consumed, len(records), {
            'file': self.artifacts[f'command-{serial:04d}.stdout'],
            'sha256': hashlib.sha256(raw).hexdigest()}

    def python_route(self, digest, commands):
        """Join fresh, ordered worker replies to this native batch before using any."""
        request = {'bind_sha256': digest}
        raw = self.command(self.worker, ('/usr/bin/python3', '-I', '-B', '-c', CRUN_PYTHON_ROUTE),
                           payload=canonical_json(request), timeout=20)
        document = analysis.decode(raw)
        require(set(document) == {'records', 'bind_sha256'} and document['bind_sha256'] == digest
                and isinstance(document['records'], list) and len(document['records']) == 4,
                'crun Python route batch incomplete or stale')
        replies = {}
        for argv, row in zip(commands, document['records'], strict=True):
            require(set(row) == {'argv', 'input', 'returncode', 'stdout', 'stderr'}
                    and row['argv'] == list(argv) and row['input'] is None
                    and type(row['returncode']) is int and row['returncode'] == 0
                    and row['stderr'] == '', 'crun Python route command differs')
            replies[argv] = base64.b64decode(row['stdout'], validate=True)
        require(sum(map(len, replies.values())) <= _ROUTE_LIMIT, 'crun Python route output limit')
        return replies

    def dense_binding(self, rows, prefix, *, after=False):
        """Validate one exact batch without merging it into the invocation ledger."""
        command, used, total, native = self.dense_capture(rows, 'bind', after=after)
        child = _Run(self.directory, self.deployment, self.controller, self.worker,
                     self.reference, self.config_digest, arm=self.arm, count=self.count,
                     memory=self.memory,
                     runtime_owner=self.runtime_owner,
                     uid=self.uid, nodes=self.nodes, deadline=self.deadline)
        if after:
            child.startup_logs = self.startup_logs.copy()
        def save(name, raw, *, producer=False, stream_limit=NATIVE_STREAM_LIMIT):
            require(producer is False and type(stream_limit) is int
                    and len(raw) <= stream_limit <= NATIVE_STREAM_LIMIT,
                    'dense binding receipt outside native budget')
            self.save(prefix+name, raw)
            child.artifacts[name] = self.artifacts[prefix+name]
            return raw
        route = None
        if self.arm == 'crun-python':
            allowed = _python_route_commands(wamr.check_runtime.crun_spec(self.arm))
            def python_command(guest, arguments, *, payload=None, **kwargs):
                nonlocal route
                if guest == self.worker and payload is None and tuple(arguments) in allowed:
                    if not (self.dense_startup_400 or self.dense_with_warmup):
                        return self.command(guest, arguments, **kwargs)
                    if route is None:
                        route = self.python_route(native['sha256'], allowed)
                    require(tuple(arguments) in route, 'crun Python route command reused')
                    return route.pop(tuple(arguments))
                return command(guest, arguments, payload=payload, **kwargs)
            child.command = python_command
        else:
            child.command = command
        child.save = save
        child.kube = self.kube
        child.bind(rows, expected_count=len(rows), native_batch=True, after=after)
        require(not route and len(used) == total,
                'dense batch has unexpected/unconsumed native records')
        return child, native

    def remember_dense_logs(self, child):
        """Keep first-read file identities unique across independently bound batches."""
        require({log[:2] for log in self.startup_logs.values()}.isdisjoint(
            log[:2] for log in child.startup_logs.values()), 'dense startup log reused')
        self.startup_logs.update(child.startup_logs)

    def dense_bind(self, rows):
        """Merge exactly one native batch into the initial cleanup and startup ledger."""
        self.cleanup_rebind_incomplete = True
        child, native = self.dense_binding(rows, f'dense-{len(self.dense_batches)+1:03d}.')
        self.cleanup_rebind = child.proof
        if self.memory and self.dense_400:
            self.cleanup_rebind_artifact = child.artifacts['runtime-proof.json']
        def task_ids(bindings):
            return {row[key] for row in bindings.values() for key in ('container_id', 'sandbox_id')}

        require(all(uid not in self.cri for uid in child.cri)
                and task_ids(self.cri).isdisjoint(task_ids(child.cri)), 'dense identity reused')
        processes = [*child.proof['application_processes'].values(),
                     *child.proof['sandbox_processes'].values()]
        process_keys = {(row['host_pid'], row['start_ticks']) for row in processes}
        process_keys.update((row['pid'], row['start_ticks'])
                            for row in child.proof['runtime']['shims'].values())
        require(not self.dense_processes & process_keys, 'dense native process identity reused')
        if self.dense_with_warmup:
            pids = {pid for pid, _ in self.dense_processes | process_keys}
            per_pod = 2 if self.arm in SHIM_ARMS else 3
            require(len(pids) == per_pod*(len(self.cri)+len(child.cri)), 'dense live PID reused')
        if self.dense_batches:
            first = analysis.decode(self._read(self.dense_batches[0]['proof']['file']))
            require(child.proof['runtime']['containerd'] == first['runtime']['containerd']
                    and child.proof['runtime'].get('runc') == first['runtime'].get('runc'),
                    'dense runtime daemon or configured runc changed')
            if self.arm != 'runc-python':
                require(child.proof['runtime_class'] == first['runtime_class']
                    and child.proof['loaded_configuration']['config']['containerd'] ==
                        first['loaded_configuration']['config']['containerd'],
                    f'dense {self.arm} runtime route/class changed')
        starts = {}
        for pod in rows:
            uid = pod['metadata']['uid']
            file = child.artifacts[uid+'.started.application.cri']
            starts[uid] = dense_start(file, self._read(file))
            require(starts[uid]['file_sha256'] == child.startup_logs[uid][2],
                    'dense startup log changed')
        self.remember_dense_logs(child)
        file = child.artifacts['runtime-proof.json']
        self.dense_batches.append({'pod_uids': sorted(child.cri), 'native': native,
            'proof': {'file': file, 'sha256': analysis.sha(self._read(file))}})
        self.cri.update(child.cri)
        self.dense_processes.update(process_keys)
        self.dense_starts.update(starts)
        kind = 'R12DenseMemoryProofIndex' if self.dense_memory else 'R12DenseStartupProofIndex'
        self.proof = {'kind': kind, 'batches': self.dense_batches,
                      'starts': self.dense_starts, 'memory_window_qualified': False}
        self.cleanup_rebind_incomplete = False
        self.cleanup_rebind = None
        self.cleanup_rebind_artifact = None

    def dense_memory_rebind(self, rows):
        """Reobserve every initial native batch under a separate immutable artifact prefix."""
        self.cleanup_rebind_incomplete = True
        by_uid = {row['metadata']['uid']: row for row in rows}
        require(len(by_uid) == len(rows) and set(by_uid) == set(self.cri),
                'dense memory current Pod union differs')
        repeated = []
        for index, initial in enumerate(self.dense_batches, 1):
            batch = [by_uid[uid] for uid in initial['pod_uids']]
            self.cleanup_rebind_incomplete = True
            current, native = self.dense_binding(batch, f'dense-after-{index:03d}.', after=True)
            self.cleanup_rebind = current.proof
            if self.dense_400:
                self.cleanup_rebind_artifact = current.artifacts['after.runtime-proof.json']
            self.cleanup_rebind_incomplete = False
            before = self._read(initial['proof']['file'])
            file = current.artifacts['after.runtime-proof.json']
            after = self._read(file)
            require(hashlib.sha256(before).hexdigest() == initial['proof']['sha256']
                    and after == canonical_json(current.proof),
                    'dense memory native container or process binding changed')
            same = memory_membership.binding_matches(self.arm, analysis.decode(before),
                analysis.decode(after), runtime_owner=self.runtime_owner, expected_count=len(batch)
                ) if self.arm != 'runc-python' else before == after
            require(same,
                    'dense memory native container or process binding changed')
            self.cleanup_rebind = None
            self.cleanup_rebind_artifact = None
            repeated.append({'pod_uids': initial['pod_uids'], 'native': native,
                             'proof': {'file': file, 'sha256': hashlib.sha256(after).hexdigest()}})
        return repeated

    def dense_memory_empty(self):
        """Observe no owned Job or Pods at the idle and pre-create checkpoints."""
        selector = ','.join(key+'='+value for key, value in sorted(self.labels.items()))
        require(self.get_job() is None and analysis.decode(self.kube(
            'get', 'pods', '-l', selector, '-o', 'json'))['items'] == [],
            'dense memory workload already exists')
        return self.serial

    def dense_memory_checkpoint(self):
        """Capture a full current API Pod set and point it at the native command ledger."""
        rows = self.memory_running()
        return rows, {'job_receipt': f'command-{self.serial-1:04d}',
                      'pods_receipt': f'command-{self.serial:04d}'}

    def dense_close_reserve(self):
        """Budget separate time for the post-window private mounted read."""
        return DENSE_MEMORY_PHASE_CLOSE_SECONDS + (
            metrics_producer.CAPTURE_SECONDS if self.dense_producer else 0)

    def memory_sample_contract(self, phase):
        """Return the phase duration and attempt cap for this admitted memory route."""
        if phase != 'loaded':
            return memory_clock.BASELINE
        if self.memory and self.count == 10:
            return memory_clock.TEN_LOADED
        if self.dense_memory and (self.count == 100 or self.dense_producer):
            return memory_clock.DENSE_LOADED
        return memory_clock.STANDARD_LOADED

    def dense_400_running_args(self, created):
        """Bind the compact hint to the exact Job controller selector."""
        controller = {'batch.kubernetes.io/controller-uid': self.uid}
        require(created['spec']['selector'] == {'matchLabels': controller},
                '400-Pod memory Job selector differs')
        selector = ','.join(key+'='+value for key, value in
                            sorted((self.labels | controller).items()))
        return ('get', 'pods', '-l', selector, '--field-selector=status.phase=Running',
                '-o', 'name')

    def dense_400_running_names(self, raw):
        """Accept only unique names from the exact Job's compact readiness hint."""
        names = raw.decode('ascii').splitlines()
        require(len(names) <= self.count and len(names) == len(set(names))
                and all(re.fullmatch('pod/'+self.name+r'-[a-z0-9]{1,16}', name)
                        for name in names), '400-Pod Running list differs')
        return {name.removeprefix('pod/') for name in names}

    def wait_dense_400(self, created, minimum):
        """Use a bounded native readiness hint before the full UID and task checkpoint."""
        args = self.dense_400_running_args(created)
        for _ in range(DENSE_400_READY_POLLS):
            if time.monotonic()+minimum >= self.deadline:
                break
            self.memory_job()
            names = self.dense_400_running_names(self.kube(*args))
            if len(names) == self.count:
                return names
            self._pause(3)
        raise TimeoutError('400-Pod memory Running set could not fit the Job deadline')

    def execute_dense_memory(self):
        """Pair the dense resource phase with native identity checkpoints."""
        require(self.dense_idle_empty is not None, 'dense memory idle checkpoint unavailable')
        self.dense_capacity()
        empty = self.dense_memory_empty()
        started = time.monotonic()
        created = self.create_job()
        self.deadline = min(self.deadline, started + self.request['spec']['activeDeadlineSeconds'])
        duration, _attempts = self.memory_sample_contract('loaded')
        minimum = duration + self.dense_recheck_seconds + self.dense_close_reserve()
        if self.dense_400:
            names = self.wait_dense_400(created, minimum)
        else:
            while time.monotonic()+minimum < self.deadline:
                self.memory_job()
                rows = self.pods()
                require(not any(row['status']['phase'] == 'Succeeded' for row in rows),
                        'dense memory Pod completed before the Running checkpoint')
                if len(rows) == self.count and all(row['status']['phase'] == 'Running'
                                                    for row in rows):
                    break
                self._pause(1)
            else:
                raise TimeoutError('Dense memory Running set could not fit the Job deadline')
        rows, initial = self.dense_memory_checkpoint()
        if self.dense_400:
            require(names == set(self.pod_uids), '400-Pod Running hint differs from live Pod set')
        self.save('running.json', canonical_json(rows))
        rows.sort(key=lambda row: row['metadata']['uid'])
        for offset in range(0, len(rows), 8):
            self.dense_bind(rows[offset:offset+8])
        require(len(self.cri) == len(self.pod_uids) == self.count
                and set(self.cri) == set(self.pod_uids.values()),
                'dense memory initial union differs')
        self.started = self.count
        binding = {'kind': 'R12DenseMemoryNativeCohort', 'job_uid': self.uid,
                   'pods': self.cri, 'nodes': self.nodes}
        self.save('runtime-proof.json', canonical_json(binding))
        _rows, before = self.dense_memory_checkpoint()
        require(self.deadline > time.monotonic()+minimum,
                'dense memory phase and rebind do not fit the Job deadline')
        self.snapshot('loaded')
        rows, after = self.dense_memory_checkpoint()
        self.node_identities()
        repeated = self.dense_memory_rebind(rows)
        _rows, final = self.dense_memory_checkpoint()
        self.save('after.runtime-proof.json', canonical_json(binding))
        self.save('dense-proofs.json', canonical_json({**self.proof, 'repeated': repeated}))
        self.save('dense-memory-checkpoints.json', canonical_json({
            'kind': 'R12DenseMemoryCheckpointsV1',
            'idle_absent_pods_receipt': f'command-{self.dense_idle_empty:04d}',
            'precreate_absent_pods_receipt': f'command-{empty:04d}', 'initial': initial,
            'before_loaded': before, 'after_loaded': after, 'final': final,
            'continuous_coverage': False}))
        self.memory_completion()

    def check_completion(self, pod):
        """Require the original bound container in every successful Pod observation."""
        uid = pod['metadata']['uid']
        require(uid in self.cri, 'Pod completed before native binding')
        states = pod['status'].get('containerStatuses', [])
        require(len(states) == 1 and set(states[0].get('state', {})) == {'terminated'},
                'initial completion state differs')
        state, = states
        terminal = state['state']['terminated']
        cid = 'containerd://'+self.cri[uid]['container_id']
        require(type(terminal.get('exitCode')) is int and terminal['exitCode'] == 0
                and state.get('containerID') == terminal.get('containerID') == cid,
                'initial completion differs')

    def dense_complete(self, rows):
        """Retain final native frames, with the same bound initial Start in each completed log."""
        command, used, total, native = self.dense_capture(rows, 'logs')
        completed_logs = {}
        original = self.command
        try:
            self.command = command
            for pod in rows:
                uid = pod['metadata']['uid']
                self.check_completion(pod)
                goodbye = ('Goodbye, World! #WASM-RUST'
                           if self.arm not in ('runc-python', 'crun-python')
                           else 'Goodbye, World!')
                require(self.application_log(pod) == ['Hello, World!', 'Sleeping for 60 seconds',
                        goodbye], 'dense completed application markers differ')
                path = self.artifacts[uid+'.completed.application.cri']
                raw = self._read(path)
                markers = [line for line in raw.splitlines()
                           if line.split(b' ', 3)[-1] == b'Hello, World!']
                require(len(markers) == 1 and hashlib.sha256(markers[0]).hexdigest() ==
                        self.dense_starts[uid]['raw_sha256'], 'dense initial Start changed')
                if self.dense_startup_400:
                    completed_logs[uid] = {'file': path, 'sha256': hashlib.sha256(raw).hexdigest()}
            require(len(used) == total, 'dense log batch has unexpected native records')
            if self.dense_startup_400:
                return {'native': native, 'logs': completed_logs}
        finally:
            self.command = original

    def timed_startup_bind(self, rows, pod_list):
        """Retain the owner bracket for an attempted Python400 binding."""
        timing = {'preceding_pod_list': pod_list, 'pods': len(rows),
                  'bind_begin_ns': self._stamp()}
        self.startup_400_timings.append(timing)
        try:
            self.dense_bind(rows)
        finally:
            timing['bind_end_ns'] = self._stamp()

    def execute_dense(self):
        """Bind each newly Running initial Pod; concurrency and calibrated timing stay separate."""
        require(not self.memory and self.count != 10
                and self.count in startup_densities(self.arm), 'dense startup not admitted')
        self.dense_capacity()
        selector = ','.join(key+'='+value for key, value in sorted(self.labels.items()))
        require(self.get_job() is None and analysis.decode(self.kube(
            'get', 'pods', '-l', selector, '-o', 'json'))['items'] == [],
            'dense workload already exists')
        if self.dense_startup_400:
            self.deadline = min(self.deadline, time.monotonic()+300)
        self.create_job()
        if not self.dense_startup_400:
            self.deadline = min(self.deadline, time.monotonic()+300)
        completed, snapshots, primary = set(), [], None
        terminal_batches = []
        summary_limit = self.native_byte_limit
        if self.dense_startup_400:
            self.native_byte_limit -= DENSE_400_STARTUP_SUMMARY_BYTES
        try:
            while time.monotonic() < self.deadline:
                record = self.get_job()
                succeeded = self.job_completions(record)
                # After all initial tasks are bound, retain small Job readbacks during the
                # sleep hold; terminal success still requires a fresh full Pod snapshot.
                if len(self.cri) == self.count and succeeded < self.count:
                    self._pause(1)
                    continue
                rows = self.pods()
                pod_list = f'command-{self.serial:04d}'
                pending = []
                for pod in rows:
                    if running_container(pod) and pod['metadata']['uid'] not in self.cri:
                        pending.append(pod)
                snapshots.append({'owner_monotonic_ns': self._stamp(),
                    'observed': len(rows), 'running': sum(row['status']['phase'] == 'Running'
                                                       for row in rows),
                    'bound': len(self.cri), 'completed': sum(row['status']['phase'] == 'Succeeded'
                                                          for row in rows)})
                require(len(snapshots) <= 300, 'dense startup polling bound exhausted')
                if self.dense_startup_400 or self.wasmedge_startup_100:
                    pending.sort(key=dense_running_priority)
                width = self.startup_bind_limit
                for offset in range(0, len(pending), width):
                    batch = pending[offset:offset+width]
                    if self.dense_startup_400 and self.arm == 'runc-python':
                        self.timed_startup_bind(batch, pod_list)
                    else:
                        self.dense_bind(batch)
                if succeeded == self.count:
                    require(len(rows) == self.count and all(row['status']['phase'] == 'Succeeded'
                            for row in rows), 'dense terminal Pod union differs')
                    for offset in range(0, len(rows), 8):
                        batch = rows[offset:offset+8]
                        terminal = self.dense_complete(batch)
                        if self.dense_startup_400:
                            terminal_batches.append(terminal)
                        completed.update(row['metadata']['uid'] for row in batch)
                    require(len(self.cri) == len(self.pod_uids) == self.count
                            and set(self.cri) == set(self.pod_uids.values()) == completed,
                            'dense exact initial union or Job completion differs')
                    self.completed = self.count
                    self.proof['complete'] = True
                    if self.dense_startup_400:
                        self.proof['terminal_batches'] = terminal_batches
                        self.native_byte_limit = summary_limit
                    self.save('dense-proofs.json', canonical_json(self.proof))
                    self.save('completed.json', canonical_json({'job': record,
                        'pod_uids': sorted(completed),
                        'applications_completed': self.completed}))
                    return
                self._pause(1)
            raise TimeoutError('Dense initial workload did not complete')
        except BaseException as error:
            primary = error
            raise
        finally:
            receipt_failure = None
            if self.dense_startup_400:
                self.native_byte_limit = summary_limit
            if 'dense-proofs.json' not in self.artifacts:
                try:
                    self.save('dense-proofs.json', canonical_json({
                        'kind': 'R12DenseStartupProofIndex', 'batches': self.dense_batches,
                        'starts': self.dense_starts, 'complete': False,
                        'memory_window_qualified': False, **(
                            {'terminal_batches': terminal_batches} if self.dense_startup_400
                            else {})}))
                except BaseException as error:
                    if primary is None:
                        receipt_failure = error
                    else:
                        primary.add_note('Dense proof index receipt: '+str(error)[:512])
            try:
                self.save('dense-concurrency.json', canonical_json({
                    'kind': 'R12DenseStartupConcurrency', 'snapshots': snapshots,
                    'peak_observed_running': max((row['running'] for row in snapshots), default=0),
                    'memory_window_qualified': False, 'continuous_coverage': False,
                    'clock_qualified': False}))
            except BaseException as error:
                if primary is None:
                    if receipt_failure is None:
                        receipt_failure = error
                    else:
                        receipt_failure.add_note('Dense concurrency receipt: '+str(error)[:512])
                else:
                    primary.add_note('Dense concurrency receipt: '+str(error)[:512])
            if receipt_failure is not None:
                raise receipt_failure
            if self.startup_400_timings:
                try:
                    self.save('dense-startup-timings.json', canonical_json({
                        'owner_clock': 'CLOCK_MONOTONIC', 'clock_qualified': False,
                        'attempts': self.startup_400_timings}))
                except (OSError, ValueError) as error:
                    if primary is not None:
                        primary.add_note('Dense timing receipt: '+str(error)[:512])

    def node_identities(self):
        """Bind the two actual Ready nodes, worker pod capacity, UID and boot continuity."""
        rows = analysis.decode(self.kube('get', 'nodes', '-o', 'json'))['items']
        require(len(rows) == 2, 'expected two Kubernetes nodes')
        for guest in (self.controller, self.worker):
            node, = (row for row in rows if row['metadata']['name'] == shared._hostname(guest))
            ready = [row['status'] for row in node['status']['conditions']
                     if row['type'] == 'Ready']
            require(shared._uid(node['metadata']['uid'])
                    and [row['address'] for row in node['status']['addresses']
                         if row['type'] == 'InternalIP'] == [guest.ip]
                    and (ready == ['True'] if self.dense_memory else 'True' in ready),
                    'node not Ready/bound')
            identity = {'node_uid': node['metadata']['uid'],
                        'boot_id': node['status']['nodeInfo']['bootID']}
            require(shared._uid(identity['boot_id'])
                    and self.nodes.get(guest.vm_id) in (None, identity), 'node UID/boot changed')
            self.nodes[guest.vm_id] = identity
            if guest.vm_id != self.worker.vm_id:
                continue
            slots = node['status']['allocatable']['pods']
            if self.dense_memory:
                spec = node['spec']
                require(slots == '500' and ipaddress.IPv4Network(spec['podCIDR']).prefixlen == 22
                        and spec['podCIDRs'] == [spec['podCIDR']],
                        'dense native worker advertised capacity differs')
            else:
                require(int(slots) >= 10, 'worker lacks ten pod slots')
        return rows

    def mapped_processes(self, processes, boot, *, grouped):
        """Join exact application handles in the same waves used by the worker."""
        program = {'crun-wasmtime': WASMTIME_PROCESS, 'crun-wasmer': WASMER_PROCESS,
                   'crun-wasmedge': WASMEDGE_PROCESS, 'crun-wamr': WAMR_PROCESS}[self.arm]
        width = 4 if grouped else len(processes)
        items = list(processes.items())
        mapped = {}
        for offset in range(0, len(items), width):
            wave = dict(items[offset:offset+width])
            request = {cid: {'pid': row['host_pid'], 'start_ticks': row['start_ticks']}
                       for cid, row in wave.items()}
            observed = analysis.decode(self.command(self.worker,
                ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', program),
                payload=canonical_json({'processes': request})))
            check_wamr_processes(observed, wave, boot, arm=self.arm)
            mapped.update(observed['processes'])
        return mapped

    def read_python_route(self):
        """Authenticate the configured crun/Python installation for this binding."""
        selected = wamr.check_runtime.crun_spec(self.arm)
        cat_wrapper, hash_binary, read_version, read_closure = _python_route_commands(selected)
        expected, prefix = _python_route_pins(selected)
        wrapper = self.command(self.worker, cat_wrapper)
        require(wrapper == expected, 'native crun wrapper differs')
        binary = selected['prefix']+'/bin/crun'
        digest = self.command(self.worker, hash_binary)
        require(digest.decode().split() == [selected['sha256'], binary],
                'native crun private binary hash differs')
        version = self.command(self.worker, read_version).decode()
        require(version.startswith(prefix) and '+WASM:wamr' in version,
                'native crun recovered version differs')
        closure = self.command(self.worker, read_closure).decode()
        wamr.check_runtime.private_yajl(closure, Path(selected['prefix'])/'lib/libyajl.so.2')
        return {'path': binary, 'sha256': selected['sha256'], 'wrapper': selected['wrapper'],
                'wrapper_sha256': hashlib.sha256(wrapper).hexdigest(),
                'version': version, 'closure': closure,
                'scope': 'configured native route readback; no transient crun exec trace'}

    def _runtime_class(self, config):
        """Check the loaded route and the owned class before reading any task."""
        containerd = config['config']['containerd']
        default = containerd['runtimes']['runc']
        require(containerd['defaultRuntimeName'] == 'runc'
                and containerd['snapshotter'] == 'overlayfs'
                and default['runtimeType'] == 'io.containerd.runc.v2', 'loaded runc route differs')
        if self.arm == 'runc-python':
            if self.count == 10:
                require(default['options']['SystemdCgroup'] is True
                        and default['options']['BinaryName'] == ''
                        and all(default[key] == '' for key in ('runtimeEngine', 'runtimePath',
                                                              'runtimeRoot', 'baseRuntimeSpec')),
                        'loaded default runc overrides differ')
            return None
        wamr.check_loaded(config, arm=self.arm)
        expected = wamr.runtime_class(self.runtime_owner, arm=self.arm)
        name = expected['metadata']['name']
        actual = analysis.decode(self.kube('get', 'runtimeclass', name, '-o', 'json'))
        metadata = actual['metadata']
        require(metadata.get('name') == name and actual['handler'] == expected['handler']
                and shared._uid(metadata.get('uid')) and not actual.get('overhead')
                and not actual.get('scheduling'), 'current Wasm RuntimeClass differs')
        require(metadata.get('annotations') == expected['metadata']['annotations'],
                'current Wasm RuntimeClass ownership differs')
        if self.count == 10 or self.dense_with_warmup:
            require(not metadata.get('deletionTimestamp')
                    and all(actual[k] == expected[k] for k in ('kind', 'apiVersion')),
                    'current RuntimeClass is deleting or has wrong type')
        return actual

    def _check_process_spec(self, process, *, sandbox, strict):
        """Distinguish the native pause task, Python control and Wasm application."""
        python = self.arm in ('runc-python', 'crun-python')
        args = process['args']
        require(isinstance(args, list) and args, 'missing OCI arguments')
        if sandbox:
            require(args[0] == '/pause' and (not (strict or python) or len(args) == 1)
                    and (not strict or process['cwd'] == '/'),
                    'pause arguments or working directory differ')
            return
        mapped_memory = self.memory and self.arm in MAPPED_CRUN_ARMS
        if python:
            require(args == ['python3', 'app.py'] and process['cwd'] == '/app',
                    'Python application arguments or working directory differ')
        else:
            require(args[0] == '/main.wasm', 'Wasm entrypoint differs')
            if strict or mapped_memory:
                require(len(args) == 1 and process['cwd'] == '/',
                        'Wasm application arguments or working directory differ')
        if strict or mapped_memory:
            label = self.arm
            if mapped_memory:
                engine = {'crun-wamr': 'WAMR', 'crun-wasmedge': 'WasmEdge',
                          'crun-wasmtime': 'Wasmtime', 'crun-wasmer': 'Wasmer'}[self.arm]
                label = engine+' memory'
            check_oci_hold(process['env'], 6000 if self.memory else 60, label)
        if self.arm == 'crun-wasmedge':
            env = process.get('env', [])
            require(isinstance(env, list) and all(isinstance(value, str)
                    and not value.startswith(('WASMEDGE_PLUGIN_PATH=', 'WASMEDGE_WASINN_PRELOAD='))
                    for value in env), 'WasmEdge OCI plugin override differs')

    def _container_info(self, identifier, *, sandbox, pause_image, shim):
        """Match one saved task to the image, runtime options, annotations and process."""
        info = analysis.decode(self.command(self.worker, ('sudo', '-n', 'ctr', '--address',
            CONTAINERD, '-n', 'k8s.io', 'containers', 'info', identifier)))
        require(info['ID'] == identifier and info['Snapshotter'] == 'overlayfs'
                and bool(info['SnapshotKey'])
                and info['Runtime']['Name'] == (shim['runtime_type'] if shim
                                                else 'io.containerd.runc.v2'),
                'actual containerd runtime/snapshot differs')
        require(info['Image'] == (pause_image if sandbox else self.reference),
                'actual container image differs')
        mapped = self.arm in MAPPED_CRUN_ARMS
        strict = (self.count == 10 or self.dense_with_warmup or
                  self.dense_startup_400 and self.arm != 'runc-python')
        if self.arm == 'crun-python' or (strict and mapped):
            check_crun_options(info, self.arm)
        elif strict and shim:
            require(info['Runtime']['Options'] is None, 'Wasm shim runtime options differ')
        elif self.count == 10 and self.arm == 'runc-python':
            require(info['Runtime']['Options'] == {
                'type_url': 'containerd.runc.v1.Options', 'value': 'SAE='},
                'saved runc systemd cgroup options differ')
        annotations = info['Spec']['annotations']
        variant = 'module.wasm.image/variant'
        variant_ok = (annotations.get(variant) == 'compat-smart' if mapped
                      else variant not in annotations)
        require(variant_ok
                and 'run.oci.handler' not in annotations
                and annotations.get('io.kubernetes.cri.container-type') == (
                    'sandbox' if sandbox else 'container'), 'OCI task routing annotations differ')
        self._check_process_spec(info['Spec']['process'], sandbox=sandbox, strict=strict)
        return info

    def bind(self, rows, *, expected_count=10, native_batch=False, after=False):
        """Join current API UIDs through CRI/ctr to runtime daemons and live task handles."""
        # pylint: disable=too-many-locals
        require(type(expected_count) is int and type(native_batch) is bool,
                'native binding batch operand types differ')
        require(expected_count == self.count == len(rows) == 10 if not native_batch else
                (self.scoped_startup_native or self.dense_with_warmup
                 or self.arm in DENSE_ARMS and (self.count == 100 or self.dense_400))
                and 1 <= expected_count == len(rows) <= self.startup_bind_limit,
                'native binding batch bound differs')
        boot = self.nodes[self.worker.vm_id]['boot_id']
        processes, containers, sandbox_processes = {}, {}, {}
        config = analysis.decode(self.command(self.worker, ('sudo', '-n', 'crictl', 'info')))
        shim_spec = (wamr.check_runtime.shim_spec(self.arm)
                     if self.arm in SHIM_ARMS else None)
        native_pause = shim_spec is None
        verify_shim = shim_spec is not None and (
            self.count == 10 or self.memory or self.cached_bind_waves)
        runtime_class = self._runtime_class(config)
        handler = runtime_class['handler'] if runtime_class else ''
        default = config['config']['containerd']['runtimes']['runc']
        binary = (default.get('options', {}).get('BinaryName', '')
                  if self.arm == 'runc-python' else '')
        native_crun = self.read_python_route() if self.arm == 'crun-python' else None
        for pod in rows:
            state, = pod['status']['containerStatuses']
            require(running_container(pod), 'application is not Running')
            cid = state['containerID'].removeprefix('containerd://')
            require(state['containerID'] == 'containerd://'+cid
                    and re.fullmatch('[0-9a-f]{64}', cid), 'invalid current container ID')
            record = analysis.decode(self.command(self.worker,
                ('sudo', '-n', 'crictl', 'inspect', '-o', 'json', cid)))
            sid = record['info']['sandboxID']
            require(re.fullmatch('[0-9a-f]{64}', sid), 'invalid current sandbox ID')
            sandbox = analysis.decode(self.command(self.worker,
                ('sudo', '-n', 'crictl', 'inspectp', '-o', 'json', sid)))
            require(type(record['status']['metadata']['attempt']) is int
                    and type(sandbox['status']['metadata']['attempt']) is int,
                    'native attempt types differ')
            identity = kata.cri_identity(record, sandbox, pod, cid, self.reference,
                                         self.config_digest)
            require(record['status']['state'] == 'CONTAINER_RUNNING'
                    and sandbox['status']['state'] == 'SANDBOX_READY', 'CRI is not Running/Ready')
            if self.count == 10 or self.dense_with_warmup:
                identity.update(cri_lifetime(record, sandbox, handler))
            self.cri[pod['metadata']['uid']] = identity
            for identifier in (sid, cid):
                containers[identifier] = self._container_info(
                    identifier, sandbox=identifier == sid,
                    pause_image=config['config']['sandboxImage'], shim=shim_spec)
            pid = record['info']['pid']
            require(isinstance(pid, int) and not isinstance(pid, bool) and pid > 0,
                    'invalid application host PID')
            observer = (WASMTIME_EXECUTABLE if self.arm == 'crun-wasmtime' else
                        WASMER_EXECUTABLE if self.arm == 'crun-wasmer' else
                        WASMEDGE_EXECUTABLE if self.arm == 'crun-wasmedge' else
                        WAMR_EXECUTABLE if self.arm == 'crun-wamr' else raw_trace.NATIVE)
            native = analysis.decode(self.command(self.worker,
                ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', observer),
                payload=canonical_json({'action': 'process', 'pid': pid})))
            process = raw_trace.process_identity(native, boot=boot,
                container_id=cid if not shim_spec or verify_shim else None,
                executable_sha256=shim_spec['sha256'] if shim_spec else None)
            require(process['host_pid'] == pid and
                    (shim_spec and not verify_shim or process['namespace_pid'] == 1),
                    'application process identity differs')
            if verify_shim:
                require(process['executable'] == shim_spec['path'],
                        'Wasm shim application executable differs')
            elif self.arm in MAPPED_CRUN_ARMS:
                check_wamr_executable(process, arm=self.arm)
            elif self.arm in ('runc-python', 'crun-python'):
                require(process['executable'] == '/usr/local/bin/python3.9',
                        'Python process identity differs')
            processes[cid] = process
            sandbox_pid = sandbox['info']['pid']
            require(isinstance(sandbox_pid, int) and not isinstance(sandbox_pid, bool)
                    and sandbox_pid > 0, 'invalid sandbox task PID')
            sandbox_native = analysis.decode(self.command(self.worker,
                ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', raw_trace.NATIVE),
                payload=canonical_json({'action': 'process', 'pid': sandbox_pid})))
            sandbox_processes[sid] = raw_trace.process_identity(sandbox_native, boot=boot,
                container_id=sid if native_pause else None)
            require(sandbox_processes[sid]['host_pid'] == sandbox_pid,
                    'sandbox task PID differs')
            if verify_shim:
                require(sandbox_processes[sid]['namespace_pid'] == sandbox_pid,
                        'Wasm sandbox task is outside the host PID namespace')
            elif native_pause:
                require(sandbox_processes[sid]['namespace_pid'] == 1
                        and sandbox_processes[sid]['executable'] == '/pause',
                        'native crun sandbox process differs')
            require(self.application_log(pod, stage='after' if after else 'started') == [
                'Hello, World!', f'Sleeping for {6000 if self.memory else 60} seconds'],
                'application start markers differ')
        require(len(self.cri) == expected_count
                and len({row[key] for row in self.cri.values()
                         for key in ('container_id', 'sandbox_id')}) == 2*expected_count
                and len({row['host_pid'] for row in processes.values()}) == expected_count,
                'duplicate or incomplete sandbox/application set')
        tasks = self.command(self.worker, ('sudo', '-n', 'ctr', '--address', CONTAINERD,
                                          '-n', 'k8s.io', 'tasks', 'list')).decode().splitlines()
        all_tasks = check_live_tasks(tasks, processes, sandbox_processes)
        sandboxes = {row['sandbox_id'] for row in self.cri.values()}
        native = analysis.decode(self.command(self.worker,
            ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c', NATIVE),
            payload=canonical_json({'action': 'runtime', 'sandboxes': sorted(sandboxes),
                'binary': binary,
                'arm': self.arm, 'task_pids': sorted(row['host_pid'] for row in processes.values()),
                'shim_path': shim_spec['path']
                    if shim_spec else ''})))
        if self.count == 10 and self.arm == 'runc-python':
            require(native['runc'].get('configured_binary') == binary,
                    'configured runc binary differs from request')
        if shim_spec:
            census = native['shim_census']
            require(census['accepted_sandboxes'] == sorted(sandboxes)
                    and isinstance(census['candidates'], list)
                    and len(census['candidates']) <= (48 if expected_count > 8 else 32)
                    and census['missing_sandboxes'] == census['duplicate_sandboxes'] == []
                    and census['truncated'] is False, 'dense shim census differs')
        check_runtime(native, boot, sandboxes, arm=self.arm,
                      task_pids={row['host_pid'] for row in (
                          all_tasks if native_pause else processes).values()},
                      sandbox_processes=sandbox_processes)
        if verify_shim:
            check_shim_candidates(native, self.cri, processes, sandbox_processes)
        if self.arm in MAPPED_CRUN_ARMS:
            waves = native_batch and (expected_count > 8 or self.cached_bind_waves)
            mappings = self.mapped_processes(processes, boot, grouped=waves)
            for cid, process in processes.items():
                engine = {'crun-wasmtime': 'wasmtime', 'crun-wasmer': 'wasmer',
                          'crun-wasmedge': 'wasmedge'}.get(
                    self.arm, 'wamr')
                mapped = mappings[cid]
                if self.count == 10 or self.scoped_startup_native or self.memory:
                    maps = mapped.get('maps')
                    label = 'WasmEdge' if engine == 'wasmedge' else engine.capitalize()
                    require(isinstance(maps, str) and 0 < len(maps) <= 1024*1024,
                            label+' raw process maps unavailable')
                    memory_membership.check_mapped_library(
                        maps, mapped, wamr.check_runtime.crun_spec(self.arm)['library'], label)
                process[engine] = mapped
        self.proof = {'job_uid': self.uid, 'pods': self.cri, 'nodes': self.nodes,
                      'application_processes': processes, 'runtime': native,
                      'sandbox_processes': sandbox_processes,
                      'containerd': containers, 'loaded_configuration': config}
        if self.arm == 'crun-python':
            self.proof['native_crun'] = native_crun
        if runtime_class is not None:
            self.proof['runtime_class'] = runtime_class
        self.save('after.runtime-proof.json' if after else 'runtime-proof.json',
                  canonical_json(self.proof))

    def snapshot(self, phase):
        """Capture native resource responses between exact current-set readbacks."""
        require(phase in ('baseline', 'loaded'), 'unknown resource phase')
        if self.memory:
            if phase == 'baseline' and self.worker_metrics_warmup:
                # Keep worker scrape reappearance outside the measured idle phase and
                # leave the ordinary attempt cadence and cleanup ledger reserve intact.
                deadline = min(self.deadline, time.monotonic()+WORKER_METRICS_WARMUP_SECONDS)
                worker_metrics(self.kube, shared._hostname(self.worker), deadline,
                               baseline=True, poll_seconds=WORKER_METRICS_POLL_SECONDS,
                               pause=self._pause)
            self.memory_samples(phase)
            return
        self.node_identities()
        names = set(self.pod_uids) if phase == 'loaded' else set()
        worker = shared._hostname(self.worker)
        deadline = min(self.deadline, time.monotonic()+20)
        node = worker_metrics(self.kube, worker, deadline, baseline=phase == 'baseline',
                              pause=self._pause)
        while True:
            pods = analysis.decode(self.kube('get', '--raw',
                                       '/apis/metrics.k8s.io/v1beta1/namespaces/default/pods'))
            if names <= {row['metadata']['name'] for row in pods['items']}:
                break
            require(phase == 'loaded' and time.monotonic() < deadline,
                    'current Pod metrics coverage missing')
            current = self.pods()
            require(len(current) == 10 and all(map(running_container, current)),
                    'Pod metrics unavailable during concurrent Running interval')
            self._pause(1)
        free = self.command(self.worker, ('/usr/bin/env', 'LC_ALL=C', '/usr/bin/free', '--bytes'))
        self.command(self.worker, ('/usr/bin/cat', '/proc/meminfo'))
        observation = resource_observation(node, pods, free, worker, names)
        observation.update(phase=phase, node=self.nodes[self.worker.vm_id],
                           pod_uids=dict(self.pod_uids) if phase == 'loaded' else {})
        self.node_identities()
        self.save(phase+'.json', canonical_json(observation))

    def memory_job(self, *, active=None):
        """Verify exact owned Job liveness and an optional reported active count."""
        self.job_completions(self.get_job(), active=active)

    def memory_running(self):
        """Recheck the exact owned live initial Pod set."""
        self.memory_job()
        rows = self.pods()
        require(len(rows) == self.count and all(running_container(row)
                and not row['metadata'].get('deletionTimestamp') for row in rows),
                'memory initial live Pod membership differs')
        return rows

    def memory_sample_checkpoint(self):
        """Keep dense sample polls bounded while retaining full Pod phase fences."""
        if self.dense_memory:
            self.memory_job(active=self.count)
        else:
            self.memory_running()

    def memory_attempt(self, names, worker, measure):
        """Read all four raw sources even when the first PodMetrics lag startup."""
        def node_request(*args, **kwargs):
            return measure('node', self.kube, *args, **kwargs)

        node = worker_metrics(node_request, worker, self.deadline,
                              baseline=not names, pause=self._pause)
        pods = analysis.decode(measure(
            'pods', self.kube, 'get', '--raw', memory_clock.METRICS_PODS))
        free = measure('free', self.command, self.worker, memory_clock.FREE)
        meminfo = measure('meminfo', self.command, self.worker, memory_clock.MEMINFO)
        for key in ('MemTotal', 'MemFree', 'MemAvailable'):
            require(len(re.findall(rb'^'+key.encode()+rb':\s+[0-9]+ kB$',
                                   meminfo, re.MULTILINE)) == 1,
                    'incomplete or duplicate meminfo read')
        require(isinstance(pods['items'], list), 'invalid Pod metrics list')
        if not names <= {row['metadata']['name'] for row in pods['items']}:
            return None
        observation = resource_observation(node, pods, free, worker, names)
        observation.update(free_raw=free.decode('ascii'), meminfo_raw=meminfo.decode('ascii'))
        return observation

    def check_samples(self, observations, names, stop):
        """Require advancing readings after excluding conflicting timestamp groups."""
        eligible = observations
        if names and self.arm in WARMUP_MEMORY_ARMS:
            conflicts = memory_clock.conflicting_metric_attempts(observations, names)
            if conflicts:
                stop['metrics_quarantine'] = conflicts
                excluded = {attempt for group in conflicts for attempt in group['attempts']}
                eligible = [row for row in observations if row['attempt'] not in excluded]
        advancing_metrics(eligible, names)

    def save_samples(self, phase, bounds, clock_capture, observations, *, stop):
        """Save the discrete capture contract, including all retained raw command ordinals."""
        duration, max_attempts = self.memory_sample_contract(phase)
        scope = ('dense Job active-count checks and separately bound Pod phase fences; '
                 if self.dense_memory else
                 'discrete running-state readbacks; gaps between queries are unobserved; ')
        self.save(phase+'.json', canonical_json({'phase': phase, 'capture_bounds': bounds,
            'clock_capture': clock_capture,
            'requested_duration_seconds': duration,
            'max_attempts': max_attempts,
            'observations': observations,
            'pod_uids': dict(self.pod_uids) if phase == 'loaded' else {},
            **stop,
            'node': self.nodes[self.worker.vm_id], 'continuous_coverage': False,
            'clock_qualified': False, 'producer_window_enclosed': False,
            'limit': scope+'producer timestamps/windows are unqualified '
                           'and may precede capture'}))

    def limit_memory_samples(self):
        """Keep dense phase receipts within their share of the native byte budget."""
        if self.dense_memory:
            cap = DENSE_400_SAMPLE_LIMIT if self.dense_400 else DENSE_MEMORY_SAMPLE_LIMIT
            self.native_byte_limit = min(self.native_byte_limit, cap)

    def loaded_reserve(self):
        """Keep enough commands and bytes for phase close, rebind and cleanup."""
        reserve = LOADED_COMMAND_RESERVE
        if self.dense_400:
            # At 400 Pods crun/Python uses 150 rebind calls plus seven phase and Node checks.
            reserve = 160 if self.dense_with_warmup else 64
        if self.serial + LOADED_ATTEMPT_COMMANDS > self.native_command_limit-reserve:
            return memory_clock.LOADED_RESERVE_STOP
        # Six dense reads plus the two phase-finalization artifacts.
        if self.dense_memory and self.native_bytes+8*NATIVE_STREAM_LIMIT > self.native_byte_limit:
            return 'dense_memory_sample_byte_reserve'
        return None

    def memory_samples(self, phase):
        """Pace idle and loaded readbacks within their separate finite intervals."""
        loaded = phase == 'loaded'
        contract = self.memory_sample_contract(phase)
        duration, max_attempts = contract
        pause = memory_clock.SAMPLE_PAUSE_SECONDS[contract]
        nodes = self.node_identities()
        names = set(self.pod_uids) if loaded else set()
        worker = shared._hostname(self.worker)
        previous_deadline = self.deadline
        previous_byte_limit = self.native_byte_limit
        worker_clock = memory_clock.PhaseClock(self, phase)
        phase_start, bounds = None, {}
        observations = []
        stop = {}

        try:
            self.limit_memory_samples()
            worker_clock.start(nodes, worker)
            if self.membership is not None:
                self.membership.snapshot(phase, reserve=duration+20)
            start = time.monotonic()
            end = start+duration
            reserve = (self.dense_recheck_seconds+self.dense_close_reserve()
                       if loaded and self.dense_memory else 0)
            require(end+reserve <= previous_deadline, 'memory phase cannot fit the native deadline')
            bounds.update(owner_boot_id=owner_boot(), wall_start_ns=time.time_ns(),
                          monotonic_start_ns=time.monotonic_ns())
            phase_start = worker_clock.stamp()
            for attempt in range(max_attempts):
                tick = time.monotonic()
                if end-tick < MEMORY_MIN_REMAINING_SECONDS:
                    break
                if loaded and (reason := self.loaded_reserve()):
                    stop['sample_stop_reason'] = reason
                    break
                self.deadline = min(end, tick+MEMORY_ATTEMPT_SECONDS)
                if names:
                    self.memory_sample_checkpoint()
                before = {'wall_ns': time.time_ns(), 'monotonic_ns': time.monotonic_ns()}
                worker_clock.commands.clear()
                observation = self.memory_attempt(names, worker, worker_clock.measure)
                if observation is not None:
                    observation.update(capture_before=before,
                        capture_after={'wall_ns': time.time_ns(),
                                       'monotonic_ns': time.monotonic_ns()},
                        raw_commands=dict(worker_clock.commands), attempt=attempt+1)
                    observations.append(observation)
                if names:
                    self.memory_sample_checkpoint()
                remaining = end-time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(pause, remaining))
            time.sleep(max(0, end-time.monotonic()))
            self.check_samples(observations, names, stop)
        finally:
            self.deadline = previous_deadline
            try:
                try:
                    phase_end = worker_clock.stamp()
                    bounds.update(wall_end_ns=time.time_ns(), monotonic_end_ns=time.monotonic_ns())
                finally:
                    worker_clock.retire()
                clock_capture = worker_clock.receipt(phase_start, phase_end)
                self.save_samples(phase, bounds, clock_capture, observations, stop=stop)
            finally:
                self.native_byte_limit = previous_byte_limit
        self.node_identities()

    def execute_memory(self):
        """Pair exact native bindings around collection, then deliberately delete the hold."""
        initial = self.proof
        before = copy.deepcopy(initial)
        self.memory_running()
        if self.membership is not None:
            # Preserve the loaded phase, clock setup and required native readbacks.
            duration, _ = self.memory_sample_contract('loaded')
            self.membership.watch('baseline', reserve=duration+50)
        self.snapshot('loaded')
        rows = self.memory_running()
        self.node_identities()
        try:
            self.bind(rows, after=True)
            require(memory_membership.binding_matches(self.arm, before, self.proof,
                                                      runtime_owner=self.runtime_owner),
                    'memory native task/process/runtime identity changed')
        except BaseException:
            self.cleanup_rebind_incomplete = self.proof is initial
            if not self.cleanup_rebind_incomplete:
                self.cleanup_rebind = self.proof
            # Keep both known sandbox generations visible to guarded cleanup.
            self.cri = {**before['pods'], **self.cri}
            self.proof = before
            raise
        self.memory_running()
        self.memory_completion()

    def memory_completion(self):
        """Record starts, the deliberate Job hold and the remaining measurement limits."""
        limit = ('paired dense native bindings and discrete API checkpoints'
                 if self.dense_memory else
                 'paired native bindings; check the separate API membership replay')
        self.save('memory-window.json', canonical_json({'job_uid': self.uid,
            'pod_uids': self.pod_uids, 'application_started': self.count,
            'natural_completion_observed': False,
            'planned_termination': 'UID-guarded owned Job deletion; see cleanup.json for outcome',
            'continuous_coverage': False, 'scientific_qualified': False,
            'limit': limit}))
        self.save('completed.json', canonical_json({'application_started': self.count,
            'applications_naturally_completed': 0, 'termination': 'deliberate owned Job deletion'}))

    def owned_job_command(self, operation, *args, **kwargs):
        """Preserve the original native write and optionally bind its membership fence."""
        if self.membership is None:
            return self.kube(*args, **kwargs)
        return self.membership.command(self.membership.commands, operation, *args, **kwargs)

    def _delete_job(self, *, require_delete=False):
        """Require the UID-guarded write on success and allow absence on recovery."""
        current = self.get_job()
        if require_delete:
            require(self.job_completions(current) == (0 if self.memory else self.count),
                    'Job completion count changed before deletion')
        elif current is None:
            return
        uri = '/apis/batch/v1/namespaces/default/jobs/'+self.name
        raw = self.owned_job_command('delete', 'delete', '--raw', uri, '-f', '-',
                                     payload=canonical_json(shared._delete_options(self.uid)))
        response = analysis.decode(raw)
        if response['kind'] == 'Job':
            uid = response['metadata']['uid']
        else:
            require(response['kind'] == 'Status' and response.get('status') == 'Success',
                    'Job deletion did not succeed')
            uid = response['details']['uid']
        require(uid == self.uid, 'Job deletion UID differs')

    def _worker_sandboxes(self):
        """Require a real list, including when proving final absence."""
        raw = self.command(self.worker, ('sudo', '-n', 'crictl', 'pods', '-o', 'json'))
        rows = analysis.decode(raw)['items']
        require(isinstance(rows, list), 'invalid worker CRI sandbox inventory')
        return rows

    def _active_containers(self, sandboxes):
        """Check the worker inventory against all known generations and late attempts."""
        active = analysis.decode(self.command(self.worker,
            ('sudo', '-n', 'crictl', 'ps', '-a', '-o', 'json')))['containers']
        cids = {row['container_id'] for row in self.cri.values()}
        for proof in (self.proof if self.count == 10 else None, self.cleanup_rebind):
            if proof is not None:
                cids.update(row['container_id'] for row in proof['pods'].values())
        return dense_owned_containers(
            active, self.name, set(self.pod_uids.values()), sandboxes, cids)

    def _processes_gone(self, payload, *, grouped=False):
        """A live PID must be a typed, ordered occurrence in this generation query."""
        program = DENSE_GROUP_RUNTIME if grouped else NATIVE
        raw = self.command(self.worker, ('sudo', '-n', '/usr/bin/python3', '-I', '-B', '-c',
                                         program), payload=payload)
        result = analysis.decode(raw)
        require(result['boot_id'] == self.nodes[self.worker.vm_id]['boot_id'],
                'cleanup boot changed')
        alive = result.get('alive')
        requested = (row['pid'] for row in analysis.decode(payload)['processes'])
        require(set(result) == {'boot_id', 'absent', 'alive'}
                and isinstance(alive, list) and result['absent'] is (not alive)
                and all(type(pid) is int and pid in requested for pid in alive),
                'cleanup process absence differs')
        return result['absent']

    def _owned_sandbox(self, row, owned, *, match_name):
        """Recognize known IDs and late sandboxes in this Job's namespace."""
        metadata = row.get('metadata', {})
        if row['id'] in owned or metadata.get('uid') in self.pod_uids.values():
            return True
        if metadata.get('namespace') != 'default':
            return False
        name = metadata.get('name', '')
        if self.dense_400:
            return name.startswith(self.name+'-')
        return match_name and bool(re.fullmatch(re.escape(self.name)+r'-[a-z0-9]{1,16}', name))

    def _pause_cleanup(self, delay):
        """Keep cleanup polls within the remaining command budget."""
        if self.paced_dense_cleanup:
            delay = 60 if self.dense_400 else 12
        elif self.memory and self.count == 10:
            delay = 5
        self._wait_cleanup(delay)

    def _wait_cleanup(self, delay):
        """Clip the final wait to the time left for cleanup."""
        self._pause(min(delay, max(0, self.deadline-time.monotonic())))

    def cleanup(self, *, require_delete=False):
        """Delete only a bound Job UID; then require all exact owned sandboxes absent."""
        if not self.attempted:
            require(not require_delete, 'Job creation was not attempted')
            return
        if self.count != 10:
            self.cleanup_dense(require_delete=require_delete)
            return
        require(self.uid is not None, 'Unconfirmed create cleanup')
        self.deadline = time.monotonic()+CLEANUP_SECONDS
        self._delete_job(require_delete=require_delete)
        while time.monotonic() < self.deadline:
            if self.get_job() is None and not self.pods(deleting=True):
                rows = self._worker_sandboxes()
                owned = {row['sandbox_id'] for row in self.cri.values()}
                if self.cleanup_rebind is not None or self.cleanup_rebind_incomplete:
                    owned.update(row['sandbox_id'] for row in self.proof['pods'].values())
                proofs = (proof for proof in (self.proof, self.cleanup_rebind) if proof is not None)
                if (not any(self._owned_sandbox(row, owned, match_name=True) for row in rows)
                        and not self._active_containers(owned)
                        and all(self.cleanup_processes_gone(proof) for proof in proofs)):
                    require(self.proof is not None,
                            'initial binding incomplete; process generations unverified')
                    require(not self.cleanup_rebind_incomplete,
                            'Memory rebind incomplete; all process generations are unverified')
                    self.save('cleanup.json', canonical_json({'job_uid': self.uid,
                        'pod_uids': self.pod_uids, 'sandbox_ids': sorted(owned), 'absent': True}))
                    return
            self._pause_cleanup(.5)
        raise TimeoutError('Owned Job/Pod/sandbox cleanup is unverified')

    def cleanup_processes_gone(self, proof):
        """Check one bounded generation of native applications, pause tasks and shims."""
        process_rows = [{'pid': row['host_pid'], 'start_ticks': row['start_ticks']}
                        for row in proof['application_processes'].values()]
        # Dense startup records the sandbox and shim roles separately even when shared.
        if self.arm not in SHIM_ARMS or self.scoped_startup_native:
            process_rows += [{'pid': row['host_pid'], 'start_ticks': row['start_ticks']}
                             for row in proof['sandbox_processes'].values()]
        process_rows += [{'pid': row['pid'], 'start_ticks': row['start_ticks']}
                         for row in proof['runtime']['shims'].values()]
        if self.count == 10 or self.dense_with_warmup:
            size = 10 if self.count == 10 else len(proof['pods'])
            expected = (2 if self.arm in SHIM_ARMS else 3)*size
            require(size > 0
                    and len(proof['application_processes']) == size
                    and len(proof['runtime']['shims']) == size
                    and len(process_rows) == len({r['pid'] for r in process_rows}) == expected,
                    'cleanup process count differs')
        grouped = self.dense_startup_400 and len(proof['application_processes']) > 8
        payload = canonical_json({'action': 'gone', 'processes': process_rows})
        return self._processes_gone(payload, grouped=grouped)

    def cleanup_dense(self, *, require_delete=False):
        """Delete only the exact owned Job and finalize each already bound process batch."""
        require(self.uid is not None, 'Unconfirmed dense create cleanup')
        wamr_400 = self.dense_400 and self.arm == 'crun-wamr'
        addon_400 = self.dense_400 and self.arm != 'runc-python'
        scoped_startup = self.scoped_startup_native
        if addon_400 or (self.dense_memory and self.count == 100):
            now = time.monotonic()
            if self.dense_cleanup_deadline is None:
                budget = ADDON_400_CLEANUP_SECONDS if addon_400 else CLEANUP_SECONDS
                self.dense_cleanup_deadline = now+budget
            self.deadline = self.dense_cleanup_deadline
            if now >= self.deadline:
                raise TimeoutError('Dense cleanup deadline exhausted before retry')
        elif self.dense_400:
            self.deadline = time.monotonic()+DENSE_400_CLEANUP_SECONDS
        else:
            self.deadline = time.monotonic()+CLEANUP_SECONDS
        if self.dense_400:
            self.dense_cleanup_started = True
            self.native_byte_limit = DENSE_400_NATIVE_LIMIT
        if self.dense_memory and not self.dense_400:
            self.native_byte_limit = DENSE_MEMORY_BYTE_LIMIT
        self._delete_job(require_delete=require_delete)
        while time.monotonic() < self.deadline:
            api_gone = self.get_job() is None and not self.pods(deleting=True)
            if api_gone:
                rows = self._worker_sandboxes()
                owned = {row['sandbox_id'] for row in self.cri.values()}
                if self.cleanup_rebind is not None:
                    owned.update(row['sandbox_id'] for row in self.cleanup_rebind['pods'].values())
                if not any(self._owned_sandbox(row, owned,
                            match_name=scoped_startup or self.dense_memory) for row in rows):
                    absence = {'job': f'command-{self.serial-2:04d}',
                               'pods': f'command-{self.serial-1:04d}',
                               'sandboxes': f'command-{self.serial:04d}', 'processes': []}
                    if (wamr_400 or self.dense_startup_400 or scoped_startup
                            or self.paced_dense_cleanup):
                        if self._active_containers(owned):
                            self._pause_cleanup(1)
                            continue
                        absence['containers'] = f'command-{self.serial:04d}'
                    all_gone = True
                    for batch in self.dense_batches:
                        raw = self._read(batch['proof']['file'])
                        require(hashlib.sha256(raw).hexdigest() == batch['proof']['sha256'],
                                'dense cleanup proof changed')
                        proof = analysis.decode(raw)
                        gone = self.cleanup_processes_gone(proof)
                        all_gone = all_gone and gone
                        absence['processes'].append(f'command-{self.serial:04d}')
                    if self.cleanup_rebind is not None:
                        gone = self.cleanup_processes_gone(self.cleanup_rebind)
                        all_gone = all_gone and gone
                        if self.dense_400 and self.memory:
                            absence['alternate'] = self.dense_alternate_absence()
                    if all_gone:
                        require(not self.cleanup_rebind_incomplete
                                and len(self.pod_uids) == self.count == len(self.cri)
                                and set(self.cri) == set(self.pod_uids.values()),
                                f'{self.arm} dense binding incomplete; '
                                'process generations unverified')
                        cleanup = {'job_uid': self.uid, 'pod_uids': self.pod_uids,
                                   'sandbox_ids': sorted(owned), 'absent': True}
                        if self.dense_400 or scoped_startup or self.paced_dense_cleanup:
                            cleanup['native_absence'] = absence
                        if self.dense_startup_400:
                            cleanup['captured_process_pods'] = len(self.cri)
                            cleanup['unverified_process_pods'] = self.count-len(self.cri)
                        self.save('cleanup.json', canonical_json(cleanup))
                        return
            self._pause_cleanup(1 if addon_400 or self.wasmedge_startup_100 else .5)
        raise TimeoutError('Dense owned Job/Pod/sandbox/process cleanup is unverified')

    def dense_alternate_absence(self):
        """Link a failed binding generation to its saved proof and native absence command."""
        path = self.cleanup_rebind_artifact
        require(path is not None, 'alternate dense memory proof artifact is unavailable')
        raw = self._read(path)
        require(raw == canonical_json(self.cleanup_rebind), 'alternate dense memory proof changed')
        return {'file': path, 'sha256': hashlib.sha256(raw).hexdigest(),
                'receipt': f'command-{self.serial:04d}'}


def dense_owned_containers(containers, name, pod_uids, sandbox_ids, container_ids):
    """Find bound generations and late scoped CRI containers after API deletion."""
    require(isinstance(containers, list), 'invalid worker CRI container inventory')
    for row in containers:
        labels = row.get('labels', {})
        if (row['id'] in container_ids or row.get('podSandboxId') in sandbox_ids
                or labels.get('io.kubernetes.pod.uid') in pod_uids
                or (labels.get('io.kubernetes.pod.namespace') == 'default'
                    and re.fullmatch(re.escape(name)+r'-[a-z0-9]{1,16}',
                                     labels.get('io.kubernetes.pod.name', '')))):
            return True
    return False


def dense_running_priority(pod):
    """Order current Running attempts by start time and then Pod UID."""
    state, = pod['status']['containerStatuses']
    timestamp = analysis.timestamp(state['state']['running']['startedAt'])
    require(timestamp > 0, 'invalid Running container start time')
    return timestamp, pod['metadata']['uid']


def _workload_images(experiment, plan, deployment, staged, forwards):
    """Match the planned controller and worker to the staged workload image."""
    owner, controller, worker, declarations = planned_scope(experiment, plan)
    platform = ('linux/amd64' if experiment.benchmark.config['arm'] in
                ('runc-python', 'crun-python') else 'wasi/wasm')
    guests, bound = shared._bound_images(experiment, plan, deployment, staged, forwards,
                                         owner, declarations, expected_platform=platform)
    return guests[controller], guests[worker], declarations['worker'], bound['worker'][1]


def run_benchmark(experiment, plan, deployment, runner, staged, forwards, directory):
    """Run the selected R12 control through the normal benchmark boundary."""
    # Established dispatcher interface.
    # pylint: disable=too-many-positional-arguments
    del runner
    run, cause, detail = None, None, None
    producer_image = None
    dense_capture = None
    timing = None
    status, cleanup, cleanup_detail = 'invalid_input', 'not_started', None
    images, placements = (), ()
    try:
        directory = Path(directory)
        require(re.fullmatch('[0-9a-f]{32}', directory.name), 'invalid invocation token')
        controller, worker, declaration, image = _workload_images(
            experiment, plan, deployment, staged, forwards)
        count = experiment.benchmark.config['pods']
        producer_image = metrics_producer.bind_image(experiment, plan, staged, forwards,
            capture_option={100: metrics_producer.DENSE_OPTION, 400: R12_DENSE_400_OPTION}.get(
                count, 'r12_selection_capture'))
        (directory/'benchmark').mkdir(mode=0o700)
        run = _Run(directory, deployment, controller, worker,
                   image.immutable_ref, image.identity.config_digest,
                   count=count,
                   memory=experiment.benchmark.config['pass'] == 'memory',
                   arm=experiment.benchmark.config['arm'],
                   runtime_owner=next(('software.module:'+row.id for row in experiment.software
                       if row.descriptor.name == 'wasm_runtime'), None))
        if run.dense_400:
            run.deadline = time.monotonic()+DENSE_400_EXECUTION_SECONDS
            run.native_byte_limit = DENSE_400_NATIVE_LIMIT-DENSE_400_CLEANUP_BYTES
        elif run.dense_memory:
            run.native_byte_limit = DENSE_MEMORY_BYTE_LIMIT-DENSE_MEMORY_CLEANUP_RESERVE
        elif run.memory:
            run.membership = memory_membership.Capture(run)
        if run.dense_memory and producer_image is not None:
            run.dense_producer = True
            dense_capture = metrics_producer.DenseCapture(run, *producer_image)
        run.record_protocol({key: experiment.benchmark.config[key] for key in OPTIONS})
        status = 'launch_failed'
        nodes = run.node_identities()
        inspected = run.pre_pull()
        images = ({'role': 'worker', 'vm_id': worker.vm_id,
            'source_ref': declaration.source_ref,
            'manifest_digest': image.identity.manifest_digest,
            'config_digest': image.identity.config_digest, 'staged_ref': image.immutable_ref,
            'observed_image_id': inspected['status']['id']},)
        placements = ({'role': 'worker', 'vm_id': worker.vm_id, 'guest_name': worker.name,
                       'runtime_node': shared._hostname(run.worker)},)
        if producer_image is not None and dense_capture is None:
            producer_before = metrics_producer.capture(run, *producer_image)
        if dense_capture is not None:
            dense_capture.observe('before')
        if run.dense_memory:
            run.dense_idle_empty = run.dense_memory_empty()
        run.snapshot('baseline')
        status = 'execution_failed'
        if not run.memory and run.count in startup_clock.DENSITIES:
            timing = startup_clock.Capture()
            timing.execute(run, nodes)
        else:
            run.execute()
        run.node_identities()
        if producer_image is not None and dense_capture is None:
            producer = metrics_producer.reconcile(
                producer_before, metrics_producer.capture(run, *producer_image))
            run.save('producer-selection.json', canonical_json(producer), producer=True)
        if dense_capture is not None:
            dense_capture.observe('after')
        if run.membership is not None:
            run.membership.snapshot('final')
        run.cleanup(require_delete=True)
        cleanup, status = 'succeeded', 'succeeded'
        if run.membership is not None:
            run.membership.finish()
    except BaseException as error:
        cause, detail = error, str(error) or type(error).__name__
    finally:
        if run is not None and cleanup != 'succeeded':
            try:
                run.cleanup()
                cleanup = 'succeeded'
            except BaseException as error:
                cleanup, cleanup_detail = 'failed', str(error)
        if timing is not None:
            try:
                timing.save(run, NATIVE_STREAM_LIMIT)
            except BaseException as error:
                if cause is not None:
                    cause.add_note('R12 startup clock could not be retained: '
                                   f'{type(error).__name__}: {error}')
                elif isinstance(error, (OSError, ValueError)):
                    cause, detail = error, str(error)
                    status = 'missing_required_data'
                else:
                    raise
        if dense_capture is not None:
            try:
                run.save(metrics_producer.DENSE_ROLE, canonical_json(dense_capture.receipt()),
                         producer=True)
            except (OSError, ValueError) as error:
                if cause is None:
                    cause, detail = error, str(error)
                    status = 'missing_required_data'
                else:
                    cause.add_note('R12 dense producer status could not be retained: '+str(error))
    count = experiment.benchmark.config['pods']
    if experiment.benchmark.config['pass'] == 'memory':
        roles = MEMORY_ROLES_BY_COUNT.get(count, MEMORY_ROLES)
    else:
        roles = STARTUP_ROLES_BY_COUNT.get(count, STARTUP_ROLES)
    if dense_capture is not None:
        roles = (*roles, metrics_producer.DENSE_ROLE)
    elif producer_image is not None:
        roles = (*roles, *metrics_producer.ROLES)
    evidence = execution.BenchmarkExecution('wasm_memory',
        {key: experiment.benchmark.config[key] for key in OPTIONS}, roles,
        dict(run.artifacts) if run else {}, images, placements,
        {'applications.requested': experiment.benchmark.config['pods'],
         'applications.completed': run.completed if run else 0,
         **({'applications.started': run.started if run else 0}
            if experiment.benchmark.config['pass'] == 'memory' else {}),
         'runtime.bound_sandboxes': len(run.cri) if run else 0},
        {'runtime.bound_sandboxes': float(len(run.cri) if run else 0)},
        status, detail, cleanup, cleanup_detail)
    if cause is not None or cleanup != 'succeeded':
        raise execution.BenchmarkFailure(evidence) from cause
    return evidence


def finalize_result(completion):
    """Publish functional observations and independent cleanup through the portable bundle."""
    return execution.publish_completion(completion, procedure_id='wasm_memory',
        expected_artifact_roles=ROLES, missing_detail='R12 control evidence is missing',
        label='R12 Wasm benchmark')


RUNTIME = BenchmarkRuntime('wasm_memory', preflight, run_benchmark, finalize_result)
