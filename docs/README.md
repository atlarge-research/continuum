# Continuum

Continuum provisions cloud, edge and endpoint VMs, installs software and measures workloads. One YAML experiment selects an environment, software and the phases to run. This branch targets QEMU. Continuum 1.0 is in development.

## Run an experiment

[Plan a two-VM example offline](guides/developer_walkthrough.md) with Python 3.12. To launch a guest, first check [host setup and allocation](guides/smoke_runner_isolation.md). The CLI can create, retain or delete VMs.

- [YAML reference](guides/configuration_reference.md) · [Commands and results](guides/cheatsheet.md) · [Resume and cleanup](architecture/runtime_execution_pipeline.md#continuation-and-cleanup)
- [Networking](guides/NETWORK.md) · [Cache](architecture/qemu_cache_contract.md) · [Privilege boundaries](guides/agent_sudo_boundaries.md)
- [Troubleshooting](guides/ISSUES.md) · [VM debugging](guides/vm_debugging_runbook.md)

## Extend the framework

- [Configuration and modules](architecture/configuration_restructuring_design.md) · [Software discovery](architecture/software_module_architecture_plan.md) · [Execution and benchmark results](architecture/runtime_execution_pipeline.md)
- [Image classification](applications/image_classification.md) · [Signal](projects/edgeless-signal.md) · [Translation](applications/text_translation.md) · [Empty](applications/empty.md) · [Empty with Kata](applications/empty_kata.md)

## Reproduce research or teach

[Projects and citations](projects/README.md) · [Case and figure contracts](development/reproduction_inventory.md) · [Columbo](projects/columbo_on_continuum.md) · [Kata](projects/kube_kata_on_continuum.md)

## Develop and release 1.0

- [Current work and remaining proof](rework_kickoff.md) · [Review](../AGENTS.md#change-and-review) · [Testing](guides/operational_testing_strategy.md)
- [Principles](development/rework_plan_stack.md) · [Engineering lessons](development/rework_release_handoff.md) · [Migration](guides/migration_notes.md) · [Release policy](development/rework_milestone_release_plan.md) · [Inventory](development/configuration_inventory.md)

[Continuum research group](https://atlarge-research.com/continuum/) · [License](../LICENSE)

This work is funded by NWO TOP OffSense (OCENW.KLEIN.209).
