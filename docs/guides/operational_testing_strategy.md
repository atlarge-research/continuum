# Testing Continuum

Choose the smallest check that can fail for the suspected reason. A parser pass can establish input shape. Only the matching deployment proves behavior on the selected platform. The [plan](../rework_kickoff.md#integration-and-release) records current results and remaining proof.

## Offline development

| Change | First check | What remains to prove |
| --- | --- | --- |
| YAML, module, planner or lock | Resolve shipped and private-equivalent fixtures, exercise invalid intent, assignment escape, dependency and replay failures. | Verify real placement, effective options, software and image identity. |
| Runtime or teardown | Exercise exact and conflicting ownership, missing or partial observations, cancellation and uncertain cleanup. | Compare actual before/after inventories, retained bindings and guest state. |
| Benchmark or study | Test saved-bundle readers, bad hashes, absent roles, malformed data, clocks and incomplete cleanup. Recompute from raw data. | Prove complete outcomes, measurement protocol, repetitions, exclusions and comparability. |
| Test runner | Use local integration fixtures for selection, prerequisite errors, manifests, child commands, receipt handling and stale evidence. | Inspect fresh summary entries, streams, metadata and live effects. |
| Documentation or path | Check consumers, tracked inventories, links including fragments and the scope of support claims. | A document change never renews evidence. |

Run the relevant test from the root, for example `python3 -m unittest tests.integration.test_example_configs`. For documentation, run `python3 scripts/test/check_docs_paths.py`. Independently compare each changed support or release claim with the source revision, configuration, native evidence and limitations.

For a quick check across configuration, planning, the CLI and results, run the following from the repository root. Broad verification uses `scripts/test/run_cloud_static_audit.sh`. Both work with a single revision. Compare historical sources only when deciding a remaining migration or substantiating a specific research claim.

```bash
python3 -m unittest tests.unit.test_resolved_experiment tests.unit.test_owned_plan tests.unit.test_resolved_lock tests.unit.test_pilot_cli tests.unit.test_benchmark_result_bundle
```

For a wider run, select the top-level unit modules, the [research and teaching tests](../../tests/unit/project_cases/) or the integration suite. Top-level modules cover framework, application and development code. Some use project inputs and packaging fixtures. Recursive discovery under `tests/unit` includes the project tests.

```bash
python3 -B -m unittest tests/unit/test_*.py
python3 -B -m unittest discover -s tests/unit/project_cases -t .
python3 -B -m unittest discover -s tests/integration -t .
```

Activate the [Python 3.12 environment](developer_walkthrough.md) with the [development dependencies](../../requirements-dev.txt) and [Ansible collections](../../collections/requirements.yml). The local role tests use `ansible-playbook` both beside the interpreter and on `PATH`. The Mahimahi checks also use Git, GNU make, GNU tar and GNU patch.

```bash
python3 -m unittest tests.integration.test_role_execution tests.integration.test_mahimahi_cache tests.integration.test_knative_install \
    tests.integration.test_kubernetes_roles tests.integration.test_kata_roles
```

### Agreed testing changes

Keep offline `unittest` coverage under `tests/unit/` and `tests/integration/`, with live command helpers under `scripts/test/support/`. Compare collected tests before and after a move, explain deliberate removals and update discovery, tests, audit policy and report consumers together.

Consolidate only equivalent coverage at the same boundary. Remove tests for retired code with the corresponding [reviewed cut](../development/configuration_inventory.md). Keep regression protection for safety, assignment, resume, workload completion and failure paths. Prefer committed offline fixtures and proportionate physical proof over another harness. Preserve historical report meanings.

#### Where checks belong

- The framework validates inputs, enforces safe execution and verifies ownership, final outcomes and cleanup. Preserve the evidence that distinguishes success from failure.
- Each research project checks whether saved observations support its scientific claims. Benchmarks collect what must be observed during execution.
- Functional and regression tests exercise current behavior and failure paths outside normal execution.
- Temporary diagnostics help explain a failure or choose a deployment. Keep them outside normal execution where possible. Retire them when the question is settled, subject to the agreed removal approvals.

For each substantial check, identify the failure it detects, whether that failure can still occur and what already detects it reliably at the same boundary. Keep the check where its result matters. For example, deleting a VM cannot establish that the workload cleaned up inside it.

## Broad and release checks

The [static audit](../../scripts/test/run_cloud_static_audit.sh) runs combined discovery once, including [runner suite selections](../../tests/unit/test_suite_inventory.py). It checks compilation, shell syntax, whitespace, [paths, links and headings](../../scripts/test/check_docs_paths.py) and suite listing. The [runner](../../scripts/test/static_audit.py) prints progress and saves a JSON report in ignored `logs/cloud_static_audit/`. Use `--extended` for informational YAML and Ansible lint. Select the Python 3.12 environment with [development dependencies](../../requirements-dev.txt) and the [required collections](../../collections/requirements.yml). The audit reports missing or mismatched lint tools. Check host prerequisites when preparing the actual run.

To inspect a saved run offline, use `python3 -B -m scripts.test.check_results /absolute/test_results_TIMESTAMP.json` with the original inputs and results in place. For [candidate acceptance](smoke_runner_isolation.md#candidate-evidence), the [reader](../../scripts/test/check_results.py) requires all twelve executions across both operational passes to reference the same latest extended report on the frozen revision. Routine audits have separate filenames.

## Physical verification

Follow [normal-user setup and admission](smoke_runner_isolation.md) and the [operational manifest](smoke_runner_isolation.md#scenarios-and-retained-results). Running a suite or config can create VMs and change retained state. Check authorization, source, hosts, isolation, trust, IP allocation and protected inventory first. Use an actual approved private configuration. A suite name or a historical wrapper command alone supplies none of these.

| Boundary | Inspect in addition to zero exit, no timeout and clean Ansible recaps |
| --- | --- |
| Infrastructure | Lock and state snapshots, actual guests, boot and SSH bindings, Python observations, disk and CPU policy. For network cases compare both directed plans, native policy and measured results. |
| Software | Exact selected owners and inventories, service and node readiness, package and runtime versions, immutable images, endpoints and any monitoring health and forwards. |
| Benchmark | Procedure-specific identities, raw counts and durations, logged failures, clock uncertainty, bundle integrity, workload cleanup and independent extraction. |
| Continuation | Successful predecessor and matching guarded state, unchanged guests and software, matching lock fingerprint and complete attempt receipts. |
| Exit | Actual requested teardown or deliberate retention on every owner, scoped process and registry cleanup, unrelated inventory unchanged. Preserve all failures before retry. |

Record the exact command, code revision, environment, case inputs, logs and evidence paths. Use [runtime evidence](../architecture/runtime_execution_pipeline.md), [VM diagnostics](vm_debugging_runbook.md) and the [retention rules](smoke_runner_isolation.md#artifact-retention-review) to explain any gap. Development subsets can establish bounded engineering progress. For the final candidate follow the [required order and repetition rules](../development/rework_milestone_release_plan.md#5-exact-candidate-acceptance), including both operational passes before other live gates and the retained Knative case last.
