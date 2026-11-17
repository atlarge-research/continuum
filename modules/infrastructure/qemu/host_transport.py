"""Foreground physical-host calls and account-lock ownership for canonical QEMU."""

import json
import os
from pathlib import Path
import select
import subprocess
import time

from infrastructure.machine import physical_ssh_arguments
from modules.infrastructure.qemu import host_workspace


_SOURCE = Path(__file__).with_name('host_workspace.py').read_text(encoding='utf-8')


def observe(owner, config, root):
    """Read the configured host's facts without a separately declared host map."""
    if owner.is_local:
        return host_workspace.observe(str(root))
    [(output, errors)] = owner.process_on_owner(
        config, arguments('observe', {'root': str(root)}), timeout_seconds=30,
    )
    if errors:
        raise RuntimeError(f'QEMU owner observation failed on {owner.name}: {errors}')
    observed = json.loads('\n'.join(output))
    host_workspace._request(observed)  # pylint: disable=protected-access
    if observed['root'] != str(root) or observed['login'] != owner.user:
        raise ValueError('QEMU observed owner differs from the configured transport/root')
    return observed


def arguments(operation, request):
    """Execute the exact standard-library source through the existing owner transport."""
    return ['/usr/bin/python3', '-I', '-B', '-c', _SOURCE, operation,
            json.dumps(request, sort_keys=True, separators=(',', ':'))]


def query(owner, config, operation, request):
    """Keep checks on their physical owner, never resolve a foreign path locally."""
    [(output, errors)] = owner.process_on_owner(
        config, arguments(operation, request), timeout_seconds=30,
    )
    if errors:
        raise RuntimeError(f'QEMU workspace {operation} on {owner.name}: {errors}')
    observed = json.loads('\n'.join(output))
    expected = {key: request[key] for key in ('uid', 'login', 'machine_id', 'root', 'real_root')}
    if not isinstance(observed, dict) or any(observed.get(key) != value
                                              for key, value in expected.items()):
        raise ValueError(f'QEMU workspace response differs on {owner.name}')
    if operation == 'create' and observed.get('created') is not True:
        raise ValueError(f'QEMU workspace creation unverified on {owner.name}')
    return observed


class OwnerLease:
    """Hold the existing UID lock through one explicitly owned foreground SSH process."""

    def __init__(self, owner, config, request):
        self.owner, self.config, self.request = owner, config, request
        self.process = None
        self.observation = None

    def __enter__(self):
        argv = physical_ssh_arguments(self.config, self.owner.name,
                                      arguments('guard', self.request))
        self.process = subprocess.Popen(  # pylint: disable=consider-using-with
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            line = bytearray()
            deadline = time.monotonic() + 15
            while not line.endswith(b'\n'):
                remaining = deadline - time.monotonic()
                ready = select.select([self.process.stdout], [], [], max(0, remaining))[0]
                if remaining <= 0 or not ready:
                    raise TimeoutError(
                        f'QEMU account lock readiness timed out on {self.owner.name}')
                byte = os.read(self.process.stdout.fileno(), 1)
                if not byte or len(line) >= 4096:
                    raise RuntimeError(f'QEMU account lock did not start on {self.owner.name}')
                line.extend(byte)
            observed = json.loads(line)
            # Check every peer identity field before admitting any remote effects.
            # pylint: disable-next=too-many-boolean-expressions
            if (not isinstance(observed, dict) or observed.get('held') is not True
                or any(observed.get(key) != self.request[key]
                       for key in ('uid', 'login', 'machine_id'))
                or not isinstance(observed.get('pid'), int) or isinstance(observed['pid'], bool)
                or observed['pid'] <= 0 or not isinstance(observed.get('start_ticks'), str)
                or not observed['start_ticks'].isdecimal()):
                raise ValueError(f'QEMU account-lock identity differs on {self.owner.name}')
            self.observation = observed
            self.check()
            return self
        except BaseException:
            self._stop()
            raise

    def check(self):
        """Reject subsequent effects or phase advancement after connection/lock loss."""
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError(f'QEMU account-lock connection lost on {self.owner.name}')

    def _stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.kill()
        self.process.communicate(timeout=5)

    def __exit__(self, _kind, _error, _traceback):
        try:
            self.check()
            output, errors = self.process.communicate(b'release\n', timeout=5)
            if (self.process.returncode or errors
                or json.loads(output) != {'released': True}):
                raise RuntimeError(f'QEMU account lock release unverified on {self.owner.name}')
        except BaseException as failure:
            self._stop()
            if _error is not None:
                _error.add_note(
                    f'QEMU account-lock release failed on {self.owner.name}: {failure!r}')
                return False
            raise
        return False
