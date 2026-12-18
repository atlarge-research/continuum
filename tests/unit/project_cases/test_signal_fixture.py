"""Native-free checks for the project-owned R06 fixture entry point."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock
import zipfile


PROJECT = Path(__file__).resolve().parents[3] / "projects/edgeless-signal"


def wav(value):
    """A complete small PCM recording, unique for each synthetic sample."""
    pcm = struct.pack("<1001h", *([value] * 1001))
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, 500000, 1000000, 2, 16)
            + b"data" + struct.pack("<I", len(pcm)) + pcm)


class SignalFixtureTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue((PROJECT / "fixture.py").is_file(), "R06 preparation entry is missing")
        spec = importlib.util.spec_from_file_location("r06_fixture_test", PROJECT / "fixture.py")
        self.fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.fixture)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.root.chmod(0o700)
        self.archive = self.root / "source.zip"
        self.readme = self.root / "README.md"
        self.code = self.root / "CNN.py"
        self.readme.write_bytes(b"Synthetic documented plant identity\n")
        self.code.write_bytes(b"raise RuntimeError(\"must never execute\")\n")
        self.members = []
        for label, category in enumerate(("Tomato Dry", "Tomato Cut")):
            for plant in range(1 + label * 100, 13 + label * 100):
                for sound in range(1, 4):
                    value = label * 1000 + plant * 4 + sound
                    self.members.append((f"{category}/id_{plant}_sound_{sound}.wav", wav(value)))
        self.write_archive()
        self.pin_sources()

    def write_archive(self, reverse=False):
        with zipfile.ZipFile(self.archive, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in reversed(self.members) if reverse else self.members:
                archive.writestr(name, data)

    def pin_sources(self):
        pins = {}
        for key, path in (("archive", self.archive), ("readme", self.readme), ("code", self.code)):
            data = path.read_bytes()
            pins[key] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        self.fixture.SOURCE_PINS = pins

    def arguments(self, command, output):
        return [command, "--archive", str(self.archive), "--readme", str(self.readme),
                "--code", str(self.code), "--output", str(output)]

    def run_main(self, command, output):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return self.fixture.main(self.arguments(command, output))

    def test_prepare_verify_accounts_for_every_sound_and_excludes_fixture_plants(self):
        output = self.root / "prepared"
        self.assertEqual(self.run_main("prepare", output), 0)
        self.assertEqual(self.run_main("verify", output), 0)
        fixture = json.loads((output / "fixture_manifest.json").read_bytes())
        split = json.loads((output / "split_manifest.json").read_bytes())
        rows = split["samples"]
        self.assertEqual(len(rows), 72)
        self.assertEqual(len(fixture["samples"]), 32)
        self.assertEqual([row["label"] for row in fixture["samples"]], [0] * 16 + [1] * 16)
        groups = {}
        for row in rows:
            groups.setdefault(row["disposition"], set()).add(row["plant_id"])
        self.assertEqual(len(groups["fixture"]), 16)
        self.assertEqual(groups["fixture"], groups["excluded_fixture_plant_remainder"])
        self.assertEqual(len(groups["validation"]), 2)
        self.assertEqual(len(groups["training"]), 6)
        self.assertFalse(groups["training"] & groups["validation"])
        self.assertFalse(groups["fixture"] & (groups["training"] | groups["validation"]))
        matrix = json.loads((output / "matrices.json").read_bytes())
        for name, record in matrix["splits"].items():
            tensor = (output / f"{name}.f32le").read_bytes()
            labels = (output / f"{name}.u8").read_bytes()
            expected_rows = [row for row in rows if row["disposition"] == name]
            if name == "fixture":
                expected_rows = fixture["samples"]
            self.assertEqual(record["row_ids"], [row["sample_id"] for row in expected_rows])
            self.assertEqual(labels, bytes(row["label"] for row in expected_rows))
            self.assertEqual(len(tensor), len(expected_rows) * 1001 * 4)
            self.assertEqual(hashlib.sha256(tensor).hexdigest(), record["tensor_sha256"])
        self.assertEqual(os.stat(output).st_mode & 0o777, 0o700)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in output.iterdir()))

    def test_numeric_ranking_is_independent_of_zip_order(self):
        first = self.fixture.render(self.archive, self.readme, self.code)
        self.write_archive(reverse=True)
        self.pin_sources()
        second = self.fixture.render(self.archive, self.readme, self.code)
        a = json.loads(first["fixture_manifest.json"])["samples"]
        b = json.loads(second["fixture_manifest.json"])["samples"]
        self.assertEqual(a, b)
        self.assertEqual([row["plant_id"] for row in a[::2]],
                         [9, 8, 2, 5, 12, 3, 11, 4, 110, 108, 103, 107, 106, 111, 101, 104])
        self.assertTrue(all(row["sound_id"] in (1, 2) for row in a))

    def test_pcm_scaling_has_exact_golden_boundaries(self):
        raw = bytearray(wav(0))
        raw[44:54] = struct.pack("<5h", -32768, -1, 0, 1, 32767)
        pcm, tensor = self.fixture.pcm_tensor(bytes(raw))
        self.assertEqual(pcm[:10], bytes.fromhex("0080ffff00000100ff7f"))
        self.assertEqual(tensor[:20], bytes.fromhex("000080bf000000b8000000000000003800fe7f3f"))
        self.assertEqual(len(tensor), 4004)

    def test_wrong_riff_shape_and_truncation_are_rejected(self):
        for offset, replacement in ((0, b"RIFX"), (20, b"\x03\x00"), (22, b"\x02\x00"),
                                    (24, struct.pack("<I", 44100)), (34, b"\x08\x00"),
                                    (40, struct.pack("<I", 2000))):
            with self.subTest(offset=offset):
                raw = bytearray(wav(1))
                raw[offset:offset + len(replacement)] = replacement
                with self.assertRaises(ValueError):
                    self.fixture.pcm_tensor(bytes(raw))
        with self.assertRaises(ValueError):
            self.fixture.pcm_tensor(wav(1)[:-1])

    def test_duplicate_content_is_rejected_before_output(self):
        self.members[1] = (self.members[1][0], self.members[0][1])
        self.write_archive()
        self.pin_sources()
        output = self.root / "duplicate"
        self.assertEqual(self.run_main("prepare", output), 1)
        self.assertFalse(output.exists())

    def test_plant_shared_between_labels_and_insufficient_plants_are_rejected(self):
        self.members[-1] = ("Tomato Cut/id_1_sound_4.wav", self.members[-1][1])
        self.write_archive()
        self.pin_sources()
        with self.assertRaises(ValueError):
            self.fixture.render(self.archive, self.readme, self.code)
        self.members = self.members[:21]
        self.write_archive()
        self.pin_sources()
        with self.assertRaises(ValueError):
            self.fixture.render(self.archive, self.readme, self.code)

    def test_source_pin_failure_has_no_output(self):
        self.code.write_bytes(b"changed")
        output = self.root / "wrong-source"
        self.assertEqual(self.run_main("prepare", output), 1)
        self.assertFalse(output.exists())

    def test_nonplant_recording_instance_zero_is_excluded_not_a_tomato_plant(self):
        self.members.append(("Empty Pot/id_0_sound_1.wav", wav(30000)))
        self.members.append(("Greenhouse Noises/id_0_sound_1.wav", wav(30001)))
        self.write_archive()
        self.pin_sources()
        files = self.fixture.render(self.archive, self.readme, self.code)
        split = json.loads(files["split_manifest.json"])
        self.assertEqual(len(split["samples"]), 72)
        self.assertEqual(split["source_class_counts"]["Empty Pot"], 1)
        self.assertEqual(split["source_class_counts"]["Greenhouse Noises"], 1)

    def test_zip_escape_and_symlink_members_are_rejected(self):
        for name in ("../escape.wav", "/absolute.wav", "Tomato Dry\\id_1_sound_1.wav",
                     "Unexpected/id_1_sound_1.wav", "Tomato Dry/id_01_sound_1.wav"):
            with self.subTest(name=name):
                self.members.append((name, wav(30000)))
                self.write_archive()
                self.pin_sources()
                with self.assertRaises(ValueError):
                    self.fixture.render(self.archive, self.readme, self.code)
                self.members.pop()
        with zipfile.ZipFile(self.archive, "w") as archive:
            info = zipfile.ZipInfo("Tomato Dry/id_1_sound_1.wav")
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            archive.writestr(info, b"elsewhere")
        self.pin_sources()
        with self.assertRaises(ValueError):
            self.fixture.render(self.archive, self.readme, self.code)

    def test_existing_output_symlink_and_public_parent_reject_without_writes(self):
        output = self.root / "existing"
        output.mkdir(mode=0o700)
        self.assertEqual(self.run_main("prepare", output), 1)
        self.assertEqual(list(output.iterdir()), [])
        alias = self.root / "alias"
        alias.symlink_to(output, target_is_directory=True)
        self.assertEqual(self.run_main("prepare", alias), 1)
        self.root.chmod(0o755)
        self.assertEqual(self.run_main("prepare", self.root / "public"), 1)
        self.assertFalse((self.root / "public").exists())

    def test_partial_failure_preserves_primary_and_has_no_completion(self):
        output = self.root / "partial"
        primary = KeyboardInterrupt("cancel preparation")
        real_write = self.fixture._write

        def fail(fd, name, raw):
            if name == "matrices.json":
                raise primary
            return real_write(fd, name, raw)

        with mock.patch.object(self.fixture, "_write", fail):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.fixture.prepare(self.archive, self.readme, self.code, output)
        self.assertIs(caught.exception, primary)
        self.assertFalse((output / "preparation.json").exists())
        self.assertEqual(json.loads((output / "failure.json").read_bytes())["failure_type"],
                         "KeyboardInterrupt")
        self.assertEqual(self.run_main("verify", output), 1)

    def test_verify_rejects_matrix_mutation_and_extra_files(self):
        output = self.root / "mutated"
        self.assertEqual(self.run_main("prepare", output), 0)
        original = (output / "fixture.u8").read_bytes()
        (output / "fixture.u8").write_bytes(bytes([1]) + original[1:])
        self.assertEqual(self.run_main("verify", output), 1)
        (output / "fixture.u8").write_bytes(original)
        (output / "foreign").write_text("unaccounted")
        self.assertEqual(self.run_main("verify", output), 1)

    def test_help_does_not_read_sources_or_allocate(self):
        with mock.patch.object(self.fixture, "render", side_effect=AssertionError("source IO")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.fixture.main(["--help"]), 0)

    def test_source_mutation_during_read_fails_before_output(self):
        real_read = self.fixture.os.fstat
        touched = False

        def mutate(fd):
            nonlocal touched
            info = real_read(fd)
            if info.st_ino == self.archive.stat().st_ino and not touched:
                touched = True
                self.archive.write_bytes(self.archive.read_bytes() + b"changed")
            return info

        with mock.patch.object(self.fixture.os, "fstat", mutate):
            self.assertEqual(self.run_main("prepare", self.root / "source-drift"), 1)
        self.assertFalse((self.root / "source-drift").exists())

    def test_output_directory_substitution_does_not_write_outside(self):
        output = self.root / "output"
        saved = self.root / "saved-owned-output"
        outside = self.root / "outside"
        outside.mkdir(mode=0o700)
        real_write = self.fixture._write
        replaced = False

        def substitute(fd, name, raw):
            nonlocal replaced
            if not replaced:
                replaced = True
                output.rename(saved)
                output.symlink_to(outside, target_is_directory=True)
            return real_write(fd, name, raw)

        with mock.patch.object(self.fixture, "_write", substitute):
            self.assertEqual(self.run_main("prepare", output), 1)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertTrue((saved / "failure.json").exists())
        self.assertFalse((saved / "preparation.json").exists())

    def test_mutation_at_publication_boundary_cannot_report_success(self):
        output = self.root / "publication-drift"
        real_link = self.fixture.os.link

        def mutate(source, destination, **kwargs):
            if destination == "fixture.u8":
                fd = os.open(source, os.O_WRONLY, dir_fd=kwargs["src_dir_fd"])
                with os.fdopen(fd, "wb") as stream:
                    stream.write(b"wrong")
            return real_link(source, destination, **kwargs)

        with mock.patch.object(self.fixture.os, "link", mutate):
            self.assertEqual(self.run_main("prepare", output), 1)
        self.assertFalse((output / "preparation.json").exists())
        self.assertTrue((output / "failure.json").exists())

    def test_failure_receipt_error_cannot_replace_primary_cancellation(self):
        primary = KeyboardInterrupt("original cancellation")

        def fail(_fd, name, _raw):
            if name == "failure.json":
                raise OSError("evidence unavailable")
            raise primary

        with mock.patch.object(self.fixture, "_write", fail):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.fixture.prepare(self.archive, self.readme, self.code, self.root / "failed")
        self.assertIs(caught.exception, primary)
        self.assertTrue(any("evidence unavailable" in note
                            for note in getattr(primary, "__notes__", ())))

    def test_duplicate_logical_name_and_decode_caps_reject(self):
        self.members.append(self.members[0])
        with contextlib.redirect_stderr(io.StringIO()):
            self.write_archive()
        self.pin_sources()
        with self.assertRaises(ValueError):
            self.fixture.render(self.archive, self.readme, self.code)
        self.members = [("Tomato Dry/id_1_sound_1.wav", b"x" * 16385)]
        self.write_archive()
        self.pin_sources()
        with self.assertRaises(ValueError):
            self.fixture.render(self.archive, self.readme, self.code)


if __name__ == "__main__":
    unittest.main()
