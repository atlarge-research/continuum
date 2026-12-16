---
name: continuum-test-workflows
description: Use when choosing, running or updating Continuum tests, scripts/test commands, suite discovery, documentation checks, unittest/pytest or YAML/Ansible lint, or distinguishing cloud-safe and VM-backed validation.
---

# Continuum Test Workflows

Read `AGENTS.md`, `scripts/test/test_config.json` and `scripts/test/run_tests.py`. For broad static checks also inspect `scripts/test/run_cloud_static_audit.sh`; its current required flags are authoritative. Use continuum-cloud-static-audit for audit work.

## Cloud-safe commands

```bash
scripts/test/run_cloud_static_audit.sh
env PYTHONPATH=. python3 -m unittest discover -s tests/unit -t .
env PYTHONPATH=. python3 -m unittest discover -s tests/integration -t .
env PYTHONPATH=. python3 -m unittest discover -s tests -t .
python3 scripts/test/run_tests.py --list-suites
python3 scripts/test/run_tests.py --check-prereqs --suite smoke
```

Use focused tests while editing. For broad verification the audit runs combined discovery once. Add `--extended` for informational offline lint with `requirements-dev.txt`. Check live prerequisites on the selected host. Inspect its JSON report. Use the qualified Python 3.12 environment. Check private results separately as described in [candidate evidence](../../../docs/guides/smoke_runner_isolation.md#candidate-evidence).

## VM-backed work

Actually running `run_tests.py --suite` or `--config` can create VMs and modify retained state. Do not do this from cloud-only/sandbox contexts. For authorized physical work use continuum-smoke-host-runner and prepare the six private experiment mappings in `docs/guides/smoke_runner_isolation.md`.

```bash
sh scripts/test/setup_agent_host.sh verify
sh scripts/test/run_smoke_host.sh operational_regression --manifest /absolute/private/test-manifest.json
```

This is normal-user execution from the live checkout, not the retired separate smoke account or installed hostctl/wrapper. No sudo repo scripts, account creation, dedicated-repo sync or automated ownership repair. Preserve failed artifacts and respect the approved scenario/gates. Suite listing and parser acceptance do not certify runtime support.

Offline tests live in `tests/unit/` and `tests/integration/`. The live runner keeps shared helpers in `scripts/test/support/`. Expected negative-path ERROR logs are not failures; read the final summary. Mahimahi is fetched into the run's `<base_path>/.continuum/mahimahi`, never a repo-root vendored checkout.

Before a reviewed local commit, report exact files/commands, pass/fail, deliberately skipped VM validation, remaining dirty files and limitations. Keep generated logs, images, private evidence and credentials out of Git.
