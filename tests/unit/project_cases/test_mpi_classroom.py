"""Exercise the actual MPI compiler RUN without network or package effects."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


_PROJECT = Path(__file__).resolve().parents[3]/'projects/mpi-classroom'
_CA_SHA256 = '22b557a27055b33606b6559f37703928d3e4ad79f110b407d04986e1843543d1'
_APT = '''#!/usr/bin/python3
import json,os,sys
args=sys.argv[1:]
with open(os.environ['MPI_APT_CALLS'],'a') as out: out.write(json.dumps(args)+'\\n')
if 'update' in args and os.environ['MPI_UPDATE_FAIL']=='1':
 print('W: failed to fetch a test index',file=sys.stderr)
 sys.exit(100 if 'APT::Update::Error-Mode=any' in args else 0)
'''


class MpiClassroomTests(unittest.TestCase):
    """Preserve strict update/TLS behavior at the shipped Dockerfile command boundary."""

    def _run(self, root, *, fail_update=False, corrupt_ca=False):
        text = (_PROJECT/'Dockerfile').read_text()
        run, = [part for part in text.replace('\\\n', '').split('\n')
                if part.startswith('RUN ') and 'apt-get' in part]
        command = re.sub(r'^RUN (?:--mount=\S+ )?', '', run)
        cert = root/'snapshot-ca.pem'
        cert.write_bytes((_PROJECT/'snapshot-isrg-root-x1.pem').read_bytes())
        if corrupt_ca:
            cert.write_bytes(b'wrong public CA')
        lists = root/'lists'
        lists.mkdir()
        command = command.replace('/tmp/mpi-snapshot-ca.pem', str(cert))
        command = command.replace('/tmp/lesson-snapshot.list', str(root/'sources.list'))
        command = command.replace('/var/lib/apt/lists/*', str(lists/'*'))
        binaries = root/'bin'
        binaries.mkdir()
        (binaries/'apt-get').write_text(_APT)
        (binaries/'apt-get').chmod(0o700)
        (binaries/'dpkg-query').write_text('#!/bin/sh\nprintf "5.0.7-1"\n')
        (binaries/'dpkg-query').chmod(0o700)
        calls = root/'calls.jsonl'
        environment = dict(os.environ, PATH=str(binaries)+':/usr/bin:/bin',
                           MPI_APT_CALLS=str(calls), MPI_UPDATE_FAIL=str(int(fail_update)))
        result = subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True,
                                env=environment, cwd=root, timeout=10, check=False)
        observed = [json.loads(line) for line in calls.read_text().splitlines()] if (
            calls.exists()) else []
        return result, observed, cert

    def test_failed_update_never_reaches_install(self):
        """The real RUN must reject update warnings instead of using stale/empty indices."""
        with tempfile.TemporaryDirectory() as temporary:
            result, calls, _cert = self._run(Path(temporary), fail_update=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn('update', calls[0])
        self.assertIn('APT::Update::Error-Mode=any', calls[0])

    def test_both_operations_use_only_the_pinned_host_scoped_ca(self):
        """Use actual arguments and exact certificate bytes without global trust changes."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, calls, cert = self._run(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(calls), 2)
            for arguments in calls:
                self.assertIn('Acquire::https::snapshot.debian.org::CaInfo='+str(cert), arguments)
                self.assertIn('Dir::Etc::sourcelist='+str(root/'sources.list'), arguments)
                self.assertIn('Dir::Etc::sourceparts=-', arguments)
                self.assertFalse(any('Verify-' in arg or 'AllowInsecure' in arg
                                     for arg in arguments))
            self.assertIn('libopenmpi-dev=5.0.7-1', calls[1])
            self.assertFalse((root/'sources.list').exists())
            self.assertEqual(hashlib.sha256(cert.read_bytes()).hexdigest(), _CA_SHA256)
        text = (_PROJECT/'Dockerfile').read_text()
        self.assertIn('--mount=type=bind,source=snapshot-isrg-root-x1.pem,', text)
        self.assertIn('target=/tmp/mpi-snapshot-ca.pem,readonly', text)
        self.assertNotRegex(text, r'(?m)^COPY .*snapshot-isrg-root-x1')

    def test_changed_certificate_fails_before_apt(self):
        """Mounted trust bytes must match the selected public root, even before update."""
        with tempfile.TemporaryDirectory() as temporary:
            result, calls, _cert = self._run(Path(temporary), corrupt_ca=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])
