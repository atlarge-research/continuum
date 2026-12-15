# Configuration design

Use the [YAML reference](../guides/configuration_reference.md#file-model) for accepted input and the [plan](../rework_kickoff.md#implementation-packets) for outstanding work. These are engineering decisions for [CFG, RUN](../rework_kickoff.md#implementation-packets) and [CUT](../rework_kickoff.md#integration-and-release).

## 7.1 BR23 configuration and module cutover

One experiment names one environment and one software profile. This separates study intent from machine allocations and reusable installation choices. Changing a host should not require editing a paper’s workload. Keep selectors, module IDs, resources and image inputs explicit so the resolved record still explains what ran.

| Boundary | Invariant and reason |
| --- | --- |
| [Read](../../input/configuration/yaml_io.py) | Hash the same bytes the strict PyYAML loader parses. Reject ambiguous keys and values before composition. Retain the source path for diagnostics, relative inputs and offline replay. |
| [Resolve](../../input/configuration/resolve_experiment.py) | Compose once. Preserve distinct same-tier clusters, VM specs and explicit pairs through placement, provisioning and measurement. Flattening to one spec per tier loses the different Mist subscriber and publisher allocations. Validate and default each option with its selected descriptor. |
| [Represent](../../input/configuration/resolved_experiment.py) | Frozen dataclasses and read-only collections describe intent. Keep module-owned options under their instance and live hosts, connections, staged bytes and runner handles in the execution context. Avoid a second mutable configuration and call-site defaults. |
| [Plan](software_module_architecture_plan.md) | Bind only declared capabilities. Build assigned actions and image declarations separately from the settings. Recompute the same plan from the same intent. Restrict changes to the exact authorized VMs. |
| [Execute](runtime_execution_pipeline.md) | The normal CLI selects one supported route and at most one procedure. The coordinator admits live owners, reservations and inputs. It records attempts, phase progress, evidence and cleanup outside the lock. |

Keep the pinned YAML dependency and reuse the existing VM, network and selector validators. JSON Schema could catch structural errors but would duplicate module rules while leaving composition, discovery, placement and scoped dependency checks in Python. Reconsider a generator or schema only for a demonstrated consumer that can share the same definitions.

## Lock and replay

[Lock v2](../../input/configuration/resolved_lock.py) serializes `ContinuumExperimentLock` as canonical JSON. The checksummed payload includes all three source identities, resolved settings (including resources, assignments and bindings), the complete plan and a resume fingerprint. A checksum detects accidental drift. Prove provenance separately with the trusted source, invocation and preserved evidence.

`load_lock` reconstructs intent from settings, uses the installed descriptors with the recorded source context, recomputes all derived records and compares the entire canonical document. It can operate offline after moving the result. It cannot verify current source files, images, hosts or guest state. Reject incompatible locks and regenerate from reviewed YAML.

The resume fingerprint includes provider settings except `delete_on_exit`, infrastructure and network, software selections sorted by ID, software bindings and the software phase plan. It deliberately omits benchmark choices and run targets so producer and consumer can differ. This is a compatibility check. [Retained admission](runtime_execution_pipeline.md#continuation-and-cleanup) additionally requires the same source revision, exact successful predecessor and current live identities. Changed benchmark parameters still need evidence of safe cleanup and idempotence before repeated use.

## Finish the cutover

The CLI already uses the resolved experiment and owned plan. The older parser, projection, adapter and helper tests remain relevant to some templates and inventories. While they exist, read validated structural values through existing helpers and typed module options directly. Avoid key-by-key wrappers, alias fallback and a parallel runtime schema. Migrate remaining consumers and coverage together, following the [per-path conditions](../development/configuration_inventory.md). Retain historical inputs and evidence under their original contract.

For parity, verify that a defaulted KubeControl option survives YAML, image selection and lock replay with the same plan and resume contract. Compare assignments and both directions of actual paired links for [Figure 6](../development/reproduction_inventory.md#selected-figure-restoration). Cover the [module extension checks](software_module_architecture_plan.md#extension-checks), launcher and host identities, separate results, [cache reuse boundaries](qemu_cache_contract.md), failed continuations and fresh replacement. Require the selected integrated QEMU cases before closing [CUT](../rework_kickoff.md#integration-and-release).
