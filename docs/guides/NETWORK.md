# QEMU networking

Separate physical attachment from guest link emulation. Record the [host allocation](smoke_runner_isolation.md#canonical-multi-host-admission) and configure the actual `provider.config.bridge`, `gateway` and `ip` values. Check the existing libvirt network, interface addresses, routes, guest and base ranges on every owner. Cross-host guests need a working path between owners. The local default bridge may be isolated.

```sh
virsh --connect qemu:///system net-list --all
ip address show
ip route show
```

Check coordinator reservations, live inventory, ARP and ping before launch. A silent address can still be occupied. Stop on conflict. If attachment, forwarding, firewall or bridge netfilter policy prevents connectivity, preserve the observations and involve the operator. Do not repair shared host networking from a test or bypass it with fictitious profile values.

## Verify the intended link

1. Read the [static profile and pair fields](configuration_reference.md#describe-vms-and-links) or [replay declarations](configuration_reference.md#br23-replay-trace-declarations). Verify the resolved VM IDs, allocation and both traffic directions. Zero delay can still require route evidence.
2. [Fresh link setup](../../modules/infrastructure/qemu/directed_links.py) discovers the actual guest interfaces. It requires a stock root qdisc (`fq_codel`, `pfifo_fast` or `noqueue`) before applying commands. On failure preserve the original state. Never flush an unexpected qdisc. Inspect `ip route get <peer-ip>`, `tc -j qdisc show dev <interface>`, classes and filters through [pinned SSH](vm_debugging_runbook.md).
3. Inspect the invocation’s `network_validation.json` for allocations, guest bindings, links, interfaces, commands, raw traffic control and requested netperf measurements. Compare the observed policy and measured direction, rate and latency to the plan. A complete capture with `effective_tc_comparison: not_performed` alone cannot establish equivalence. The [retained path](../architecture/runtime_execution_pipeline.md#continuation-and-cleanup) checks unchanged observations without reapplying policy.
4. For replay verify `replay_validation.json`, trace identity, management bypass, finite probes where required and cleanup. Read [the study protocol](../projects/cellular-network.md). A run without the finite check cannot establish that qualification.

Historical network runs can instead carry `netperf_results_*.ndjson`. Use `python3 scripts/test/verify_network_profiles.py --base-path <base_path>` for those logs. Above 100 Mbps, a positive finite throughput check leaves rate fidelity unresolved. Record actual versions and results.
