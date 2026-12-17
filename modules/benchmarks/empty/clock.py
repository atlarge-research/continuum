"""Finite foreground clock handshakes through the already pinned guest transport."""

import base64
import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import shlex
import subprocess
import threading
import time

from infrastructure.ansible import scoped_ssh_options
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.runtime_receipt import canonical_json

PROTOCOL = 'r03-causal-envelope-v1'
R04_RESOURCE_PROTOCOL = 'r04-resource-envelope-v1'
R04_RESOURCE_OBSERVER_SECONDS = 960
CAP = 4*1024*1024
OBSERVER = r'''
import ctypes,json,os,pathlib,select,sys,time
class Timespec(ctypes.Structure):
 _fields_=[('seconds',ctypes.c_long),('nanoseconds',ctypes.c_long)]
class Itimerspec(ctypes.Structure):
 _fields_=[('interval',Timespec),('value',Timespec)]
libc=ctypes.CDLL(None,use_errno=True)
libc.timerfd_create.argtypes=[ctypes.c_int,ctypes.c_int]
libc.timerfd_settime.argtypes=[ctypes.c_int,ctypes.c_int,ctypes.POINTER(Itimerspec),ctypes.c_void_p]
boot=pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
fd=libc.timerfd_create(0,os.O_NONBLOCK|os.O_CLOEXEC)
assert fd>=0,'timerfd_create failed'
def check():
 assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boot,'boot changed'
 try:
  os.read(fd,8)
 except BlockingIOError:return
 raise RuntimeError('step watch expired or invalid')
def emit(row):print(json.dumps(row,sort_keys=True),flush=True)
def request(started):
 raw=b''
 while not raw.endswith(b'\n'):
  remaining=180-(time.monotonic()-started)
  assert remaining>0,'observer window exhausted'
  assert select.select([0],[],[],remaining)[0],'observer request timeout'
  chunk=os.read(0,129-len(raw));assert chunk,'observer request EOF'
  raw+=chunk
  assert len(raw)<=128 and raw.count(b'\n')<=1,'request framing'
 return raw
primary=None
try:
 timer=Itimerspec(Timespec(0,0),Timespec(time.time_ns()//1000000000+240,0))
 assert libc.timerfd_settime(fd,3,ctypes.byref(timer),None)==0,'timerfd_settime failed'
 check();emit({'type':'ready','boot_id':boot,'armed':True,'wall_ns':time.time_ns()})
 started=time.monotonic();count=0;previous=-1
 while True:
  raw=request(started)
  assert raw.endswith(b'\n') and len(raw)<=128,'request framing/EOF'
  assert time.monotonic()-started<=180,'observer window exhausted'
  q=json.loads(raw);assert set(q)=={'action','id'} and type(q['id'])is int and q['id']==count
  check();wall=time.time_ns();check()
  assert wall>previous,'realtime order changed'
  if q['action']=='stop':
   emit({'type':'stopped','id':count,'boot_id':boot,'step_free':True,
         'samples':count,'wall_ns':wall});break
  assert q['action']=='sample' and count<20000,'sample request/cap'
  emit({'type':'sample','id':count,'boot_id':boot,'wall_ns':wall})
  previous=wall;count+=1
except BaseException as error:primary=error
finally:
 try:os.close(fd)
 except BaseException as error:
  if primary is None:primary=error
  else:primary.add_note('timerfd close: '+type(error).__name__)
if primary is not None:
 print(type(primary).__name__,file=sys.stderr);raise SystemExit(1)
'''

# Preserve the original causal source and its archived pin. R04 resource reads and
# the R12 startup worker use the longer watch with the same handshake framing.
R04_RESOURCE_OBSERVER = (OBSERVER
    .replace('remaining=180-', f'remaining={R04_RESOURCE_OBSERVER_SECONDS}-')
    .replace('<=180,', f'<={R04_RESOURCE_OBSERVER_SECONDS},')
    .replace('+240,0', f'+{R04_RESOURCE_OBSERVER_SECONDS + 60},0'))


def owner_boot():
    """Bind the monotonic reference to this controller invocation's current boot."""
    return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()


def _sample_interval(value):
    """Keep the internal pacing option finite and positive before allocating observers."""
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError('clock sample interval must be finite and positive')
    return value


def _initial_sampling(value):
    """Validate an optional initial interval/duration pair before allocating resources."""
    if value is None:
        return None
    if not isinstance(value, tuple) or len(value) != 2:
        raise ValueError('initial clock sampling must be an interval/duration pair')
    return tuple(_sample_interval(part) for part in value)


class _Observer:
    """One fixed request/response child with independently retained terminal failures."""

    def __init__(self, argv, identity, reference, *, sample_interval=.001, initial_sampling=None,
                 resource=False):
        self.sample_interval = _sample_interval(sample_interval)
        self.initial_sampling = _initial_sampling(initial_sampling)
        self.argv, self.identity, self.reference = argv, identity, reference
        self.child = None
        self.selector = selectors.DefaultSelector()
        self.pending = bytearray()
        self.stderr = bytearray()
        self.rows, self.errors = [], []
        self.ready, self.final = {}, {}
        self.ready_raw, self.final_raw, self.stop_request = '', '', ''
        self.bytes = 0
        self.deadline = time.monotonic()+(R04_RESOURCE_OBSERVER_SECONDS if resource else 180)
        self.protocol = R04_RESOURCE_PROTOCOL if resource else PROTOCOL
        self.observer_source = R04_RESOURCE_OBSERVER if resource else OBSERVER
        self.stop = threading.Event()
        self.started = threading.Event()
        self.thread = None
        self.returncode = None
        self.final_boot = None

    def error(self, stage, error):
        """Retain finite failure types and messages without losing the first cause."""
        if len(self.errors) < 16:
            self.errors.append(stage+': '+type(error).__name__+': '+str(error)[:256])

    def line(self, deadline):
        """Read one bounded response while draining and preserving bounded stderr."""
        while b'\n' not in self.pending:
            remaining = min(deadline, self.deadline)-time.monotonic()
            if remaining <= 0:
                raise TimeoutError('clock response deadline')
            for key, _events in self.selector.select(min(remaining, .1)):
                raw = os.read(key.fileobj.fileno(), 4096)
                if not raw:
                    self.selector.unregister(key.fileobj)
                    if key.data == 'stdout':
                        raise EOFError('clock observer response ended')
                    continue
                if key.data == 'stderr':
                    self.stderr.extend(raw)
                    if len(self.stderr) > 65536:
                        raise ValueError('clock stderr cap')
                else:
                    self.pending.extend(raw)
                    if len(self.pending) > 1024:
                        raise ValueError('clock response line cap')
        raw, _, remainder = self.pending.partition(b'\n')
        self.pending = bytearray(remainder)
        return (raw+b'\n').decode('utf-8')

    def request(self, action):
        """The lower timestamp precedes the request, including any SSH buffering."""
        raw = canonical_json({'action': action, 'id': len(self.rows)})+b'\n'
        before = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        if self.child.stdin.write(raw) != len(raw):
            raise OSError('clock request write was incomplete')
        response = self.line(time.monotonic()+2)
        after = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
        return {'request': raw.decode(), 'before_ns': before, 'after_ns': after,
                'response': response}

    def sample(self):
        """Reserve the maximum next record before sending another request."""
        if self.bytes+2048 > CAP-262144 or len(self.rows) >= 20000:
            raise ValueError('clock sample resource cap')
        row = self.request('sample')
        reply = json.loads(row['response'])
        if reply.get('type') != 'sample' or reply.get('id') != len(self.rows):
            raise ValueError('clock response ID differs')
        self.rows.append(row)
        self.bytes += len(canonical_json(row))+1

    def _wait_interval(self, elapsed):
        """Use owner elapsed time rather than sample count to end the initial interval."""
        if self.initial_sampling is not None and elapsed < self.initial_sampling[1]:
            return self.initial_sampling[0]
        return self.sample_interval

    def run(self):
        """Keep the watch continuous until the caller confirms actual application Start."""
        try:
            # Both pipes retain independent ownership after partial setup failures.
            # pylint: disable-next=consider-using-with
            self.child = subprocess.Popen(self.argv, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, env={})
            self.selector.register(self.child.stdout, selectors.EVENT_READ, 'stdout')
            self.selector.register(self.child.stderr, selectors.EVENT_READ, 'stderr')
            self.ready_raw = self.line(time.monotonic()+10)
            self.ready = json.loads(self.ready_raw)
            if (self.ready.get('type') != 'ready' or self.ready.get('armed') is not True
                or self.ready.get('boot_id') != self.identity['boot_id']):
                raise ValueError('clock observer readiness/boot differs')
            self.sample()
            sampling_started = time.monotonic() if self.initial_sampling is not None else None
            self.started.set()
            while not self.stop.wait(self._wait_interval(
                    time.monotonic()-sampling_started if sampling_started is not None else 0)):
                self.sample()
            self.sample()  # Sent after the caller's actual CRI Start observation.
            final = self.request('stop')
            self.stop_request, self.final_raw = final['request'], final['response']
            self.final = json.loads(self.final_raw)
        except BaseException as error:
            self.error('observer', error)
        finally:
            self.started.set()
            if self.child is not None:
                reaped = False
                try:
                    self.child.stdin.close()
                except BaseException as error:
                    self.error('stdin close', error)
                try:
                    self.returncode = self.child.wait(timeout=3)
                    reaped = True
                except BaseException as error:
                    self.error('wait', error)
                    try:
                        self.child.kill()
                    except BaseException as secondary:
                        self.error('kill', secondary)
                    try:
                        self.returncode = self.child.wait(timeout=3)
                        reaped = True
                    except BaseException as secondary:
                        self.error('reap', secondary)
                for name in ('stdout', 'stderr'):
                    try:
                        stream = getattr(self.child, name)
                        cap = 65537-len(self.stderr) if name == 'stderr' else 65537
                        raw = stream.read(max(0, cap)) if reaped else b''
                        if name == 'stderr':
                            self.stderr.extend(raw)
                            if len(self.stderr) > 65536:
                                self.error('stderr', ValueError('clock stderr cap'))
                        elif raw:
                            self.pending.extend(raw)
                    except BaseException as error:
                        self.error(name+' terminal read', error)
                    try:
                        getattr(self.child, name).close()
                    except BaseException as error:
                        self.error(name+' close', error)
            try:
                self.selector.close()
            except BaseException as error:
                self.error('selector close', error)

    def start(self):
        """Require armed readiness and one valid sample before any workload apply."""
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        if not self.started.wait(12) or self.errors or not self.rows:
            raise ValueError('clock observer failed before workload launch')

    def finish(self):
        """Stop the foreground child while preserving cancellation through all finalizers."""
        primary = None
        def attempt(stage, action):
            nonlocal primary
            try:
                return action()
            except BaseException as error:
                self.error(stage, error)
                if not isinstance(error, Exception):
                    if primary is None:
                        primary = error
                    else:
                        primary.add_note(stage+': '+type(error).__name__)
                return None
        self.stop.set()
        if self.thread is None or self.thread.ident is None:
            attempt('unstarted selector close', self.selector.close)
        else:
            attempt('join', lambda: self.thread.join(timeout=5))
            if self.thread.is_alive():
                if self.child is not None:
                    attempt('forced stop', self.child.kill)
                attempt('final join', lambda: self.thread.join(timeout=5))
                if self.thread.is_alive():
                    self.error('terminal', RuntimeError('observer/remote exit unverified'))
        self.final_boot = attempt('owner boot', owner_boot)
        if primary is not None:
            raise primary
        return self.snapshot()

    def snapshot(self):
        """Preserve partial operands without reading another clock or starting a child."""
        return {'protocol': self.protocol, **self.identity, 'reference': self.reference,
            'owner_boot_id_after': self.final_boot,
            'observer_source_sha256': hashlib.sha256(self.observer_source.encode()).hexdigest(),
            'argv': self.argv, 'ready': self.ready, 'ready_raw': self.ready_raw,
            'samples': self.rows, 'final': self.final, 'final_raw': self.final_raw,
            'stop_request': self.stop_request, 'returncode': self.returncode,
            'stderr': base64.b64encode(self.stderr).decode(), 'stderr_encoding': 'base64',
            'errors': self.errors,
            'partial_stdout_b64': base64.b64encode(self.pending).decode(),
            'remote_exit': ('normal_foreground_stop' if self.returncode == 0 and not self.errors
                and self.final.get('type') == 'stopped'
                else 'unverified_until_owned_guest_teardown')}


def observer_argv(deployment, guest, *, resource=False):
    """Build the exact foreground observer command for either clock protocol."""
    return ['/usr/bin/ssh', *scoped_ssh_options(deployment.known_hosts), '-T', '-i',
            str(deployment.ssh_key), '--', guest_login_name(guest.name)+'@'+guest.ip,
            shlex.join(('/usr/bin/python3', '-I', '-B', '-c',
                        R04_RESOURCE_OBSERVER if resource else OBSERVER))]


class Window:
    """Each admitted set of guests shares one owner RAW clock reference."""

    def __init__(self, deployment, guests, run_id, save, *, sample_interval=.001,
                 initial_sampling=None, resource=False):
        sample_interval = _sample_interval(sample_interval)
        initial_sampling = _initial_sampling(initial_sampling)
        self.save, self.observers, self.files, self.closed = save, [], {}, False
        reference = {'clock': 'CLOCK_MONOTONIC_RAW', 'boot_id': owner_boot()}
        try:
            for guest, node in guests:
                argv = observer_argv(deployment, guest, resource=resource)
                identity = {'run_id': run_id, 'clock_id': 'node-'+str(guest.vm_id),
                            'node_uid': node['metadata']['uid'],
                            'boot_id': node['status']['nodeInfo']['bootID']}
                self.observers.append(_Observer(argv, identity, reference,
                    sample_interval=sample_interval, initial_sampling=initial_sampling,
                    resource=resource))
        except BaseException as primary:
            for observer in self.observers:
                try:
                    observer.finish()
                except BaseException as secondary:
                    primary.add_note('clock construction cleanup: '+type(secondary).__name__)
            raise

    def start(self):
        """Start only foreground children with exact current guest identities."""
        for observer in self.observers:
            observer.start()

    def request_stop(self):
        """Signal both foreground observers without joining threads or writing receipts."""
        for observer in self.observers:
            observer.stop.set()

    def finish(self):
        """Attempt both independent stops and receipts even when one finalizer fails."""
        if self.closed:
            return
        self.closed = True
        primary = None
        for observer in self.observers:
            try:
                record = observer.finish()
            except BaseException as error:
                if primary is None:
                    primary = error
                else:
                    primary.add_note('independent clock stop: '+type(error).__name__)
                record = observer.snapshot()
            try:
                raw = canonical_json(record)
                if len(raw) > CAP:
                    raise ValueError('clock receipt resource cap')
                name = 'clock-'+observer.identity['clock_id']+'.json'
                self.save(name, raw)
                self.files[observer.identity['clock_id']] = {
                    'path': name, 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
            except BaseException as error:
                if primary is None:
                    primary = error
                else:
                    primary.add_note('independent clock finalizer: '+type(error).__name__)
        if primary is not None:
            raise primary
