"""Build tiny Columbo source and Kubernetes node fixtures for offline tests."""

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile

from projects.columbo import artifacts


ROLE = Path(__file__).resolve().parents[2] / "roles/resource_manager/kubecontrol_node"


def node_checker():
    """Load the checker installed by the node role without running its entry point."""
    spec = importlib.util.spec_from_file_location("kubecontrol_check_node",
                                                 ROLE / "files/check_node.py")
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    return checker


def sha(raw):
    """Return the digest of the fixture bytes."""
    return hashlib.sha256(raw).hexdigest()


def create_candidate(root):
    """Build the same pinned fixture for the packager and node admission."""
    source = root / "work"
    source.mkdir(mode=0o700)
    fork = source / "source/fork"
    fork.mkdir(parents=True)
    rows = {}
    for name, raw in (("LICENSE", b"source license\n"), (".hidden", b"hidden\n"),
                      ("long/" + "x" * 110, b"long path\n")):
        path = fork / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o644)
        rows[name] = {"kind": "file", "mode": 0o644, "bytes": len(raw), "sha256": sha(raw)}
    rows["long"] = {"kind": "directory", "mode": 0o755}
    (fork / "long").chmod(0o755)
    (fork / "link").symlink_to(".hidden")
    rows["link"] = {"kind": "link", "link": ".hidden"}
    (fork / "docs/LICENSES").mkdir(parents=True)
    for name in ("docs", "docs/LICENSES"):
        (fork / name).chmod(0o755)
        rows[name] = {"kind": "directory", "mode": 0o755}
    go_license = source / "go/LICENSE"
    go_license.parent.mkdir()
    go_license.write_bytes(b"Go license\n")
    go_license.chmod(0o644)
    go_row = {"kind": "file", "mode": 0o644, "bytes": 11, "sha256": sha(b"Go license\n")}
    licenses = {"source": {"LICENSE": rows["LICENSE"], "docs/LICENSES": rows["docs/LICENSES"]},
                "go": {"go/LICENSE": go_row}}
    metadata = {}
    for name, value in (("source-patched.json", rows), ("source-after.json", rows),
                        ("licenses.json", licenses),
                        ("toolchain-manifest.json", {"go/LICENSE": go_row})):
        raw = (json.dumps(value, sort_keys=True) + "\n").encode()
        (source / name).write_bytes(raw)
        metadata[str(source / name)] = {"bytes": len(raw), "sha256": sha(raw)}
    binaries = []
    for role in artifacts.BINARY_ROLES:
        path = fork / "_output/dockerized/bin/linux/amd64" / role
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = (role + " fixture\n").encode()
        path.write_bytes(raw)
        path.chmod(0o755)
        binaries.append({"path": str(path), "bytes": len(raw), "sha256": sha(raw),
            "identity": list(artifacts.identity(path.stat())),
            "CGO_ENABLED": "1" if role == "kubelet" else "0",
            "ELF_needed_lines": ["fixture dynamic requirement"] if role == "kubelet" else []})
    audit = {"verdict": "CLEAR_SOURCE_BUILD_FUNCTIONAL_CANDIDATE_ONLY", "root": str(source),
        "source": {"commit": "1" * 40, "patch_sha256": "2" * 64,
                   "epoch": "1794147200", "version": "fixture dirty derivative",
                   "patched_equal_after": True, "source_notices": 2, "Go_notices": 1},
        "metadata_descriptors": metadata,
        "remaining_packaging_handoff": {"binary_receipt_projection": binaries}}
    acceptance = {"source_functional_candidate_accepted": True,
                  "actual_audit_sha256": sha(artifacts.canonical(audit)),
                  "source_patch_sha256": "2" * 64}
    (root / "audit.json").write_bytes(artifacts.canonical(audit))
    (root / "acceptance.json").write_bytes(artifacts.canonical(acceptance))
    candidate = artifacts.load_candidate(root / "audit.json", sha(artifacts.canonical(audit)),
        root / "acceptance.json", sha(artifacts.canonical(acceptance)))
    return source, candidate


def node_archive(case):
    """Prepare a fresh node archive in a temporary directory owned by the test."""
    root = Path(case.enterContext(tempfile.TemporaryDirectory()))
    source, candidate = create_candidate(root)
    directory = root / "node"
    result = artifacts.prepare_node_archive(candidate, source, directory)
    option = {"archive": str(directory / "node.tar.gz"),
              "sha256": result["node_archive"]["sha256"],
              "manifest": str(directory / "expected.json"),
              "manifest_sha256": sha((directory / "expected.json").read_bytes())}
    return result, option


def save_manifest(result, option):
    """Write the selected manifest and update the matching private hash."""
    raw = artifacts.canonical(result)
    Path(option["manifest"]).chmod(0o600)
    Path(option["manifest"]).write_bytes(raw)
    option["manifest_sha256"] = sha(raw)
