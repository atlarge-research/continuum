# Continuum

Continuum provisions cloud, edge and endpoint virtual machines, installs software and measures workloads. A YAML experiment selects one environment and one software profile. The ordinary CLI resolves placements, runs the requested phases and saves evidence for offline analysis. The rework targets QEMU. Check [current progress](rework_kickoff.md#current-position) before relying on a feature.

| To do this | Start here |
| --- | --- |
| Pick up development | [Current position, progress and remaining work](rework_kickoff.md) · [Engineering lessons](development/rework_release_handoff.md) |
| Assess the design | [Principles and source map](development/rework_plan_stack.md) · [Configuration](architecture/configuration_restructuring_design.md) · [Software](architecture/software_module_architecture_plan.md) · [Execution](architecture/runtime_execution_pipeline.md) |
| Try a small case | [Developer walkthrough](guides/developer_walkthrough.md) · [YAML reference](guides/configuration_reference.md) · [Commands](guides/cheatsheet.md) · [Migration](guides/migration_notes.md) |
| Prepare a host | [Runner and admission](guides/smoke_runner_isolation.md) · [Cache](architecture/qemu_cache_contract.md) · [Networking](guides/NETWORK.md) · [Privilege boundaries](guides/agent_sudo_boundaries.md) |
| Diagnose a run | [Troubleshooting](guides/ISSUES.md) · [VM debugging](guides/vm_debugging_runbook.md) |
| Reproduce research or teach | [Projects and citations](projects/README.md) · [Case and figure contracts](development/reproduction_inventory.md) · [Columbo](projects/columbo_on_continuum.md) · [Kata](projects/kube_kata_on_continuum.md) |
| Prepare a workload | [Classification](applications/image_classification.md) · [Signal](projects/edgeless-signal.md) · [Translation](applications/text_translation.md) · [Empty](applications/empty.md) · [Empty with Kata](applications/empty_kata.md) |
| Contribute | [Review and conventions](../AGENTS.md#change-and-review) · [Testing](guides/operational_testing_strategy.md) |
| Review release readiness | [Policy](development/rework_milestone_release_plan.md) · [Inventory](development/configuration_inventory.md) |

Use repository-root commands unless a guide specifies a different working directory. Start with `python3 continuum.py --help`. Running an experiment or live suite can create VMs and change retained state. Read the host guide before doing so.

[Continuum research group](https://atlarge-research.com/continuum/) · [License](../LICENSE)

This work is funded by NWO TOP OffSense (OCENW.KLEIN.209).
