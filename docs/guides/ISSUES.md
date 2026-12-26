# Troubleshooting a run

Preserve the exact CLI output and the reported invocation directory. Identify the last successful [phase and receipt](../architecture/runtime_execution_pipeline.md). For runner cases select the exact child and result index using [summary and full tail](smoke_runner_isolation.md#scenarios-and-retained-results). Compare observed identities to the lock and immutable state snapshot before connecting to a retained machine. Use the [VM runbook](vm_debugging_runbook.md) for read-only inspection.

## Provisioning or teardown

**Domain already exists or reappears.** The system libvirt connection matters. On node2 a bare `virsh` used the empty session connection while guests remained on `qemu:///system`. Inspect the latter on every physical owner. Check the actual UUID, both disks, workspace, login, name and concurrent inventory. A name suffix or private directory alone cannot prove ownership. The ordinary CLI refuses same-account reclaim candidates even across workspaces. During teardown it rechecks the owner, name and disks of each bound transient UUID before stopping it and confirms that the UUID is gone. Protect retained allocations before retrying.

**Guest remains after requested deletion.** Check the delete policy and each owner’s result. Preserve state, logs, XML, disk references and unrelated inventory. Verify absence on the original connection after authorized scoped cleanup. Stop on uncertainty. A dropped guard or closed local SSH process leaves the remote outcome unknown. [Failure evidence](../development/rework_release_handoff.md#provisioning-and-teardown)

**Access denied.** Check the actual login, groups, `/dev/kvm` and every parent of the allocated base path with `namei -l`. Libvirt needs traversal. A private output root and a traversable [dedicated runtime root](developer_walkthrough.md#diagnose-a-runtime-directory-refusal) serve different purposes. Inspect numeric ownership and ACLs before considering the [cache rules](../architecture/qemu_cache_contract.md). Never use blanket permission repair or run the framework as root.

**Insufficient pinning capacity.** Compare admitted representative physical cores on each owner with requested vCPUs. Check effective host cpusets, observed vCPU masks and live quota/period. A generated XML file alone cannot prove enforcement.

**SSH timeout.** The normal QEMU runtime checks preseeded host keys under a shared 600-second fresh guest deadline and uses shorter retained checks. Verify exact guest identity, boot state, address, [bridge and route](NETWORK.md). A banner or an unauthenticated scan supplies no replacement trust. Do not repair keys or start another mutation after an ambiguous failure.

## Installation and images

- **Ansible stalled.** Inspect the last task, actual interpreter and wrapper receipts, managed temporary directories and VM reachability. Compare DNS, outbound repository access and exact package versions from the affected guest. Preserve any uncertain Python installation and its incoming locator. Do not retry by changing privileges.
- **Pull failed.** Compare immutable source, staged alias, loopback authority, SSH forwarding target and runtime-specific trust configuration. An HTTP response to an HTTPS client can indicate a protocol mismatch. Check the actual guest registry path before changing anything. External sources retain TLS requirements. Verify namespace and port against the lock. Avoid service restarts and firewall changes on shared hosts.
- **Kubernetes is Ready but the application is not.** Inspect Pod owner, UID, conditions, waiting reasons, events and native container IDs. Check the advertised route separately. An ingress listener returning 404 can still have no working function route. [Knative checks](configuration_reference.md#br23-knative-development-inputs)

## Workload or continuation

For the [single-worker MQTT procedure](../../modules/benchmarks/image_classification/runtime.py), a running Pod and its ready, unrestarted subscriber must also show the broker subscription and enough distinct prepared worker processes. The readiness budget is 300 seconds. The Job and publishers share a completion deadline derived from readiness plus configured duration plus 180 seconds. Check Job identity and exit, exact publisher names, labels, image and container IDs, raw logs, samples and counts. Keep timing exclusions visible. Other procedures have their own bounds.

The older [application adapter](https://github.com/atlarge-research/continuum/blob/7b06ec30b43abdfdf4ca3815c62c9ee6333e788e/application/runtime_helpers.py) used a separate `worker_ready_timeout_seconds` and bounded Pod-event diagnostics. Attribute old timeout reports to their actual implementation. Timed commands can preserve partial output. Local reaping cannot guarantee a remote process stopped.

For a refusal before a resumed leg, inspect the [resume fingerprint](../architecture/configuration_restructuring_design.md#lock-and-replay), successful predecessor, deployment state, attempt receipts and live bindings. Preserve discrepancies as evidence. Never rewrite a lock, manufacture a completion marker or retry an uncertain mutation. After diagnosing a concrete cause, exercise the smallest relevant test under the applicable approval. Use a fresh deployment for incompatible inputs.
