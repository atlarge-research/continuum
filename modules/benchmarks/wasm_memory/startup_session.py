"""One foreground worker login for the live shim/Wasmer 400-Pod startup bindings."""

from contextlib import ExitStack
from hashlib import sha256
import json
import os
import re
import selectors
import subprocess
import time

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.execution import CaptureFailure

ROLE = 'binding-session.json'
PYTHON = ('/usr/bin/python3', '-I', '-B', '-c')
PREFIX = ('sudo', '-n', *PYTHON)

# Only the two fixed observers run under sudo. Each has its own stdin at EOF after
# one request and inherits the two raw pipes. Neither JSON output nor an empty
# stderr can contain a literal NUL. The parent must receive both matching footers.
_DRIVER = r'''
import hashlib, json, os, signal, subprocess, sys
signal.alarm(360)
with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as source:
    boot = source.read().strip()
serial = total = 0

def reply(token, code):
    raw = f'\0{boot} {serial} {total} {token} {code}\n'.encode()
    for fd in (1, 2):
        if os.write(fd, raw) != len(raw):
            raise OSError('incomplete binding footer')

reply('ready', 0)
while True:
    line = sys.stdin.buffer.readline(16385)
    if not line:
        reply('closed', 0)
        break
    if len(line) > 16384 or not line.endswith(b'\n'):
        raise ValueError('invalid binding size')
    raw = line[:-1]
    query = json.loads(raw)
    if (json.dumps(query, sort_keys=True, separators=(',', ':'), allow_nan=False).encode() != raw
            or set(query) != {'action', 'arm', 'pods'} or query['action'] != 'bind'
            or query['arm'] != 'shim-wasmer' or not isinstance(query['pods'], list)):
        raise ValueError('invalid binding request')
    width = len(query['pods'])
    if not 1 <= width <= 24 or total + width > 400:
        raise ValueError('invalid binding count')
    serial += 1
    total += width
    program = programs[width > 8]
    child = subprocess.run((*prefix, program), input=raw, timeout=35 if width > 8 else 20)
    reply(hashlib.sha256(program.encode()+b'\0'+raw).hexdigest(), child.returncode)
'''


def driver(programs):
    """Embed fixed commands in the trusted SSH argv, never in the request stream."""
    return f'prefix = {PREFIX!r}\nprograms = {programs!r}\n'+_DRIVER


def _remaining(deadline):
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Wasmer binding session timed out')
    return remaining


def _exchange(child, deadline, expected, *, request=b'', limits=(0, 0), final=False):
    """Drain both pipes while sending a request. Preserve partial bytes on any capture error."""
    streams = (bytearray(), bytearray())
    footers = [b'', b'']
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ, 0)
            selector.register(child.stderr, selectors.EVENT_READ, 1)
            if request:
                if selector.select(0):
                    raise ValueError('unexpected data before binding request')
                selector.register(child.stdin, selectors.EVENT_WRITE, 2)
            while selector.get_map():
                for key, _ in selector.select(_remaining(deadline)):
                    index = key.data
                    if index == 2:
                        request = request[os.write(key.fd, request):]
                        if not request:
                            selector.unregister(key.fileobj)
                        continue
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        if not final or not footers[index].endswith(b'\n'):
                            raise EOFError('binding session ended early')
                        selector.unregister(key.fileobj)
                        continue
                    if not footers[index]:
                        body, zero, rest = chunk.partition(b'\0')
                        room = limits[index]-len(streams[index])
                        streams[index].extend(body[:room])
                        if len(body) > room:
                            raise ValueError('binding stream exceeded its limit')
                        chunk = zero+rest
                    footers[index] += chunk
                    if len(footers[index]) > 160 or b'\n' in footers[index][:-1]:
                        raise ValueError('unexpected binding footer bytes')
                if not final and all(tail.endswith(b'\n') for tail in footers):
                    break
        status = footers[0].rsplit(b' ', 1)[-1]
        if (request or footers[0] != footers[1] or not re.fullmatch(
                rb'-?[0-9]{1,3}\n', status) or not -255 <= int(status) <= 255
                or footers[0] != f'\0{expected} {int(status)}\n'.encode()):
            raise ValueError('binding footer mismatch')
        _remaining(deadline)
        return int(status), bytes(streams[0]), bytes(streams[1])
    except BaseException as error:
        # A cancelled command still owes its partial streams to the native ledger.
        # Admission and shutdown have no ledger entries and propagate cancellation directly.
        if not isinstance(error, Exception) and not limits[0]:
            raise
        reason = error if isinstance(error, Exception) else type(error).__name__
        raise CaptureFailure(reason, bytes(streams[0]), bytes(streams[1])) from error


def _digest(raw):
    return sha256(raw).hexdigest()


class Session:
    """Bind the physical worker, observer programs and child exits to the command ledger."""

    def __init__(self, run, programs):
        self.run = run
        self.programs = programs
        self.child = None
        self.total = 0
        self.boot = run.nodes[run.worker.vm_id]['boot_id']
        self.record = {
            'kind': 'R12WasmerBindingSession', 'run_id': run.directory.name,
            'worker_vm_id': run.worker.vm_id, 'boot_id': self.boot,
            'driver_sha256': _digest(driver(programs).encode()),
            'ready': False, 'commands': [], 'closed': False, 'ssh_returncode': None,
        }

    def _marker(self, token):
        return f"{self.boot} {len(self.record['commands'])} {self.total} {token}"

    def start(self):
        """Verify the foreground worker boot before submission starts."""
        if self.child is not None:
            raise ValueError('binding session already opened')
        deadline = min(self.run.deadline, time.monotonic()+20)
        argv = self.run.ssh_argv(self.run.worker, (*PYTHON, driver(self.programs)))
        # The foreground process spans requests. dispose() owns its bounded wait.
        # pylint: disable-next=consider-using-with
        self.child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, bufsize=0, env={})
        os.set_blocking(self.child.stdin.fileno(), False)
        if _exchange(self.child, deadline, self._marker('ready'))[0] != 0:
            raise ValueError('binding session not ready')
        self.record['ready'] = True

    def capture(self, arguments, payload, timeout, *, stream_limit, stdout_limit=None):
        """Run exactly one short or grouped binding and preserve the original raw streams."""
        deadline = min(self.run.deadline, time.monotonic()+timeout)
        if (not self.record['ready'] or self.record['closed'] or not payload
                or len(payload) >= 16384 or b'\n' in payload):
            raise ValueError('invalid binding session request')
        query = json.loads(payload)
        if (not isinstance(query, dict) or set(query) != {'action', 'arm', 'pods'}
                or not isinstance(query['pods'], list) or canonical_json(query) != payload):
            raise ValueError('invalid binding payload')
        width = len(query['pods'])
        program = self.programs[width > 8]
        if (tuple(arguments) != (*PREFIX, program)
                or query['arm'] != 'shim-wasmer' or query['action'] != 'bind'
                or not 1 <= width <= 24 or self.total+width > 400):
            raise ValueError('unexpected binding command')
        self.total += width
        signature = _digest(program.encode()+b'\0'+payload)
        row = {'receipt': f'command-{self.run.serial:04d}', 'binding_sha256': signature}
        self.record['commands'].append(row)
        code, out, err = _exchange(self.child, deadline, self._marker(signature),
            request=payload+b'\n', limits=(stdout_limit or stream_limit, stream_limit))
        row.update(returncode=code, stdout_sha256=_digest(out), stderr_sha256=_digest(err))
        return code, out, err

    def finish(self):
        """Verify EOF on both channels and the SSH child exit before terminal observations."""
        if self.total != 400 or not self.record['ready']:
            raise ValueError('incomplete binding session')
        deadline = min(self.run.deadline, time.monotonic()+10)
        self.child.stdin.close()
        if _exchange(self.child, deadline, self._marker('closed'), final=True)[0] != 0:
            raise ValueError('binding session failed to close')
        self._wait(_remaining(deadline))
        if self.record['ssh_returncode'] != 0:
            raise ValueError('binding SSH exited unsuccessfully')
        self.record['closed'] = True

    def _wait(self, timeout):
        try:
            code = self.child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise TimeoutError('binding SSH did not exit') from None
        if not isinstance(code, int) or isinstance(code, bool):
            raise ValueError('missing binding SSH exit')
        self.record['ssh_returncode'] = code

    def dispose(self):
        """Reap only the owned SSH process. Forced termination cannot prove remote closure."""
        if self.child is not None:
            with ExitStack() as cleanup:
                # Close stdin before waiting even if the SSH process cannot be signalled.
                cleanup.callback(self._wait, 5)
                for pipe in (self.child.stderr, self.child.stdout, self.child.stdin):
                    cleanup.callback(pipe.close)
                if self.child.poll() is None:
                    self.child.kill()


def execute(run, programs):
    """Own the session across admission, creation and collection, outside passive replay."""
    session = run.binding_session = Session(run, programs)
    primary = None
    try:
        run.execute()
        if not session.record['closed']:
            raise ValueError('binding session was not verified')
    except BaseException as error:
        primary = error
    finally:
        run.binding_session = None
        for action in (session.dispose, lambda: run.save(ROLE, canonical_json(session.record))):
            try:
                action()
            except BaseException as error:
                if primary is None:
                    primary = error
                else:
                    primary.add_note('binding session finalizer: '+type(error).__name__)
    if primary is not None:
        raise primary
