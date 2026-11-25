# VM Debugging Runbook

This runbook describes how to inspect Continuum-managed VMs during failed operational smoke runs.

Use the normal-user commands and explicit retained-root/venv exports in `docs/smoke_runner_isolation.md`. Support status remains in `docs/release_certification_matrix.md`; active gates are `docs/rework_milestone_release_plan.md`. Preserve failures before any retry.

The intended order is:

1. read Continuum logs first,
2. inspect saved state and lock artifacts,
3. SSH into retained VMs when logs are not enough,
4. fall back to host-level `virsh` inspection on QEMU when guest receipts are missing.

## 1. When To Use This

Use this document when:

1. a smoke run fails after infrastructure has been created,
2. software installation is incomplete or inconsistent,
3. network-validation output looks wrong,
4. you need to compare VM state against Continuum logs before attempting a rerun.

Do not use this as the primary success path for tests. It is a debugging path.

## 2. First Places To Look

Start with artifacts that Continuum already writes:

1. captured CLI output and the reported invocation directory under the sibling `<base_path>-results/` directory or the selected `--output-dir`
2. invocation `invocation.json`, `experiment_lock.json` and `phase_leg.json` or `retained_leg.json` for phase-only runs
3. invocation `deployment_state.json` when saved, and current runtime state under `<base_path>/.continuum/state.json`
4. invocation `python-vm-<id>.json` guest observations and software output
5. invocation `network_validation.json` or `retained_network_validation.json` when required
6. the reported portable benchmark result bundle and its declared artifacts when the benchmark leg runs

## 3. Find The Guest And Use Pinned SSH

The canonical CLI reports its invocation evidence directory. Successful guest Python observations in `python-vm-<id>.json` include the exact target login, IP and guest binding; `deployment_state.json`, when available, records deployment identities. Verbose CLI output also includes runtime target details. A failure before those receipts are written may require the host-side inspection below.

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

## 4. QEMU Fallback When Guest Receipts Are Missing

If a run fails before guest receipts are available, use the host-side QEMU tooling on the recorded physical owner:

```bash
virsh --connect qemu:///system list --all
```

This shows which Continuum VMs are still running.

Useful follow-up commands:

```bash
virsh --connect qemu:///system domifaddr <vm-name>
virsh --connect qemu:///system console <vm-name>
```

`virsh --connect qemu:///system domifaddr` is often the fastest way to recover the guest IP when logs are not enough.

## 5. Minimal First-Pass Checks Inside A VM

Once you can reach a VM, start with low-cost checks.

General reachability:

```bash
ls
uname -a
systemctl --failed
```

Kubernetes smoke path:

```bash
kubectl get nodes -o wide
kubectl get pods -A
systemctl status kubelet
```

Container/runtime debugging:

```bash
docker ps -a
docker images
journalctl -u docker --no-pager | tail -n 100
```

Network-validation path:

```bash
tc qdisc show
tc class show dev ens2
pgrep netserver
```

## 6. How To Correlate VM State With Continuum Artifacts

Use these mappings:

1. log file:
   - command ordering,
   - Ansible/runtime failures,
   - phase transitions
2. experiment lock:
   - canonical normalized config,
   - planner snapshot,
   - source profile references
3. state file:
   - last completed phase,
   - persisted machine metadata,
   - SSH target lists

If VM reality and the saved state disagree, treat that as a higher-priority bug than the immediate phase failure.

## 7. Failure-Specific Guidance

Infrastructure failure after VM creation:

1. check the host log for provisioning step boundaries,
2. recover VM names with `virsh --connect qemu:///system list --all`,
3. verify guest reachability with SSH or `virsh --connect qemu:///system console`,
4. compare guest IPs to `state.json`.

Software failure:

1. check SSH access hints,
2. inspect platform services (`kubelet`, container runtime, control-plane pods),
3. run `kubectl get nodes -o wide` from the control node,
4. compare observed cluster membership against the smoke scenario topology.

Network-validation failure:

1. check `<base_path>/.continuum/logs/network_validation/netperf_results_*.ndjson`,
2. run `python3 scripts/test/verify_network_profiles.py --base-path <base_path>`,
3. inspect `tc` state inside the involved VMs,
4. verify that `netserver` is running.

Resume failure:

1. inspect `<base_path>/.continuum/state.json`,
2. confirm `phase_completed`,
3. compare the `resume_contract` hash/details with `<base_path>/.continuum/experiment_lock.yaml`,
4. compare provider/resource-manager identity in the state file with the current config,
5. only then inspect VMs directly.

Retained benchmark smoke failure:

1. keep the retained base path intact,
2. inspect benchmark stdout/stderr and `<base_path>/.continuum/logs/benchmark/`,
3. use `latest-result-summary` to select the exact result index, then `latest-result-tail` with `--full` for stdout, stderr and metadata as documented in `docs/smoke_runner_isolation.md`,
4. inspect state/lock and use standard SSH, systemctl, journalctl or kubectl on the exact affected host; no framework-owned diagnostic replay is provided,
5. rerun only the smallest relevant reviewed scenario after applying a fix.

## 8. Suggested Debugging Discipline

When a smoke run fails:

1. keep all artifacts,
2. inspect logs and state first,
3. inspect VMs second,
4. apply a concrete fix,
5. rerun the smallest relevant smoke path rather than the whole matrix.

The goal is to reduce expensive reruns that are based only on guesswork.

## 9. Disk throughput checks

Continuum YAML VM specs can constrain virtual disk throughput per cluster. The active keys live under `infrastructure.clusters[].resources.vms.spec`:

- `storage_read_mbps`
- `storage_write_mbps`

Both values are in MB/s. A value of `0.0` means unlimited, which is also the parser default when the key is omitted.

Example:

```yaml
infrastructure:
  clusters:
    - id: cloud-1
      tier: cloud
      resources:
        vms:
          count: 1
          spec:
            cores: 2
            memory_gb: 4
            storage_read_mbps: 100.0
            storage_write_mbps: 50.0
```

To verify behavior inside a retained VM, identify its target from the invocation's `python-vm-<id>.json` observation or `deployment_state.json`, then connect with the pinned SSH files described above. Then run a simple guest-side check:

```bash
sudo lsblk
sudo hdparm -Ttv /dev/vda1

sudo mkdir -p /tmp/continuum-disk-check
sudo mount /dev/vda1 /tmp/continuum-disk-check
sync
sudo sh -c 'echo 3 > /proc/sys/vm/drop_caches'
sudo dd if=/dev/zero of=/tmp/continuum-disk-check/temp oflag=direct bs=128k count=16k
sudo rm -f /tmp/continuum-disk-check/temp
sudo umount /tmp/continuum-disk-check
sudo rmdir /tmp/continuum-disk-check
```

Use this as a manual diagnostic only. It is not part of the cloud-safe static audit or the default smoke success contract.
