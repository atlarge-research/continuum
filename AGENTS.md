# Repository Guidelines

## Project Overview

Continuum automates infrastructure deployment, software installation, and application benchmarking across cloud, edge, and endpoint tiers. The framework is being reworked, so expect file changes and keep new edits scoped.

## Agent Change Workflow

For non-trivial implementation or documentation work, prepare a bounded plan before editing. Before implementation, have one or more independent, read-only subagents, scaled to the task's risk and complexity, review the plan. After implementation, have one or more independent, read-only subagents review the complete uncommitted change. Reviewers must not edit files. Trivial typos and mechanical one-line corrections may skip this loop unless they touch a sensitive contract.

The primary agent must adjudicate findings as evidence, not votes or automatic requirements. Address only in-scope correctness, maintainability, evidence, security, or requirement issues that materially affect the task; reject unrelated modernization, speculative abstraction, style-only churn, and other scope expansion. The aim is to improve confidence without overengineering or blocking useful framework progress: do not treat every suggestion, preference, or theoretical concern as actionable. When an actionable finding materially changes the plan or implementation, revise and repeat the applicable planning, validation, and review until no actionable findings remain.

Keep validation proportional and follow the repository's applicable testing and specialized-skill guidance. This workflow grants no authority for destructive, external, privileged, certification, publishing, or other approval-sensitive actions.

## MCS Physical Validation

The user grants standing approval to run task-relevant physical validation on the group's MCS cluster whenever the user has authorized a time budget for the task. A general task time budget qualifies. Within that budget, proceed with normal-user preflights, test workloads and cleanup of guests created by those tests without asking again. Record the hosts, source revision, exclusive runtime roots, address allocation and ownership checks before launch. Preserve unrelated workloads and evidence. Honor any narrower task constraint and any required platform approval. Operations outside the test allocation, privilege changes, shared service changes, cloud spending, publication and merging require separate authority. Follow the [physical-host runner guide](docs/smoke_runner_isolation.md).

For this merge, the coordinating agent assigns and records non-overlapping static MCS guest and base address blocks across the shared network using the existing allocation records, configurations and admission receipts. Check inventory, ARP and ping proportionally and fail on detected conflicts. Missing ping responses alone provide insufficient availability evidence. Continuum consumes explicit configuration and preserves deterministic mapping. Keep address discovery, pool searching and distributed allocation outside Continuum. Cloud addresses come from the provider.

Ubuntu 22.04 is the physical-host baseline for this merge. Guest-image qualification remains separate. Continue development before the reviewed near-end node4 maintenance checkpoint, when the user will upgrade node4 from 20.04 to 22.04. At that checkpoint, the reviewed implementation branch may be pushed as a source backup. Preserve the existing durable evidence and concise resume instructions, pause for maintenance and resume after user confirmation. Verify actual Continuum workflows on the upgraded host and refresh affected acceptance evidence. Ubuntu 24.04 physical-host and mixed 22.04/24.04 qualification are deferred.

## Project Structure & Module Organization

The main entry point is `continuum.py`. Core Python modules live in `infrastructure/`, `resource_manager/`, `application/`, `execution_model/`, and `input/configuration/`. Ansible automation is in `playbooks/` and `roles/`, with root-level `ansible.cfg` and `.ansible-lint`. New YAML profiles and experiments live in `configs/`; legacy `.cfg` examples remain under `configuration/`. Tests are in `scripts/test/`. Docs and diagrams are under `docs/`. Mahimahi is an optional runtime dependency fetched into `<base_path>/.continuum/mahimahi` by the Ansible role for `_mahimahi` presets; do not vendor or edit a repo-root `mahimahi/` checkout unless the task explicitly targets that external project.

## Dev Environment Tips

- `pip3 install -r requirements.txt`: install Python, Ansible, linting, and test dependencies.
- `python3 continuum.py --help`: inspect runtime options.
- `python3 continuum.py configs/experiments/bench_cloud.yaml`: run a YAML example configuration.
- Keep generated logs, VM artifacts, and local temp data out of commits.

## Testing Instructions

- `PYTHONPATH=. python3 -m unittest discover -s tests/unit -t .`: run the unit suite.
- `PYTHONPATH=. python3 -m unittest discover -s tests/integration -t .`: run local e2e-runner regression tests.
- `PYTHONPATH=. python3 -m unittest discover -s tests -t .`: run the combined Python test suite.
- `python3 scripts/test/run_tests.py --suite smoke`: run the configured smoke suite from `configs/experiments/`.
- `python3 scripts/test/run_tests.py --config configs/experiments/parity/qemu/01_infraonly_cloud.yaml`: run one end-to-end config.
- `pylint --rcfile=sysconfig/pylintrc <path>` and `yamllint -c sysconfig/yamllint.yml <path>`: run lint checks.

Tests use `unittest` with unit tests under `tests/unit/test_*.py`, local e2e-runner regression tests under `tests/integration/test_*.py`, and shared helpers under `scripts/test/support/`. Classes should end in `Tests`. Add focused tests near the changed code path, especially for configuration parsing, schema validation, selector resolution, and runtime planning. End-to-end tests can create VMs or use cached base images; prefer `--suite smoke` or one `--config`.

## Coding Style & Naming Conventions

Use 4-space indentation for Python and keep lines at or below 100 characters where practical, matching `sysconfig/pylintrc`. Prefer snake_case for Python names and Ansible variables; `.ansible-lint` enforces lowercase variable names without requiring role prefixes. Keep YAML readable and deterministic; `sysconfig/yamllint.yml` allows lines up to 160 characters. Follow existing module boundaries when adding infrastructure providers, resource managers, applications, or benchmark stages.

## PR Instructions

Recent commits use short descriptive subjects such as `fix linting bugs`, `cleanup network emu configs`, and `Update README.md`. Keep subjects concise and focused on one change. Pull requests should explain the behavior change, list commands run, call out affected configs or providers, and link related issues or docs.

## Security Considerations

Do not commit generated logs, local `.tmp` files, credentials, service keys, VM images, or machine-specific IP overrides. Treat cloud and cluster config changes as high impact: document defaults, required secrets, and provider assumptions.
