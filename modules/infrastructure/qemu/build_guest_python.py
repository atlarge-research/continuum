"""Rebuild the pinned Focal guest interpreter from five local release inputs."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

from modules.infrastructure.qemu.python_bootstrap import _read_source, prepare_bundle


_PYTHON = "python312.tar.gz"
_APT = "python-apt_2.0.1ubuntu0.20.04.1.tar.xz"
_HEADERS = "libapt-pkg-dev_2.0.11_amd64.deb"
_LIBRARY = "libapt-pkg6.0_2.0.11_amd64.deb"
_WHEEL = "setuptools-80.9.0-py3-none-any.whl"
_INPUTS = {
    _PYTHON: (34505639, "ce4f6d0a6cfdb3bed6e44c2f9affd85943c76a42e25ad3a259002f31d6fb8a20"),
    _APT: (348560, "16c7dda62857ce7fa0af0d12ad9113ec9be859f19e5827595070ee8cff3a7da0"),
    _HEADERS: (98208, "af7a40f2b9c193a40b009b8ddf9862e4aec15f98330c234c51f0f23389f0cb58"),
    _LIBRARY: (842920, "f52c97ca0094622d9f43328e3eb6addf0625c52f06adfa07a6beea66419a824a"),
    _WHEEL: (1201486, "062d34222ad13e0cc312a4c02d73f059e86a4acbfbdea8f8f76b28c99f306922"),
}
_ARCHIVE = "python312-focal-apt-1.tar.gz"
_MANIFEST = "member-manifest.json"


def _stage(inputs, root):
    for name, (size, digest) in _INPUTS.items():
        data = _read_source(inputs / name, size)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Incorrect size or SHA-256 for {name}")
        (root / name).write_bytes(data)


def _build_headers(root):
    # GCC 7 embeds __FILE__ for this assertion in both APT extensions.
    # Restore the diagnostic string only in a build copy, never access the old path.
    headers = root / "headers"
    shutil.copytree(root / "python/include/python3.12", headers)
    header = headers / "cpython/bytesobject.h"
    location = ("/tmp/continuum-br23-python312.fM3aabuo/python/include/python3.12/"
                "cpython/bytesobject.h")
    header.write_bytes(f'#line 1 "{location}"\n'.encode() + header.read_bytes())
    return headers


def _compile(root):
    for name in (_PYTHON, _APT):
        with tarfile.open(root / name) as archive:
            archive.extractall(root, filter="data")
    env = {
        "PATH": "/usr/bin:/bin", "HOME": str(root), "TMPDIR": str(root), "LC_ALL": "C.UTF-8",
        "PIP_CONFIG_FILE": os.devnull, "SOURCE_DATE_EPOCH": "0",
        "CC": "/usr/bin/gcc-9", "CXX": "/usr/bin/g++-7", "CFLAGS": "-O2 -fPIC",
        "CXXFLAGS": "-O2 -fPIC", "LDSHARED": "/usr/bin/g++-7 -shared",
        "LDCXXSHARED": "/usr/bin/g++-7 -shared", "LDFLAGS": "-Wl,-rpath,$ORIGIN/../..",
        "SETUPTOOLS_USE_DISTUTILS": "local", "DEBVER": "2.0.1ubuntu0.20.04.1",
    }

    def run(*args, cwd=root):
        subprocess.run(args, cwd=cwd, env=env, check=True, timeout=300)

    sysroot = root / "sysroot"
    for package in (_HEADERS, _LIBRARY):
        run("dpkg-deb", "--extract", root / package, sysroot)
    run(root / "python/bin/python3.12", "-I", "-B", "-m", "venv", root / "venv")
    python = root / "venv/bin/python"
    run(python, "-I", "-B", "-m", "pip", "--isolated", "install", "--no-index",
        "--no-deps", "--no-cache-dir", "--disable-pip-version-check", root / _WHEEL)
    headers = _build_headers(root)
    run(python, "-I", "-B", "setup.py", "build_ext",
        f"--include-dirs={headers}:{sysroot}/usr/include",
        f"--library-dirs={sysroot}/usr/lib/x86_64-linux-gnu",
        f"--build-temp={root}/objects", f"--build-lib={root}/modules",
        "build_py", f"--build-lib={root}/modules", cwd=root / "python-apt-2.0.2")


def _assemble(root):
    runtime = root / "bundle/python"
    shutil.copytree(root / "python", runtime, symlinks=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    for entry in (runtime / "bin").iterdir():
        if entry.name not in {"python", "python3", "python3.12"}:
            entry.unlink()
    shutil.copytree(root / "modules", runtime / "lib/python3.12/site-packages",
                    dirs_exist_ok=True)
    lib = "libapt-pkg.so.6.0.0"
    shutil.copyfile(root / "sysroot/usr/lib/x86_64-linux-gnu" / lib, runtime / "lib" / lib)
    (runtime / "lib/libapt-pkg.so.6.0").symlink_to(lib)


def _package(root):
    bundle = root / "bundle"
    members = []
    with (
        (root / _ARCHIVE).open("wb") as stream_out,
        gzip.GzipFile(filename="", fileobj=stream_out, mode="wb", compresslevel=9,
                      mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive,
    ):
        for path in sorted(bundle.rglob("*")):
            name = path.relative_to(bundle).as_posix()
            info = archive.gettarinfo(str(path), arcname=name)
            if info is None:
                raise ValueError(f"Unsupported guest Python bundle member: {name}")
            info.uid = info.gid = info.mtime = 0
            info.uname = info.gname = ""
            if info.issym():
                target = path.resolve(strict=True)
                if Path(info.linkname).is_absolute() or not target.is_relative_to(bundle):
                    raise ValueError(f"Invalid link in guest Python bundle: {name}")
                info.mode = 0o777
                members.append({"path": name, "kind": "symlink", "target": info.linkname,
                                "mode": "0777"})
            elif info.isdir():
                info.mode = 0o755
                members.append({"path": name, "kind": "directory", "mode": "0755"})
            elif info.isfile():
                info.mode = 0o755 if info.mode & 0o111 else 0o644
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    stream.seek(0)
                    archive.addfile(info, stream)
                members.append({"path": name, "kind": "file", "size": info.size,
                                "sha256": digest, "mode": f"{info.mode:04o}"})
                continue
            else:
                raise ValueError(f"Unexpected member in guest Python bundle: {name}")
            archive.addfile(info)
    (root / _MANIFEST).write_text(json.dumps(members, indent=2) + "\n", encoding="utf-8")


def build(inputs, output):
    """Produce only an exact match for the bundle consumed by QEMU."""
    if os.geteuid() == 0:
        raise ValueError("Build guest Python as a normal user")
    if os.path.lexists(output):
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(prefix="continuum-python-") as work:
        root = Path(work)
        _stage(inputs, root)
        _compile(root)
        _assemble(root)
        _package(root)
        verified = prepare_bundle(root / _ARCHIVE, root / _MANIFEST)
    output.mkdir(mode=0o700)
    for name, data in ((_ARCHIVE, verified.archive_bytes), (_MANIFEST, verified.manifest_bytes)):
        with os.fdopen(os.open(output / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                       "wb") as stream:
            stream.write(data)


def main():
    """Build from local files and print the verified inputs for the private profile."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, help="directory containing the five pinned files")
    parser.add_argument("output", type=Path, help="new directory under an owned parent")
    args = parser.parse_args()
    build(args.inputs, args.output)
    print("guest_python_bundle:", json.dumps(str(args.output.resolve() / _ARCHIVE)))
    print("guest_python_manifest:", json.dumps(str(args.output.resolve() / _MANIFEST)))


if __name__ == "__main__":
    main()
