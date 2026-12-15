# Testing Continuum

Choose the smallest check that can fail for the suspected reason. A parser pass can establish input shape. Only the matching deployment proves behavior on the selected platform. The [plan](rework_kickoff.md#integration-and-release) records current results and remaining proof.

## Offline development

| Change | First check | What remains to prove |
| --- | --- | --- |
| YAML, module, planner or lock | Resolve shipped and private-equivalent fixtures, exercise invalid intent, assignment escape, dependency and replay failures. | Verify real placement, effective options, software and image identity. |
| Runtime or teardown | Exercise exact and conflicting ownership, missing or partial observations, cancellation and uncertain cleanup. | Compare actual before/after inventories, retained bindings and guest state. |
| Benchmark or study | Test saved-bundle readers, bad hashes, absent roles, malformed data, clocks and incomplete cleanup. Recompute from raw data. | Prove complete outcomes, measurement protocol, repetitions, exclusions and comparability. |
| Test runner | Use local integration fixtures for selection, prerequisite errors, manifests, child commands, receipt handling and stale evidence. | Inspect fresh summary entries, streams, metadata and live effects. |
| Documentation or path | Check consumers, tracked inventories, links including fragments and the scope of support claims. | A document change never renews evidence. |

Run from the root with repository dependencies. Use relevant individual test modules while editing. For full discovery and the audit, check that Git history includes the pinned old-main inventory at `59c3ce0ef74777aa33941475ced4bf5f283642f3` and the FAST and CCGrid source inputs at `6879a42630a9f1d4ea6904c3236d93b5febb3e9f`. A shallow clone may lack them. Verify the pinned commits and trees before diagnosing a missing case.

```sh
env PYTHONPATH=. python3 -m unittest tests.integration.test_example_configs
env PYTHONPATH=. python3 -m unittest discover -s tests -t .
python3 scripts/test/run_tests.py --list-suites
```

### Agreed testing changes

Keep offline `unittest` coverage under `tests/unit/` and `tests/integration/`, with live command helpers under `scripts/test/support/`. The [canonical audit](../scripts/test/run_cloud_static_audit.sh) already runs combined discovery once. Avoid repeating equivalent discovery for the same verification. Compare collected tests before and after a move, explain deliberate removals and update discovery, tests, audit policy and report consumers together. Keep the [coverage guard](major_function_test_coverage.md) until review confirms retained scenarios and authorizes retiring the manual inventory with its guard.

Consolidate only equivalent coverage at the same boundary. Remove tests for retired code with the corresponding [reviewed cut](configuration_inventory.md). Keep regression protection for safety, assignment, resume, workload completion and failure paths. Prefer committed offline fixtures and proportionate physical proof over another harness. Preserve historical report meanings.

## Release checks

`scripts/test/run_cloud_static_audit.sh` runs combined discovery once, including [suite selections and historical CFG coverage](../tests/unit/test_suite_inventory.py). It checks compilation, shell syntax, whitespace, [paths, links and headings](../scripts/test/check_docs_paths.py), [explicit overclaims](../scripts/test/check_release_claims.py) and suite listing. The [audit](../scripts/test/static_audit.py) prints progress and saves a JSON report in ignored `logs/cloud_static_audit/`. Use `--extended` to include YAML and Ansible lint and local suite prerequisites. These diagnostics are informational. Investigate regressions and lint changed files.

Use the [result reader](../scripts/test/check_results.py) only for explicit saved summaries or [two operational passes](smoke_runner_isolation.md#candidate-evidence). It never discovers evidence from prose. Reports from the old M1 process remain historical. Only a clean extended audit on the exact frozen revision can precede candidate runs.

## Physical verification

Follow [normal-user setup and admission](smoke_runner_isolation.md) and the [operational manifest](smoke_runner_isolation.md#scenarios-and-retained-results). Running a suite or config can create VMs and change retained state. Check authorization, source, hosts, isolation, trust, IP allocation and protected inventory first. Use an actual approved private configuration. A suite name or a historical wrapper command alone supplies none of these.

| Boundary | Inspect in addition to zero exit, no timeout and clean Ansible recaps |
| --- | --- |
| Infrastructure | Lock and state snapshots, actual guests, boot and SSH bindings, Python observations, disk and CPU policy. For network cases compare both directed plans, native policy and measured results. |
| Software | Exact selected owners and inventories, service and node readiness, package and runtime versions, immutable images, endpoints and any monitoring health and forwards. |
| Benchmark | Procedure-specific identities, raw counts and durations, logged failures, clock uncertainty, bundle integrity, workload cleanup and independent extraction. |
| Continuation | Successful predecessor and matching guarded state, unchanged guests and software, matching lock fingerprint and complete attempt receipts. |
| Exit | Actual requested teardown or deliberate retention on every owner, scoped process and registry cleanup, unrelated inventory unchanged. Preserve all failures before retry. |

Record the exact command, code revision, environment, case inputs, logs and evidence paths. Use [runtime evidence](runtime_execution_pipeline.md), [VM diagnostics](vm_debugging_runbook.md) and the [retention rules](smoke_runner_isolation.md#artifact-retention-review) to explain any gap. Development subsets can establish bounded engineering progress. For the final candidate follow the [required order and repetition rules](rework_milestone_release_plan.md#5-exact-candidate-acceptance), including both operational passes before other live gates and the retained Knative case last.
