"""Run offline checks once and retain their exit codes and diagnostics outside Git."""

import argparse
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
REPORTS = Path("logs/cloud_static_audit")
EXTENDED_PREFIX = "cloud_static_audit_extended_"
PYTHON = [sys.executable, "-B"]
REQUIRED = {
    "compile": PYTHON
    + [
        "-m",
        "compileall",
        "-q",
        "continuum.py",
        "input/configuration",
        "infrastructure",
        "resource_manager",
        "modules",
        "application/runtime_helpers.py",
        "scripts/test",
        "tests",
    ],
    "audit_syntax": ["bash", "-n", "scripts/test/run_cloud_static_audit.sh"],
    "runner_syntax": ["sh", "-n", "scripts/test/run_smoke_host.sh"],
    "setup_syntax": ["sh", "-n", "scripts/test/setup_agent_host.sh"],
    "whitespace": ["git", "diff", "--check", "HEAD"],
    "tests": PYTHON + ["-m", "unittest", "discover", "-s", "tests", "-t", "."],
    "docs": PYTHON + ["scripts/test/check_docs_paths.py"],
    "claims": PYTHON + ["scripts/test/check_release_claims.py"],
    "suites": PYTHON + ["scripts/test/run_tests.py", "--list-suites"],
}
LINT_PATHS = [
    "playbooks",
    "roles",
    "application/image_classification/launch_benchmark_kubernetes.yml",
    "application/text_translation/launch_benchmark_kubernetes.yml",
]
LINT = {
    "yaml": PYTHON + ["-m", "yamllint", "-c", "sysconfig/yamllint.yml", "configs", *LINT_PATHS],
    "ansible": PYTHON + ["-m", "ansiblelint", "--offline", "-c", ".ansible-lint", *LINT_PATHS],
}


def clean_revision(root):
    """Return the clean checkout's commit, or None for development and exported sources."""

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-optional-locks", *args], cwd=root, text=True, stderr=subprocess.PIPE
        ).strip()

    try:
        if Path(git("rev-parse", "--show-toplevel")) == root and not git(
            "status", "--porcelain", "--untracked-files=normal"
        ):
            return git("rev-parse", "--verify", "HEAD")
    except (OSError, subprocess.CalledProcessError):
        pass
    return None


def latest_extended(root):
    """Read the newest extended reservation. Never substitute an earlier completed report."""
    try:
        paths = (root / REPORTS).glob(EXTENDED_PREFIX + "*.json")
        attempts = ((int(stamp), path) for path in paths
                    if (stamp := path.stem[len(EXTENDED_PREFIX):]).isdecimal())
        _, latest = max(attempts, default=(0, None))
        if latest and latest.is_file() and latest.resolve(strict=True) == latest:
            return latest, latest.read_bytes()
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def lint_environment(name):
    """Use only the selected interpreter's tools, including Ansible subprocesses."""
    packages = ("yamllint",) if name == "yaml" else ("ansible-core", "ansible-lint")
    pins = {
        line.split("==")[0]: line
        for file in ("requirements.txt", "requirements-dev.txt")
        for line in (ROOT / file).read_text(encoding="utf-8").splitlines()
        if "==" in line
    }
    for package in packages:
        try:
            installed = metadata.version(package)
        except metadata.PackageNotFoundError:
            installed = "missing"
        if pins.get(package) != f"{package}=={installed}":
            raise ValueError(
                f"Skipped {name} lint. Found {package} {installed}. "
                f"Use the environment from requirements-dev.txt ({pins.get(package, package)})."
            )
    path = os.pathsep.join((str(Path(sys.executable).parent), os.environ.get("PATH", "")))
    return {**os.environ, "PATH": path}


def run_check(name, command, *, required):
    """Show progress during a long suite and keep failure output in the report."""
    print(f"{name} ...", flush=True)
    try:
        result = subprocess.run(
            command,
            cwd=ROOT,
            env=lint_environment(name) if name in LINT else None,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        code, output = result.returncode, result.stdout
    except (OSError, ValueError) as error:
        code, output = 127, str(error)
    tail = output.splitlines()[-160:]
    if code:
        print("\n".join(tail))
    print(
        name,
        "passed" if not code else "FAILED" if required else "informational findings",
        flush=True,
    )
    return {"exit": code, "command": command, "output": tail}


def main():
    """A dirty tree can pass development checks, but cannot supply candidate proof."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--extended", action="store_true", help="include offline YAML and Ansible lint"
    )
    args = parser.parse_args()
    started = time.time_ns()
    prefix = EXTENDED_PREFIX if args.extended else "cloud_static_audit_"
    report = ROOT / REPORTS / f"{prefix}{started}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    # An interrupted extended run still supersedes the previous candidate report.
    with report.open("x", encoding="utf-8") as stream:
        revision = clean_revision(ROOT)
        checks = {k: run_check(k, cmd, required=True) for k, cmd in REQUIRED.items()}
        extra = {}
        if args.extended:
            extra = {k: run_check(k, cmd, required=False) for k, cmd in LINT.items()}
        json.dump(
            {
                "checkout": str(ROOT),
                "python": sys.executable,
                "revision": revision,
                "final_revision": clean_revision(ROOT),
                "started_ns": started,
                "finished_ns": time.time_ns(),
                "required": checks,
                "informational": extra,
            },
            stream,
            indent=2,
        )
    print(f"Wrote {report}")
    return int(any(check["exit"] != 0 for check in checks.values()))


if __name__ == "__main__":
    sys.exit(main())
