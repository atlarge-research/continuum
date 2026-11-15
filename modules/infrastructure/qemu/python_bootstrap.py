"""Stage one reviewed Python runtime on held, pinned Focal QEMU guest targets.

Callers must hold and validate the exact allocation/domain before and after each
operation. These checks provide domain authority for the name/address receipts.
Package tasks and sudo require separate qualification. Repair and another
mutating attempt require explicit recovery authority.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from ipaddress import IPv4Address
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import tarfile
import tempfile
from types import MappingProxyType
from uuid import UUID

from infrastructure.orchestration_schema import guest_login_name
from infrastructure.pinned_image_registry import _capture
from infrastructure.registry_forwarding import _ssh
from input.configuration.validation_utils import is_int
from modules.infrastructure.qemu.guest_images import guest_image

_ARTIFACT_SHA256 = "b1bf05407a008b767d52014b4a17b4da2cba1c7339e2e086ca57c525de470976"
_MANIFEST_SHA256 = "b47a8a4cc95eab881a7c3008813f24f160679a732673d5ec804a1593e215868e"
_ARCHIVE_LIMIT = 64 * 1024 * 1024
_MANIFEST_LIMIT = 2 * 1024 * 1024
_PAYLOAD_LIMIT = 128 * 1024 * 1024
_MEMBER_LIMIT = 5000
_PROBE_SECONDS = 60
_UPLOAD_SECONDS = 120
_INSTALL_SECONDS = 180

# The framework supplies these wrapper bytes. Verification checks them and
# binds them into the installation's ready marker.
_ANSIBLE_WRAPPER = br'''#!/bin/sh
set -eu
for name in $(/usr/bin/env | /usr/bin/sed -n 's/^\(_*PYTHON[A-Za-z0-9_]*\|LD_[A-Za-z0-9_]*\)=.*/\1/p'); do
    unset "$name"
done
prefix=$(CDPATH= cd -- "$(/usr/bin/dirname -- "$0")" && pwd -P)
exec "$prefix/python/bin/python3.12" -I -B "$@"
'''


@dataclass(frozen=True)
class PythonTarget:
    """Exact transport target. Held allocation validation belongs to the caller."""

    name: str
    ip: str
    login: str
    guest_release: str = "20.04"

    def __post_init__(self):
        guest_image(self.guest_release)
        if (
            not isinstance(self.name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", self.name)
            or self.login != guest_login_name(self.name)
            or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", self.login)
        ):
            raise ValueError("Python target requires the exact name and derived guest login")
        address = IPv4Address(self.ip)
        if str(address) != self.ip or address.is_loopback or address.is_unspecified:
            raise ValueError("Python target requires a canonical assigned IPv4 address")


@dataclass(frozen=True)
class PreparedPythonBundle:
    """Content-verified immutable source bytes, independent of their original files."""

    archive_bytes: bytes
    manifest_bytes: bytes
    artifact_sha256: str
    manifest_sha256: str


@dataclass(frozen=True)
class PythonInstallation:
    """Fresh ABI import evidence. Package tasks and live domains need separate admission."""

    target: PythonTarget
    boot_id: str
    guest_uid: int
    prefix: str
    interpreter: str
    ansible_interpreter: str
    wrapper_sha256: str
    wrapper_mode: int
    artifact_sha256: str
    manifest_sha256: str
    mapped_files: tuple[tuple[str, str], ...]
    libpython_kind: str


def cache_identity(guest_release="20.04"):
    """Return fixed bootstrap inputs for canonical base recipe metadata."""
    image = guest_image(guest_release)
    identity = {
        "continuum_guest_python_artifact_sha256": _ARTIFACT_SHA256,
        "continuum_guest_python_manifest_sha256": _MANIFEST_SHA256,
        "continuum_guest_python_wrapper_sha256": hashlib.sha256(_ANSIBLE_WRAPPER).hexdigest(),
        "continuum_guest_python_wrapper_mode": 0o700,
    }
    if image.release != "20.04":
        identity.update(continuum_guest_python_guest_release=image.release,
                        continuum_guest_python_system_version="3.10")
    return MappingProxyType(identity)


def validate_installation(proof, target: PythonTarget):
    """Validate a typed receipt supplied by the caller holding its guest allocation."""
    if not isinstance(proof, PythonInstallation) or not isinstance(target, PythonTarget):
        raise ValueError("guest Python requires a typed installation and exact target")
    prefix = f"/home/{target.login}/.continuum/python/{_ARTIFACT_SHA256}"
    expected = {
        "target": target, "prefix": prefix,
        "interpreter": prefix + "/python/bin/python3.12",
        "ansible_interpreter": prefix + "/ansible-python",
        "artifact_sha256": _ARTIFACT_SHA256, "manifest_sha256": _MANIFEST_SHA256,
        "wrapper_sha256": hashlib.sha256(_ANSIBLE_WRAPPER).hexdigest(),
        "wrapper_mode": 0o700, "libpython_kind": "embedded",
    }
    if any(getattr(proof, name) != value for name, value in expected.items()):
        raise ValueError("guest Python installation differs from its target or fixed identity")
    if not is_int(proof.wrapper_mode) or not is_int(proof.guest_uid) or proof.guest_uid <= 0:
        raise ValueError("guest Python installation requires integer mode and positive guest UID")
    _uuid(proof.boot_id)
    return proof.ansible_interpreter


class PythonBootstrapError(RuntimeError):
    """Preserve the exact failed target/locator and possible remote effects."""

    def __init__(self, target, message, *, incoming=None, effects_uncertain=False):
        self.target = target
        self.incoming = incoming
        self.effects_uncertain = effects_uncertain
        super().__init__(f"{target.name} at {target.ip}: {message}")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json(raw):
    def reject(_value):
        raise ValueError("non-finite JSON value")
    return json.loads(raw, object_pairs_hook=_pairs, parse_constant=reject)


def _relative(value):
    if (
        not isinstance(value, str) or not value or "\x00" in value
        or PurePosixPath(value).is_absolute() or ".." in PurePosixPath(value).parts
        or str(PurePosixPath(value)) != value
    ):
        raise ValueError("bundle member requires a canonical relative path")
    return value


def _manifest(raw):
    rows = _json(raw)
    if not isinstance(rows, list) or not rows or len(rows) > _MEMBER_LIMIT:
        raise ValueError("invalid bundle manifest size")
    members, total = {}, 0
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid bundle manifest row")
        path = _relative(row.get("path"))
        kind = row.get("kind")
        keys = {"path", "kind", "mode"}
        if kind == "file":
            keys |= {"size", "sha256"}
            if (
                type(row.get("size")) is not int or row["size"] < 0
                or not isinstance(row.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"])
            ):
                raise ValueError("invalid bundle file size or digest")
            total += row["size"]
        elif kind == "symlink":
            keys.add("target")
            target = row.get("target")
            if not isinstance(target, str) or not target or "\x00" in target or target.startswith("/"):
                raise ValueError("invalid bundle symlink target")
        elif kind != "directory":
            raise ValueError("unsupported bundle member kind")
        if (
            set(row) != keys or path in members or path.split("/")[0] != "python"
            or not isinstance(row.get("mode"), str)
            or row["mode"] not in ({"0777"} if kind == "symlink" else {"0644", "0755"})
            or (kind == "directory" and row["mode"] != "0755")
        ):
            raise ValueError("invalid or duplicate bundle member")
        members[path] = row
    if total > _PAYLOAD_LIMIT:
        raise ValueError("bundle expansion limit exceeded")
    links = {}
    for path, row in members.items():
        for parent in PurePosixPath(path).parents:
            if str(parent) != "." and members.get(str(parent), {}).get("kind") != "directory":
                raise ValueError("bundle member has an absent or symlink parent")
        if row["kind"] == "symlink":
            parts = list(PurePosixPath(path).parent.parts)
            for part in PurePosixPath(row["target"]).parts:
                if part == "..":
                    if not parts:
                        raise ValueError("bundle symlink escapes prefix")
                    parts.pop()
                elif part != ".":
                    parts.append(part)
            if "/".join(parts) not in members:
                raise ValueError("bundle symlink has no admitted destination")
            links[path] = "/".join(parts)
    for path in links:
        visited = set()
        while path in links:
            if path in visited:
                raise ValueError("bundle symlink cycle")
            visited.add(path)
            path = links[path]
    return members


def _read_source(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("bundle input must be a bounded regular file")
        contents = stream.read(limit + 1)
    if len(contents) > limit:
        raise ValueError("bundle input exceeds limit")
    return contents


def _validate_archive(contents, members):
    observed = set()
    with tarfile.open(fileobj=io.BytesIO(contents), mode="r:gz") as archive:
        for member in archive:
            row = members.get(member.name)
            kind = "file" if member.isfile() else "directory" if member.isdir() else (
                "symlink" if member.issym() else "unsupported"
            )
            if (
                row is None or member.name in observed or row["kind"] != kind
                or member.mode != int(row["mode"], 8)
                or member.size != row.get("size", 0)
                or (kind == "symlink" and member.linkname != row["target"])
            ):
                raise ValueError("archive differs from admitted member manifest")
            if kind == "file":
                if hashlib.sha256(archive.extractfile(member).read()).hexdigest() != row["sha256"]:
                    raise ValueError("archive member digest mismatch")
            observed.add(member.name)
    if observed != set(members):
        raise ValueError("archive omits admitted members")


def prepare_bundle(archive_path: Path, manifest_path: Path) -> PreparedPythonBundle:
    """Verify the one admitted locally supplied bundle before any guest effects."""
    archive = _read_source(archive_path, _ARCHIVE_LIMIT)
    manifest = _read_source(manifest_path, _MANIFEST_LIMIT)
    if (
        hashlib.sha256(archive).hexdigest() != _ARTIFACT_SHA256
        or hashlib.sha256(manifest).hexdigest() != _MANIFEST_SHA256
    ):
        raise ValueError("Python bundle or member manifest digest mismatch")
    _validate_archive(archive, _manifest(manifest))
    return PreparedPythonBundle(archive, manifest, _ARTIFACT_SHA256, _MANIFEST_SHA256)


_RUNTIME_PROBE = r'''
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys

prefix = Path(sys.argv[1])
members = json.loads((prefix / ".members.json").read_bytes())
members = {row["path"]: row for row in members}
if sys.version_info[:3] != (3, 12, 16) or not (
    sys.flags.isolated and sys.flags.no_user_site and sys.flags.dont_write_bytecode
):
    raise ValueError("unexpected bundled interpreter flags or version")
if sys.prefix != str(prefix / "python") or sys.base_prefix != sys.prefix:
    raise ValueError("bundled interpreter did not relocate")
executable = Path("/proc/self/exe").resolve(strict=True)
if executable != prefix / "python/bin/python3.12":
    raise ValueError("unexpected bundled executable")
if any(key.startswith(("LD_", "PYTHON")) for key in os.environ):
    raise ValueError("runtime environment was not scrubbed")
sys.setdlopenflags(os.RTLD_NOW | os.RTLD_LOCAL)
extensions = []
for name in ("apt_pkg", "apt_inst"):
    module = importlib.import_module(name)
    expected = prefix / ("python/lib/python3.12/site-packages/" + name
                         + ".cpython-312-x86_64-linux-gnu.so")
    if module.__file__ != str(expected):
        raise ValueError("unexpected apt extension origin")
    extensions.append(str(expected))
paths = set()
for line in Path("/proc/self/maps").read_text().splitlines():
    fields = line.split(None, 5)
    if len(fields) == 6 and fields[5].startswith("/"):
        if fields[5].endswith(" (deleted)"):
            raise ValueError("deleted mapped runtime file")
        paths.add(fields[5])
private_apt = str(prefix / "python/lib/libapt-pkg.so.6.0.0")
if sorted(path for path in paths if "/libapt-pkg.so." in path) != [private_apt]:
    raise ValueError("unexpected private libapt mapping")
if not set(extensions + [str(executable), private_apt]) <= paths:
    raise ValueError("missing runtime mapping")
libpython = sorted(path for path in paths if "/libpython" in path)
for name, module in tuple(sys.modules.items()):
    origin = getattr(module, "__file__", None)
    if origin and not origin.startswith("<"):
        try:
            Path(origin).relative_to(prefix)
        except ValueError:
            raise ValueError("Python module outside runtime prefix: " + name)
mapped = {}
for path in sorted(paths):
    file = Path(path)
    try:
        relative = str(file.relative_to(prefix))
    except ValueError:
        if any(word in file.name for word in ("libpython", "apt_pkg", "apt_inst")):
            raise ValueError("foreign mapped Python runtime")
        if ".so" not in file.name:
            continue
    else:
        row = members.get(relative)
        if row is None or row["kind"] != "file":
            raise ValueError("unadmitted mapped runtime file")
    digest = hashlib.sha256(file.read_bytes()).hexdigest()
    if file.is_relative_to(prefix) and digest != row["sha256"]:
        raise ValueError("mapped runtime bytes changed")
    mapped[path] = digest
print(json.dumps({"mapped_files": mapped, "extensions": extensions,
                  "libpython": libpython, "libpython_kind": "shared" if libpython else "embedded",
                  "executable": str(executable), "private_apt": private_apt,
                  "dlopen_flags": sys.getdlopenflags()}, separators=(",", ":")))
'''

# The initial inspection/extraction program deliberately remains Python 3.8 compatible.
_GUEST_PROGRAM = r'''
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import platform
import pwd
import socket
import stat
import subprocess
import sys
import tarfile
from uuid import UUID, uuid4

def read_private(path, limit):
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > limit):
            raise ValueError("unsafe private installation file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("private installation file exceeds limit")
    return raw

def identity(request, connection):
    target = request["target"]
    guest_release = target.get("guest_release", "20.04")
    system_python = {"20.04": (3, 8), "22.04": (3, 10)}.get(guest_release)
    account = pwd.getpwuid(os.geteuid())
    local = connection.split()
    release = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines()
                   if "=" in line)
    if (os.geteuid() <= 0 or account.pw_name != target["login"]
            or account.pw_dir != "/home/" + target["login"]
            or socket.gethostname() != target["name"].replace("_", "")
            or len(local) != 4 or local[2:] != [target["ip"], "22"]
            or str(ipaddress.IPv4Address(local[0])) != local[0]
            or release.get("ID", "").strip('"') != "ubuntu"
            or release.get("VERSION_ID", "").strip('"') != guest_release
            or platform.machine() != "x86_64" or sys.version_info[:2] != system_python):
        cohort = "Focal" if guest_release == "20.04" else "Jammy"
        raise ValueError("unexpected authenticated " + cohort + " guest target")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if str(UUID(boot)) != boot:
        raise ValueError("invalid guest boot identity")
    return boot, os.geteuid(), Path(account.pw_dir)

def directory(path, create=False, private=False):
    if create and not os.path.lexists(str(path)):
        os.mkdir(str(path), 0o700)
    info = os.lstat(str(path))
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & (0o077 if private else 0o022)):
        raise ValueError("unsafe Python installation directory")

def sync(path):
    descriptor = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

def write_new(path, raw, mode=0o600):
    descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(descriptor, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())

def rehash(prefix, members, request, ready=False):
    expected = {row["path"] for row in members} | {".members.json", "ansible-python"}
    if ready:
        expected.add(".ready.json")
    observed = set()
    for root, dirs, files in os.walk(str(prefix), followlinks=False):
        for name in dirs + files:
            observed.add(str((Path(root) / name).relative_to(prefix)))
    if observed != expected:
        raise ValueError("unexpected or missing installed members")
    wrapper = prefix / "ansible-python"
    raw = read_private(wrapper, 4096)
    if (raw != request["wrapper"].encode("ascii")
            or hashlib.sha256(raw).hexdigest() != request["wrapper_sha256"]
            or stat.S_IMODE(os.lstat(str(wrapper)).st_mode) != 0o700):
        raise ValueError("framework Ansible wrapper changed")
    for row in members:
        path = prefix / row["path"]
        info = os.lstat(str(path))
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != int(row["mode"], 8):
            raise ValueError("installed member ownership or mode changed")
        if row["kind"] == "symlink":
            if not stat.S_ISLNK(info.st_mode) or os.readlink(str(path)) != row["target"]:
                raise ValueError("installed symlink changed")
            path.resolve(strict=True).relative_to(prefix)
        elif row["kind"] == "directory":
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("installed directory changed")
        elif (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
              or info.st_size != row["size"]
              or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]):
            raise ValueError("installed file changed")

def runtime(prefix, program):
    command = [str(prefix / "python/bin/python3.12"), "-I", "-B", "-c", program, str(prefix)]
    result = subprocess.run(command, check=False, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=25, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
    if result.returncode:
        raise ValueError("bundled runtime import failed: " + result.stderr.decode(errors="replace")[-512:])
    if len(result.stdout) > 24576:
        raise ValueError("runtime observation exceeds limit")
    return json.loads(result.stdout)

def marker(request, uid, prefix):
    result = {"kind": "ContinuumGuestPython", "schema_version": 1,
            "target": request["target"], "uid": uid, "prefix": str(prefix),
            "artifact_sha256": request["artifact_sha256"],
            "manifest_sha256": request["manifest_sha256"],
            "ansible_interpreter": str(prefix / "ansible-python"),
            "wrapper_sha256": request["wrapper_sha256"], "wrapper_mode": 0o700}
    if request["target"].get("guest_release", "20.04") == "22.04":
        result["system_python"] = [3, 10]
    return result

def verify(request, connection, prefix, boot, uid, ready=True):
    directory(prefix, private=True)
    raw = read_private(prefix / ".members.json", 2097152)
    if hashlib.sha256(raw).hexdigest() != request["manifest_sha256"]:
        raise ValueError("installed manifest changed")
    members = json.loads(raw)
    if ready and json.loads(read_private(prefix / ".ready.json", 4096)) != marker(request, uid, prefix):
        raise ValueError("invalid Python ready marker")
    rehash(prefix, members, request, ready)
    observation = runtime(prefix, request["runtime_program"])
    # Check every installed byte again after executing the fresh runtime, and
    # recheck target/boot after that scan before publishing ready or returning.
    rehash(prefix, members, request, ready)
    if identity(request, connection)[:2] != (boot, uid):
        raise ValueError("guest target or boot changed during Python verification")
    result = {"boot_id": boot, "guest_uid": uid, "prefix": str(prefix),
            "interpreter": str(prefix / "python/bin/python3.12"),
            "ansible_interpreter": str(prefix / "ansible-python"),
            "wrapper_sha256": request["wrapper_sha256"], "wrapper_mode": 0o700,
            "artifact_sha256": request["artifact_sha256"],
            "manifest_sha256": request["manifest_sha256"], "runtime": observation}
    if "guest_release" in request["target"]:
        result["guest_release"] = request["target"]["guest_release"]
        result["system_python"] = [3, 10]
    return result

def extract(raw, members, payload):
    os.mkdir(str(payload), 0o700)
    admitted = {row["path"]: row for row in members}
    observed, links = set(), []
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for member in archive:
            row = admitted.get(member.name)
            kind = "file" if member.isfile() else "directory" if member.isdir() else (
                "symlink" if member.issym() else "unsupported")
            if (row is None or member.name in observed or row["kind"] != kind
                    or member.mode != int(row["mode"], 8)
                    or member.size != row.get("size", 0)
                    or (kind == "symlink" and member.linkname != row["target"])):
                raise ValueError("uploaded archive member differs")
            path = payload / member.name
            if kind == "directory":
                os.mkdir(str(path), int(row["mode"], 8))
                os.chmod(str(path), int(row["mode"], 8))
            elif kind == "symlink":
                links.append((path, row["target"]))
            else:
                content = archive.extractfile(member).read()
                if hashlib.sha256(content).hexdigest() != row["sha256"]:
                    raise ValueError("uploaded archive member digest differs")
                write_new(path, content, int(row["mode"], 8))
            observed.add(member.name)
    if observed != set(admitted):
        raise ValueError("uploaded archive omits members")
    for path, target in links:
        os.symlink(target, str(path))
    for root, _dirs, _files in os.walk(str(payload), topdown=False):
        sync(Path(root))

def main(request, connection):
    wrapper = request["wrapper"].encode("ascii")
    if hashlib.sha256(wrapper).hexdigest() != request["wrapper_sha256"]:
        raise ValueError("framework wrapper digest differs")
    boot, uid, home = identity(request, connection)
    parent = home / ".continuum" / "python"
    prefix = parent / request["artifact_sha256"]
    incoming = parent / ("." + request["artifact_sha256"] + ".incoming")
    create = request["mode"] == "begin"
    directory(home)
    directory(home / ".continuum", create=create, private=True)
    directory(parent, create=create, private=True)
    if request["mode"] in ("begin", "verify"):
        if os.path.lexists(str(incoming)):
            raise ValueError("incomplete Python incoming directory: " + str(incoming))
        if os.path.lexists(str(prefix)):
            return {"ready": verify(request, connection, prefix, boot, uid)}
        if not create:
            raise ValueError("missing Python installation: " + str(prefix))
        os.mkdir(str(incoming), 0o700)
        attempt = {"nonce": str(uuid4()), "boot_id": boot, "uid": uid, **marker(request, uid, prefix)}
        write_new(incoming / ".attempt.json", json.dumps(attempt).encode())
        sync(incoming)
        sync(parent)
        return {"incoming": str(incoming), "nonce": attempt["nonce"], "boot_id": boot}
    if request["mode"] != "install" or os.path.lexists(str(prefix)):
        raise ValueError("invalid Python installation transition")
    directory(incoming, private=True)
    attempt = json.loads(read_private(incoming / ".attempt.json", 4096))
    expected = {"nonce": request["nonce"], "boot_id": boot, "uid": uid, **marker(request, uid, prefix)}
    if attempt != expected or request["boot_id"] != boot:
        raise ValueError("Python incoming identity changed")
    archive = read_private(incoming / "archive.tar.gz", 67108864)
    manifest = read_private(incoming / "members.json", 2097152)
    if (hashlib.sha256(archive).hexdigest() != request["artifact_sha256"]
            or hashlib.sha256(manifest).hexdigest() != request["manifest_sha256"]):
        raise ValueError("uploaded source digest mismatch")
    members = json.loads(manifest)
    payload = incoming / "payload"
    extract(archive, members, payload)
    write_new(payload / ".members.json", manifest)
    write_new(payload / "ansible-python", wrapper, 0o700)
    sync(payload)
    os.rename(str(payload), str(prefix))
    sync(parent)
    result = verify(request, connection, prefix, boot, uid, ready=False)
    write_new(prefix / ".ready.tmp", json.dumps(marker(request, uid, prefix)).encode())
    os.link(str(prefix / ".ready.tmp"), str(prefix / ".ready.json"), follow_symlinks=False)
    os.unlink(str(prefix / ".ready.tmp"))
    sync(prefix)
    # Only this invocation's known incoming files are removed after durable ready.
    for name in ("archive.tar.gz", "members.json", ".attempt.json"):
        os.unlink(str(incoming / name))
    os.rmdir(str(incoming))
    sync(parent)
    return {"ready": verify(request, connection, prefix, boot, uid)}

if __name__ == "__main__":
    try:
        print(json.dumps(main(json.loads(sys.argv[1]), sys.argv[2]), separators=(",", ":")))
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__ + ": " + str(exc)[:512]}))
'''


def _require_bundle(bundle):
    if (
        not isinstance(bundle, PreparedPythonBundle)
        or bundle.artifact_sha256 != _ARTIFACT_SHA256
        or bundle.manifest_sha256 != _MANIFEST_SHA256
        or hashlib.sha256(bundle.archive_bytes).hexdigest() != _ARTIFACT_SHA256
        or hashlib.sha256(bundle.manifest_bytes).hexdigest() != _MANIFEST_SHA256
    ):
        raise ValueError("guest bootstrap requires the admitted prepared bundle")


def _locator(bundle, target):
    prefix = f"/home/{target.login}/.continuum/python/{bundle.artifact_sha256}"
    return prefix, str(PurePosixPath(prefix).parent / ("." + bundle.artifact_sha256 + ".incoming"))


def _remote(bundle, target, ssh, mode, *, nonce=None, boot_id=None):
    request = {
        "target": {"name": target.name, "ip": target.ip, "login": target.login},
        "artifact_sha256": bundle.artifact_sha256, "manifest_sha256": bundle.manifest_sha256,
        "mode": mode, "runtime_program": _RUNTIME_PROBE,
        "wrapper": _ANSIBLE_WRAPPER.decode("ascii"),
        "wrapper_sha256": hashlib.sha256(_ANSIBLE_WRAPPER).hexdigest(),
    }
    if target.guest_release != "20.04":
        request["target"]["guest_release"] = target.guest_release
    if nonce is not None:
        request.update(nonce=nonce, boot_id=boot_id)
    command = shlex.join([
        "/usr/bin/python3", "-I", "-B", "-c", _GUEST_PROGRAM,
        json.dumps(request, separators=(",", ":")),
    ]) + ' "$SSH_CONNECTION"'
    output = _capture(
        [*ssh, "--", f"{target.login}@{target.ip}", command],
        {"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
        _INSTALL_SECONDS if mode == "install" else _PROBE_SECONDS, 32768,
    )
    result = _json(output)
    if not isinstance(result, dict) or "error" in result:
        raise RuntimeError(result.get("error", "invalid guest Python response") if isinstance(
            result, dict
        ) else "invalid guest Python response")
    return result


def _uuid(value):
    if not isinstance(value, str):
        raise ValueError("guest proof requires a canonical boot/attempt UUID")
    parsed = UUID(value)
    if not parsed.int or str(parsed) != value:
        raise ValueError("guest proof requires a canonical boot/attempt UUID")


def _installation(bundle, target, result):
    if set(result) != {"ready"} or not isinstance(result["ready"], dict):
        raise ValueError("invalid guest Python installation response")
    row = result["ready"]
    prefix, _incoming = _locator(bundle, target)
    release_fields = {"guest_release", "system_python"} if target.guest_release != "20.04" else set()
    if (
        set(row) != {"boot_id", "guest_uid", "prefix", "interpreter", "artifact_sha256",
                     "manifest_sha256", "runtime", "ansible_interpreter", "wrapper_sha256",
                     "wrapper_mode"} | release_fields
        or (release_fields and row["guest_release"] != target.guest_release)
        or (release_fields and row["system_python"] != [3, 10])
        or type(row["guest_uid"]) is not int or row["guest_uid"] <= 0
        or row["prefix"] != prefix or row["interpreter"] != prefix + "/python/bin/python3.12"
        or row["artifact_sha256"] != bundle.artifact_sha256
        or row["manifest_sha256"] != bundle.manifest_sha256
        or row["ansible_interpreter"] != prefix + "/ansible-python"
        or row["wrapper_sha256"] != hashlib.sha256(_ANSIBLE_WRAPPER).hexdigest()
        or type(row["wrapper_mode"]) is not int or row["wrapper_mode"] != 0o700
    ):
        raise ValueError("guest Python installation identity differs")
    _uuid(row["boot_id"])
    observation = row["runtime"]
    expected_extensions = [prefix + "/python/lib/python3.12/site-packages/" + name
                           + ".cpython-312-x86_64-linux-gnu.so" for name in ("apt_pkg", "apt_inst")]
    expected_apt = prefix + "/python/lib/libapt-pkg.so.6.0.0"
    if (
        not isinstance(observation, dict)
        or set(observation) != {"mapped_files", "extensions", "libpython", "libpython_kind",
                                "executable", "private_apt", "dlopen_flags"}
        or observation["extensions"] != expected_extensions
        or observation["executable"] != row["interpreter"]
        or observation["private_apt"] != expected_apt
        or observation["libpython_kind"] != "embedded" or observation["libpython"] != []
        or observation["dlopen_flags"] != os.RTLD_NOW | os.RTLD_LOCAL
    ):
        raise ValueError("guest Python mapped origins differ")
    mapped = observation["mapped_files"]
    if not isinstance(mapped, dict) or not mapped or len(mapped) > 128:
        raise ValueError("invalid guest mapped-file evidence")
    members = _manifest(bundle.manifest_bytes)
    for path, digest in mapped.items():
        if (
            not isinstance(path, str) or not path.startswith("/")
            or str(PurePosixPath(path)) != path or ".." in PurePosixPath(path).parts
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ValueError("invalid guest mapped-file identity")
        if path.startswith(prefix + "/"):
            expected = members.get(path[len(prefix) + 1:])
            if expected is None or expected.get("sha256") != digest:
                raise ValueError("guest mapped bytes differ from admitted bundle")
        elif any(word in PurePosixPath(path).name for word in (
            "libapt-pkg", "apt_pkg", "apt_inst", "libpython",
        )):
            raise ValueError("foreign guest Python/APT mapping")
    if not set(expected_extensions + [row["interpreter"], expected_apt]) <= set(mapped):
        raise ValueError("missing guest Python/APT mappings")
    return PythonInstallation(
        target, row["boot_id"], row["guest_uid"], prefix, row["interpreter"],
        row["ansible_interpreter"], row["wrapper_sha256"], row["wrapper_mode"],
        bundle.artifact_sha256, bundle.manifest_sha256, tuple(sorted(mapped.items())),
        observation["libpython_kind"],
    )


def verify_guest(bundle, target: PythonTarget, *, ssh_key: Path, known_hosts: Path):
    """Require a complete untampered prefix and verify it through reads."""
    _require_bundle(bundle)
    if not isinstance(target, PythonTarget):
        raise ValueError("expected exact Python target")
    ssh = _ssh(ssh_key, known_hosts)
    try:
        return _installation(bundle, target, _remote(bundle, target, ssh, "verify"))
    except (OSError, ValueError, RuntimeError) as exc:
        raise PythonBootstrapError(target, str(exc)) from exc


def bootstrap_guest(
    bundle, target: PythonTarget, *, ssh_key: Path, known_hosts: Path, invocation_dir: Path,
):
    """Install once or verify an existing complete prefix.

    A failed or disconnected bootstrap can leave remote effects and an incoming
    locator. The caller must retain that failure. Recovery and another mutating
    attempt require explicit authority. Verification requires a complete prefix.
    """
    _require_bundle(bundle)
    if not isinstance(target, PythonTarget):
        raise ValueError("expected exact Python target")
    if invocation_dir.resolve(strict=True) != invocation_dir:
        raise ValueError("Python upload requires a canonical private invocation directory")
    info = invocation_dir.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Python upload requires an owned private invocation directory")
    ssh = _ssh(ssh_key, known_hosts)
    _prefix, incoming = _locator(bundle, target)
    try:
        response = _remote(bundle, target, ssh, "begin")
        if "ready" in response:
            return _installation(bundle, target, response)
        if set(response) != {"incoming", "nonce", "boot_id"} or response["incoming"] != incoming:
            raise ValueError("guest Python incoming locator differs")
        _uuid(response["nonce"])
        _uuid(response["boot_id"])
        with tempfile.TemporaryDirectory(prefix="python-upload-", dir=invocation_dir) as scratch:
            directory = Path(scratch)
            for name, raw in (("archive.tar.gz", bundle.archive_bytes),
                              ("members.json", bundle.manifest_bytes)):
                descriptor = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(raw)
            # Reuse every identity and trust option from the exact SSH policy.
            # Omit ssh's no-PTY flag because scp uses -T for another purpose.
            scp = ["/usr/bin/scp", "-q", "-B", *(arg for arg in ssh[1:] if arg != "-T")]
            _capture([
                *scp, "--", str(directory / "archive.tar.gz"), str(directory / "members.json"),
                f"{target.login}@{target.ip}:{incoming}/",
            ], {"LC_ALL": "C", "PATH": "/usr/bin:/bin"}, _UPLOAD_SECONDS, 4096)
        result = _remote(
            bundle, target, ssh, "install", nonce=response["nonce"], boot_id=response["boot_id"],
        )
        installation = _installation(bundle, target, result)
        if installation.boot_id != response["boot_id"]:
            raise ValueError("guest boot changed after Python upload")
        return installation
    except (OSError, ValueError, RuntimeError) as exc:
        raise PythonBootstrapError(
            target, str(exc), incoming=incoming, effects_uncertain=True,
        ) from exc
    except BaseException as exc:
        exc.add_note(
            f"Python bootstrap for {target.name} at {target.ip}. incoming={incoming}. "
            "effects_uncertain=True. Preserve remote evidence and obtain recovery authority."
        )
        raise
