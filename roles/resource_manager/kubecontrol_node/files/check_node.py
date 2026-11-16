"""Fixed-domain, standard-library-only node binary and native loader checks."""

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import resource
import stat
import struct
import subprocess
import sys
import tempfile

ROLES = ("kubelet", "kubeadm", "kubectl", "kubectl-convert", "kube-proxy", "kube-log-runner")
MIB = 1024 ** 2


def require(value, message):
    """Reject a failed precondition without installing or stopping services."""
    if not value:
        raise ValueError(message)


def file_hash(path, cap=320 * MIB):
    """Hash one bounded regular file without following its final symlink."""
    def nofollow(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW)
    with open(path, "rb", opener=nofollow) as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= cap,
                "Invalid binary/library type or size")
        digest = hashlib.sha256()
        count = 0
        while raw := stream.read(65536):
            count += len(raw)
            require(count <= cap, "Growing binary/library")
            digest.update(raw)
        after = os.fstat(stream.fileno())
        require((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                and count == before.st_size, "Binary/library changed during read")
        return digest.hexdigest()


def elf_requirements(path):
    """Read finite ELF64 little-endian amd64 headers and dynamic declarations."""
    with open(path, "rb") as stream:
        size = os.fstat(stream.fileno()).st_size

        def read(offset, count):
            require(0 <= offset <= size and 0 <= count <= MIB and offset + count <= size,
                    "Invalid ELF section bounds")
            stream.seek(offset)
            raw = stream.read(count)
            require(len(raw) == count, "Truncated ELF")
            return raw

        header = read(0, 64)
        require(header[:7] == b"\x7fELF\x02\x01\x01", "Expected ELF64 little-endian binary")
        fields = struct.unpack("<16sHHIQQQIHHHHHH", header)
        require(fields[1] in (2, 3) and fields[2] == 62 and fields[3] == 1,
                "Expected executable amd64 ELF")
        offset, width, count = fields[5], fields[9], fields[10]
        require(width == 56 and 0 < count <= 128, "Invalid ELF program headers")
        segments = [struct.unpack("<IIQQQQQQ", read(offset + index * width, width))
                    for index in range(count)]
        interpreters = [row for row in segments if row[0] == 3]
        require(len(interpreters) <= 1, "Multiple ELF interpreters")
        interpreter = None
        if interpreters:
            row = interpreters[0]
            raw = read(row[2], row[5])
            require(len(raw) <= 4096 and raw.endswith(b"\0") and b"\0" not in raw[:-1],
                    "Invalid ELF interpreter")
            interpreter = raw[:-1].decode("ascii")
            require(interpreter == "/lib64/ld-linux-x86-64.so.2", "Unsupported ELF interpreter")
        needed, strings, strings_size = [], None, None
        dynamics = [row for row in segments if row[0] == 2]
        require(len(dynamics) <= 1, "Multiple ELF dynamic segments")
        if dynamics:
            row = dynamics[0]
            require(row[5] <= 65536 and row[5] % 16 == 0, "Invalid ELF dynamic table")
            terminated = False
            for tag, value in struct.iter_unpack("<qQ", read(row[2], row[5])):
                if tag == 0:
                    terminated = True
                    break
                if tag == 1:
                    needed.append(value)
                if tag == 5:
                    require(strings is None, "Duplicate ELF string table")
                    strings = value
                if tag == 10:
                    require(strings_size is None, "Duplicate ELF string table size")
                    strings_size = value
            require(terminated, "Unterminated ELF dynamic table")
        names = []
        if needed:
            require(strings is not None and strings_size is not None and strings_size <= MIB,
                    "Missing ELF string table")
            loads = [row for row in segments if row[0] == 1
                     and row[3] <= strings and strings + strings_size <= row[3] + row[5]]
            require(len(loads) == 1, "Invalid ELF string table mapping")
            table = read(loads[0][2] + strings - loads[0][3], strings_size)
            for index in needed:
                require(index < len(table) and b"\0" in table[index:], "Invalid ELF needed name")
                name = table[index:table.index(b"\0", index)].decode("ascii")
                require(re.fullmatch(r"[A-Za-z0-9_.+-]+", name), "Unsafe ELF library name")
                names.append(name)
        require(len(names) == len(set(names)), "Duplicate ELF needed library")
        return interpreter, set(names)


def declared_requirements(row):
    """Interpret the existing readelf receipt projection, rejecting unknown lines."""
    require(isinstance(row, dict) and set(row) == {"CGO_ENABLED", "ELF_needed_lines"}
            and row["CGO_ENABLED"] in ("0", "1")
            and isinstance(row["ELF_needed_lines"], list), "Invalid native projection")
    interpreter, needed = None, set()
    for line in row["ELF_needed_lines"]:
        match = re.fullmatch(r"\s*\[Requesting program interpreter: ([^\]]+)\]\s*", line)
        library = re.fullmatch(r"\s*0x[0-9a-f]+ \(NEEDED\)\s+Shared library: \[([^\]]+)\]\s*", line)
        require(match is not None or library is not None, "Unknown native declaration")
        if match:
            require(interpreter is None, "Duplicate interpreter declaration")
            interpreter = match[1]
        if library:
            require(library[1] not in needed, "Duplicate library declaration")
            needed.add(library[1])
    require(row["CGO_ENABLED"] != "0" or (interpreter is None and not needed),
            "Static projection declares dynamic requirements")
    return interpreter, needed


def run(arguments, staging):
    """Bound native command time, CPU and both output streams without a shell."""
    def limits():
        resource.setrlimit(resource.RLIMIT_FSIZE, (MIB, MIB))
        resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    environment = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C",
                   "LD_BIND_NOW": "1"}
    with tempfile.TemporaryFile(dir=staging) as output, \
            tempfile.TemporaryFile(dir=staging) as errors:
        result = subprocess.run(arguments, stdout=output, stderr=errors, timeout=30,
                                env=environment, check=False, preexec_fn=limits)
        output.seek(0)
        errors.seek(0)
        raw, error = output.read(MIB + 1), errors.read(MIB + 1)
    require(len(raw) <= MIB and len(error) <= MIB, "Native command output cap")
    text = (raw + error).decode("utf-8", "strict")
    require(result.returncode == 0, "Native command failed: " + text[:4096])
    require(re.search(r"not found|undefined symbol|unresolved|symbol lookup error|"
                      r"relocation error|version .+ not found", text, re.IGNORECASE) is None,
            "Native loader/relocation failure: " + text[:4096])
    return text


def native_closure(binary, interpreter, needed, staging):
    """Resolve immediate relocations and record actual target library identities."""
    require(interpreter is not None and needed, "Kubelet requires explicit dynamic closure")
    loader = Path(interpreter).resolve(strict=True)
    require(loader.is_file(), "Missing kubelet loader")
    text = run(["/usr/bin/ldd", "-r", str(binary)], staging)
    resolved, loader_seen = {}, False
    for line in text.splitlines():
        match = re.fullmatch(r"\s*(\S+) => (/\S+) \(0x[0-9a-f]+\)\s*", line)
        direct = re.fullmatch(r"\s*(/\S+) \(0x[0-9a-f]+\)\s*", line)
        if match:
            require(match[1] not in resolved, "Duplicate native library resolution")
            resolved[match[1]] = Path(match[2]).resolve(strict=True)
        elif direct:
            require(Path(direct[1]).resolve(strict=True) == loader,
                    "Unexpected loader resolution")
            loader_seen = True
        else:
            require(re.fullmatch(r"\s*linux-vdso\.so\.1 \(0x[0-9a-f]+\)\s*", line),
                    "Unknown native loader diagnostic: " + line)
    require(loader_seen and needed <= set(resolved), "Missing resolved kubelet loader/libraries")
    libraries = {name: {"path": str(path), "sha256": file_hash(path, 64 * MIB)}
                 for name, path in resolved.items()}
    return {"loader": {"path": str(loader), "sha256": file_hash(loader, 64 * MIB)},
            "libraries": libraries, "ldd_relocations": text}


def check(directory, expected, hashes_only=False):
    """Check all six identities before native execution; return ordinary observations."""
    require(set(expected["members"]) == set(ROLES), "Exactly six member pins required")
    observations = {}
    for role in ROLES:
        path = directory / role
        require(stat.S_IMODE(path.lstat().st_mode) == 0o755, "Node binary mode differs")
        require(file_hash(path) == expected["members"][role],
                "Node binary hash differs: " + role)
        if not hashes_only:
            actual = elf_requirements(path)
            declared = declared_requirements(expected["native"][role])
            require(actual == declared, "Node ELF requirements differ: " + role)
            if role == "kubelet":
                observations = {"interpreter": actual[0], "needed": sorted(actual[1])}
    if hashes_only:
        return {"installed_member_hashes": expected["members"]}
    closure = native_closure(directory / "kubelet", observations["interpreter"],
                             set(observations["needed"]), directory)
    version = run([str(directory / "kubelet"), "--version"], directory).strip()
    require(re.fullmatch(r"v1\.27\.0(?:[-+][A-Za-z0-9.+-]+)?", expected["version"])
            and version == "Kubernetes " + expected["version"],
            "Unexpected native kubelet version")
    with open("/etc/os-release", encoding="utf-8") as stream:
        os_release = stream.read(65537)
    require(len(os_release) <= 65536, "OS release output cap")
    return {**observations, **closure, "version": version, "kernel": platform.uname()._asdict(),
            "os_release": os_release, "archive_sha256": expected["archive_sha256"],
            "manifest_sha256": expected["manifest_sha256"],
            "source_sha256": expected["source_sha256"]}


if __name__ == "__main__":
    require(len(sys.argv) in (3, 4), "Expected binary directory and pinned projection")
    require(len(sys.argv) == 3 or sys.argv[3] == "--hashes-only", "Unknown node checker mode")
    expected_path = Path(sys.argv[2])
    require(expected_path.stat().st_size <= MIB, "Node projection size cap")
    print(json.dumps(check(Path(sys.argv[1]), json.loads(expected_path.read_bytes()),
                           len(sys.argv) == 4), sort_keys=True))
