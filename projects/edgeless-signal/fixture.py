"""Prepare the fixed R06 tomato fixture using only the Python standard library.

This module reads the companion training script as data and never executes it.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import time
import zipfile


PROJECT = Path(__file__).resolve().parent
SOURCE_PINS = {
    "archive": {"bytes": 10003060,
                "sha256": "5134d53a9d5e8d225bfa1c31d13d0c7f9da09b4c9edb9749168aa9a2ef0a1b63"},
    "readme": {"bytes": 806,
               "sha256": "2e5c7c4b47f967d8a0ef073a0faa39a793ce5689fd0f618bbf7907a5451871ba"},
    "code": {"bytes": 2389,
             "sha256": "276e96a9757254516c19c5f1cd4f5845d1204c891b74c221b30e0ab014deef17"},
}
RECIPE_SHA256 = "1d5b01ac622b1a59d45bb41560069e49bcb18b63e70f863d7b6133f40667d64e"
CLASSES = ("Tomato Dry", "Tomato Cut")
SOURCE_CLASSES = (*CLASSES, "Tobacco Cut", "Tobacco Dry", "Empty Pot", "Greenhouse Noises")
SAMPLE = re.compile(r"id_(0|[1-9][0-9]*)_sound_(0|[1-9][0-9]*)\.wav\Z")
MANIFEST_CAP = 1024**2
SOURCE_CAP = 16 * 1024**2
MATRIX_CAP = 16 * 1024**2


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _identity(info):
    return tuple(getattr(info, name) for name in (
        "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink", "st_size",
        "st_mtime_ns", "st_ctime_ns"))


def _read(path, cap, expected=None):
    """Read one bounded, unchanged regular source, without following symlinks."""
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Source path must be absolute and canonical")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_nlink != 1 or not 0 < before.st_size <= cap):
            raise ValueError("Unsafe source type, ownership or size")
        raw = stream.read(cap + 1)
        if len(raw) != before.st_size or len(raw) > cap:
            raise ValueError("Source size changed")
        if (_identity(before) != _identity(os.fstat(stream.fileno()))
                or _identity(before) != _identity(path.stat(follow_symlinks=False))):
            raise ValueError("Source identity changed during read")
    if expected is not None and (len(raw) != expected["bytes"] or _sha(raw) != expected["sha256"]):
        raise ValueError("Pinned source bytes/SHA-256 differ")
    return raw


def pcm_tensor(raw):
    """Return raw PCM and exact little-endian float32, with no fitted transform."""
    if len(raw) != 2046 or raw[:4] != b"RIFF" or raw[8:16] != b"WAVEfmt ":
        raise ValueError("Expected the complete standard 2046-byte RIFF/WAVE recording")
    if (struct.unpack_from("<I", raw, 4)[0] != len(raw) - 8
            or struct.unpack_from("<IHHIIHH", raw, 16) != (16, 1, 1, 500000, 1000000, 2, 16)
            or raw[36:40] != b"data" or struct.unpack_from("<I", raw, 40)[0] != 2002):
        raise ValueError("Expected PCM16 mono 500000Hz and exactly 1001 frames")
    pcm = raw[44:]
    values = struct.unpack("<1001h", pcm)
    tensor = struct.pack("<1001f", *(value / 32768 for value in values))
    return pcm, tensor


def _inventory(raw, deadline):
    samples, counts, names, logical = [], {}, set(), set()
    digests = {name: set() for name in ("wav", "pcm", "tensor")}
    plants = {}
    decoded = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        if not 0 < len(members) <= 6000:
            raise ValueError("ZIP member count exceeds source contract")
        for member in members:
            if time.monotonic() > deadline:
                raise TimeoutError("R06 preparation deadline exceeded")
            name = member.filename
            parts = name.rstrip("/").split("/")
            mode = member.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if (name in names or "\\" in name or name.startswith("/")
                    or any(part in ("", ".", "..") for part in parts)
                    or member.flag_bits & 1 or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                raise ValueError("Unsupported or duplicate ZIP member")
            names.add(name)
            if member.is_dir():
                if len(parts) != 1 or parts[0] not in SOURCE_CLASSES or member.file_size:
                    raise ValueError("Unexpected source directory")
                continue
            if (kind == stat.S_IFDIR or len(parts) != 2 or parts[0] not in SOURCE_CLASSES
                    or not 0 < member.file_size <= 16384):
                raise ValueError("Unexpected source class/member size")
            matched = SAMPLE.fullmatch(parts[1])
            if matched is None:
                raise ValueError("Expected canonical numeric plant/sound IDs")
            decoded += member.file_size
            if decoded > SOURCE_CAP:
                raise ValueError("Decoded source budget exceeded")
            with archive.open(member) as stream:
                data = stream.read(16385)
                if len(data) != member.file_size or len(data) > 16384 or stream.read(1):
                    raise ValueError("Changed or oversized WAV member")
            pcm, tensor = pcm_tensor(data)
            counts[parts[0]] = counts.get(parts[0], 0) + 1
            if parts[0] not in CLASSES:
                continue
            label = CLASSES.index(parts[0])
            plant, sound = (int(value) for value in matched.groups())
            sample_id = f"tomato:{plant}:{sound}"
            if sample_id in logical or (plant in plants and plants[plant] != label):
                raise ValueError("Duplicate sample or plant shared between class labels")
            logical.add(sample_id)
            plants[plant] = label
            hashes = {"wav": _sha(data), "pcm": _sha(pcm), "tensor": _sha(tensor)}
            for key, digest in hashes.items():
                if digest in digests[key]:
                    raise ValueError(f"Duplicate tomato {key} content")
                digests[key].add(digest)
            samples.append({"sample_id": sample_id, "member": name, "plant_id": plant,
                            "sound_id": sound, "label": label, "wav_sha256": hashes["wav"],
                            "pcm_sha256": hashes["pcm"], "_tensor": tensor})
    return sorted(samples, key=lambda row: (row["label"], row["plant_id"], row["sound_id"])), counts


def _rank(domain, label, plant):
    raw = json.dumps(["r06-tomato-v1", 20261107, domain, label, plant],
                     separators=(",", ":")).encode()
    return _sha(raw), plant


def _partition(samples):
    fixture_rows = []
    for label in (0, 1):
        plants = {}
        for row in samples:
            if row["label"] == label:
                plants.setdefault(row["plant_id"], []).append(row)
        eligible = [plant for plant, rows in plants.items() if len(rows) >= 2]
        if len(eligible) < 8 or len(plants) <= 8:
            raise ValueError("Insufficient plants for fixed balanced fixture and disjoint fit splits")
        selected = sorted(eligible, key=lambda plant: _rank("fixture", label, plant))[:8]
        remainder = sorted(set(plants) - set(selected),
                           key=lambda plant: _rank("validation", label, plant))
        validation = set(remainder[:(len(remainder) + 4) // 5])
        if len(validation) == len(remainder):
            raise ValueError("Both training and validation require plants of each label")
        for plant, rows in plants.items():
            if plant in selected:
                for index, row in enumerate(rows):
                    row["disposition"] = ("fixture" if index < 2
                                          else "excluded_fixture_plant_remainder")
            else:
                for row in rows:
                    row["disposition"] = "validation" if plant in validation else "training"
        for plant in selected:
            fixture_rows.extend(plants[plant][:2])
    return fixture_rows


def render(archive, readme, code):
    """Return deterministic bounded output bytes, with no output side effects."""
    recipe = _read(PROJECT / "fixture_recipe.json", MANIFEST_CAP)
    if _sha(recipe) != RECIPE_SHA256:
        raise ValueError("R06 recipe SHA-256 differs")
    paths = {"archive": archive, "readme": readme, "code": code}
    sources = {key: _read(path, SOURCE_CAP, SOURCE_PINS[key]) for key, path in paths.items()}
    rows, counts = _inventory(sources["archive"], time.monotonic() + 1800)
    fixture_rows = _partition(rows)
    binding = {"schema_version": 1, "recipe_sha256": _sha(recipe), "sources": SOURCE_PINS}
    disposition = {}
    for row in rows:
        disposition[row["disposition"]] = disposition.get(row["disposition"], 0) + 1
    public_rows = [{key: value for key, value in row.items() if not key.startswith("_")}
                   for row in rows]
    public_fixture = [{**{key: value for key, value in row.items() if not key.startswith("_")},
                       "tensor_sha256": _sha(row["_tensor"])} for row in fixture_rows]
    output = {
        "fixture_recipe.json": recipe,
        "fixture_manifest.json": _json({**binding, "kind": "R06TomatoFixture",
                                         "shape": [32, 1001, 1], "samples": public_fixture}),
        "split_manifest.json": _json({**binding, "kind": "R06TomatoSplits",
                                       "source_class_counts": counts, "dispositions": disposition,
                                       "samples": public_rows}),
    }
    matrices = {}
    matrix_bytes = 0
    for name in ("fixture", "training", "validation"):
        selected = fixture_rows if name == "fixture" else [
            row for row in rows if row["disposition"] == name]
        tensor = b"".join(row["_tensor"] for row in selected)
        labels = bytes(row["label"] for row in selected)
        matrix_bytes += len(tensor) + len(labels)
        if matrix_bytes > MATRIX_CAP:
            raise ValueError("Matrix output budget exceeded")
        output[f"{name}.f32le"] = tensor
        output[f"{name}.u8"] = labels
        matrices[name] = {"shape": [len(selected), 1001, 1], "dtype": "float32",
                          "byte_order": "little", "labels_dtype": "uint8",
                          "row_ids": [row["sample_id"] for row in selected],
                          "tensor_sha256": _sha(tensor), "labels_sha256": _sha(labels)}
    output["matrices.json"] = _json({**binding, "kind": "R06TomatoMatrices", "splits": matrices})
    if any(len(raw) > MANIFEST_CAP for name, raw in output.items() if name.endswith(".json")):
        raise ValueError("Generated metadata exceeds 1MiB")
    output["preparation.json"] = _json({**binding, "kind": "R06TomatoPreparation",
                                        "status": "complete", "files": {
                                            name: {"bytes": len(raw), "sha256": _sha(raw)}
                                            for name, raw in output.items()}})
    if sum(map(len, output.values())) > 64 * 1024**2:
        raise ValueError("Output allocation exceeds 64MiB")
    return output


def _directory(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Private directory must be absolute and canonical")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
                or (info.st_dev, info.st_ino) != (path.stat().st_dev, path.stat().st_ino)):
            raise ValueError("Expected owned private 0700 directory")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _same_directory(path, fd):
    held = os.fstat(fd)
    named = Path(path).stat(follow_symlinks=False)
    if (not stat.S_ISDIR(named.st_mode) or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
            or named.st_uid != os.getuid() or stat.S_IMODE(named.st_mode) != 0o700
            or Path(path).resolve() != Path(path)):
        raise ValueError("Private output directory identity changed")


def _write(fd, name, raw):
    """Publish a fixed output name exclusively within the held private directory."""
    temporary = f".{name}.partial"
    output = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=fd)
    with os.fdopen(output, "w+b") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        before = os.fstat(stream.fileno())
        stream.seek(0)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 2
                or before.st_size != len(raw) or stream.read(len(raw) + 1) != raw
                or _identity(before) != _identity(os.fstat(stream.fileno()))
                or _identity(before) != _identity(os.stat(temporary, dir_fd=fd,
                                                         follow_symlinks=False))
                or _identity(before) != _identity(os.stat(name, dir_fd=fd,
                                                         follow_symlinks=False))):
            raise ValueError("Output changed at exclusive publication boundary")
        os.unlink(temporary, dir_fd=fd)
        final = os.fstat(stream.fileno())
        if (final.st_nlink != 1
                or _identity(final) != _identity(os.stat(name, dir_fd=fd, follow_symlinks=False))):
            raise ValueError("Published output identity differs")
    os.fsync(fd)


def prepare(archive, readme, code, output):
    """Prepare an exclusive private cache, retaining partial outputs on failure."""
    files = render(archive, readme, code)
    output = Path(output)
    if not output.is_absolute() or output.name in ("", ".", ".."):
        raise ValueError("Output must be a fresh absolute private directory")
    parent = _directory(output.parent)
    fd = None
    try:
        _same_directory(output.parent, parent)
        os.mkdir(output.name, 0o700, dir_fd=parent)
        fd = os.open(output.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                     dir_fd=parent)
        _same_directory(output, fd)
        for name in sorted(set(files) - {"preparation.json"}):
            _same_directory(output, fd)
            _write(fd, name, files[name])
        _same_directory(output.parent, parent)
        _same_directory(output, fd)
        _write(fd, "preparation.json", files["preparation.json"])
        _same_directory(output, fd)
        os.fsync(parent)
    except BaseException as primary:
        if fd is not None:
            try:
                _write(fd, "failure.json", _json({"status": "failed",
                                                "failure_type": type(primary).__name__,
                                                "detail": str(primary)[:2048]}))
            except BaseException as secondary:
                primary.add_note(f"R06 failure evidence unavailable: {secondary}")
        raise
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def verify(archive, readme, code, output):
    """Recompute every byte from admitted sources and verify the complete allocation."""
    files = render(archive, readme, code)
    output = Path(output)
    fd = _directory(output)
    try:
        if set(os.listdir(fd)) != set(files):
            raise ValueError("Incomplete or unaccounted output allocation")
        for name, expected in files.items():
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(descriptor, "rb") as stream:
                before = os.fstat(stream.fileno())
                if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                        or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
                        or before.st_size != len(expected) or stream.read(len(expected) + 1) != expected
                        or _identity(before) != _identity(os.fstat(stream.fileno()))
                        or _identity(before) != _identity(os.stat(name, dir_fd=fd,
                                                                 follow_symlinks=False))):
                    raise ValueError("Prepared output bytes or identity differ")
        _same_directory(output, fd)
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "verify"))
    for name in ("archive", "readme", "code", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit as result:
        return int(result.code)
    try:
        operation = prepare if args.command == "prepare" else verify
        operation(args.archive, args.readme, args.code, args.output)
    except (ValueError, OSError, zipfile.BadZipFile, TimeoutError) as error:
        print(f"R06 fixture failed: {error}", file=sys.stderr)
        return 1
    print(f"R06 fixture {args.command} complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
