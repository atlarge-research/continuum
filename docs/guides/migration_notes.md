# Migrating experiments to the ordinary CLI

Start from the [three-file model](configuration_reference.md#file-model) and [one-VM walkthrough](developer_walkthrough.md). Use the [shipped examples](configuration_reference.md#shipped-examples-and-profiles) for current syntax. Preserve each historical input’s original settings and evidence.

| Older input or assumption | Current action |
| --- | --- |
| CFG, inline environment or ad hoc flags | Create a `ContinuumExperiment` and reference both `ContinuumEnvironment` and `ContinuumSoftware`. Give each integer schema version 1. Keep machine-specific paths, tools, placement and addresses in a private environment profile. |
| Tier counts with one shared spec | Define named clusters and per-cluster VM specs. Recompute VM IDs and explicit endpoint pairs. Verify assignments before provisioning. |
| `software.orchestrator` or `software.addons` | Select registered instances under `software.modules` with `id`, `type`, `assign_to` and `config`. Include every dependency explicitly. Use an empty list for a plain infrastructure deployment. |
| `application` target, `workload` or `benchmark.pipeline` | Select `benchmark` and one mapping with those same four instance fields. Move component coordination into the procedure. Remove the mapping entirely for earlier phases. Use the supported [phase routes](configuration_reference.md#choose-phases). |
| `run.image_prefetch`, off/on switches or mutable tags | Choose `run.registry_refresh: missing` or `all`. Supply immutable role pins and verify staged images. Preserve licenses and acquisition records. |
| OpenFaaS or standalone Mist modules | Consult the [Knative case](../development/reproduction_inventory.md#knative-serverless-qualification-for-br23) or use explicit paired endpoints with `endpoint_runtime` and classification. Record differences in fixture, network, resource units and timing. |
| Old lock, shared logs or changed deployment | Regenerate a lock from reviewed YAML. Use a fresh authorized workspace for incompatible state. Preserve each prior invocation separately. Never edit a predecessor to force continuation. |

Check the resolved resources, selectors, role images, phase plan, network and resume fingerprint, then run [offline tests](operational_testing_strategy.md). A valid plan can still lack the private inputs or native dependencies to execute. The temporary projection and legacy test consumers remain subject to the [inventory and removal conditions](../development/configuration_inventory.md).
