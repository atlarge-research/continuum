"""Own finite, opt-in CRI inputs; an empty source approval list blocks real profiles.

Only a separately reviewed source change can approve a real native qualification.
The guest entry point below is copied from this exact module into private software
scratch. It has no repository imports, acquisition or manifest-selected commands.
"""

from __future__ import annotations

# Closed protocol records keep their acceptance predicates together for review.
# This one provider source also supplies the standalone guest executable. Splitting
# it would add an unreviewed executable/import boundary to the finite packet.
# pylint: disable=too-many-boolean-expressions,unidiomatic-typecheck,too-many-lines

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
import tomllib  # pylint: disable=import-error  # Maintained launcher/guest Python is3.12.
from uuid import UUID, uuid4

APPROVED_PROFILE_QUALIFICATIONS = ()
_STOCK_CONFIG_SHA256 = '98a755b347be5c4f5ed76f749c58738e74220d446dd1b0f9621bd7c981868e01'
_COHORT = {"containerd", "runc", "shim_runc_v2"}
_CHECKS = {
    "source_and_notices",
    "binary_hashes",
    "guest_base_abi",
    "loader_and_mapped_closure",
    "required_cpu_features",
    "kernel_cgroups",
    "containerd_config_parse",
    "containerd_service_start",
    "cri_ready",
    "default_runc_sandbox",
    "named_handler_probes",
    "bounded_shutdown",
}
_ROLES = _COHORT | {"handler", "loader", "library", "notice", "helper"}
_ID = re.compile(r"[a-z][a-z0-9_-]{0,62}")
_SHA = re.compile(r"[0-9a-f]{64}")
_REV = re.compile(r"[0-9a-f]{40}")
_BASE_EXECUTABLES = {"/usr/bin/containerd", "/usr/bin/runc", "/usr/bin/containerd-shim-runc-v2"}
_UNIT_PATHS = {
    "/lib/systemd/system/containerd.service",
    "/usr/lib/systemd/system/containerd.service",
}


def canonical(value):
    """Serialize the subject without qualification references or derived paths."""
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def subject_digest(spec):
    """Bind every spec field; qualification references are a separate manifest member."""
    return _hash(canonical(spec))


def _fields(value, keys):
    if not isinstance(value, Mapping) or set(value) != set(keys.split()):
        raise ValueError(f"expected exactly these CRI fields: {keys}")


def _number(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError("CRI integer outside its finite bound")


def _text(value, limit=128, pattern=None):
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode()) > limit
        or not value.isascii()
        or not value.isprintable()
        or (pattern is not None and pattern.fullmatch(value) is None)
    ):
        raise ValueError("invalid bounded CRI string")


def _items(value, lower, upper):
    if not isinstance(value, list) or not lower <= len(value) <= upper:
        raise ValueError("CRI array outside its finite bound")


def _absolute(value):
    _text(value, 4096)
    path = PurePosixPath(value)
    if (
        not path.is_absolute()
        or str(path) != value
        or ".." in path.parts
        or any(token in value for token in ("$", "{{", "}}", "{subject"))
    ):
        raise ValueError("CRI source requires a canonical absolute path")
    return Path(value)


def _relative(value, prefixes=("bin", "lib", "share")):
    _text(value, 256)
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or str(path) != value
        or len(path.parts) > 8
        or path.parts[0] not in prefixes
        or any(
            part in {".", ".."} or re.fullmatch(r"[A-Za-z0-9_.+-]+", part) is None
            for part in path.parts
        )
        or path.parts[0] == "share"
        and path.parts[:2] != ("share", "licenses")
    ):
        raise ValueError("CRI destination escapes its finite payload root")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate CRI JSON key")
        result[key] = value
    return result


def _json(raw, limit):
    if not isinstance(raw, bytes) or len(raw) > limit:
        raise ValueError("CRI JSON exceeds its byte bound")

    def invalid(_value):
        raise ValueError("nonfinite CRI JSON number")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=invalid)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("invalid CRI JSON") from exc

    def depth(item, level=0):
        if level > 16:
            raise ValueError("CRI JSON exceeds depth limit")
        if isinstance(item, dict):
            for child in item.values():
                depth(child, level + 1)
        elif isinstance(item, list):
            for child in item:
                depth(child, level + 1)

    depth(value)
    return value


def resolve_option(value):
    """Validate the optional provider locator without reading or executing its payload."""
    _fields(value, "schema_version manifest sha256")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("unsupported CRI profile option schema")
    _absolute(value["manifest"])
    _text(value["sha256"], 64, _SHA)
    return dict(value)


def _guest_spec(guest):
    _fields(
        guest,
        "machine os_release_sha256 kernel_release kernel_config_sha256 "
        "glibc_version loader base_files cpu_features cgroup_mode",
    )
    if guest["machine"] != "x86_64" or guest["cgroup_mode"] not in {"v1", "v2"}:
        raise ValueError("unsupported CRI guest subject")
    for key in ("os_release_sha256", "kernel_config_sha256"):
        _text(guest[key], 64, _SHA)
    _text(guest["kernel_release"], 128, re.compile(r"[A-Za-z0-9_.+-]+"))
    _text(guest["glibc_version"], 128, re.compile(r"[0-9]+\.[0-9]+"))
    _items(guest["base_files"], 1, 16)
    records = [guest["loader"], *guest["base_files"]]
    for row in records:
        _fields(row, "path sha256")
        _absolute(row["path"])
        _text(row["sha256"], 64, _SHA)
    paths_seen = [row["path"] for row in guest["base_files"]]
    if (
        len(paths_seen) != len(set(paths_seen))
        or guest["loader"] not in guest["base_files"]
        or not _BASE_EXECUTABLES <= set(paths_seen)
        or len(set(paths_seen).intersection(_UNIT_PATHS)) != 1
    ):
        raise ValueError("incomplete or duplicate qualified guest base footprint")
    _items(guest["cpu_features"], 0, 128)
    for feature in guest["cpu_features"]:
        _text(feature, 32, re.compile(r"[a-z0-9_]+"))
    if guest["cpu_features"] != sorted(set(guest["cpu_features"])):
        raise ValueError("guest CPU requirements must be sorted and unique")


def validate_spec(spec):
    """Validate the closed finite artifact/handler graph without granting qualification."""
    _fields(spec, "id cohort guest files links handlers provenance")
    _text(spec["id"], 63, _ID)
    _fields(spec["cohort"], "containerd runc shim_runc_v2")
    _guest_spec(spec["guest"])
    _items(spec["files"], 1, 64)
    _items(spec["links"], 0, 32)
    _items(spec["handlers"], 1, 9)
    _items(spec["provenance"], 1, 32)
    files, destinations, sources = {}, {}, set()
    total = 0
    for row in spec["files"]:
        _fields(row, "id role source_path destination bytes sha256 mode")
        _text(row["id"], 63, _ID)
        _text(row["role"], 63, _ID)
        _absolute(row["source_path"])
        _relative(row["destination"])
        _text(row["sha256"], 64, _SHA)
        _number(row["bytes"], 1, 128 * 1024 * 1024)
        _number(row["mode"], 420, 493)
        executable = row["role"] not in {"notice", "library"}
        prefix = "share/licenses/" if row["role"] == "notice" else "lib/"
        if (
            row["role"] not in _ROLES
            or row["mode"] != (493 if executable else 420)
            or executable
            and not row["destination"].startswith(
                ("bin/", "lib/") if row["role"] == "loader" else "bin/"
            )
            or not executable
            and not row["destination"].startswith(prefix)
            or row["id"] in files
            or row["destination"] in destinations
            or row["source_path"] in sources
        ):
            raise ValueError("invalid or duplicate CRI regular record")
        files[row["id"]] = row
        destinations[row["destination"]] = row
        sources.add(row["source_path"])
        total += row["bytes"]
    if total > 512 * 1024 * 1024:
        raise ValueError("CRI payload exceeds total byte bound")
    for role, name in (
        ("containerd", "containerd"),
        ("runc", "runc"),
        ("shim_runc_v2", "containerd-shim-runc-v2"),
    ):
        record = spec["cohort"][role]
        _fields(record, "file_id version source_revision")
        _text(record["file_id"], 63, _ID)
        _text(record["version"])
        _text(record["source_revision"], 40, _REV)
        row = files.get(record["file_id"])
        if (
            row is None
            or row["role"] != role
            or row["destination"] != "bin/" + name
            or sum(file["role"] == role for file in files.values()) != 1
        ):
            raise ValueError("missing or inconsistent exact CRI cohort")
    for row in spec["links"]:
        _fields(row, "id source_path destination target")
        _text(row["id"], 63, _ID)
        _absolute(row["source_path"])
        _relative(row["destination"], ("lib",))
        _relative(row["target"])
        if (
            row["id"] in files
            or row["destination"] in destinations
            or row["source_path"] in sources
        ):
            raise ValueError("duplicate CRI link identity")
        files[row["id"]] = row
        destinations[row["destination"]] = row
        sources.add(row["source_path"])
    for row in spec["links"]:
        seen = set()
        while "target" in row:
            if row["destination"] in seen or len(seen) >= 8:
                raise ValueError("cyclic or too deep CRI link graph")
            seen.add(row["destination"])
            row = destinations.get(row["target"])
            if row is None:
                raise ValueError("undeclared CRI link target")
    names = set()
    for handler in spec["handlers"]:
        _fields(
            handler,
            "name runtime_type binary_file_id shim_file_id "
            "pod_annotations container_annotations",
        )
        _text(handler["name"], 63, _ID)
        _text(handler["runtime_type"], 128, re.compile(r"[a-z0-9_.-]+"))
        if handler["name"] in names | {"runc", "default"}:
            raise ValueError("duplicate or reserved CRI handler")
        names.add(handler["name"])
        for key in ("binary_file_id", "shim_file_id"):
            _text(handler[key], 63, _ID)
            row = files.get(handler[key])
            if row is None or row.get("mode") != 493:
                raise ValueError("handler references an undeclared executable")
        for key in ("pod_annotations", "container_annotations"):
            _items(handler[key], 0, 8)
            for annotation in handler[key]:
                _text(annotation)
            if handler[key] != sorted(set(handler[key])):
                raise ValueError("handler annotations must be sorted and unique")
    provenance = set()
    for row in spec["provenance"]:
        _fields(row, "component source_uri source_revision source_archive_sha256 notice_file_ids")
        _text(row["source_uri"], 2048)
        _text(row["component"], 63, _ID)
        _text(row["source_revision"], 40, _REV)
        _text(row["source_archive_sha256"], 64, _SHA)
        _items(row["notice_file_ids"], 1, 64)
        for file_id in row["notice_file_ids"]:
            _text(file_id, 63, _ID)
        if (
            not row["source_uri"].startswith("https://")
            or row["component"] in provenance
            or len(set(row["notice_file_ids"])) != len(row["notice_file_ids"])
            or any(
                files.get(file_id, {}).get("role") != "notice" for file_id in row["notice_file_ids"]
            )
        ):
            raise ValueError("incomplete CRI source or notice provenance")
        provenance.add(row["component"])
    if provenance != _COHORT | names:
        raise ValueError("provenance must cover exactly the selected cohort and handlers")


def _metadata(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _ancestors(path):
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("CRI source ancestors must be canonical and nonsymlink")
    for parent in path.parents:
        info = parent.stat()
        if info.st_uid not in {0, os.geteuid()} or (
            info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
        ):
            raise ValueError(
                f"CRI source has an untrusted ancestor {parent}: "
                f"owner={info.st_uid}, caller={os.geteuid()}, mode={stat.S_IMODE(info.st_mode):04o}"
            )


def _read(path, limit):
    path = _absolute(str(path))
    _ancestors(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > limit
            or before.st_uid not in {0, os.geteuid()}
            or before.st_mode & 0o022
        ):
            raise ValueError("CRI input must be bounded owner-controlled regular bytes")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if (
        len(raw) > limit
        or _metadata(before) != _metadata(after)
        or _metadata(after) != _metadata(path.lstat())
    ):
        raise ValueError("CRI source changed during admission")
    return raw


def _reference(row, limit):
    _fields(row, "path bytes sha256")
    _number(row["bytes"], 1, limit)
    _text(row["sha256"], 64, _SHA)
    raw = _read(_absolute(row["path"]), limit)
    if len(raw) != row["bytes"] or _hash(raw) != row["sha256"]:
        raise ValueError("CRI evidence reference changed")
    return raw


def _qualification(manifest, evidence, review, evidence_hash, review_hash):
    spec = manifest["spec"]
    subject = subject_digest(spec)
    _fields(
        evidence,
        "kind schema_version subject_sha256 source_revision guest artifacts "
        "handlers checks records result",
    )
    _fields(
        review,
        "kind schema_version subject_sha256 evidence_sha256 review_id "
        "producer_identity reviewer_identity decision limitations",
    )
    for row, kind in (
        (evidence, "ContinuumCRINativeQualification"),
        (review, "ContinuumCRINativeQualificationReview"),
    ):
        if (
            row["kind"] != kind
            or type(row["schema_version"]) is not int
            or row["schema_version"] != 1
            or row["subject_sha256"] != subject
        ):
            raise ValueError("CRI qualification subject or schema differs")
    _text(evidence["source_revision"], 40, _REV)
    _text(review["review_id"], 63, _ID)
    for key in ("producer_identity", "reviewer_identity"):
        _text(review[key])
    _items(review["limitations"], 0, 16)
    _fields(evidence["checks"], " ".join(sorted(_CHECKS)))
    for limitation in review["limitations"]:
        _text(limitation, 512)
    if (
        evidence["guest"] != spec["guest"]
        or evidence["handlers"] != spec["handlers"]
        or evidence["result"] != "pass"
        or set(evidence["checks"]) != _CHECKS
        or any(value != "pass" for value in evidence["checks"].values())
        or review["decision"] != "approved"
        or review["evidence_sha256"] != evidence_hash
        or review["producer_identity"] == review["reviewer_identity"]
    ):
        raise ValueError("CRI native qualification or independent review is incomplete")
    files = {row["id"]: row for row in spec["files"]}
    expected = {key for key, row in files.items() if row["role"] != "notice"}
    observed = set()
    _items(evidence["artifacts"], 1, 64)
    base = {row["path"] for row in spec["guest"]["base_files"]}
    for row in evidence["artifacts"]:
        _fields(row, "file_id sha256 mapped_profile_ids mapped_base_paths")
        file_id = row["file_id"]
        _text(file_id, 63, _ID)
        if (
            file_id in observed
            or file_id not in expected
            or row["sha256"] != files[file_id]["sha256"]
        ):
            raise ValueError("CRI native artifact association differs")
        observed.add(file_id)
        for key, allowed, limit in (
            ("mapped_profile_ids", set(files), 64),
            ("mapped_base_paths", base, 16),
        ):
            _items(row[key], 0, limit)
            for value in row[key]:
                _text(value, 4096 if key == "mapped_base_paths" else 63)
            if row[key] != sorted(set(row[key])) or not set(row[key]) <= allowed:
                raise ValueError("CRI mapped dependency closure differs")
    if observed != expected:
        raise ValueError("CRI qualification omits a native artifact")
    if (subject, evidence_hash, review_hash) not in APPROVED_PROFILE_QUALIFICATIONS:
        raise ValueError("CRI native qualification has no independently approved source identity")


@dataclass(frozen=True)
class Profile:
    """Admitted immutable bytes, rather than live source paths or arbitrary callbacks."""

    manifest: bytes
    evidence: bytes
    review: bytes
    payload: tuple[tuple[str, bytes, int], ...]

    @property
    def spec(self):
        """Return a fresh decoded spec so callers cannot mutate the admitted bytes."""
        return _json(self.manifest, 262144)["spec"]

    @property
    def subject_sha256(self):
        """Return the noncircular artifact/guest/handler subject."""
        return subject_digest(self.spec)

    @property
    def manifest_sha256(self):
        """Bind qualification locators separately into lock/cache identity."""
        return _hash(self.manifest)


def admit(option):
    """Opaque whole-graph preflight; no target code imports, probes or acquisition."""
    option = resolve_option(option)
    raw = _read(Path(option["manifest"]), 262144)
    if _hash(raw) != option["sha256"]:
        raise ValueError("CRI manifest hash changed")
    manifest = _json(raw, 262144)
    _fields(manifest, "kind schema_version spec qualification")
    if (
        manifest["kind"] != "ContinuumCRIProfile"
        or type(manifest["schema_version"]) is not int
        or manifest["schema_version"] != 1
    ):
        raise ValueError("unsupported CRI manifest schema")
    validate_spec(manifest["spec"])
    qualification = manifest["qualification"]
    _fields(qualification, "evidence review")
    evidence = _reference(qualification["evidence"], 1048576)
    review = _reference(qualification["review"], 262144)
    evidence_data = _json(evidence, 1048576)
    _qualification(manifest, evidence_data, _json(review, 262144), _hash(evidence), _hash(review))
    _items(evidence_data["records"], 1, 32)
    records, total = set(), 0
    for record in evidence_data["records"]:
        _fields(record, "id path bytes sha256")
        _text(record["id"], 63, _ID)
        if record["id"] in records:
            raise ValueError("duplicate native evidence record")
        records.add(record["id"])
        total += len(_reference({key: record[key] for key in ("path", "bytes", "sha256")}, 1048576))
    if total > 33554432:
        raise ValueError("native evidence exceeds total bound")
    payload = []
    source_destinations = {
        row["destination"]: row["source_path"]
        for row in manifest["spec"]["files"] + manifest["spec"]["links"]
    }
    for row in manifest["spec"]["files"]:
        contents = _read(Path(row["source_path"]), 134217728)
        info = Path(row["source_path"]).lstat()
        if (
            len(contents) != row["bytes"]
            or _hash(contents) != row["sha256"]
            or stat.S_IMODE(info.st_mode) != row["mode"]
        ):
            raise ValueError("CRI payload hash, size or mode differs")
        payload.append((row["id"], contents, row["mode"]))
    for row in manifest["spec"]["links"]:
        source = Path(row["source_path"])
        _ancestors(source)
        before = source.lstat()
        if (
            not stat.S_ISLNK(before.st_mode)
            or before.st_uid not in {0, os.geteuid()}
            or os.path.normpath(os.path.join(source.parent, os.readlink(source)))
            != source_destinations[row["target"]]
            or _metadata(before) != _metadata(source.lstat())
        ):
            raise ValueError("CRI source link graph differs")
    return Profile(raw, evidence, review, tuple(payload))


def _write(path, raw, mode=0o600):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    os.fchmod(descriptor, mode)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def snapshot(option, scratch):
    """Independently re-admit and copy exact private bytes before software effects."""
    profile = admit(option)
    root = Path(scratch) / "cri-profile"
    root.mkdir(mode=0o700)
    payload = root / "payload"
    payload.mkdir(mode=0o700)
    for name, raw in (
        ("profile.json", profile.manifest),
        ("evidence.json", profile.evidence),
        ("review.json", profile.review),
        ("program.py", Path(__file__).read_bytes()),
    ):
        _write(root / name, raw)
    for file_id, raw, mode in profile.payload:
        _write(payload / file_id, raw, mode)
    return profile


def paths(subject):
    """Derive concrete paths only after hashing relative logical spec destinations."""
    _text(subject, 64, _SHA)
    prefix = "/opt/continuum/cri/" + subject
    return {
        "prefix": prefix,
        "config": prefix + "/config.toml",
        "persistent_root": "/var/lib/continuum/cri/" + subject + "/containerd",
        "runtime_state": "/run/continuum/cri/" + subject + "/containerd",
        "plugin_opt": "/var/lib/continuum/cri/" + subject + "/opt",
        "owner": "/var/lib/continuum/cri/owner.json",
        "receipt": "/var/lib/continuum/cri/" + subject + "/activation.json",
        "active": "/var/lib/continuum/cri/active.json",
        "dropin": "/etc/systemd/system/containerd.service.d/90-continuum-cri-profile.conf",
    }


def render_config(stock, profile, authority, pause):
    """Render the whole config while checking its exact permitted semantic difference."""
    if (
        re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", authority) is None
        or not 1024 <= int(authority.rpartition(":")[2]) <= 65535
    ):
        raise ValueError("profile requires the admitted loopback registry")
    if re.fullmatch(r"[a-z0-9_./:-]+@sha256:[0-9a-f]{64}", pause) is None:
        raise ValueError("profile requires the verified pause digest")
    if _hash(stock) != _STOCK_CONFIG_SHA256:
        raise ValueError("stock containerd config source identity differs")
    target = paths(profile.subject_sha256)
    spec = profile.spec
    text = stock.decode("utf-8").replace("REGISTRY-IP", authority)
    replacements = {
        'root = "/var/lib/containerd"': "root = " + json.dumps(target["persistent_root"]),
        'state = "/run/containerd"': "state = " + json.dumps(target["runtime_state"]),
        'path = "/opt/containerd"': "path = " + json.dumps(target["plugin_opt"]),
        'sandbox_image = "k8s.gcr.io/pause:3.9"': "sandbox_image = " + json.dumps(pause),
        'BinaryName = ""': "BinaryName = " + json.dumps(target["prefix"] + "/bin/runc"),
    }
    for original, replacement in replacements.items():
        if text.count(original) != 1:
            raise ValueError("stock containerd config differs from finite profile template")
        text = text.replace(original, replacement)
    files = {row["id"]: row for row in spec["files"]}
    for handler in sorted(spec["handlers"], key=lambda row: row["name"]):
        table = '[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.' + handler["name"] + "]"
        text += "\n" + table + "\n"
        for key in ("runtime_type", "pod_annotations", "container_annotations"):
            text += key + " = " + json.dumps(handler[key]) + "\n"
        text += (
            table[:-1]
            + ".options]\nBinaryName = "
            + json.dumps(target["prefix"] + "/" + files[handler["binary_file_id"]]["destination"])
            + "\n"
        )
        text += "SystemdCgroup = true\n"
    parsed = tomllib.loads(text)
    baseline = tomllib.loads(stock.decode().replace("REGISTRY-IP", authority))
    baseline["root"], baseline["state"] = target["persistent_root"], target["runtime_state"]
    baseline["plugins"]["io.containerd.internal.v1.opt"]["path"] = target["plugin_opt"]
    cri = baseline["plugins"]["io.containerd.grpc.v1.cri"]
    cri["sandbox_image"] = pause
    runtimes = cri["containerd"]["runtimes"]
    runtimes["runc"]["options"]["BinaryName"] = target["prefix"] + "/bin/runc"
    for handler in spec["handlers"]:
        runtimes[handler["name"]] = {
            key: handler[key]
            for key in ("runtime_type", "pod_annotations", "container_annotations")
        }
        runtimes[handler["name"]]["options"] = {
            "BinaryName": target["prefix"] + "/" + files[handler["binary_file_id"]]["destination"],
            "SystemdCgroup": True,
        }
    if parsed != baseline:
        raise ValueError("profile config changes fields outside the approved finite transform")
    return text.encode()


def _collect_observations(request):
    """Collect fixed read-only Linux facts; this function also runs under distro Python3.8."""
    # Keep this function self-contained: source is sent over pinned SSH during prepare.
    # pylint: disable=too-many-locals,reimported
    import hashlib as hashes  # pylint: disable=import-outside-toplevel
    import json as codec  # pylint: disable=import-outside-toplevel
    import os as host  # pylint: disable=import-outside-toplevel
    import stat as modes  # pylint: disable=import-outside-toplevel
    import subprocess as commands  # pylint: disable=import-outside-toplevel

    def command(arguments):
        result = commands.run(
            arguments,
            check=True,
            stdout=commands.PIPE,
            stderr=commands.PIPE,
            timeout=10,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
        )
        if len(result.stdout) > 1048576:
            raise ValueError("CRI observation exceeds bound")
        return result.stdout.decode().strip()

    def state(path):
        row = {
            "path": path,
            "type": "absent",
            "uid": None,
            "gid": None,
            "mode": None,
            "bytes": None,
            "sha256": None,
            "target": None,
        }
        try:
            info = host.lstat(path)
        except FileNotFoundError:
            return row
        row.update(uid=info.st_uid, gid=info.st_gid, mode=modes.S_IMODE(info.st_mode))
        if modes.S_ISREG(info.st_mode):
            if info.st_nlink != 1 or info.st_size > 134217728:
                raise ValueError("invalid observed regular file")
            fd = host.open(path, host.O_RDONLY | host.O_NOFOLLOW)
            with host.fdopen(fd, "rb") as stream:
                raw = stream.read(134217729)
                after = host.fstat(stream.fileno())
            if (
                len(raw) != info.st_size
                or info.st_ino != after.st_ino
                or info.st_mtime_ns != after.st_mtime_ns
                or info.st_ctime_ns != after.st_ctime_ns
            ):
                raise ValueError("observed file changed")
            row.update(type="regular", bytes=len(raw), sha256=hashes.sha256(raw).hexdigest())
        elif modes.S_ISLNK(info.st_mode):
            row.update(type="symlink", target=host.readlink(path))
        elif modes.S_ISDIR(info.st_mode):
            row["type"] = "directory"
        elif modes.S_ISSOCK(info.st_mode):
            row["type"] = "socket"
        else:
            raise ValueError("unexpected observed file type")
        return row

    def read(path):
        with open(path, "rb") as stream:
            raw = stream.read(1048577)
        if len(raw) > 1048576:
            raise ValueError("observation input too large")
        return raw

    control_records = {}

    def identity(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def control(path, mode):
        # This is used only for the fixed config/drop-in and three marker paths.
        ancestors = []
        parent = host.path.dirname(path)
        while True:
            try:
                info = host.lstat(parent)
            except FileNotFoundError:
                pass  # An absent future profile path is permitted during stock preparation.
            else:
                if (not modes.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                    or info.st_mode & 0o022):
                    raise ValueError("unsafe provider control ancestry: " + parent)
                ancestors.append(state(parent))
            if parent == "/":
                break
            parent = host.path.dirname(parent)
        try:
            before = host.lstat(path)
        except FileNotFoundError:
            result = state(path)
            control_records[path] = {"state": result, "nlink": None, "ancestors": ancestors}
            return result
        if (not modes.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_gid != 0
            or modes.S_IMODE(before.st_mode) != mode or before.st_nlink != 1
            or before.st_size > 262144):
            raise ValueError("provider control requires root-owned single-link regular bytes: "
                             + path)
        result = state(path)
        if identity(before) != identity(host.lstat(path)):
            raise ValueError("provider control changed during observation")
        control_records[path] = {"state": result, "nlink": before.st_nlink,
                                 "ancestors": ancestors}
        return result

    def marker(path):
        row = control(path, 0o600)
        if row["type"] == "absent":
            return None
        fd = host.open(path, host.O_RDONLY | host.O_NOFOLLOW | host.O_CLOEXEC | host.O_NONBLOCK)
        with host.fdopen(fd, "rb") as stream:
            before = host.fstat(stream.fileno())
            if (not modes.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_gid != 0
                or modes.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1):
                raise ValueError("provider marker identity changed")
            raw = stream.read(262145)
            after = host.fstat(stream.fileno())
        if (len(raw) > 262144 or len(raw) != row["bytes"]
            or hashes.sha256(raw).hexdigest() != row["sha256"]
            or identity(before) != identity(after)
            or identity(after) != identity(host.lstat(path))):
            raise ValueError("provider marker changed during no-follow read")
        return codec.loads(raw)

    spec, layout = request["spec"], request["layout"]
    base_files = [
        {"path": row["path"], "sha256": state(row["path"])["sha256"]}
        for row in spec["guest"]["base_files"]
    ]
    cpu_sets = [
        set(line.split(":", 1)[1].split())
        for line in read("/proc/cpuinfo").decode().splitlines()
        if line.startswith("flags")
    ]
    if not cpu_sets or not set(spec["guest"]["cpu_features"]) <= set.intersection(*cpu_sets):
        raise ValueError("required guest CPU features are absent")
    if host.path.exists("/sys/fs/cgroup/unified/cgroup.controllers"):
        raise ValueError("hybrid cgroups are not an admitted profile mode")
    kernel = host.uname().release
    footprint = {
        "machine": host.uname().machine,
        "os_release_sha256": hashes.sha256(read("/etc/os-release")).hexdigest(),
        "kernel_release": kernel,
        "kernel_config_sha256": hashes.sha256(read("/boot/config-" + kernel)).hexdigest(),
        "glibc_version": command(["/usr/bin/getconf", "GNU_LIBC_VERSION"]).split()[-1],
        "loader": {
            "path": spec["guest"]["loader"]["path"],
            "sha256": state(spec["guest"]["loader"]["path"])["sha256"],
        },
        "base_files": base_files,
        "cpu_features": spec["guest"]["cpu_features"],
        "cgroup_mode": "v2" if host.path.exists("/sys/fs/cgroup/cgroup.controllers") else "v1",
    }
    properties = command(
        [
            "/usr/bin/systemctl",
            "show",
            "containerd.service",
            "--property=MainPID,FragmentPath,DropInPaths,ActiveState,SubState",
        ]
    )
    properties = dict(line.split("=", 1) for line in properties.splitlines())
    pid = int(properties["MainPID"])
    if pid <= 0:
        raise ValueError("containerd has no live main process")
    executable = host.readlink("/proc/" + str(pid) + "/exe")
    argv = read("/proc/" + str(pid) + "/cmdline").decode().rstrip("\0").split("\0")
    environment = dict(
        row.split("=", 1)
        for row in read("/proc/" + str(pid) + "/environ").decode().split("\0")
        if "=" in row
    )
    ticks = int(read("/proc/" + str(pid) + "/stat").decode().rsplit(")", 1)[1].split()[19])
    fragment = host.path.realpath(properties["FragmentPath"])
    service = {
        "unit": "containerd.service",
        "fragment": state(fragment),
        "dropins": [control(path, 0o644) if path == layout["dropin"] else state(path)
                    for path in properties["DropInPaths"].split()],
        "active_state": properties["ActiveState"],
        "sub_state": properties["SubState"],
        "pid": pid,
        "start_ticks": ticks,
        "executable": state(executable),
        "exec_start": argv,
        "path": environment.get("PATH", ""),
    }
    socket_path = "/run/containerd/containerd.sock"
    sockets = [
        line.split()
        for line in read("/proc/net/unix").decode().splitlines()[1:]
        if line.split()[-1] == socket_path
    ]
    handles = "/proc/" + str(pid) + "/fd"
    links = {host.readlink(handles + "/" + name) for name in host.listdir(handles)}
    if len(sockets) != 1 or "socket:[" + sockets[0][6] + "]" not in links:
        raise ValueError("CRI socket is not owned by the captured main PID")
    endpoint = "unix://" + socket_path
    cli = ["/usr/bin/crictl", "--runtime-endpoint=" + endpoint, "--image-endpoint=" + endpoint]
    cri = codec.loads(command(cli + ["info"]))
    empty = True
    for namespace in command(["/usr/bin/ctr", "namespaces", "list", "-q"]).splitlines():
        if (
            not namespace
            or len(namespace) > 63
            or any(
                c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
                for c in namespace
            )
        ):
            raise ValueError("invalid containerd namespace")
        for kind in ("containers", "tasks"):
            empty = empty and not command(
                ["/usr/bin/ctr", "--namespace", namespace, kind, "list", "-q"]
            )
    for kind in ("pods", "ps"):
        document = codec.loads(
            command(cli + [kind, *(["-a"] if kind == "ps" else []), "-o", "json"])
        )
        empty = empty and not document.get("items", document.get("containers", []))
    mapped = set()
    for line in read("/proc/" + str(pid) + "/maps").decode().splitlines():
        parts = line.split(maxsplit=5)
        if len(parts) == 6 and parts[-1].startswith("/"):
            mapped.add(host.path.realpath(parts[-1]))
    if len(mapped) > 80:
        raise ValueError("mapped containerd closure exceeds its bound")
    profile_files = [
        {"id": row["id"], "state": state(layout["prefix"] + "/" + row["destination"])}
        for row in spec["files"] + spec["links"]
    ]
    markers = {}
    for name in ("owner", "receipt", "active"):
        path = layout[name]
        markers[name] = marker(path)
    return {
        "boot_id": read("/proc/sys/kernel/random/boot_id").decode().strip(),
        "footprint": footprint,
        "service": service,
        "config": control(
            layout["config"] if request["mode"] == "profile" else "/etc/containerd/config.toml",
            0o644),
        "control_records": control_records,
        "socket": state(socket_path),
        "empty_runtime": bool(empty),
        "cri": cri,
        "mapped_files": [
            {"path": path, "sha256": state(path)["sha256"]} for path in sorted(mapped)
        ],
        "profile_files": profile_files,
        "markers": markers,
        "package_version": command(["/usr/bin/dpkg-query", "-W", "-f=${Version}", "containerd.io"]),
        "admin_exists": host.path.lexists("/etc/kubernetes/admin.conf"),
        "domain_uuid": read("/sys/class/dmi/id/product_uuid").decode().strip().lower(),
    }


def _probe(query, guest, request):
    program = "import json,sys\n" + inspect.getsource(_collect_observations)
    program += "\nprint(json.dumps(_collect_observations(json.loads(sys.argv[1]))))\n"
    output = query(
        guest,
        (
            "sudo",
            "-n",
            "/usr/bin/python3",
            "-I",
            "-B",
            "-c",
            shlex.quote(program),
            shlex.quote(canonical(request).decode()),
        ),
        timeout=60,
    )
    return _json("\n".join(output).encode(), 1048576)


def _check_footprint(observed, request):
    if observed["domain_uuid"] != request["guest"]["uuid"]:
        raise ValueError("actual guest UUID differs from its admitted binding")
    if observed["footprint"] != request["spec"]["guest"]:
        raise ValueError("actual guest ABI/base/kernel/cgroup footprint differs")
    UUID(observed["boot_id"])
    service = observed["service"]
    if (
        service["active_state"] != "active"
        or service["sub_state"] != "running"
        or service["pid"] <= 0
        or service["start_ticks"] <= 0
        or observed["socket"]["type"] != "socket"
        or observed["socket"]["uid"] != 0
        or observed["socket"]["gid"] != 0
        or observed["socket"]["path"] != "/run/containerd/containerd.sock"
    ):
        raise ValueError("actual containerd service/socket identity is not admitted")


def _check_prior(observed, request):
    _check_footprint(observed, request)
    base = {row["path"]: row["sha256"] for row in request["spec"]["guest"]["base_files"]}
    service = observed["service"]
    fragment, executable = service["fragment"], service["executable"]
    if (
        observed["package_version"] != "1.7.27-1"
        or observed["admin_exists"]
        or not observed["empty_runtime"]
        or service["dropins"]
        or fragment["path"] not in _UNIT_PATHS
        or fragment["sha256"] != base.get(fragment["path"])
        or executable["path"] != "/usr/bin/containerd"
        or executable["sha256"] != base["/usr/bin/containerd"]
        or service["exec_start"] != ["/usr/bin/containerd"]
        or observed["config"]["sha256"] != request["stock_hash"]
        or any(observed["markers"].values())
        or any(row["state"]["type"] != "absent" for row in observed["profile_files"])
    ):
        raise ValueError("unknown/pre-existing cluster, profile or stock service/config drift")
    for file in (fragment, executable, observed["config"]):
        if (
            file["type"] != "regular"
            or file["uid"] != 0
            or file["gid"] != 0
            or file["mode"] not in {420, 493}
        ):
            raise ValueError("stock ownership or regular-file mode differs")
    if request.get("prior") is not None and observed != request["prior"]:
        raise ValueError("guest prior state changed between preparation and activation")


def _recheck_prior(observed, request):
    """Recheck prior service state after our own intent/artifact writes, without adoption."""
    _check_footprint(observed, request)
    for key in (
        "boot_id",
        "footprint",
        "service",
        "config",
        "socket",
        "empty_runtime",
        "package_version",
        "admin_exists",
        "domain_uuid",
    ):
        if observed[key] != request["prior"][key]:
            raise ValueError("prior service or guest identity changed before publication")
    if (
        observed["markers"]["owner"] != _owner_marker(request)
        or observed["markers"]["active"] is not None
    ):
        raise ValueError("provider intent ownership changed before activation")


def _request(profile, context, guest, stock, authority, pause):
    bindings = [
        {
            "vm_id": assigned.vm_id,
            "name": assigned.name,
            "uuid": assigned.uuid,
            "ip": assigned.ip,
            "owner_id": assigned.owner_id,
            "overlay_path": str(assigned.overlay_path),
            "cloud_init_path": str(assigned.cloud_init_path),
        }
        for _resource, assigned in context.targets
    ]
    return {
        "schema_version": 1,
        "provider_id": context.selection.id,
        "provider_action_uuid": str(uuid4()),
        "deployment_sha256": _hash(canonical(bindings)),
        "guest": next(row for row in bindings if row["vm_id"] == guest.vm_id),
        "spec": profile.spec,
        "subject_sha256": profile.subject_sha256,
        "manifest_sha256": profile.manifest_sha256,
        "qualification_evidence_sha256": _hash(profile.evidence),
        "qualification_review_sha256": _hash(profile.review),
        "layout": paths(profile.subject_sha256),
        "mode": "stock",
        "prior": None,
        "authority": authority,
        "pause": pause,
        "stock_hash": _hash(stock.replace(b"REGISTRY-IP", authority.encode())),
        "config_hash": _hash(render_config(stock, profile, authority, pause)),
    }


def prepare_inventory(context, inventory, assets, query):
    """Re-admit sources and authenticate every exact prior guest before any playbook."""
    profile = snapshot(context.selection.config["cri_profile"], context.scratch)
    source = Path(__file__).resolve().parents[3] / "resource_manager/kubernetes/cloud/config.toml"
    stock = source.read_bytes()
    root = context.scratch / "cri-profile"
    _write(root / "stock.toml", stock)
    _write(
        root / "config.toml",
        render_config(stock, profile, assets.authority, assets.image("pause").immutable_ref),
    )
    options = {}
    for _resource, guest in context.targets:
        request = _request(
            profile, context, guest, stock, assets.authority, assets.image("pause").immutable_ref
        )
        observed = _probe(query, guest, request)
        _check_prior(observed, request)
        request["prior"] = observed
        path = root / f"request-{guest.vm_id}.json"
        _write(path, canonical(request))
        options[f"vm_{guest.vm_id}"] = {
            "request_src": str(path),
            "program_src": str(root / "program.py"),
            "source_root": str(root),
            "files": [{"id": file_id, "mode": mode} for file_id, _raw, mode in profile.payload],
            "evidence_dest": str(context.evidence_root / f"cri-{guest.vm_id}.json"),
        }
    # Core retains exactly three module transport fields. Per-guest inputs are group vars.
    for group in inventory["all"]["children"].values():
        hosts = group.pop("hosts")
        group["children"] = {
            "cri_"
            + alias: {
                "hosts": {alias: fields},
                "vars": {"rm_containerd_setup_profile": options[alias]},
            }
            for alias, fields in hosts.items()
        }


def _verify_live(observed, request, receipt):
    _check_footprint(observed, request)
    layout, spec = request["layout"], request["spec"]
    service = observed["service"]
    _admit_control(observed, layout["config"], 0o644, observed["config"])
    if len(service["dropins"]) != 1:
        raise ValueError("profile requires its one exact owned service drop-in")
    _admit_control(observed, layout["dropin"], 0o644, service["dropins"][0])
    files = {row["id"]: row for row in spec["files"]}
    binary = files[spec["cohort"]["containerd"]["file_id"]]
    if (
        service["executable"]["path"] != layout["prefix"] + "/bin/containerd"
        or service["executable"]["sha256"] != binary["sha256"]
        or service["exec_start"]
        != [layout["prefix"] + "/bin/containerd", "--config", layout["config"]]
        or service["path"] != layout["prefix"] + "/bin"
        or observed["config"]["sha256"] != request["config_hash"]
        or [row["path"] for row in service["dropins"]] != [layout["dropin"]]
        or service["dropins"][0]["sha256"] != _hash(_dropin(request))
    ):
        raise ValueError("active profile executable/PATH/config/drop-in identity differs")
    expected = {row["id"]: row for row in spec["files"] + spec["links"]}
    for row in observed["profile_files"]:
        original, actual = expected.pop(row["id"]), row["state"]
        if actual["path"] != layout["prefix"] + "/" + original["destination"]:
            raise ValueError("profile file observation escapes its exact declared destination")
        if actual["uid"] != 0 or actual["gid"] != 0:
            raise ValueError("profile file ownership differs")
        if "target" in original:
            resolved = os.path.normpath(
                os.path.join(os.path.dirname(actual["path"]), actual["target"])
            )
            if (
                actual["type"] != "symlink"
                or resolved != layout["prefix"] + "/" + original["target"]
            ):
                raise ValueError("staged link target differs")
        elif (
            actual["type"] != "regular"
            or actual["bytes"] != original["bytes"]
            or actual["sha256"] != original["sha256"]
            or actual["mode"] != original["mode"]
        ):
            raise ValueError("staged profile bytes or mode differ")
    if expected:
        raise ValueError("profile file observation is incomplete")
    mapped = {layout["prefix"] + "/" + row["destination"]: row["sha256"] for row in spec["files"]}
    mapped.update({row["path"]: row["sha256"] for row in spec["guest"]["base_files"]})
    if not any(
        row["path"] == layout["prefix"] + "/bin/containerd" for row in observed["mapped_files"]
    ) or any(mapped.get(row["path"]) != row["sha256"] for row in observed["mapped_files"]):
        raise ValueError("running containerd has an unqualified mapped dependency")
    config = observed["cri"]["config"]
    runtimes = config["containerd"]["runtimes"]
    if (
        set(runtimes) != {"runc"} | {row["name"] for row in spec["handlers"]}
        or config["containerd"]["defaultRuntimeName"] != "runc"
        or config["sandboxImage"] != request["pause"]
        or config["registry"].get("configPath")
        or config["registry"]["mirrors"]
        != {request["authority"]: {"endpoint": ["http://" + request["authority"]]}}
        or not any(
            row["type"] == "RuntimeReady" and row["status"] is True
            for row in observed["cri"]["status"]["conditions"]
        )
    ):
        raise ValueError("effective running CRI profile configuration differs")
    for handler in [
        {
            "name": "runc",
            "runtime_type": "io.containerd.runc.v2",
            "binary_file_id": spec["cohort"]["runc"]["file_id"],
            "pod_annotations": [],
            "container_annotations": [],
        },
        *spec["handlers"],
    ]:
        actual = runtimes[handler["name"]]
        if (
            actual["runtimeType"] != handler["runtime_type"]
            or actual["options"]["BinaryName"]
            != layout["prefix"] + "/" + files[handler["binary_file_id"]]["destination"]
            or actual["options"].get("SystemdCgroup") is not True
            or actual.get("podAnnotations", []) != handler["pod_annotations"]
            or actual.get("containerAnnotations", []) != handler["container_annotations"]
        ):
            raise ValueError("effective CRI handler table differs")
    if receipt is not None:
        validate_receipt(receipt)
        for key in (
            "provider_id",
            "provider_action_uuid",
            "deployment_sha256",
            "subject_sha256",
            "manifest_sha256",
            "qualification_evidence_sha256",
            "qualification_review_sha256",
        ):
            if receipt[key] != request[key]:
                raise ValueError("profile receipt binding differs")
        if receipt["status"] != "committed" or receipt["guest"]["boot_id"] != observed["boot_id"]:
            raise ValueError("profile receipt is incomplete or guest rebooted")


def _dropin(request):
    layout = request["layout"]
    return (
        "[Service]\nExecStart=\nExecStart="
        + layout["prefix"]
        + "/bin/containerd --config "
        + layout["config"]
        + "\nEnvironment=PATH="
        + layout["prefix"]
        + "/bin\n"
    ).encode()


def verify_activation(context, query):
    """Check the fetched committed receipt and current service before image pulls/kubeadm."""
    for _resource, guest in context.targets:
        request = _json(
            (context.scratch / "cri-profile" / f"request-{guest.vm_id}.json").read_bytes(), 262144
        )
        receipt = _json((context.evidence_root / f"cri-{guest.vm_id}.json").read_bytes(), 262144)
        request["mode"] = "profile"
        observed = _probe(query, guest, request)
        _verify_live(observed, request, receipt)
        _check_markers(observed, request, receipt)


def _predecessor_receipt(context, prior_evidence, guest):
    """Read the original per-guest commit from the existing authenticated predecessor."""
    from modules.runtime_dispatch import (  # pylint: disable=import-outside-toplevel
        RetainedSoftwareEvidence,
    )
    if not isinstance(prior_evidence, RetainedSoftwareEvidence):
        raise ValueError("profile verification requires typed predecessor evidence")
    modules = prior_evidence.prior.experiment.software
    matches = [index for index, module in enumerate(modules)
               if module.id == context.selection.id and module.descriptor.name == "kubernetes"]
    bindings = [bound for bound in prior_evidence.state.guests if bound.vm_id == guest.vm_id]
    if len(matches) != 1 or bindings != [guest]:
        raise ValueError("profile predecessor provider or guest binding differs")
    path = (prior_evidence.directory / "software" / f"module-{matches[0]}"
            / f"cri-{guest.vm_id}.json")
    raw = _read(path, 262144)
    receipt = _json(raw, 262144)
    validate_receipt(receipt)
    if receipt["kind"] != "ContinuumCRIActivation" or receipt["status"] != "committed":
        raise ValueError("profile predecessor lacks its original committed activation receipt")
    return receipt, _hash(raw)


def verify_existing(context, query, assets, prior_evidence):
    """Use the predecessor provider receipt and live observations without prepare or repair."""
    profile = admit(context.selection.config["cri_profile"])
    for _resource, guest in context.targets:
        # The source is only a binding locator; no target artifact is staged or executed.
        bindings = [
            {
                "vm_id": assigned.vm_id,
                "name": assigned.name,
                "uuid": assigned.uuid,
                "ip": assigned.ip,
                "owner_id": assigned.owner_id,
                "overlay_path": str(assigned.overlay_path),
                "cloud_init_path": str(assigned.cloud_init_path),
            }
            for _resource, assigned in context.targets
        ]
        receipt, receipt_sha256 = _predecessor_receipt(context, prior_evidence, guest)
        request = {
            "spec": profile.spec,
            "layout": paths(profile.subject_sha256),
            "mode": "profile",
            "guest": next(row for row in bindings if row["vm_id"] == guest.vm_id),
        }
        request.update(
            {
                key: receipt[key]
                for key in (
                    "provider_id",
                    "provider_action_uuid",
                    "deployment_sha256",
                    "subject_sha256",
                    "manifest_sha256",
                    "qualification_evidence_sha256",
                    "qualification_review_sha256",
                )
            }
        )
        if (
            request["provider_id"] != context.selection.id
            or request["subject_sha256"] != profile.subject_sha256
            or request["manifest_sha256"] != profile.manifest_sha256
            or request["qualification_evidence_sha256"] != _hash(profile.evidence)
            or request["qualification_review_sha256"] != _hash(profile.review)
            or receipt["deployment_sha256"] != _hash(canonical(bindings))
            or any(receipt["guest"][key] != value for key, value in request["guest"].items())
        ):
            raise ValueError("retained profile predecessor identity differs")
        request["authority"] = assets.authority
        request["pause"] = assets.image("pause").immutable_ref
        request["config_hash"] = receipt["candidate"]["config"]["sha256"]
        observed = _probe(query, guest, request)
        _verify_live(observed, request, receipt)
        _check_markers(observed, request, receipt, receipt_sha256)
        _write(
            context.evidence_root / f"cri-retained-{guest.vm_id}.json",
            canonical(
                {
                    **receipt,
                    "kind": "ContinuumCRIRetainedVerification",
                    "status": "verified",
                    "observed": _observation_record(observed, request),
                    "operations": [{"name": "retained_verify", "attempted": True,
                                    "outcome": "ok", "error_sha256": None}],
                    "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            ),
        )


def _owner_marker(request):
    return {
        "kind": "ContinuumCRIProfileOwner",
        "schema_version": 1,
        **{
            key: request[key]
            for key in (
                "provider_id",
                "provider_action_uuid",
                "deployment_sha256",
                "subject_sha256",
                "manifest_sha256",
                "qualification_evidence_sha256",
                "qualification_review_sha256",
            )
        },
        "guest_uuid": request["guest"]["uuid"],
        "boot_id": request["prior"]["boot_id"],
    }


def _admit_control(observed, path, mode, expected_state=None):
    """Admit only the five fixed control records and their exact directory ancestry."""
    records = observed.get("control_records", {})
    if not isinstance(records, Mapping):
        raise ValueError("profile control observations must be a mapping")
    record = records.get(path)
    _fields(record, "state nlink ancestors")
    state = record["state"]
    _file_record(state)
    if (state["path"] != path or state["type"] != "regular" or state["uid"] != 0
        or state["gid"] != 0 or state["mode"] != mode or type(record["nlink"]) is not int
        or record["nlink"] != 1 or state["bytes"] > 262144
        or expected_state is not None and state != expected_state):
        raise ValueError("profile control file identity or permissions differ")
    ancestors = record["ancestors"]
    _items(ancestors, 1, 16)
    for parent in ancestors:
        _file_record(parent)
    if [row.get("path") for row in ancestors] != [str(parent) for parent in Path(path).parents]:
        raise ValueError("profile control ancestry is incomplete or different")
    for parent in ancestors:
        if (parent["type"] != "directory" or parent["uid"] != 0 or parent["gid"] != 0
            or parent["mode"] & 0o022):
            raise ValueError("profile control ancestry is not an owned safe directory")
    return state


def _check_markers(observed, request, receipt, receipt_sha256=None):
    """An active filename or matching artifact hash cannot adopt another transaction."""
    owner = _owner_marker({**request, "prior": {"boot_id": receipt["guest"]["boot_id"]}})
    active = {
        **owner,
        "kind": "ContinuumCRIProfileActive",
        "activation_receipt_sha256": receipt_sha256 or _hash(canonical(receipt)),
    }
    for name, expected in (("owner", owner), ("receipt", receipt), ("active", active)):
        state = _admit_control(observed, request["layout"][name], 0o600)
        raw = canonical(expected)
        expected_sha256 = receipt_sha256 if name == "receipt" and receipt_sha256 else _hash(raw)
        if state["sha256"] != expected_sha256 or state["bytes"] != len(raw):
            raise ValueError("profile marker bytes differ from the admitted commit")
    if (
        observed["markers"]["owner"] != owner
        or observed["markers"]["active"] != active
        or observed["markers"]["receipt"] != receipt
    ):
        raise ValueError(
            "profile owner/commit marker differs from the complete predecessor receipt"
        )


def _observation_record(observed, request):
    return {
        "service": observed["service"],
        "socket": observed["socket"],
        "runtime_ready": True,
        "effective_config_sha256": observed["config"]["sha256"],
        "handler_table_sha256": _hash(canonical(request["spec"]["handlers"])),
        "mapped_files": observed["mapped_files"],
        "guest_footprint_sha256": _hash(canonical(observed["footprint"])),
    }


def _error(exc):
    def bounded(value, limit):
        return str(value).encode()[:limit].decode("utf-8", errors="ignore")
    return {
        "type": type(exc).__name__[:128],
        "message": bounded(exc, 4096),
        "cause": bounded(exc.__cause__, 4096) if exc.__cause__ else None,
        "notes": [bounded(note, 512) for note in getattr(exc, "__notes__", ())[:16]],
    }


def _state(path):
    path = Path(path)
    row = {
        "path": str(path),
        "type": "absent",
        "uid": None,
        "gid": None,
        "mode": None,
        "bytes": None,
        "sha256": None,
        "target": None,
    }
    if not path.exists() and not path.is_symlink():
        return row
    info = path.lstat()
    row.update(uid=info.st_uid, gid=info.st_gid, mode=stat.S_IMODE(info.st_mode))
    if path.is_symlink():
        row.update(type="symlink", target=os.readlink(path))
    elif path.is_file():
        raw = _read(path, 134217728)
        row.update(type="regular", bytes=len(raw), sha256=_hash(raw))
    elif path.is_dir():
        row["type"] = "directory"
    elif stat.S_ISSOCK(info.st_mode):
        row["type"] = "socket"
    else:
        raise ValueError("unsupported profile state file")
    return row


def _sync(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic(path, raw, mode=0o600):
    """Replace only a previously admitted task-owned receipt, with explicit durability."""
    path = Path(path)
    temporary = path.with_name("." + path.name + "." + uuid4().hex)
    _write(temporary, raw, mode)
    os.replace(temporary, path)
    _sync(path.parent)


def _new_directory(path, mode=0o700, exclusive=False):
    path = Path(path)
    missing = []
    for ancestor in (path, *path.parents):
        if ancestor.exists():
            info = ancestor.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("untrusted guest profile directory ancestor")
            if ancestor == path and exclusive:
                raise ValueError("pre-existing guest profile path cannot be adopted")
        else:
            missing.append(ancestor)
    for ancestor in reversed(missing):
        ancestor.mkdir(mode=mode)
        descriptor = os.open(ancestor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(descriptor, mode)
        finally:
            os.close(descriptor)
        _sync(ancestor.parent)


def _rename_new(source, destination):
    """Linux no-replace rename; no check-then-overwrite directory or drop-in fallback."""
    import ctypes  # pylint: disable=import-outside-toplevel

    library = ctypes.CDLL(None, use_errno=True)
    rename = library.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), str(destination))
    _sync(Path(destination).parent)


def _publish_marker(path, raw):
    """Publish a complete marker exclusively, never a partly written final filename."""
    path = Path(path)
    temporary = path.with_name("." + path.name + "." + uuid4().hex)
    _write(temporary, raw)
    _rename_new(temporary, path)


def _run(arguments, timeout=10, path="/usr/sbin:/usr/bin:/sbin:/bin"):
    result = subprocess.run(
        arguments,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env={"PATH": path, "LC_ALL": "C"},
    )
    if len(result.stdout) > 1048576 or len(result.stderr) > 4096:
        raise ValueError("profile command output exceeds bound")
    return result.stdout


def _guest_collect(request):
    program = "import json,sys\n" + inspect.getsource(_collect_observations)
    program += "\nprint(json.dumps(_collect_observations(json.loads(sys.argv[1]))))\n"
    return _json(
        _run([sys.executable, "-I", "-B", "-c", program, canonical(request).decode()], timeout=60),
        1048576,
    )


def _guest_inputs(directory):
    request = _json(_read(directory / "request.json", 262144), 262144)
    _fields(
        request,
        "schema_version provider_id provider_action_uuid deployment_sha256 guest spec "
        "subject_sha256 manifest_sha256 qualification_evidence_sha256 qualification_review_sha256 "
        "layout mode prior authority pause stock_hash config_hash",
    )
    raw = _read(directory / "profile.json", 262144)
    manifest = _json(raw, 262144)
    _fields(manifest, "kind schema_version spec qualification")
    validate_spec(manifest["spec"])
    evidence, review = (
        _read(directory / name, limit)
        for name, limit in (("evidence.json", 1048576), ("review.json", 262144))
    )
    _qualification(
        manifest, _json(evidence, 1048576), _json(review, 262144), _hash(evidence), _hash(review)
    )
    profile = Profile(raw, evidence, review, ())
    if (
        type(request["schema_version"]) is not int
        or request["schema_version"] != 1
        or request["spec"] != profile.spec
        or request["subject_sha256"] != profile.subject_sha256
        or request["manifest_sha256"] != profile.manifest_sha256
        or request["qualification_evidence_sha256"] != _hash(evidence)
        or request["qualification_review_sha256"] != _hash(review)
        or request["layout"] != paths(profile.subject_sha256)
        or request["mode"] != "stock"
    ):
        raise ValueError("guest activation inputs differ from approved profile")
    _text(request["provider_id"], 63, _ID)
    for key in ("provider_action_uuid",):
        if str(UUID(request[key])) != request[key]:
            raise ValueError("noncanonical provider action UUID")
    _text(request["deployment_sha256"], 64, _SHA)
    stock = _read(directory / "stock.toml", 262144)
    config = _read(directory / "config.toml", 262144)
    if (
        config != render_config(stock, profile, request["authority"], request["pause"])
        or _hash(config) != request["config_hash"]
        or _hash(stock.replace(b"REGISTRY-IP", request["authority"].encode()))
        != request["stock_hash"]
    ):
        raise ValueError("guest prepared config differs")
    return request, profile


def _guest_stage(request, profile, directory):
    layout = request["layout"]
    if any(
        Path(path).exists() or Path(path).is_symlink()
        for path in (
            "/var/lib/continuum/cri",
            layout["prefix"],
            layout["dropin"],
            "/run/continuum/cri",
        )
    ):
        raise ValueError("profile intent or activation paths already exist")
    _new_directory("/var/lib/continuum/cri", exclusive=True)
    _publish_marker(layout["owner"], canonical(_owner_marker(request)))
    _sync(Path(layout["owner"]).parent)
    _new_directory(Path(layout["receipt"]).parent, exclusive=True)
    stage = Path("/opt/continuum/cri/.stage-" + request["provider_action_uuid"])
    _new_directory(stage, exclusive=True)
    for row in profile.spec["files"]:
        raw = _read(directory / "payload" / row["id"], 134217728)
        if _hash(raw) != row["sha256"] or len(raw) != row["bytes"]:
            raise ValueError("uploaded profile file differs")
        destination = stage / row["destination"]
        _new_directory(destination.parent, mode=0o755)
        _write(destination, raw, row["mode"])
    for row in profile.spec["links"]:
        destination = stage / row["destination"]
        _new_directory(destination.parent, mode=0o755)
        os.symlink(os.path.relpath(stage / row["target"], destination.parent), destination)
    _write(stage / "config.toml", _read(directory / "config.toml", 262144), 0o644)
    _write(stage / "profile.json", profile.manifest)
    for parent, _children, _files in os.walk(stage, topdown=False):
        _sync(parent)
    output = _run(
        [str(stage / "bin/containerd"), "--config", str(stage / "config.toml"), "config", "dump"],
        path=str(stage / "bin"),
    )
    if tomllib.loads(output.decode()) != tomllib.loads((stage / "config.toml").read_text()):
        raise ValueError("candidate binary interprets a different full config")
    version = _run([str(stage / "bin/containerd"), "--version"], path=str(stage / "bin"))
    if profile.spec["cohort"]["containerd"]["version"] not in version.decode().split():
        raise ValueError("candidate binary version differs")
    _recheck_prior(_guest_collect(request), request)
    _rename_new(stage, layout["prefix"])
    for key in ("persistent_root", "runtime_state", "plugin_opt"):
        _new_directory(layout[key], exclusive=True)


def _guest_dropin(request):
    _recheck_prior(_guest_collect(request), request)
    path = Path(request["layout"]["dropin"])
    _new_directory(path.parent, mode=0o755)
    temporary = path.with_name(".continuum-cri-" + request["provider_action_uuid"])
    _write(temporary, _dropin(request), 0o644)
    _rename_new(temporary, path)


def _guest_restart(_request):
    _run(["/usr/bin/systemctl", "daemon-reload"])
    _run(["/usr/bin/systemctl", "restart", "containerd.service"], timeout=30)


def _guest_verify(request):
    request = {**request, "mode": "profile"}
    observed = _guest_collect(request)
    _verify_live(observed, request, None)
    if (observed["markers"]["owner"] != _owner_marker(request)
        or observed["markers"]["active"] is not None):
        raise ValueError("profile intent changed before commit")
    return observed


def _new_receipt(request):
    prior = request["prior"]
    return {
        "kind": "ContinuumCRIFailure",
        "schema_version": 1,
        **{
            key: request[key]
            for key in (
                "provider_id",
                "provider_action_uuid",
                "deployment_sha256",
                "subject_sha256",
                "manifest_sha256",
                "qualification_evidence_sha256",
                "qualification_review_sha256",
            )
        },
        "guest": {
            **request["guest"],
            "boot_id": prior["boot_id"],
            "base_subject_sha256": _hash(canonical(request["spec"]["guest"])),
        },
        "prior": {
            "config": prior["config"],
            "service": prior["service"],
            "socket": prior["socket"],
            "empty_runtime": prior["empty_runtime"],
        },
        "candidate": None,
        "observed": None,
        "operations": [],
        "status": "failed_before_activation",
        "primary": None,
        "secondary": [],
        "restoration": {
            "decision": "not_attempted_preserve_uncertain",
            "attempted": False,
            "operations": [],
            "reason": "Automatic recovery is outside this packet",
        },
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _candidate(request):
    layout = request["layout"]
    return {
        "files": [
            _state(layout["prefix"] + "/" + row["destination"])
            for row in request["spec"]["files"] + request["spec"]["links"]
        ],
        "config": _state(layout["config"]),
        "dropin": _state(layout["dropin"]),
        "profile_root": layout["prefix"],
        "persistent_root": layout["persistent_root"],
        "runtime_state": layout["runtime_state"],
        "handlers_sha256": _hash(canonical(request["spec"]["handlers"])),
    }


def _persist_receipt(request, directory, receipt, owned):
    validate_receipt(receipt)
    raw = canonical(receipt)
    if len(raw) > 262144:
        raise ValueError("profile receipt exceeds bound")
    _atomic(directory / "receipt.json", raw)
    if owned:
        if _json(_read(request["layout"]["owner"], 262144), 262144) != _owner_marker(request):
            raise ValueError("refusing to overwrite a foreign provider receipt")
        _atomic(request["layout"]["receipt"], raw)


def _file_record(row):
    _fields(row, "path type uid gid mode bytes sha256 target")
    _absolute(row["path"])
    if row["type"] not in {"regular", "symlink", "directory", "socket", "absent"}:
        raise ValueError("unknown profile file state")
    absent = row["type"] == "absent"
    for key, upper in (("uid", 2**32 - 1), ("gid", 2**32 - 1), ("mode", 511)):
        if absent and row[key] is None:
            continue
        _number(row[key], 0, upper)
    if row["type"] == "regular":
        _number(row["bytes"], 0, 134217728)
        _text(row["sha256"], 64, _SHA)
    elif row["bytes"] is not None or row["sha256"] is not None:
        raise ValueError("nonregular profile state carries regular-file evidence")
    if row["type"] == "symlink":
        _text(row["target"], 4096)
    elif row["target"] is not None:
        raise ValueError("nonlink profile state carries a link target")


def _service_record(row):
    _fields(
        row,
        "unit fragment dropins active_state sub_state pid start_ticks executable exec_start path",
    )
    if row["unit"] != "containerd.service":
        raise ValueError("wrong profile service")
    _file_record(row["fragment"])
    _items(row["dropins"], 0, 1)
    for file in row["dropins"]:
        _file_record(file)
    for key in ("active_state", "sub_state"):
        _text(row[key], 32)
    for key in ("pid", "start_ticks"):
        _number(row[key], 0, 2**63 - 1)
    if row["executable"] is not None:
        _file_record(row["executable"])
    _items(row["exec_start"], 0, 8)
    for argument in row["exec_start"]:
        _text(argument, 4096)
    if not isinstance(row["path"], str) or len(row["path"].encode()) > 4096:
        raise ValueError("profile service PATH exceeds bound")


def validate_receipt(receipt):
    """Admit the exact finite activation/failure/retained protocol on every read and write."""
    _fields(
        receipt,
        "kind schema_version provider_id provider_action_uuid deployment_sha256 guest "
        "subject_sha256 manifest_sha256 qualification_evidence_sha256 qualification_review_sha256 "
        "prior candidate observed operations status primary secondary restoration recorded_at",
    )
    statuses = {
        "ContinuumCRIActivation": {"committed"},
        "ContinuumCRIFailure": {"failed_before_activation", "failed_uncertain"},
        "ContinuumCRIRestorationDecision": {"not_attempted"},
        "ContinuumCRIRetainedVerification": {"verified", "rejected", "uncertain"},
    }
    if (
        type(receipt["schema_version"]) is not int
        or receipt["schema_version"] != 1
        or receipt["status"] not in statuses.get(receipt["kind"], set())
    ):
        raise ValueError("unknown profile receipt kind/schema/status")
    complete = receipt["status"] in {"committed", "verified"}
    _text(receipt["provider_id"], 63, _ID)
    if str(UUID(receipt["provider_action_uuid"])) != receipt["provider_action_uuid"]:
        raise ValueError("noncanonical profile action identity")
    for key in (
        "deployment_sha256",
        "subject_sha256",
        "manifest_sha256",
        "qualification_evidence_sha256",
        "qualification_review_sha256",
    ):
        _text(receipt[key], 64, _SHA)
    guest = receipt["guest"]
    _fields(
        guest,
        "vm_id name uuid ip owner_id overlay_path cloud_init_path boot_id base_subject_sha256",
    )
    _number(guest["vm_id"], 1, 2**31 - 1)
    for key in ("name", "owner_id"):
        _text(guest[key], 128)
    from ipaddress import IPv4Address  # pylint: disable=import-outside-toplevel

    if str(IPv4Address(guest["ip"])) != guest["ip"]:
        raise ValueError("noncanonical guest receipt address")
    for key in ("uuid", "boot_id"):
        if guest[key] is None and not complete and key == "boot_id":
            continue
        if str(UUID(guest[key])) != guest[key]:
            raise ValueError("noncanonical guest receipt UUID")
    for key in ("overlay_path", "cloud_init_path"):
        _absolute(guest[key])
    if guest["base_subject_sha256"] is not None or complete:
        _text(guest["base_subject_sha256"], 64, _SHA)
    prior = receipt["prior"]
    if prior is not None:
        _fields(prior, "config service socket empty_runtime")
        _file_record(prior["config"])
        _file_record(prior["socket"])
        _service_record(prior["service"])
        if type(prior["empty_runtime"]) is not bool:
            raise ValueError("invalid prior empty-runtime observation")
    candidate = receipt["candidate"]
    if candidate is not None:
        _fields(
            candidate,
            "files config dropin profile_root persistent_root runtime_state handlers_sha256",
        )
        _items(candidate["files"], 0, 96)
        for row in [*candidate["files"], candidate["config"], candidate["dropin"]]:
            _file_record(row)
        for key in ("profile_root", "persistent_root", "runtime_state"):
            _absolute(candidate[key])
        _text(candidate["handlers_sha256"], 64, _SHA)
    observed = receipt["observed"]
    if observed is not None:
        _fields(
            observed,
            "service socket runtime_ready effective_config_sha256 handler_table_sha256 "
            "mapped_files guest_footprint_sha256",
        )
        _service_record(observed["service"])
        _file_record(observed["socket"])
        if type(observed["runtime_ready"]) is not bool:
            raise ValueError("invalid runtime-ready observation")
        for key in ("effective_config_sha256", "handler_table_sha256", "guest_footprint_sha256"):
            _text(observed[key], 64, _SHA)
        _items(observed["mapped_files"], 0, 80)
        for row in observed["mapped_files"]:
            _fields(row, "path sha256")
            _absolute(row["path"])
            _text(row["sha256"], 64, _SHA)
    if complete and (
        prior is None
        or candidate is None
        or observed is None
        or receipt["primary"] is not None
        or receipt["secondary"]
    ):
        raise ValueError("successful profile receipt is incomplete")
    _items(receipt["operations"], 0, 16)
    for operation in receipt["operations"]:
        _fields(operation, "name attempted outcome error_sha256")
        if (
            operation["name"]
            not in {
                "admit",
                "snapshot",
                "prior_check",
                "intent",
                "stage",
                "validate",
                "publish_artifacts",
                "publish_dropin",
                "daemon_reload",
                "restart",
                "verify",
                "commit",
                "retained_verify",
                "receipt_write",
            }
            or type(operation["attempted"]) is not bool
            or operation["outcome"] not in {"ok", "failed", "unknown", "not_attempted"}
        ):
            raise ValueError("invalid profile operation record")
        if operation["error_sha256"] is not None:
            _text(operation["error_sha256"], 64, _SHA)
    _items(receipt["secondary"], 0, 16)
    for error in ([receipt["primary"]] if receipt["primary"] is not None else []) + receipt[
        "secondary"
    ]:
        _fields(error, "type message cause notes")
        _text(error["type"])
        for key in ("message", "cause"):
            if error[key] is not None and (
                not isinstance(error[key], str) or len(error[key].encode()) > 4096
            ):
                raise ValueError("profile error exceeds bound")
        _items(error["notes"], 0, 16)
        if any(not isinstance(note, str) or len(note.encode()) > 512 for note in error["notes"]):
            raise ValueError("profile notes exceed bound")
    restoration = receipt["restoration"]
    _fields(restoration, "decision attempted operations reason")
    if (
        restoration["decision"] != "not_attempted_preserve_uncertain"
        or restoration["attempted"] is not False
        or restoration["operations"] != []
        or not isinstance(restoration["reason"], str)
        or len(restoration["reason"].encode()) > 1024
    ):
        raise ValueError("automatic profile restoration is forbidden")
    _text(receipt["recorded_at"], 32, re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z"))
    if len(canonical(receipt)) > 262144:
        raise ValueError("profile receipt exceeds byte bound")


def _operation(receipt, name):
    row = {"name": name, "attempted": True, "outcome": "unknown", "error_sha256": None}
    receipt["operations"].append(row)
    return row


def _activate(request, profile, directory):
    """One explicit provider transaction, with no restoration/retry/adoption path."""
    receipt = _new_receipt(request)
    owned, uncertain = False, False
    try:
        operation = _operation(receipt, "prior_check")
        _check_prior(_guest_collect(request), request)
        operation["outcome"] = "ok"
        operation = _operation(receipt, "publish_artifacts")
        _guest_stage(request, profile, directory)
        operation["outcome"] = "ok"
        owned = True
        receipt["candidate"] = _candidate(request)
        _persist_receipt(request, directory, receipt, owned)
        uncertain = True  # Set before the call: even a lost acknowledgement may have published it.
        receipt["status"] = "failed_uncertain"
        operation = _operation(receipt, "publish_dropin")
        _guest_dropin(request)
        operation["outcome"] = "ok"
        _persist_receipt(request, directory, receipt, owned)
        operation = _operation(receipt, "restart")
        _guest_restart(request)
        operation["outcome"] = "ok"
        operation = _operation(receipt, "verify")
        observed = _guest_verify(request)
        operation["outcome"] = "ok"
        receipt.update(
            kind="ContinuumCRIActivation",
            status="committed",
            candidate=_candidate(request),
            observed=_observation_record(observed, request),
        )
        _persist_receipt(request, directory, receipt, owned)
        active = {
            **_owner_marker(request),
            "kind": "ContinuumCRIProfileActive",
            "activation_receipt_sha256": _hash(canonical(receipt)),
        }
        _publish_marker(request["layout"]["active"], canonical(active))
        _sync(Path(request["layout"]["active"]).parent)
    except BaseException as exc:
        if receipt["operations"] and receipt["operations"][-1]["outcome"] == "unknown":
            receipt["operations"][-1].update(
                outcome="unknown" if uncertain else "failed", error_sha256=_hash(str(exc).encode())
            )
        receipt.update(
            kind="ContinuumCRIFailure",
            status="failed_uncertain" if uncertain else "failed_before_activation",
            primary=_error(exc),
        )
        try:
            marker = Path(request["layout"]["owner"])
            owned = marker.exists() and _json(_read(marker, 262144), 262144) == _owner_marker(
                request
            )
            _persist_receipt(request, directory, receipt, owned)
        except BaseException as secondary:
            receipt["secondary"].append(_error(secondary))
            try:
                _atomic(directory / "receipt.json", canonical(receipt))
            except BaseException as final:
                exc.add_note(  # pylint: disable=no-member  # Python3.12 exception notes.
                    "CRI failure receipt durability uncertain: " + repr(final)
                )
        raise
    return receipt


def _main():
    def interrupted(_signal, _frame):
        raise TimeoutError("CRI activation interrupted; remote effects may be uncertain")
    signal.signal(signal.SIGTERM, interrupted)
    if len(sys.argv) != 2 or os.geteuid() != 0:
        raise ValueError("CRI activation requires its private request directory and guest root")
    directory = _absolute(sys.argv[1])
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("CRI upload directory must be exclusive root-owned0700")
    request, profile = _guest_inputs(directory)
    _activate(request, profile, directory)


if __name__ == "__main__":
    _main()
