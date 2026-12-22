"""Exercise private crun build inputs and delivery without running a compiler."""

# pylint: disable=missing-function-docstring
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[3]/'projects/wasm-memory/crun/build.py'
SPEC = importlib.util.spec_from_file_location('r12_crun', SCRIPT)
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def _pin(data):
    return {'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}


class CrunBuildTests(unittest.TestCase):
    """Cover input verification, extraction boundaries and all four product checks."""

    def setUp(self):
        # pylint: disable-next=consider-using-with
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_handler_patches_match_the_descriptor(self):
        for name, digest in builder.PATCHES.items():
            with self.subTest(patch=name):
                self.assertEqual(_pin((builder.HERE/name).read_bytes())['sha256'], digest)

    def test_inputs_reject_links_and_pipes_without_waiting_for_a_writer(self):
        data = self.root/'regular'
        data.write_bytes(b'input')
        link = self.root/'link'
        link.symlink_to(data)
        with self.assertRaises(OSError):
            builder.checked(link, _pin(b'input')['sha256'], 5)
        for name in json.loads((builder.HERE/'inputs.json').read_bytes()):
            os.mkfifo(self.root/name)
        output = self.root/'out'
        result = subprocess.run(
            [sys.executable, '-B', SCRIPT, '--inputs', self.root, '--output', output],
            env=dict(os.environ, PYTHONPATH=str(SCRIPT.parents[3])), timeout=10,
            capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('ValueError: Unexpected file or size', result.stderr)
        self.assertFalse(output.exists())

    def test_check_pins_before_running_tools(self):
        pins = {'crun-installer.tar.gz': _pin(b'archive'), 'wasm_export.h': _pin(b'header')}
        (self.root/'inputs.json').write_bytes(json.dumps(pins).encode())
        self.enterContext(patch.object(builder, 'HERE', self.root))
        name = 'crun-wamr.patch'
        self.enterContext(patch.object(builder, 'PATCHES', {name: _pin(b'patch')['sha256']}))
        sources = {'crun-installer.tar.gz': b'archive', 'wasm_export.h': b'header', name: b'patch'}
        for leaf, data in sources.items():
            (self.root/leaf).write_bytes(data)
        self.assertEqual(builder.inputs(self.root), sources)
        with patch.object(builder.subprocess, 'run') as command:
            for leaf, data in sources.items():
                for changed in (data[:-1], data.upper()):
                    with self.subTest(leaf=leaf), self.assertRaisesRegex(ValueError, leaf):
                        (self.root/leaf).write_bytes(changed)
                        builder.build(self.root, self.root/'out')
                (self.root/leaf).write_bytes(data)
            command.assert_not_called()

    def test_source_links_stay_inside_after_stripping_archive_root(self):
        member = tarfile.TarInfo('upstream/include/test.h')
        member.type = tarfile.SYMTYPE
        member.linkname = '../test.h'
        self.assertEqual(builder.source_member(member, self.root).name, 'include/test.h')
        member.linkname = '../../other'
        with self.assertRaises(tarfile.LinkOutsideDestinationError):
            builder.source_member(member, self.root)
        for name in ('/src/file', 'src/../file', 'file'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                builder.source_member(tarfile.TarInfo(name), self.root)

    def test_package_relocates_only_the_known_libcap_link(self):
        member = tarfile.TarInfo('./usr/lib/x86_64-linux-gnu/libcap.so')
        member.type = tarfile.SYMTYPE
        member.linkname = '/lib/x86_64-linux-gnu/libcap.so.2.32'
        link = builder.package_member(member, self.root)
        self.assertEqual((self.root/link.name).parent.joinpath(link.linkname).resolve(),
                         self.root/member.linkname.lstrip('/'))
        member.linkname = '/lib/other'
        with self.assertRaises(tarfile.AbsoluteLinkError):
            builder.package_member(member, self.root)
        self.assertIsNone(builder.package_member(tarfile.TarInfo('etc/config'), self.root))

    def test_withhold_all_products_if_the_last_pin_differs(self):
        engines = ('wamr', 'wasmtime', 'wasmer', 'wasmedge')
        expected = {'crun-'+engine: engine.encode() for engine in engines}
        spec = {name: _pin(data) for name, data in expected.items()}

        def produce(root, _system, _sources, engine):
            root.mkdir()
            (root/'crun').write_bytes(engine.encode())
            return root/'crun'

        self.enterContext(patch.object(builder, 'inputs', return_value={}))
        self.enterContext(patch.object(builder, 'prepare_sysroot'))
        self.enterContext(patch.object(builder, 'compile_crun', side_effect=produce))
        self.enterContext(patch.object(builder.check_runtime, 'crun_spec', side_effect=spec.get))
        target = self.root/'products'
        correct = spec['crun-wasmedge']
        spec['crun-wasmedge'] = _pin(b'WasmEdge')
        with self.assertRaisesRegex(ValueError, 'Content differs'):
            builder.build(self.root, target)
        self.assertFalse(target.exists())
        spec['crun-wasmedge'] = correct
        mask = os.umask(0o077)
        try:
            builder.build(self.root, target)
        finally:
            os.umask(mask)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()}, expected)
        for path in target.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with self.assertRaises(FileExistsError):
            builder.build(self.root, target)
