"""Authenticate bounded workload OCI exports without executing their contents."""
# Exact bounds deliberately reject bool values.
# pylint: disable=unidiomatic-typecheck

from contextlib import nullcontext
import gzip
import hashlib
import json
import re
import tarfile

from .oci_image_identity import verify_leaf_config, verify_leaf_manifest

MAX_ARCHIVE = 512 * 1024**2
_MAX_UNCOMPRESSED = 3 * 1024**3
_INDEX = "application/vnd.oci.image.index.v1+json"
_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate OCI JSON key")
        result[key] = value
    return result


def _verify_blob(archive, member, layout):
    hashed = hashlib.sha256()
    target = (layout / member.name).open("xb") if layout is not None else nullcontext()
    with target as output, archive.extractfile(member) as stream:
        while chunk := stream.read(1024**2):
            hashed.update(chunk)
            if output is not None:
                output.write(chunk)
    if hashed.hexdigest() != member.name.rsplit("/", 1)[1]:
        raise ValueError("OCI compressed/blob SHA-256 differs")


def _verified_members(archive, layout):
    if layout is not None:
        layout.mkdir(mode=0o700)
        (layout / "blobs" / "sha256").mkdir(mode=0o700, parents=True)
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
            or declared_bytes > MAX_ARCHIVE):
            raise ValueError("Invalid OCI member")
        if member.name not in {"index.json", "oci-layout"} and not re.fullmatch(
            r"blobs/sha256/[0-9a-f]{64}", member.name,
        ):
            raise ValueError("Unexpected OCI member path")
        members[member.name] = member
        if member.name.startswith("blobs/"):
            _verify_blob(archive, member, layout)
    return members


def verify_oci_archive(path, *, max_expanded_bytes=_MAX_UNCOMPRESSED, layout=None):
    """Verify an export and optionally stream its exact bytes to a new private layout.

    The caller owns scratch cleanup and must only use the layout after successful return.
    """
    if (type(max_expanded_bytes) is not int
        or not 1 <= max_expanded_bytes <= _MAX_UNCOMPRESSED):
        raise ValueError("Expanded OCI limit must be a positive integer at most 3 GiB")
    if path.stat().st_size > MAX_ARCHIVE:
        raise ValueError("OCI archive exceeds its fixed budget")
    with tarfile.open(path, "r:") as archive:
        members = _verified_members(archive, layout)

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
        layout_raw = read("oci-layout")
        if obj(layout_raw) != {"imageLayoutVersion": "1.0.0"}:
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
                        identity = verify_leaf_config(manifest, config_raw, "linux/amd64")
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
                        if total > max_expanded_bytes:
                            raise ValueError("Uncompressed layer budget exceeded")
                        hashed.update(chunk)
            actual = "sha256:" + hashed.hexdigest()
            if actual != diff_id:
                raise ValueError("Uncompressed ordered layer diff_id differs")
            layers.append({"digest": layer.digest, "size": layer.size, "verified_diff_id": actual})
    if layout is not None:
        for name, data in (("oci-layout", layout_raw), ("index.json", index_raw)):
            with (layout / name).open("xb") as output:
                output.write(data)
    return {"index_digest": "sha256:" + _sha(index_raw),
            "manifest_digest": identity.manifest_digest, "config_digest": identity.config_digest,
            "layers": layers, "attestations": attestations}
