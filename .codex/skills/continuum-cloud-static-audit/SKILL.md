---
name: continuum-cloud-static-audit
description: Use when working on Continuum cloud-safe audit tasks, planning-doc drift checks, or follow-up from scripts/test/run_cloud_static_audit.sh.
---

# Continuum Cloud Static Audit

Read `AGENTS.md` and use continuum-test-workflows for test selection. The gate list lives in `scripts/test/static_audit.py`. Run it from the repository root:

```bash
scripts/test/run_cloud_static_audit.sh
```

The required checks are compilation, three shell syntax checks, Git whitespace, one combined unittest discovery (including runner suite selections), documentation links and paths, and suite listing. Review changed support and release claims independently against the source revision, configuration, evidence and limitations. The command prints status and writes ignored JSON under `logs/cloud_static_audit/`. Read the failed check’s output. Negative test messages can be expected.

Add `--extended` for the release baseline with offline YAML and Ansible lint. Use the Python 3.12 environment from `requirements-dev.txt` and installed collections. Check host readiness separately before live runs. Check applicable changed-file lint separately. Use the exact clean extended report and two private pass roots for [candidate verification](../../../docs/guides/smoke_runner_isolation.md#candidate-evidence). A static pass cannot qualify runtime support.

Do not start VMs through this skill. For approved physical-host work use continuum-smoke-host-runner and `docs/guides/smoke_runner_isolation.md`.
