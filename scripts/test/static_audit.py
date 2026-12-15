"""Run offline checks once and retain their exit codes and diagnostics outside Git."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
REPORTS = Path("logs/cloud_static_audit")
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
    "matrix": PYTHON + ["scripts/test/check_release_matrix.py"],
    "suites": PYTHON + ["scripts/test/run_tests.py", "--list-suites"],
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


def extra_checks(root):
    """Keep local lint and host readiness informational. Never launch host verification."""
    paths = [
        "playbooks",
        "roles",
        "application/image_classification/launch_benchmark_kubernetes.yml",
        "application/text_translation/launch_benchmark_kubernetes.yml",
    ]
    checks = {
        "yaml": ["yamllint", "-c", "sysconfig/yamllint.yml", "configs", *paths],
        "ansible": [
            "env",
            "XDG_CACHE_HOME=/tmp/continuum-xdg-cache",
            "ANSIBLE_LOCAL_TEMP=/tmp/continuum-ansible-local",
            "ANSIBLE_REMOTE_TEMP=/tmp/continuum-ansible-remote",
            "ansible-lint",
            "-c",
            ".ansible-lint",
            *paths,
        ],
    }
    suites = json.loads((root / "scripts/test/test_config.json").read_bytes())["test_suites"]
    for name, suite in suites.items():
        if name == "full":
            continue
        probes = suite.get("prerequisites", {}).get("checks", [])
        if probes:
            # Never forward a configurable host command to the offline audit.
            checks[name] = PYTHON + [
                "scripts/test/prime_local_registry_cache.py",
                "--check-only",
                "--suite",
                name,
            ]
        else:
            checks[name] = PYTHON + [
                "scripts/test/run_tests.py",
                "--check-prereqs",
                "--suite",
                name,
            ]
    return checks


def run_check(name, command, *, required):
    """Show progress during a long suite and keep failure output in the report."""
    print(f"{name} ...", flush=True)
    try:
        result = subprocess.run(
            command,
            cwd=ROOT,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        code, output = result.returncode, result.stdout
    except OSError as error:
        code, output = 127, str(error)
    tail = output.splitlines()[-160:]
    if code and required:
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
        "--extended", action="store_true", help="include lint and local prerequisites"
    )
    args = parser.parse_args()
    started = time.time_ns()
    report = ROOT / REPORTS / f"cloud_static_audit_{started}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    # Reserve the name now. Even an interrupted audit supersedes earlier reports.
    with report.open("x", encoding="utf-8") as stream:
        revision = clean_revision(ROOT)
        checks = {k: run_check(k, cmd, required=True) for k, cmd in REQUIRED.items()}
        extra = {}
        if args.extended:
            extra = {k: run_check(k, cmd, required=False) for k, cmd in extra_checks(ROOT).items()}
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
