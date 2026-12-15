# Inspect a retained VM

Use the [normal-user workflow](smoke_runner_isolation.md) on the recorded physical owner under the applicable authorization. Preserve CLI output and the exact invocation before any retry. For runner cases select the child and use [indexed full output](smoke_runner_isolation.md#inspect-a-result). A live discrepancy with the saved identities takes priority over the immediate failure.

## Match the guest

Compare `invocation.json`, `experiment_lock.json`, `phase_leg.json` or `retained_leg.json`, `deployment_state.json` where captured and the current `<base_path>/.continuum/state.json`. Inspect the reported benchmark `result.json` and native artifacts. Match expected owner, UUID, boot and both disk paths on the system connection. If guest receipts are missing, start with the actual domain inventory. Set `guest_uuid` to the recorded UUID before querying that domain.

```sh
virsh --connect qemu:///system list --all --uuid
virsh --connect qemu:///system dominfo "$guest_uuid"
virsh --connect qemu:///system domblklist "$guest_uuid" --details
virsh --connect qemu:///system domifaddr "$guest_uuid"
```

An address may be absent from libvirt. An IP or guest name alone never establishes identity. On a verified guest use available console diagnostics if authorized. Preserve unexpected state and stop before any cleanup.

## Use pinned SSH

The canonical CLI reports its invocation evidence directory. Successful guest Python observations in `python-vm-<id>.json` include the exact target login, IP and guest binding. `deployment_state.json`, when available, records deployment identities. Verbose CLI output also includes runtime target details. A failure before those receipts are written may require the host-side inspection below.

For a retained guest, use that run's runtime key and pinned host keys:

```sh
base_path=/path/to/recorded/runtime
target=recorded-login@recorded-ip
ssh -F /dev/null -o IdentitiesOnly=yes -o IdentityAgent=none \
    -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null \
    -o UpdateHostKeys=no -o VerifyHostKeyDNS=no -o ControlPath=none \
    -o "UserKnownHostsFile=$base_path/.continuum/ssh/known_hosts" \
    -i "$base_path/.continuum/ssh/id_rsa_continuum" "$target"
```

Set both variables to the recorded values before connecting. Retained observability runs also print their verified Grafana and Prometheus access commands.

## Check only the relevant service

| Symptom | Read-only checks inside the verified guest |
| --- | --- |
| Provisioning | Compare `uname -a`, `systemctl --failed`, relevant journals and guest addresses with cloud-init, `python-vm-<id>.json` and playbook output. |
| Cluster | On the control node use `kubectl get nodes -o wide` and `kubectl get pods -A`. Compare actual versions, owners, worker placement and readiness. Inspect `systemctl status kubelet` on kubelet guests. KubeEdge leaves ordinary kubelet stopped on edgecore guests. |
| Container | Match exact container IDs, Pod UIDs and pins to the native runtime. Use authorized Docker or CRI status and bounded logs. Check init failures, exit reasons and resource policy separately. |
| Network | Verify the actual interface, both routes and [traffic-control evidence](NETWORK.md). Netperf servers are temporary. Their absence after cleanup is expected. |
| Resume | Compare the [predecessor and attempt checks](../architecture/runtime_execution_pipeline.md#continuation-and-cleanup). Preserve original state and locks. Never start a replay to discover what happened. |

For a disk limit, compare the effective domain XML from `virsh --connect qemu:///system dumpxml "$guest_uuid"` with `storage_read_mbps` and `storage_write_mbps` in the selected cluster’s VM spec. Each positive unit is 1,000,000 bytes per second. Zero means unlimited. Use `lsblk` to identify the guest device. Configuration alone cannot establish throughput. Keep write benchmarks, remounts and cache changes out of routine diagnostics.

Record the first divergence, remaining uncertainty and verified cleanup or retention. Follow the [troubleshooting guide](ISSUES.md) before an authorized retry.
