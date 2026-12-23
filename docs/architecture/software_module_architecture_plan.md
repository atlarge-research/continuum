# Module selection, planning and execution

Follow a selection from [YAML](../guides/configuration_reference.md#file-model) through the [resolver](../../input/configuration/resolve_experiment.py) and [owned plan](../../resource_manager/owned_plan.py) to [runtime dispatch](../../modules/runtime_dispatch.py). The [retained manifest](../rework_kickoff.md#retained-module-manifest) includes goals that still need implementation or qualification.

## Ownership and discovery

The repository is the trust boundary. [Discovery](../../input/configuration/descriptor_discovery.py) reads `descriptor.py` under the installed `modules/infrastructure/`, `modules/software/` and `modules/benchmarks/` packages. A `ModuleDescriptor` declares kind, name, software role where applicable, capabilities, requirements and pure hooks for options, placement, actions and images as applicable. Reject missing or duplicate registrations. A workload supplied by a project remains data for an installed benchmark. YAML cannot supply executable plugins, add dependency edges or grant capabilities.

Infrastructure owns VM identity and the `tier` and `cluster` tags. Software may derive `role` and module tags deterministically inside its own assignment. Only benchmark metadata takes optional namespaced tags. Keep it separate from resource tags. Never let a benchmark overwrite `role`. Select at most one orchestrator. Retain software-free infrastructure and explicit add-ons. This makes installation choices and owners inspectable without implicit injection.

## Assignment and dependencies

1. Match each software selector against base tags. A `match` is exact equality on every key. Software `any_of` unions those clauses. Every clause must match at least one VM. No negation, ranges, regexes or implicit topology expansion. Sort VM IDs and preserve the original selection form.
2. Apply software placement to its own VMs only, using the original resources as input. Reject writes to reserved base keys or conflicting values. Only then resolve the benchmark’s single `match`. For example, `role: worker` selects a derived worker assignment. Other software cannot assume that tag during its own selection.
3. [Canonicalize](../../input/configuration/selector_scope.py) sorted key/value pairs and sorted union clauses as JSON. `selector_id` uses `sel_` plus the first 12 hex digits of SHA-256. A one-clause union has a different identity from a plain match. Preserve full selector, resolved VM IDs and structured scopes (`vm` with `vm_id`, `cluster` with `cluster_id`, `selector` with `selector_id`) in the lock. Use concrete IDs, scope and violated rule in conflict diagnostics.
4. [Resolve requirements](../../input/configuration/module_dependencies.py) against explicitly selected providers, infrastructure before software before benchmark. Reject a missing provider, self-dependence without another provider and unresolved cycles. Bind ready providers deterministically. Among dependency-ready software actions prefer the orchestrator and then instance ID. YAML order grants no privilege.

| Capability scope | Meaning |
| --- | --- |
| `experiment` | One selected provider anywhere in the experiment. |
| `assignment` | One provider overlapping the consumer’s assigned VMs. Enforce any stronger equality or cardinality in the module, as for Knative’s complete Kubernetes assignment. |
| `participants` | Cover **every** VM matching the requirement with selected providers. A benchmark can include these bound participants in its invocation, for example endpoint publishers alongside selected subscribers. |

These requirement scopes differ from lock identities. Presence of an endpoint provider on one endpoint can satisfy the general placement check. A procedure needing all publishers must validate full participant coverage. Preserve conflict and exclusivity tests from the legacy adapter during [cutover](configuration_restructuring_design.md#71-br23-configuration-and-module-cutover). The descriptor alone does not carry every legacy conflict rule.

## Runtime contract

The old `resource_manager.start`, `PlanEntry` and broad inventory adapter still have transitional consumers. Do not copy their groups or dispatch tables into a new module.

- **Plan.** Return a tuple of `PlaybookAction` for software or `ModuleInvocation` for infrastructure and benchmarks. Exactly one invocation coordinates a benchmark, even with multiple components. Core stamps owner identity, checks repository-relative playbooks, freezes arguments and rejects empty, duplicate or out-of-scope VM targets. Only a benchmark can cite a bound participant capability. Check pinned image owners, roles, targets and alias collisions across phases before staging.
- **Bind.** Load selected software and benchmark runtimes from the trusted package matching the descriptor. Perform pure preflight against the resolved plan. Keep QEMU-specific deployment in its provider. The current coordinator still has explicit route and topology checks. Successful discovery alone cannot establish executable support.
- **Install.** A `SoftwareRuntime` supplies `preflight`, `base_recipe` and `prepare`. [Software execution](../../modules/software/phase_execution.py) binds actual guests, private scratch, managed Python, staged images, forwards and pinned SSH. Each module prepares inventories and an `after_action` check. Admit **all** inventories before any playbook. Run actions in plan order against exact aliases. A wider assigned read set never permits widening the playbook targets. Verify real services, versions, assets and placement after installation.
- **Retain.** The optional `verify_retained` checks authenticated predecessor evidence against unchanged live software. It receives no staged-image authority. Fail on missing proof or drift. A verifier must not pull, reinstall or repair.
- **Measure.** A `BenchmarkRuntime` binds a procedure ID to `preflight`, `run_benchmark` and `finalize_result`. Keep participant ownership, verified cleanup and [portable measurements](runtime_execution_pipeline.md#br23-benchmark-procedure-and-results) in the procedure contract.

## Extend an endpoint benchmark

For a new container or command, try the [external workload example](../guides/developer_walkthrough.md#run-an-external-program) first. Change the pinned image and non-secret argument vector in YAML. Write a new benchmark module when you need a different execution or measurement procedure. Keep study-specific case selection and plots in the project.

1. Choose a unique Python package name under `modules/benchmarks/`. In `descriptor.py` export `DESCRIPTOR` with that name and `ModuleKind.BENCHMARK`. Use the same name as `benchmark.type` in YAML. The instance `id` identifies this selection. The [ordinary workload descriptor](../../modules/benchmarks/ordinary_workload/descriptor.py) resolves its options, requests `capability.endpoint_runtime` on the assignment and restricts its invocation and pinned workload image to one endpoint.
2. Import `BenchmarkRuntime` from `modules.runtime_dispatch`. In the same package export `RUNTIME = BenchmarkRuntime(name, preflight, run_benchmark, finalize_result)` from `runtime.py`. Follow the [working procedure](../../modules/benchmarks/ordinary_workload/runtime.py) from `_planned_scope` through guest binding, execution, cleanup and finalization. Use your own type consistently in the scope check, ownership labels, measurement and final result. Bind only the planned resources. Verify cleanup on failure as well as success.
3. Select the new type in a private copy of the example. [Plan offline](../guides/developer_walkthrough.md#plan-two-vms-offline) and check the target guest, image, capability provider and lock replay. Exercise the new behavior in a test. Then run the supported topology through the ordinary CLI on an admitted host and inspect the result and teardown.

For a software add-on, follow [endpoint runtime](../../modules/software/endpoint_runtime) for the action and inventory handoff and [software dispatch tests](../../tests/unit/test_software_runtime_dispatch.py) for binding. Infrastructure has a separate provider contract. The current CLI supports QEMU and checks the requested route before effects. Discovering a descriptor does not add a provider implementation.

## Extension checks

The [discovery test](../../tests/unit/test_resolved_experiment.py) adds and removes descriptors for all three kinds without editing core code. The [benchmark dispatch fixture](../../tests/unit/test_runtime_dispatch.py) shows a new binding and preflight with deliberately inert execution handlers. Use the [ordinary workload tests](../../tests/unit/test_ordinary_workload.py) for placement, image and replay and the [scoped tests](../../tests/unit/test_scoped_ordinary_workload.py) for success, failure and cleanup with simulated guest commands.

```sh
python3 -m unittest tests.unit.test_resolved_experiment.ModuleDiscoveryTests \
    tests.unit.test_software_runtime_dispatch tests.unit.test_runtime_dispatch \
    tests.unit.test_ordinary_workload tests.unit.test_scoped_ordinary_workload
```

Cover relevant failure paths in the new module. For example, reject a missing capability or out-of-scope target before provisioning and stop on changed native identity. See the [testing strategy](../guides/operational_testing_strategy.md).
