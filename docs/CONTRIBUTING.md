# Contributing to Continuum

Read [repository guidelines](../AGENTS.md) and choose a bounded change from the [plan](rework_kickoff.md). Start with a clean checkout and the [offline walkthrough](developer_walkthrough.md#check-the-checkout-offline). Use a Python 3.12 environment. The ordinary CLI and the operational test runner have different prerequisites.

## Follow one experiment through the code

1. Inspect `continuum.py` and `input/configuration/` for composition, validation, discovery and the resolved experiment. Keep options with their module. [YAML reference](configuration_reference.md)
2. Follow the [planner](software_module_architecture_plan.md) from selectors and dependencies to assigned resources. QEMU provisioning uses KVM and system libvirt. Ansible handles selected guest setup and software installation. Check the actual playbook and its roles when changing a baked input. [Cache identity](qemu_cache_contract.md)
3. Check how a procedure under `modules/benchmarks/` launches its workload, observes identities and publishes results. A project under `projects/` uses those outputs for analysis. Keep its instructions under [project guides](projects/README.md).
4. Exercise failure paths, ownership and teardown as well as successful results. Use the [testing strategy](operational_testing_strategy.md) for focused checks. Report what actually ran and any missing live evidence. Record support claims only against `docs/release_certification_matrix.md`.

## Keep the change reviewable

Follow the [review process](../AGENTS.md#change-and-review). Include tests for changed behavior and the relevant plan row and domain guidance in the same commit. Explain any compatibility, evidence or operational consequences. Keep private profiles, generated results and credentials out of the diff. Follow the [host guide](smoke_runner_isolation.md) before live validation and the [release policy](rework_milestone_release_plan.md) for approval-sensitive work.
