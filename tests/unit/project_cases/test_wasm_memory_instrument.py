"""Exercise R12 instrument input and output checks without installing Go or running images."""

# pylint: disable=missing-function-docstring
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import stat
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from infrastructure.oci_image_archive import verify_oci_archive


SCRIPT = Path(__file__).resolve().parents[3]/'projects/wasm-memory/instrumentation/build.py'
SPEC = importlib.util.spec_from_file_location('r12_build', SCRIPT)
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _descriptor(data):
    return {'size': len(data), 'digest': 'sha256:' + _sha(data)}


class InstrumentTests(unittest.TestCase):
    """Use a small stock layout and test the complete layered OCI outputs."""

    def setUp(self):
        # pylint: disable-next=consider-using-with
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.base = self.root/'base.tar'
        raw = b'base'
        self.layer = gzip.compress(raw, mtime=0)
        self.config = json.dumps({
            'architecture': 'amd64', 'os': 'linux', 'config': {}, 'history': [],
            'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + _sha(raw)]},
        }).encode()
        self.image = json.dumps({'config': _descriptor(self.config),
                                 'layers': [_descriptor(self.layer)]}).encode()
        self.enterContext(patch.object(builder.metrics, 'SOURCE', 'stock@sha256:'+_sha(self.image)))
        self.enterContext(patch.object(builder.metrics, 'CONFIG', 'sha256:'+_sha(self.config)))
        self.write_base([self.layer])

    def write_base(self, layers):
        with tarfile.open(self.base, 'w') as archive:
            index = json.dumps({'manifests': [_descriptor(self.image)]}).encode()
            builder.add_file(archive, 'index.json', index)
            for blob in (self.image, self.config):
                builder.add_file(archive, 'blobs/sha256/'+_sha(blob), blob)
            for layer in layers:
                builder.add_file(archive, 'blobs/sha256/'+_sha(self.layer), layer)

    def test_wrong_input_rejected_before_extraction(self):
        target = self.root/'work'
        for pin in (builder.SOURCE_TAR, builder.GO_TAR):
            with self.assertRaisesRegex(ValueError, 'Wrong input'):
                builder.unpack(self.base, pin, target)
            self.assertFalse(target.exists())

    def test_stock_layer_must_be_unique_and_authentic(self):
        self.assertEqual(builder.stock_image(self.base), (self.config, [self.layer]))
        changed = self.layer[:-1] + bytes([self.layer[-1] ^ 1])
        for layers in ([], [changed], [self.layer, self.layer]):
            with self.subTest(count=len(layers)), self.assertRaises(ValueError):
                self.write_base(layers)
                builder.stock_image(self.base)

    def fixtures(self):
        pins = {}
        for pods, item in builder.VARIANTS.items():
            path = self.root/str(pods)
            builder.package(path, (self.config, [self.layer]), str(pods).encode(), pods)
            verified = verify_oci_archive(path)
            pins[pods] = item._replace(archive=_sha(path.read_bytes()),
                                       manifest=verified['manifest_digest'],
                                       config=verified['config_digest'])
        self.enterContext(patch.object(builder, 'VARIANTS', pins))
        self.enterContext(patch.object(builder, 'prepare', return_value=(None, None, None)))
        compile_step = self.enterContext(patch.object(
            builder, 'compile_program', side_effect=lambda *args: str(args[-1]).encode()))
        self.enterContext(patch('builtins.print'))
        return pins, compile_step

    def test_rebuild_order_and_private_outputs(self):
        pins, compile_step = self.fixtures()
        output = self.root/'images'
        builder.build(None, None, None, self.base, output)
        self.assertEqual([call.args[-1] for call in compile_step.call_args_list], [10, 100, 400])
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o700)
        self.assertEqual(len(list(output.iterdir())), 3)
        for item in pins.values():
            path = output/(item.tag+'.oci.tar')
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(_sha(path.read_bytes()), item.archive)
        with self.assertRaises(FileExistsError):
            builder.build(None, None, None, self.base, output)
        self.assertEqual(compile_step.call_count, 3)

    def test_later_pin_mismatch_withholds_all_three_images(self):
        pins, _ = self.fixtures()
        original = pins[100]
        for field in ('archive', 'manifest', 'config'):
            pins[100] = original._replace(**{field: getattr(pins[10], field)})
            output = self.root/field
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'differs?'):
                builder.build(None, None, None, self.base, output)
            self.assertEqual(list(output.iterdir()), [])
