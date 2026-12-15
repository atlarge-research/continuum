# Continuum

Continuum provisions cloud, edge and endpoint virtual machines, installs software and measures workloads. A YAML experiment selects one environment and one software profile. The ordinary CLI resolves placements, runs the requested phases and saves evidence for offline analysis. The rework targets QEMU. Use `docs/release_certification_matrix.md` for the precise limits of recorded support.

| To do this | Start here |
| --- | --- |
| Pick up development | [Current position and 30 packets](rework_kickoff.md) · [Engineering decisions and evidence](rework_release_handoff.md) |
| Assess the design | [Principles and source map](rework_plan_stack.md) · [Configuration](configuration_restructuring_design.md) · [Software](software_module_architecture_plan.md) · [Execution](runtime_execution_pipeline.md) |
| Try a small case | [Developer walkthrough](developer_walkthrough.md) · [YAML reference](configuration_reference.md) · [Commands](cheatsheet.md) · [Migration](migration_notes.md) |
| Prepare a host | [Runner and admission](smoke_runner_isolation.md) · [Cache](qemu_cache_contract.md) · [Networking](NETWORK.md) · [Privilege boundaries](agent_sudo_boundaries.md) |
| Diagnose a run | [Troubleshooting](ISSUES.md) · [VM debugging](vm_debugging_runbook.md) |
| Reproduce research or teach | [Projects and citations](projects/README.md) · [Case and figure contracts](reproduction_inventory.md) · [Columbo](columbo_on_continuum.md) · [Kata](kube_kata_on_continuum.md) |
| Prepare a workload | [Classification](applications/image_classification.md) · [Signal](projects/edgeless-signal.md) · [Translation](applications/text_translation.md) · [Empty](applications/empty.md) · [Empty with Kata](applications/empty_kata.md) |
| Contribute | [Contributor guide](CONTRIBUTING.md) · [Repository rules](../AGENTS.md) · [Testing](operational_testing_strategy.md) · [Coverage](major_function_test_coverage.md) |
| Review release readiness | [Policy](rework_milestone_release_plan.md) · [Inventory](configuration_inventory.md) · [Certification matrix](release_certification_matrix.md) · [Parity backlog](old_main_parity_issue_seed.md) · [Historical M1 draft](release_notes_m1_draft.md) |

Use repository-root commands unless a guide specifies a different working directory. Start with `python3 continuum.py --help`. Running an experiment or live suite can create VMs and change retained state. Read the host guide before doing so.

[Continuum research group](https://atlarge-research.com/continuum/) · [License](../LICENSE)

This work is funded by NWO TOP OffSense (OCENW.KLEIN.209).
