"""Read indexed runner files and inspect retained results without project dependencies."""

from collections import deque
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import sys


SCHEMA_VERSION = 2
STREAMS = ("stdout", "stderr")


def output_directory(path):
    """Check existing parents without creating anything in a fresh workspace."""
    directory = Path(path).absolute()
    for part in (*reversed(directory.parents), directory):
        try:
            mode = part.lstat().st_mode
        except FileNotFoundError:
            if ".." in directory.relative_to(part).parts:
                raise ValueError(f"Ambiguous result directory: {directory}") from None
            break
        if not stat.S_ISDIR(mode):
            raise ValueError(f"Redirected or invalid result directory: {part}")
    return Path(os.path.abspath(directory))


def decode_json(raw, path):
    """Decode a stored byte snapshot with unique keys at every level."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError(f"{path} contains duplicate fields")
        return obj

    return json.loads(raw, object_pairs_hook=unique)


def load_json(path):
    """Reject duplicate fields, including in nested records."""
    return decode_json(path.read_bytes(), path)


def digest(raw):
    """Identify exact stored bytes, including any carriage returns or missing final LF."""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def folder(index, config_path):
    """Match the exact child position even for repeated names."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(config_path).stem).strip("._")
    return f"{index:02d}_{stem or 'test'}"


def indexed(summary):
    """Recognize the original unversioned shape or the single-copy format."""
    if "schema_version" not in summary:
        return False
    version = summary["schema_version"]
    if not isinstance(version, int) or version != SCHEMA_VERSION:
        raise ValueError("Unsupported runner summary schema")
    return True


def _metadata(raw, path, row):
    expected = {key: value for key, value in row.items() if key != "metadata_artifact"}
    actual = decode_json(raw, path)
    if json.dumps(actual, sort_keys=True, allow_nan=False) != json.dumps(
        expected, sort_keys=True, allow_nan=False
    ):
        raise ValueError(f"{path} metadata differs from summary")


def artifact(summary, path, index, kind, *, inspect=False):
    """Verify one selected file before returning its exact bytes to replay or tail."""
    row = summary["results"][index - 1]
    if not isinstance(row, dict):
        raise ValueError("Selected result entry must be a mapping")
    modern = indexed(summary)
    for name in STREAMS:
        pin = row.get(name + "_sha256")
        if modern and (name in row or not isinstance(pin, str)
                       or not re.fullmatch("sha256:[a-f0-9]{64}", pin)):
            raise ValueError("Invalid single-copy stream record")
        if not modern and name + "_sha256" in row:
            raise ValueError("Unversioned summary contains stream hashes")
    recorded = row[kind + "_artifact"]
    directory = path.with_suffix("")
    if inspect and not modern:
        # Some retained summaries predate indexed names and per-case metadata.
        file = Path(recorded)
        if not file.is_absolute() or ".." in file.parts:
            raise ValueError("Refusing nonabsolute or parent-traversal artifact")
        file.relative_to(path.parent)
    else:
        expected = directory.name if modern else str(directory)
        if summary["artifacts_dir"] != expected:
            raise ValueError(f"{path} points to a different artifact directory")
        name = "metadata.json" if kind == "metadata" else kind + ".txt"
        file = directory / folder(index, row["config_path"]) / name
        if recorded != str(file.relative_to(path.parent) if modern else file):
            raise ValueError(f"{directory} has missing or substituted {kind}")
    if not file.is_file() or file.resolve(strict=True) != file:
        raise ValueError(f"{directory} has missing or substituted {kind}")
    raw = file.read_bytes()
    if kind == "metadata":
        if modern or not inspect:
            _metadata(raw, file, row)
    elif modern:
        if digest(raw) != row[kind + "_sha256"]:
            raise ValueError(f"{path} differs from captured {kind}")
    elif (not inspect or kind in row) and row[kind] != raw.decode("utf-8"):
        raise ValueError(f"{path} differs from captured {kind}")
    return file, raw


def _summary(path, summary):
    print(f"LATEST_RESULT={path}")
    for key in ("timestamp", "total_tests", "passed", "failed", "artifacts_dir"):
        if key in summary:
            print(f"{key.upper()}={summary[key]}")
    for index, result in enumerate(summary["results"], 1):
        for key in (
            "config_path", "success", "exit_code", "success_reason", "failure_class",
            "execution_time", "timed_out", "stdout_artifact", "stderr_artifact",
            "metadata_artifact",
        ):
            if key in result:
                value = str(result[key]).replace("\n", "\\n")
                if len(value) > 1000:
                    value = value[:1000] + "...<truncated>"
                print(f"RESULT_{index:02d}_{key.upper()}={value}")


def _tail(path, summary, args):
    kind = args.pop(0) if args and args[0] in (*STREAMS, "metadata") else "stdout"
    index = args.pop(0) if args and args[0] != "--full" else "1"
    if not re.fullmatch("[1-9][0-9]*", index) or args not in ([], ["--full"]):
        print("Usage: latest-result-tail <scenario> [stdout|stderr|metadata] "
              "[positive result-index] [--full]", file=sys.stderr)
        return 2
    if int(index) > len(summary["results"]):
        raise ValueError(f"Result index {index} out of range")
    file, raw = artifact(summary, path, int(index), kind, inspect=True)
    print(f"LATEST_RESULT={path}")
    print(f"ARTIFACT={file}", flush=True)
    if args:
        sys.stdout.buffer.write(raw)
    else:
        sys.stdout.buffer.writelines(deque(BytesIO(raw), maxlen=120))
    return 0


def main():
    """Inspect an existing scenario without checking launcher or runtime prerequisites."""
    command, folder_name, *args = sys.argv[1:]
    try:
        directory = Path(folder_name)
        if directory.resolve(strict=True) != directory or not directory.is_dir():
            raise ValueError("Result directory escapes the selected retained scenario")
        paths = [path for path in directory.glob("test_results_*.json")
                 if path.is_file() and not path.is_symlink()]
        if not paths:
            raise ValueError(f"No retained test result found in {directory}")
        path = max(paths, key=lambda p: (p.stat().st_mtime_ns, str(p)))
        if path.resolve(strict=True) != path:
            raise ValueError("Result JSON escapes retained results directory")
        summary = load_json(path)
        if not isinstance(summary, dict) or not isinstance(summary.get("results"), list):
            raise ValueError("Result JSON must contain a results list")
        if command == "latest-result-tail":
            return _tail(path, summary, args)
        _summary(path, summary)
        return 0
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as error:
        print(f"Cannot inspect retained result: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
