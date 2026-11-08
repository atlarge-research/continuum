"""Prepare and observe private publisher/subscriber OCI builds with an admitted existing builder."""

# Standalone entry point loads the existing repository identity/receipt helpers below.
# Exact integer checks intentionally reject booleans; admission checks stay together.
# pylint: disable=wrong-import-position,unidiomatic-typecheck,too-many-boolean-expressions

from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time

sys.dont_write_bytecode = True
_SRC = Path(__file__).resolve().parent
_REPO = _SRC.parents[2]
sys.path.insert(0, str(_REPO))
from infrastructure.oci_image_identity import verify_leaf, verify_leaf_manifest
from input.configuration.runtime_receipt import (
    canonical_json, read_json_object, write_private_receipt,
)

_BASE_REF = (
    "docker.io/library/python@sha256:"
    "0f086103b026048cc50cb5da25ec435c023c5241a83fc44daea593377abc61c4"
)
_BASE_CONFIG = "sha256:313cf8f190a1abab00472c1f0c950c10486c22114bcd8aef2a8198fb587a6d18"
_MODEL_HASHES = {
    "model.tflite": "a6e60eb9b50ca82aedbe12f1340b3bfbc57d1e771b71d2f98bfed3cd01e339f9",
    "labels.txt": "0b3bf061c4308369f2bba235681459528ea80dbb97c8abd697d2d1ff07dfbc98",
}
_ASSET_ARCHIVES = {
    "flower": {
        "url": "https://storage.googleapis.com/download.tensorflow.org/example_images/flower_photos.tgz",
        "sha256": "4c54ace7911aaffe13a365c34f650e71dd5bf1be0a58b464e5a7183e3e595d9c",
        "bytes": 228813984, "compressed_cap": 256 * 1024**2, "decoded_cap": 256 * 1024**2,
    },
    "model": {
        "url": "https://storage.googleapis.com/download.tensorflow.org/models/"
               "mobilenet_v1_2018_02_22/mobilenet_v1_1.0_224.tgz",
        "sha256": "1ccb74dbd9c5f7aea879120614e91617db9534bdfaa53dfea54b7c14162e126b",
        "bytes": 94321541, "compressed_cap": 128 * 1024**2, "decoded_cap": 128 * 1024**2,
    },
    "labels": {
        "url": "https://storage.googleapis.com/download.tensorflow.org/models/"
               "mobilenet_v1_1.0_224_frozen.tgz",
        "sha256": "366a2d53008df0d2a82b375e2020bbc57e43bbe19971370e47b7f74ea0aaab91",
        "bytes": 19158152, "compressed_cap": 32 * 1024**2, "decoded_cap": 32 * 1024**2,
    },
}
_CATEGORIES = ("daisy", "dandelion", "roses", "sunflowers", "tulips")
_INPUT_SET = "tensorflow-flower60-ccby2-mobilenet-v1-1.0-224-v1"
_MODEL_NOTICE_FILES = (
    "model-labels.NOTICE.txt", "licenses/Apache-2.0.txt", "licenses/AOSP-MobileNet-README.txt",
    "licenses/Arm-labels-MIT.txt", "licenses/Arm-labels.txt.license", "licenses/WordNet-3.0.txt",
)
# The parent owns this exact child and enforces a hard archive deadline, including DNS.
# This fixed worker has no retry, redirect, ambient proxy or caller-selected origin policy.
_ASSET_DOWNLOAD = r'''
import hashlib,json,os,signal,ssl,stat,sys,time,urllib.request
url,destination,size,digest,seconds=sys.argv[1:]
size=int(size)
started=time.monotonic()
started_at=time.time()
deadline=started+float(seconds)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise ValueError("Asset redirects are unsupported")
def expired(*_args):
    raise TimeoutError("Asset connect/read deadline exceeded")
def remaining():
    value=min(10.0,deadline-time.monotonic())
    if value<=0:
        raise TimeoutError("Asset archive deadline exceeded")
    signal.setitimer(signal.ITIMER_REAL,value)
    return value
signal.signal(signal.SIGALRM,expired)
try:
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    request=urllib.request.Request(url,headers={"Accept-Encoding":"identity"})
    with opener.open(request,timeout=remaining()) as response:
        if response.status!=200 or response.geturl()!=url:
            raise ValueError("Asset response source/status differs")
        length=response.headers.get("Content-Length")
        if length is None or int(length)!=size:
            raise ValueError("Asset Content-Length differs")
        if response.headers.get("Content-Encoding","identity").lower()!="identity":
            raise ValueError("Asset content encoding differs")
        count=0
        hashed=hashlib.sha256()
        fd=int(destination)
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
            or stat.S_IMODE(info.st_mode)!=0o600 or info.st_size!=0
            or info.st_nlink!=1 or os.lseek(fd,0,os.SEEK_CUR)!=0):
            raise ValueError("Asset output descriptor differs")
        with os.fdopen(fd,"wb",closefd=False) as output:
            while True:
                remaining()
                chunk=response.read(min(65536,size-count+1))
                if not chunk:
                    break
                if len(chunk)>size-count:
                    raise ValueError("Asset response exceeds exact byte bound")
                output.write(chunk)
                hashed.update(chunk)
                count+=len(chunk)
            output.flush()
            os.fsync(output.fileno())
        if count!=size or hashed.hexdigest()!=digest:
            raise ValueError("Asset response length/SHA-256 differs")
        print(json.dumps({"url":url,"final_url":response.geturl(),"status":response.status,
            "bytes":count,"sha256":hashed.hexdigest(),"elapsed":time.monotonic()-started,
            "started_at_unix":started_at,"finished_at_unix":time.time(),
            "certificate_verification":"default verified HTTPS context","redirects":0}))
except BaseException as error:
    print(json.dumps({"failure_type":type(error).__name__,"detail":str(error)[:4096]}),file=sys.stderr)
    raise SystemExit(1)
finally:
    signal.setitimer(signal.ITIMER_REAL,0)
'''
_MAX_FILE = 128 * 1024**2
_MAX_ARCHIVE = 512 * 1024**2
_MAX_UNCOMPRESSED = 1024**3
_INDEX = "application/vnd.oci.image.index.v1+json"
_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _file_sha(path):
    hashed = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024**2):
            hashed.update(chunk)
    return hashed.hexdigest()


def _regular(path, limit=_MAX_FILE):
    path = Path(path)
    if (not path.is_absolute() or path.resolve() != path or not path.is_file()
        or path.is_symlink() or not stat.S_ISREG(path.stat().st_mode)
        or path.stat().st_size > limit):
        raise ValueError(f"Expected a bounded canonical regular file: {path}")
    return path.read_bytes()


def _private(path):
    path = Path(path)
    info = path.stat()
    if (path.resolve() != path or not path.is_dir() or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError(f"Expected an owner-private canonical directory: {path}")
    return path


def _fresh(path):
    path = Path(path).absolute()
    if path.parent.resolve() != path.parent:
        raise ValueError("Output parent must be canonical")
    path.mkdir(mode=0o700)
    return _private(path)


def _publish(path, value):
    if path.exists():
        raise FileExistsError(path)
    write_private_receipt(path, canonical_json(value) + b"\n", "classification build receipt")
    return path


def _source_git(role):
    relevant = [
        str(_SRC / "build_image.py"), str(_SRC / role), str(_SRC.parent / "README.md"),
        str(_SRC / "assets"),
    ]

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(_REPO), *args], env={"PATH": "/usr/bin:/bin"}, timeout=10,
        )

    return {
        "revision": git("rev-parse", "HEAD").decode().strip(),
        "epoch": int(git("show", "-s", "--format=%ct", "HEAD")),
        "full_status": git("status", "--porcelain=v1", "--untracked-files=all").decode(),
        "relevant_status": git("status", "--porcelain=v1", "--untracked-files=all", "--",
                               *relevant).decode(),
        "relevant_diff_sha256": _sha(git("diff", "--binary", "HEAD", "--", *relevant)),
    }


def _copy(data, destination, epoch):
    destination.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
    with destination.open("xb") as output:
        output.write(data)
    destination.chmod(0o644)
    os.utime(destination, (epoch, epoch))
    return {"sha256": _sha(data), "size": len(data), "mode": "0644"}


def _wheel_inputs(wheelhouse, lock):
    hashes = []
    for line in lock.decode().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(
            r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+!-]+ --hash=sha256:([0-9a-f]{64})", line,
        )
        if match is None:
            raise ValueError("Expected one exact package pin and SHA-256 per lock line")
        hashes.append(match[1])
    if not hashes or len(hashes) != len(set(hashes)):
        raise ValueError("Empty or duplicate wheel lock")
    wheelhouse = Path(wheelhouse).absolute()
    if wheelhouse.resolve() != wheelhouse:
        raise ValueError("Wheelhouse must be canonical")
    files = list(wheelhouse.glob("*.whl"))
    if len(files) > 32 or sum(file.stat().st_size for file in files) > 256 * 1024**2:
        raise ValueError("Wheelhouse exceeds its fixed budget")
    selected = {}
    for file in files:
        data = _regular(file)
        digest = _sha(data)
        if digest in hashes:
            if digest in selected:
                raise ValueError("Ambiguous wheel bytes")
            selected[digest] = (file.name, data)
    if set(selected) != set(hashes):
        raise ValueError("Missing or changed hash-locked wheel")
    return tuple(selected[digest] for digest in hashes)


def _fixed_from(data):
    """Admit only this recipe's literal single-stage base, not arbitrary Dockerfiles."""
    text = data.decode("utf-8")
    lines = text.splitlines()
    if (not lines or lines[0] != "FROM " + _BASE_REF
        or any(re.match(r"\s*#\s*(syntax|escape)\s*=", line, re.I) for line in lines)):
        raise ValueError("Expected the fixed literal FROM on the first line")
    joined = re.sub(r"\\\r?\n", "", text)
    stages = re.findall(r"^\s*FROM(?:\s|$)", joined, re.I | re.M)
    if len(stages) != 1:
        raise ValueError("Expected exactly one literal pinned FROM stage")


def _asset_identity(info):
    return tuple(getattr(info, key) for key in (
        "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink", "st_size",
        "st_mtime_ns", "st_ctime_ns",
    ))


def _asset_same(directory, name, descriptor):
    """Compare a single anchored name to its still-held inode without following links."""
    try:
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    held = os.fstat(descriptor)
    return (named.st_dev, named.st_ino) == (held.st_dev, held.st_ino)


def _asset_check_directory(path, descriptor):
    held = os.fstat(descriptor)
    named = path.stat(follow_symlinks=False)
    fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid")
    if (path.resolve() != path or not stat.S_ISDIR(held.st_mode)
        or held.st_uid != os.getuid() or stat.S_IMODE(held.st_mode) != 0o700
        or any(getattr(named, key) != getattr(held, key) for key in fields)):
        raise ValueError("Asset directory ownership or binding changed")


def _asset_close(descriptor, owner, primary):
    """Attempt owned close once; retain any earlier failure and annotate uncertainty."""
    try:
        os.close(descriptor)
    except BaseException as error:
        if primary is None:
            raise
        primary.add_note(f"Asset {owner} close unverified: {error}")


@contextmanager
def _asset_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        _asset_check_directory(path, descriptor)
        yield descriptor
    finally:
        _asset_close(descriptor, "cache directory", sys.exception())


def _asset_link(descriptor, directory, name):
    """Linux fd-source linking requires the explicit destination dirfd; no path fallback."""
    os.link(f"/proc/self/fd/{descriptor}", name, dst_dir_fd=directory, follow_symlinks=True)


def _asset_receipt(directory, name, raw):
    """Publish only acquisition evidence into its held attempt directory."""
    if name not in ("stdout", "stderr", "acquisition.json"):
        raise ValueError("Unexpected acquisition receipt name")
    temporary = ".receipt-" + os.urandom(16).hex()
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                         | os.O_CLOEXEC, 0o600, dir_fd=directory)
    try:
        with os.fdopen(os.dup(descriptor), "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        _asset_link(descriptor, directory, name)
        if not _asset_same(directory, name, descriptor):
            raise ValueError("Acquisition receipt binding changed")
        os.fsync(directory)
    finally:
        primary = sys.exception()
        try:
            if _asset_same(directory, temporary, descriptor):
                os.unlink(temporary, dir_fd=directory)
        except BaseException as error:
            if primary is None:
                raise
            primary.add_note(f"Asset receipt temporary unlink unverified: {error}")
        finally:
            _asset_close(descriptor, "receipt", primary if primary is not None else sys.exception())


def _asset_archive(path, record, selected, *, directory=None, descriptor=None, promotion=None):
    """Read this pinned source's finite regular/directory tar stream without extraction."""
    result, names, photos = {}, set(), {category: [] for category in _CATEGORIES}
    fd = (os.dup(descriptor) if descriptor is not None else os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory))
    with os.fdopen(fd, "rb") as source:
        source.seek(0)
        before = os.fstat(source.fileno())
        links = 1
        if promotion is not None:
            attempt_fd, output_fd = promotion
            if (not _asset_same(attempt_fd, "payload.partial", output_fd)
                or not _asset_same(directory, path, output_fd)
                or (before.st_dev, before.st_ino) != (
                    os.fstat(output_fd).st_dev, os.fstat(output_fd).st_ino)):
                raise ValueError("Asset promotion inode binding changed")
            links = 2
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != links
            or before.st_size != record["bytes"] or before.st_size > record["compressed_cap"]):
            raise ValueError("Unsafe or changed asset archive size/ownership")
        hashed = hashlib.sha256()
        while chunk := source.read(65536):
            hashed.update(chunk)
        if hashed.hexdigest() != record["sha256"]:
            raise ValueError("Asset archive SHA-256 differs")
        source.seek(0)
        decoded = 0
        with gzip.GzipFile(fileobj=source) as stream:
            def read(size):
                nonlocal decoded
                if not 0 <= size <= record["decoded_cap"] - decoded:
                    raise ValueError("Asset decoded stream exceeds its budget")
                value = stream.read(size)
                decoded += len(value)
                return value

            while True:
                block = read(512)
                if len(block) != 512:
                    raise ValueError("Truncated asset tar header")
                if block == b"\0" * 512:
                    if read(512) != b"\0" * 512:
                        raise ValueError("Invalid asset tar end marker")
                    while True:
                        remaining = record["decoded_cap"] - decoded
                        if remaining <= 0:
                            raise ValueError("Asset decoded stream exhausted its budget before EOF")
                        tail = read(min(65536, remaining))
                        if not tail:
                            break
                        if tail.strip(b"\0"):
                            raise ValueError("Unexpected asset trailing stream")
                    break
                member = tarfile.TarInfo.frombuf(block, "utf-8", "strict")
                name = PurePosixPath(member.name)
                if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                    or name.is_absolute() or ".." in name.parts or "\\" in member.name
                    or str(name) in names or len(names) >= 8192
                    or not 0 <= member.size <= _MAX_FILE
                    or (member.isdir() and member.size)):
                    raise ValueError("Unsupported or duplicate asset tar member")
                names.add(str(name))
                if (member.isfile() and len(name.parts) == 3
                    and name.parts[0] == "flower_photos" and name.parts[1] in photos
                    and member.name.endswith(".jpg")):
                    photos[name.parts[1]].append(member.name)
                expected = selected.get(member.name)
                if expected and (member.size != expected.get("bytes", member.size)
                                 or member.size > expected["limit"]):
                    raise ValueError("Selected asset member size differs")
                chunks, remaining = [], member.size
                while remaining:
                    chunk = read(min(65536, remaining))
                    if not chunk:
                        raise ValueError("Truncated asset member")
                    if expected:
                        chunks.append(chunk)
                    remaining -= len(chunk)
                padding = (-member.size) % 512
                if len(read(padding)) != padding:
                    raise ValueError("Truncated asset padding")
                if expected:
                    value = b"".join(chunks)
                    if _sha(value) != expected["sha256"]:
                        raise ValueError("Selected asset member SHA-256 differs")
                    result[member.name] = value
        if _asset_identity(before) != _asset_identity(os.fstat(source.fileno())):
            raise ValueError("Asset archive identity changed during verification")
        if _asset_identity(before) != _asset_identity(
                os.stat(path, dir_fd=directory, follow_symlinks=False)):
            raise ValueError("Asset cache entry changed during verification")
        if promotion is not None and not _asset_same(attempt_fd, "payload.partial", output_fd):
            raise ValueError("Asset partial binding changed during final verification")
    if set(result) != set(selected):
        raise ValueError("Missing selected asset member")
    return result, photos


def _asset_preserve(output_fd, attempt_fd, cap):
    """Keep rejected raw bytes reachable before rollback or the final descriptor close."""
    if _asset_same(attempt_fd, "payload.partial", output_fd):
        return {"name": "payload.partial", "complete": True, "method": "held partial"}
    try:
        _asset_link(output_fd, attempt_fd, "payload.partial")
        if not _asset_same(attempt_fd, "payload.partial", output_fd):
            raise ValueError("Restored asset partial binding changed")
        os.fsync(attempt_fd)
        return {"name": "payload.partial", "complete": True, "method": "restored link"}
    except (OSError, ValueError) as link_error:
        restoration = str(link_error)
    name = "diagnostic-" + os.urandom(16).hex() + ".partial"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o600, dir_fd=attempt_fd)
    before, count, hashed = os.fstat(output_fd), 0, hashlib.sha256()
    try:
        with os.fdopen(os.dup(fd), "wb") as output:
            while count < cap:
                chunk = os.pread(output_fd, min(65536, cap - count), count)
                if not chunk:
                    break
                output.write(chunk)
                count += len(chunk)
                hashed.update(chunk)
            output.flush()
            os.fsync(output.fileno())
        if not _asset_same(attempt_fd, name, fd):
            raise ValueError("Asset diagnostic binding changed")
        os.fsync(attempt_fd)
        stable = _asset_identity(before) == _asset_identity(os.fstat(output_fd))
        return {"name": name, "complete": stable and count == before.st_size,
                "bytes": count, "sha256": hashed.hexdigest(), "method": "bounded fd copy",
                "stable": stable, "truncated": count < before.st_size,
                "link_error": restoration}
    finally:
        _asset_close(fd, "preservation", sys.exception())


def _cached_asset(cache, record, selected, deadline, *, cache_fd=None):
    if cache_fd is None:
        with _asset_directory(cache) as held:
            return _cached_asset(cache, record, selected, deadline, cache_fd=held)
    _asset_check_directory(cache, cache_fd)
    name = record["sha256"] + ".tgz"
    try:
        os.stat(name, dir_fd=cache_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        result = _asset_archive(name, record, selected, directory=cache_fd)
        _asset_check_directory(cache, cache_fd)
        return result
    timeout = min(600, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("Aggregate asset acquisition deadline exceeded")
    attempt_name = "acquire-" + os.urandom(16).hex()
    _asset_check_directory(cache, cache_fd)
    os.mkdir(attempt_name, 0o700, dir_fd=cache_fd)
    attempt_fd = os.open(attempt_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                         | os.O_CLOEXEC, dir_fd=cache_fd)
    try:
        return _acquire_asset(cache, cache_fd, attempt_name, attempt_fd, name, record,
                              selected, timeout)
    finally:
        # The acquisition owns its output descriptor, including every failure path.
        _asset_close(attempt_fd, "attempt directory", sys.exception())


def _acquire_asset(cache, cache_fd, attempt_name, attempt_fd, name, record, selected, timeout):
    attempt = cache / attempt_name
    child, failure, stdout, stderr = None, None, b"", b""
    cleanup_verified, promoted, preservation = False, False, None
    output_fd = None
    started = time.monotonic()

    def bindings():
        _asset_check_directory(cache, cache_fd)
        _asset_check_directory(attempt, attempt_fd)
        if not _asset_same(cache_fd, attempt_name, attempt_fd):
            raise ValueError("Asset attempt binding changed")

    def rollback():
        nonlocal preservation
        if output_fd is None:
            return
        try:
            preservation = _asset_preserve(output_fd, attempt_fd, record["compressed_cap"])
        except BaseException as error:
            preservation = {"complete": False, "error": str(error)}
            failure.add_note(f"Asset raw-byte preservation unverified: {error}")
        try:
            if promoted:
                if not _asset_same(cache_fd, name, output_fd):
                    failure.add_note("Asset final rollback unverified: named inode changed")
                elif preservation.get("complete"):
                    os.unlink(name, dir_fd=cache_fd)
                    os.fsync(cache_fd)
                else:
                    failure.add_note("Asset final retained: complete raw-byte preservation unverified")
        except BaseException as error:
            failure.add_note(f"Asset final rollback unverified: {error}")

    try:
        try:
            bindings()
            output_fd = os.open("payload.partial", os.O_RDWR | os.O_CREAT | os.O_EXCL
                                | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=attempt_fd)
            bindings()
            argv = [sys.executable, "-I", "-B", "-c", _ASSET_DOWNLOAD, record["url"],
                    str(output_fd), str(record["bytes"]), record["sha256"], str(timeout)]
            child = subprocess.Popen(  # pylint: disable=consider-using-with
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={}, close_fds=True, pass_fds=(output_fd,),
            )
            stdout, stderr = child.communicate(
                timeout=max(.001, timeout - (time.monotonic() - started)))
            bindings()
            if child.returncode != 0 or stderr or len(stdout) > 16384:
                raise ValueError("Fixed asset download child failed")
            observed = json.loads(stdout, object_pairs_hook=_unique)
            if any(observed.get(key) != value for key, value in {
                "url": record["url"], "final_url": record["url"], "status": 200,
                "bytes": record["bytes"], "sha256": record["sha256"], "redirects": 0,
                "certificate_verification": "default verified HTTPS context",
            }.items()):
                raise ValueError("Fixed asset download observation differs")
            _asset_archive("payload.partial", record, selected, directory=attempt_fd,
                           descriptor=output_fd)
            before = os.fstat(output_fd)
            bindings()
            if not _asset_same(attempt_fd, "payload.partial", output_fd):
                raise ValueError("Asset partial binding changed before promotion")
            try:
                _asset_link(output_fd, cache_fd, name)
            except FileExistsError:
                result = _asset_archive(name, record, selected, directory=cache_fd)
            else:
                promoted = True
                after = os.fstat(output_fd)
                fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_size",
                          "st_mtime_ns")
                if (before.st_nlink != 1 or after.st_nlink != 2
                    or any(getattr(before, key) != getattr(after, key) for key in fields)):
                    raise ValueError("Asset partial changed during promotion")
                result = _asset_archive(name, record, selected, directory=cache_fd,
                                        promotion=(attempt_fd, output_fd))
                verified = os.fstat(output_fd)
                bindings()
                os.fsync(output_fd)
                os.fsync(cache_fd)
                if not _asset_same(attempt_fd, "payload.partial", output_fd):
                    raise ValueError("Asset partial binding changed after promotion")
                os.unlink("payload.partial", dir_fd=attempt_fd)
                final = os.fstat(output_fd)
                if (final.st_nlink != 1
                    or any(getattr(verified, key) != getattr(final, key) for key in fields)
                    or not _asset_same(cache_fd, name, output_fd)):
                    raise ValueError("Asset final binding changed after partial removal")
                os.fsync(attempt_fd)
                os.fsync(cache_fd)
            bindings()
        except BaseException as exc:
            failure = exc
            if isinstance(exc, subprocess.TimeoutExpired):
                stdout, stderr = exc.output or b"", exc.stderr or b""
        finally:
            if child is not None:
                try:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=3)
                    cleanup_verified = True
                    if failure is not None:
                        stdout, stderr = child.communicate(timeout=3)
                except BaseException as error:
                    if failure is None:
                        failure = error
                    else:
                        failure.add_note(f"Asset child cleanup unverified: {error}")
        if failure is not None:
            rollback()

        def receipt():
            return canonical_json({
                "url": record["url"], "archive_sha256": record["sha256"],
                "archive_bytes": record["bytes"], "start_monotonic": started,
                "end_monotonic": time.monotonic(), "deadline_seconds": timeout,
                "returncode": child.returncode if child is not None else None,
                "child_pid": getattr(child, "pid", None),
                "child_cleanup_verified": cleanup_verified,
                "failure_type": type(failure).__name__ if failure else None,
                "secondary_errors": list(getattr(failure, "__notes__", ())),
                "cache_promoted_or_verified_winner": failure is None,
                "partial_exists": output_fd is not None and _asset_same(
                    attempt_fd, "payload.partial", output_fd),
                "raw_preservation": preservation,
            }) + b"\n"

        try:
            for stream, raw in (("stdout", stdout), ("stderr", stderr)):
                if failure is None:
                    bindings()
                _asset_receipt(attempt_fd, stream, raw[:16384])
                if failure is None:
                    bindings()
            _asset_receipt(attempt_fd, "acquisition.json", receipt())
            if failure is None:
                bindings()
        except BaseException as error:
            if failure is None:
                failure = error
            else:
                failure.add_note(f"Asset acquisition receipt failed: {error}")
            rollback()
            try:
                _asset_receipt(attempt_fd, "acquisition.json", receipt())
            except BaseException as secondary:
                failure.add_note(f"Asset acquisition receipt failed: {secondary}")
        if failure is not None:
            raise failure
        return result
    finally:
        if output_fd is not None:
            _asset_close(output_fd, "output", sys.exception())


def _asset_inputs(role):
    cache = _SRC / ".asset-cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    with _asset_directory(cache) as cache_fd:
        result = _selected_asset_inputs(role, cache, cache_fd)
        _asset_check_directory(cache, cache_fd)
        return result


def _model_label_notices(binding):
    """Verify the finite versioned tracked notice bundle before asset acquisition."""
    if (not isinstance(binding, dict)
        or set(binding) != {"kind", "schema_version", "publication_authorized", "files"}
        or binding["kind"] != "ContinuumModelLabelsNoticeBinding"
        or type(binding["schema_version"]) is not int or binding["schema_version"] != 1
        or binding["publication_authorized"] is not False
        or not isinstance(binding["files"], list)
        or len(binding["files"]) != len(_MODEL_NOTICE_FILES)):
        raise ValueError("Expected versioned model/label notice binding")
    records, total = {}, 0
    for row in binding["files"]:
        if (not isinstance(row, dict) or set(row) != {"path", "bytes", "sha256"}
            or not isinstance(row["path"], str) or row["path"] not in _MODEL_NOTICE_FILES
            or row["path"] in records or type(row["bytes"]) is not int
            or not 0 < row["bytes"] <= 65536 or not isinstance(row["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) is None):
            raise ValueError("Unexpected finite model/label notice record")
        records[row["path"]] = row
        total += row["bytes"]
    if set(records) != set(_MODEL_NOTICE_FILES) or total > 65536:
        raise ValueError("Missing or excessive model/label notices")
    inputs = {}
    for name in _MODEL_NOTICE_FILES:
        raw = _regular(_SRC / "assets" / name, 65536)
        if len(raw) != records[name]["bytes"] or _sha(raw) != records[name]["sha256"]:
            raise ValueError("Model/label notice size or SHA-256 differs")
        inputs["src/notices/" + name] = raw
    return inputs


def _selected_asset_inputs(role, cache, cache_fd):
    """Select only the fixed licensed photos or exact model/labels from private cache."""
    raw = _regular(_SRC / "assets/inputs.json", 2 * 1024**2)
    manifest = json.loads(raw, object_pairs_hook=_unique)
    if (manifest.get("kind") != "ContinuumClassificationAssetInputs"
        or type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1
        or manifest.get("input_set") != _INPUT_SET):
        raise ValueError("Unexpected fixed classification asset manifest")
    deadline = time.monotonic() + 1800
    inputs = {"src/classification-inputs.json": raw}
    if role == "publisher":
        photos, record = manifest["photos"], _ASSET_ARCHIVES["flower"]
        if any(photos[key] != record[target] for key, target in (
            ("url", "url"), ("archive_sha256", "sha256"), ("archive_bytes", "bytes"),
        )):
            raise ValueError("Unexpected flower archive source")
        images = photos["images"]
        selected = {}
        for category in _CATEGORIES:
            group = sorted((i for i in images if i["category"] == category),
                           key=lambda image: image["member"])
            if len(group) != 12:
                raise ValueError("Expected twelve flower images per category")
            for rank, image in enumerate(group, 1):
                if (image["member"] in selected or not image["member"].startswith(
                        f"flower_photos/{category}/") or not image["member"].endswith(".jpg")
                    or len(PurePosixPath(image["member"]).parts) != 3
                    or image["context_path"] != f"src/images/flower_{category}_{rank:02d}.JPEG"
                    or type(image["bytes"]) is not int or not 0 < image["bytes"] <= 1024**2
                    or re.fullmatch(r"[0-9a-f]{64}", image["sha256"]) is None
                    or not isinstance(image["dimensions"], list) or len(image["dimensions"]) != 2
                    or any(type(n) is not int or not 0 < n <= 10000 for n in image["dimensions"])
                    or not isinstance(image["attribution"], str) or not image["attribution"]
                    or "\n" in image["attribution"] or "\r" in image["attribution"]):
                    raise ValueError("Unexpected flower selection/destination")
                selected[image["member"]] = {**image, "limit": 1024**2}
        if len(images) != 60 or len(selected) != 60:
            raise ValueError("Expected exactly sixty flower images")
        license_name = photos["license_member"]
        if license_name != "flower_photos/LICENSE.txt":
            raise ValueError("Unexpected flower license member")
        # License size is bounded independently; its exact full SHA binds every attribution line.
        license_record = {"sha256": photos["license_sha256"], "limit": 2 * 1024**2}
        # The source license size is read from its pinned archive, unlike selected image sizes.
        selected[license_name] = license_record
        values, actual = _cached_asset(cache, record, selected, deadline, cache_fd=cache_fd)
        if any(sorted(actual[category])[:12] != sorted(i["member"] for i in images
               if i["category"] == category) for category in _CATEGORIES):
            raise ValueError("Flower selection differs from lexical source membership")
        notice = _regular(_SRC / "assets/flower60.NOTICE.txt", 2 * 1024**2)
        license_lines, notice_lines = values[license_name].decode().splitlines(), notice.decode().splitlines()
        if (any(line not in notice_lines for line in license_lines[:3])
            or any(image["attribution"] not in license_lines
                   or image["attribution"] not in notice_lines for image in images)):
            raise ValueError("Missing exact flower notice/attribution")
        inputs.update({image["context_path"]: values[image["member"]] for image in images})
        inputs["src/flower60.NOTICE.txt"] = notice
    else:
        inputs.update(_model_label_notices(manifest["model_labels"].get("notice_binding")))
        sources = manifest["model_labels"]["sources"]
        if len(sources) != 2 or {r["kind"] for r in sources} != {"model", "labels"}:
            raise ValueError("Expected exact model and label archives")
        for source in sources:
            record = _ASSET_ARCHIVES[source["kind"]]
            name = "model.tflite" if source["kind"] == "model" else "labels.txt"
            member = ("./mobilenet_v1_1.0_224.tflite" if name == "model.tflite"
                      else "mobilenet_v1_1.0_224/labels.txt")
            if (source["url"] != record["url"] or source["archive_sha256"] != record["sha256"]
                or source["archive_bytes"] != record["bytes"] or source["member"] != member
                or source["member_sha256"] != _MODEL_HASHES[name]):
                raise ValueError("Unexpected exact model/label source")
            values, _photos = _cached_asset(cache, record,
                {member: {"bytes": source["bytes"], "sha256": _MODEL_HASHES[name],
                          "limit": _MAX_FILE}}, deadline, cache_fd=cache_fd)
            inputs["src/" + name] = values[member]
    return inputs, manifest["input_set"], _sha(raw)


def prepare(role, wheelhouse, output):
    """Snapshot exactly one role's internal candidate inputs into a fresh private allocation."""
    directory = _fresh(output)
    try:
        if role not in ("publisher", "subscriber"):
            raise ValueError("Unsupported classification role")
        source = _source_git(role)
        epoch = source["epoch"]
        context = directory / "context"
        context.mkdir(mode=0o700)
        inputs = {"Dockerfile": _regular(_SRC / role / "Dockerfile")}
        _fixed_from(inputs["Dockerfile"])
        for name in (role + ".py", "requirements.txt"):
            inputs["src/" + name] = _regular(_SRC / role / "src" / name)
        assets, input_set, manifest_sha256 = _asset_inputs(role)
        inputs.update(assets)
        inputs.update({
            "wheels/" + name: data
            for name, data in _wheel_inputs(wheelhouse, inputs["src/requirements.txt"])
        })
        files = {name: _copy(data, context / name, epoch) for name, data in sorted(inputs.items())}
        for folder in sorted((path for path in context.rglob("*") if path.is_dir()), reverse=True):
            folder.chmod(0o755)
            os.utime(folder, (epoch, epoch))
        return _publish(directory / "expected.json", {
            "kind": "ContinuumClassificationBuildInputs", "schema_version": 1,
            "role": role, "platform": "linux/amd64", "producer_git": source, "consumer_git": None,
            "base": {"reference": _BASE_REF, "config_digest": _BASE_CONFIG},
            "driver_sha256": _sha(_regular(Path(__file__).resolve())),
            "input_set": input_set, "asset_manifest_sha256": manifest_sha256,
            "recipe_inputs": {
                name: _sha(_regular(_SRC / role / name))
                for name in ("docker.sh", "src/requirements.in")
            },
            "files": files,
            "model_labels_notice_binding": {
                "schema_version": 1,
                "files": {name: record for name, record in files.items()
                          if name.startswith("src/notices/")},
            } if role == "subscriber" else None,
            "distribution": {"photos": "approved-flower60-attribution-included"
                             if role == "publisher" else "not_applicable",
                             "model_labels_notices": "versioned-source-notices-included"
                             if role == "subscriber" else "not_applicable",
                             "publication_authorized": False},
        })
    except BaseException as exc:
        try:
            receipt = _publish(directory / "failure.json", {
                "stage": "prepare", "detail": str(exc), "failure_type": type(exc).__name__,
                "secondary_errors": list(getattr(exc, "__notes__", ())),
            })
            exc.add_note(f"Preparation receipt: {receipt}")
        except BaseException as receipt_error:
            exc.add_note(f"Preparation receipt failed: {receipt_error}")
        raise


def _snapshot(prepared, expected, output):
    context = _private(prepared / "context")
    target = output / "context"
    target.mkdir(mode=0o700)
    names = set(expected["files"])
    directories = {str(parent) for name in names for parent in PurePosixPath(name).parents
                   if str(parent) != "."}
    if {str(path.relative_to(context)) for path in context.rglob("*")} != names | directories:
        raise ValueError("Prepared context contains missing or extra inputs")
    for name, record in expected["files"].items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Invalid context path")
        data = _regular(context / name)
        if (len(data) != record["size"] or _sha(data) != record["sha256"]
            or stat.S_IMODE((context / name).stat().st_mode) != int(record["mode"], 8)):
            raise ValueError(f"Changed prepared input: {name}")
        _copy(data, target / name, expected["producer_git"]["epoch"])
    for folder in sorted((p for p in target.rglob("*") if p.is_dir()), reverse=True):
        folder.chmod(0o755)
        os.utime(folder, (expected["producer_git"]["epoch"],) * 2)
    return target


def _start_ticks(pid):
    fields = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rpartition(")")[2].split()
    if len(fields) <= 19 or fields[0] in {"Z", "X", "x"}:
        raise ValueError("Admitted builder listener is not active")
    return int(fields[19])


def _admit_builder(path, expected_sha, output):
    raw = _regular(Path(path).absolute(), 64 * 1024)
    if _sha(raw) != expected_sha:
        raise ValueError("Builder admission SHA-256 differs")
    proof = json.loads(raw, object_pairs_hook=_unique)
    keys = {
        "kind", "schema_version", "uid", "root", "root_dev", "root_ino", "store", "store_dev",
        "store_ino", "socket", "socket_dev", "socket_ino", "listener_pid", "listener_start_ticks",
        "buildctl", "buildctl_sha256", "platform", "qualified_rootless_isolation",
    }
    if (set(proof) != keys or proof["kind"] != "ContinuumQualifiedPrivateBuildkit"
        or proof["schema_version"] != 1 or proof["uid"] != os.getuid()
        or proof["platform"] != "linux/amd64" or proof["qualified_rootless_isolation"] is not True):
        raise ValueError("Invalid independently qualified builder admission")
    numeric = ("schema_version", "uid", "root_dev", "root_ino", "store_dev", "store_ino",
               "socket_dev", "socket_ino", "listener_pid", "listener_start_ticks")
    if (any(type(proof[key]) is not int or proof[key] < 0 for key in numeric)
        or proof["listener_pid"] == 0 or proof["listener_start_ticks"] == 0):
        raise ValueError("Builder admission has invalid numeric identities")
    root, store = _private(proof["root"]), _private(proof["store"])
    if store == root or not store.is_relative_to(root):
        raise ValueError("Builder store is outside its private root")
    for name, value in (("root", root), ("store", store)):
        info = value.stat()
        if (info.st_dev, info.st_ino) != (proof[name + "_dev"], proof[name + "_ino"]):
            raise ValueError("Builder private root/store identity changed")
    address = Path(proof["socket"])
    if address.resolve() != address or not address.is_relative_to(root):
        raise ValueError("Builder socket is outside its canonical private root")
    info = address.stat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
        or (info.st_dev, info.st_ino) != (proof["socket_dev"], proof["socket_ino"])
        or _start_ticks(proof["listener_pid"]) != proof["listener_start_ticks"]):
        raise ValueError("Admitted builder socket/process identity changed")
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(2)
        peer.connect(str(address))
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        pid, uid, _gid = struct.unpack("3i", credentials)
    if (pid, uid) != (proof["listener_pid"], os.getuid()):
        raise ValueError("Builder listener differs from its independent admission")
    if _start_ticks(pid) != proof["listener_start_ticks"]:
        raise ValueError("Builder listener changed during binding")
    client = _regular(Path(proof["buildctl"]))
    if _sha(client) != proof["buildctl_sha256"]:
        raise ValueError("Pinned buildctl bytes differ")
    tool = output / "buildctl"
    with tool.open("xb") as stream:
        stream.write(client)
    tool.chmod(0o700)
    write_private_receipt(output / "builder-admission.json", raw, "builder admission")
    return {"client": str(tool), "address": "unix://" + str(address)}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate OCI JSON key")
        result[key] = value
    return result


def verify_oci_archive(path):
    """Authenticate OCI bytes and streamed ordered layer diff IDs without extracting files."""
    if path.stat().st_size > _MAX_ARCHIVE:
        raise ValueError("OCI archive exceeds its fixed budget")
    with tarfile.open(path, "r:") as archive:
        members = {}
        seen_names = set()
        declared_bytes = 0
        for member in archive:
            if len(seen_names) >= 4096 or member.name in seen_names:
                raise ValueError("Too many or duplicate OCI members")
            seen_names.add(member.name)
            if member.isdir():
                continue
            declared_bytes += member.size
            if (not member.isfile() or member.issparse() or member.size < 0
                or declared_bytes > _MAX_ARCHIVE):
                raise ValueError("Invalid OCI member")
            if member.name not in {"index.json", "oci-layout"} and not re.fullmatch(
                r"blobs/sha256/[0-9a-f]{64}", member.name,
            ):
                raise ValueError("Unexpected OCI member path")
            members[member.name] = member
            if member.name.startswith("blobs/"):
                hashed = hashlib.sha256()
                with archive.extractfile(member) as stream:
                    while chunk := stream.read(1024**2):
                        hashed.update(chunk)
                if hashed.hexdigest() != member.name.rsplit("/", 1)[1]:
                    raise ValueError("OCI compressed/blob SHA-256 differs")

        def read(name, limit=2 * 1024**2):
            member = members[name]
            if member.size > limit:
                raise ValueError("OCI metadata exceeds its budget")
            return archive.extractfile(member).read()

        def blob(descriptor):
            name = "blobs/sha256/" + descriptor["digest"].removeprefix("sha256:")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", descriptor["digest"]):
                raise ValueError("Invalid OCI descriptor digest")
            if members[name].size != descriptor["size"]:
                raise ValueError("OCI descriptor size differs")
            return read(name)

        def obj(raw):
            return json.loads(raw, object_pairs_hook=_unique)

        index_raw = read("index.json")
        if obj(read("oci-layout")) != {"imageLayoutVersion": "1.0.0"}:
            raise ValueError("Unsupported OCI layout")
        runnable, attestations, seen = [], [], set()

        def visit(index, depth=0):
            if (depth > 3 or index.get("schemaVersion") != 2
                or ("mediaType" in index and index["mediaType"] != _INDEX)
                or not isinstance(index.get("manifests"), list)):
                raise ValueError("Invalid OCI index")
            for descriptor in index["manifests"]:
                digest = descriptor["digest"]
                if digest in seen:
                    raise ValueError("Duplicate or cyclic OCI index descriptor")
                seen.add(digest)
                raw = blob(descriptor)
                if descriptor["mediaType"] == _INDEX:
                    visit(obj(raw), depth + 1)
                elif descriptor["mediaType"] == _MANIFEST:
                    annotations = descriptor.get("annotations", {})
                    if annotations.get("vnd.docker.reference.type") == "attestation-manifest":
                        if descriptor.get("platform") != {
                            "architecture": "unknown", "os": "unknown",
                        }:
                            raise ValueError("Attestation has an unexpected platform")
                        document = obj(raw)
                        if (document.get("schemaVersion") != 2
                            or document.get("mediaType") != _MANIFEST
                            or not isinstance(document.get("layers"), list)):
                            raise ValueError("Invalid attestation manifest")
                        blob(document["config"])
                        for layer in document["layers"]:
                            blob(layer)
                        attestations.append({"digest": digest, "annotations": annotations})
                    else:
                        if descriptor.get("platform") != {
                            "architecture": "amd64", "os": "linux",
                        }:
                            raise ValueError("Runnable index platform differs")
                        manifest = verify_leaf_manifest(raw, digest)
                        config_raw = blob({"digest": manifest.config.digest,
                                           "size": manifest.config.size})
                        identity = verify_leaf(raw, config_raw, digest, "linux/amd64")
                        runnable.append((identity, obj(config_raw)))
                else:
                    raise ValueError("Unexpected OCI descriptor type")

        visit(obj(index_raw))
        if len(runnable) != 1:
            raise ValueError("Expected exactly one runnable linux/amd64 image")
        identity, config = runnable[0]
        if any(row["annotations"].get("vnd.docker.reference.digest") != identity.manifest_digest
               for row in attestations):
            raise ValueError("Attestation is not bound to the runnable leaf")
        layers, total = [], 0
        for layer, diff_id in zip(identity.layers, config["rootfs"]["diff_ids"]):
            hashed = hashlib.sha256()
            member = members["blobs/sha256/" + layer.digest[7:]]
            if member.size != layer.size:
                raise ValueError("Layer descriptor size differs")
            with archive.extractfile(member) as compressed:
                if layer.media_type.endswith("+gzip") or layer.media_type.endswith(".gzip"):
                    stream = gzip.GzipFile(fileobj=compressed)
                elif layer.media_type.endswith(".tar"):
                    stream = compressed
                else:
                    raise ValueError("Only gzip/plain layer streams are supported")
                with stream:
                    while chunk := stream.read(1024**2):
                        total += len(chunk)
                        if total > _MAX_UNCOMPRESSED:
                            raise ValueError("Uncompressed layer budget exceeded")
                        hashed.update(chunk)
            actual = "sha256:" + hashed.hexdigest()
            if actual != diff_id:
                raise ValueError("Uncompressed ordered layer diff_id differs")
            layers.append({"digest": layer.digest, "size": layer.size, "verified_diff_id": actual})
    return {"index_digest": "sha256:" + _sha(index_raw),
            "manifest_digest": identity.manifest_digest, "config_digest": identity.config_digest,
            "layers": layers, "attestations": attestations}


def _invoke(argv, directory, timeout):
    for name in ("tmp", "docker-config"):
        (directory / name).mkdir(mode=0o700)
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(directory),
                   "TMPDIR": str(directory / "tmp"),
                   "DOCKER_CONFIG": str(directory / "docker-config")}
    with (
        (directory / "build.stdout").open("xb") as out,
        (directory / "build.stderr").open("xb") as error,
    ):
        # Explicit lifetime preserves cancellation if bounded exact-child cleanup also fails.
        # pylint: disable=consider-using-with
        child = subprocess.Popen(argv, stdout=out, stderr=error, stdin=subprocess.DEVNULL,
                                 env=environment)
        primary = None
        try:
            deadline = time.monotonic() + timeout
            while child.poll() is None:
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if out.tell() + error.tell() > 16 * 1024**2:
                    raise ValueError("Build logs exceed their fixed budget")
                time.sleep(0.1)
            if out.tell() + error.tell() > 16 * 1024**2:
                raise ValueError("Build logs exceed their monitored budget")
            if child.returncode:
                raise subprocess.CalledProcessError(child.returncode, argv)
        except BaseException as exc:
            primary = exc
            raise
        finally:
            try:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=3)
            except BaseException as cleanup_error:
                if primary is None:
                    raise
                primary.add_note(f"Exact client cleanup unverified: {cleanup_error}")


class BuildFailure(RuntimeError):
    """An incomplete build preserving its primary error and observed receipt."""

    def __init__(self, detail, receipt):
        super().__init__(detail)
        self.receipt = receipt


def build(role, prepared, expected_sha, admission, admission_sha, output, timeout=1800):
    # pylint: disable=too-many-positional-arguments
    """Consume exact prepared inputs using only the supplied independently qualified builder."""
    directory = _fresh(output)
    receipt = {"kind": "ContinuumClassificationBuildObservation", "schema_version": 1,
               "role": role, "expected_sha256": expected_sha,
               "builder_admission_sha256": admission_sha,
               "status": "failed", "image": None,
               "qualification": {"bookworm_runtime": False, "broker": False,
                                 "two_clean_builds": False, "distribution": False}}
    cause = None
    try:
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise ValueError("Build timeout must be an integer from 1 to 3600")
        prepared = _private(Path(prepared).absolute())
        raw = _regular(prepared / "expected.json", 2 * 1024**2)
        if _sha(raw) != expected_sha:
            raise ValueError("Expected receipt SHA-256 differs")
        expected = json.loads(raw, object_pairs_hook=_unique)
        if (expected["kind"] != "ContinuumClassificationBuildInputs"
            or expected["schema_version"] != 1
            or expected["role"] != role or role not in ("publisher", "subscriber")
            or expected["platform"] != "linux/amd64"
            or expected["base"] != {"reference": _BASE_REF, "config_digest": _BASE_CONFIG}):
            raise ValueError("Prepared role/platform/base differs")
        context = _snapshot(prepared, expected, directory)
        receipt["input_set"] = expected.get("input_set", "historical-unversioned")
        if "input_set" in expected:
            manifest_raw = _regular(context / "src/classification-inputs.json", 2 * 1024**2)
            if (_sha(manifest_raw) != expected["asset_manifest_sha256"]
                or json.loads(manifest_raw, object_pairs_hook=_unique)["input_set"] != expected["input_set"]):
                raise ValueError("Prepared asset manifest identity differs")
            receipt["asset_manifest_sha256"] = expected["asset_manifest_sha256"]
        _fixed_from(_regular(context / "Dockerfile"))
        write_private_receipt(directory / "expected.json", raw, "classification build inputs")
        binding = _admit_builder(admission, admission_sha, directory)
        argv = [
            binding["client"], "--addr", binding["address"], "build", "--frontend", "dockerfile.v0",
            "--local", "context=" + str(context), "--local", "dockerfile=" + str(context),
            "--opt", "platform=linux/amd64", "--opt", "attest:provenance=mode=max",
            "--opt", "build-arg:SOURCE_DATE_EPOCH=" + str(expected["producer_git"]["epoch"]),
            "--output",
            "type=oci,compression=gzip,rewrite-timestamp=true,dest=" + str(directory / "image.oci.tar"),
            "--metadata-file", str(directory / "buildkit-metadata.json"), "--progress", "plain",
        ]
        receipt["argv"] = argv
        _invoke(argv, directory, timeout)
        _regular(directory / "buildkit-metadata.json", 4 * 1024**2)
        read_json_object(directory / "buildkit-metadata.json", "BuildKit metadata")
        receipt["image"] = verify_oci_archive(directory / "image.oci.tar")
        receipt["status"] = "observed"
    except BaseException as exc:
        cause = exc
        receipt["detail"] = str(exc) or type(exc).__name__
        if not isinstance(exc, Exception):
            receipt["detail"] += "; build cancelled; builder effects remain uncertain"
    path = directory / "observed.json"
    try:
        receipt["artifacts"] = {
            path.name: {"sha256": _file_sha(path), "size": path.stat().st_size}
            for path in directory.iterdir() if path.is_file() and path.name != "buildctl"
        }
        _publish(path, receipt)
    except BaseException as publication_error:
        if cause is None:
            raise
        cause.add_note(f"Failed to publish build receipt {path}: {publication_error}")
    if cause is not None and not isinstance(cause, Exception):
        cause.add_note(
            f"Build receipt: {path}; builder effects uncertain; no daemon cleanup claimed"
        )
        raise cause.with_traceback(cause.__traceback__)
    if cause is not None:
        raise BuildFailure(receipt["detail"], path) from cause
    return path


def main(argv=None):
    """Expose only fixed-role prepare and admitted local-build commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("publisher", "subscriber"))
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_args = commands.add_parser("prepare")
    prepare_args.add_argument("--wheelhouse", required=True, type=Path)
    prepare_args.add_argument("--output", required=True, type=Path)
    build_args = commands.add_parser("build")
    build_args.add_argument("--prepared", required=True, type=Path)
    build_args.add_argument("--expected-sha256", required=True)
    build_args.add_argument("--builder-admission", required=True, type=Path)
    build_args.add_argument("--builder-admission-sha256", required=True)
    build_args.add_argument("--output", required=True, type=Path)
    build_args.add_argument("--timeout-seconds", type=int, default=1800)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            path = prepare(args.role, args.wheelhouse, args.output)
        else:
            path = build(args.role, args.prepared, args.expected_sha256, args.builder_admission,
                         args.builder_admission_sha256, args.output, args.timeout_seconds)
    except BuildFailure as exc:
        print(exc.receipt, file=sys.stderr)
        return 1
    print(path)
    print(hashlib.sha256(path.read_bytes()).hexdigest())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
