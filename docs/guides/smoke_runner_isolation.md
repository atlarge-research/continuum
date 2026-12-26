# Normal-user QEMU host workflow

Use this guide on authorized physical hosts only. Running repository code with libvirt, KVM or Docker access is high trust. Follow [standing MCS conditions](../../AGENTS.md#mcs-physical-validation), [privilege boundaries](agent_sudo_boundaries.md) and [release policy](../development/rework_milestone_release_plan.md).

## Setup and verification

Run from the live reviewed checkout as a normal user. The operator provides system libvirt, read/write KVM access, `virsh`, QEMU and cloud-image tools, ACL tools, networking, SSH and a suitable Python. The separate smoke account, installed wrappers and dedicated checkout sync are retired.

The defaults are `$HOME/continuum_smoke` and `$HOME/venvs/continuum/bin/python3`. Use canonical absolute HOME and runtime paths. Set `CONTINUUM_SMOKE_BASE_ROOT` and `CONTINUUM_SMOKE_PYTHON` explicitly when using a nondefault root or launcher. Preserve those values for inspection. Historical node4 evidence used `/mnt/sdc/continuum_smoke` and `/home/matthijs/venvs/continuum/bin/python3`. The node3 retained root was `/mnt/sdb/continuum_smoke`. Those are evidence locators, never default allocations for new work.

A private home can prevent the system QEMU service from opening a disk under the default root. Use an explicit runtime root on dedicated local storage outside that home. Leave the home closed and keep the launcher and results private. If the login supplies a trailing slash in `HOME`, remove it in the launch environment only.

```sh
sh scripts/test/setup_agent_host.sh show-config
```

For a **new default environment** only, use the commands below. The bootstrap defaults to `/usr/bin/python3.12` and accepts another existing absolute Python 3.12 path. Creation refuses an existing destination and does not install host packages.

```sh
CONTINUUM_BOOTSTRAP_PYTHON=/usr/bin/python3.12 sh scripts/test/setup_agent_host.sh create-venv
. "$HOME/venvs/continuum/bin/activate"
python3 -m pip install -r requirements.txt
```

### Install the Ansible collections

For live runs activate your controller environment, including one created in the [walkthrough](developer_walkthrough.md#prepare-python). Install any missing [pinned collections](../../collections/requirements.yml) and check the versions visible to that login.

```sh
ansible-galaxy collection install -r collections/requirements.yml
ansible-galaxy collection list
```

Install `requirements-dev.txt` for development tooling. Preserve the matching freeze for historical evidence. For a nondefault environment export `CONTINUUM_SMOKE_PYTHON="$VIRTUAL_ENV/bin/python3"`. Run `sh scripts/test/setup_agent_host.sh verify` with the selected environment. It checks Python 3.12, KVM, libvirt and required host commands without creating a runner workspace or starting guests. Check the collection versions separately. The runner’s `check-prereqs` only looks for commands. Guest traffic control and pinned image availability are verified during the actual workflow. Retained result inspection can use the recorded launcher.

The controller needs Python 3.12, ansible-core 2.21.6 and both required collections. Local physical inventory uses the current qualified executable, remote physical hosts use `/usr/bin/python3` in Core’s 3.9–3.14 range. Admission binds UID, machine and boot identity, executable and Core bytes, environment, OpenSSL and CA paths and hashes. A normal-user Core command and certificate-verified HTTPS HEAD qualify the configured Ubuntu image origin. Core `get_url` runs in check mode without credentials or body transfer. The final recap must show both tasks succeeded on `physical` with no skips or failures. Recheck under the account guard within 300 seconds and certificate validity before workspace creation. Direct QEMU starts check before keys or staging. Exact-owned cleanup remains available after later failure.

The runner sanitizes the environment and pins Core’s default stdout callback with YAML formatting. Physical tasks need no Python-APT ABI. Managed guest Python and actual package installation require separate proof. Ubuntu 22.04 is the physical merge baseline. Verify selected workflows after the [node4 maintenance checkpoint](../development/rework_milestone_release_plan.md#3-core-versus-modules). [Ansible support matrix](https://docs.ansible.com/projects/ansible/latest/reference_appendices/release_and_maintenance.html#ansible-core-support-matrix)

### Canonical multi-host admission

For remote workers verify each physical host key fingerprint through the console or administrator. Enroll the verified key under the exact configured hostname or IP in the operator’s OpenSSH known-hosts file (normally `~/.ssh/known_hosts`). Reverify after a rebuild or rotation. [Worker connections](../../infrastructure/machine.py) require strict checking and fresh sessions. File transfers need an OpenSSH SFTP client on the coordinator and an SFTP subsystem on each worker. The prerequisite probe and physical plays use the operator’s SSH trust, strict host checking, fresh connections and no Ansible privilege escalation. The coordinator opens guest connections and keeps the guest SSH client private key locally. Each worker receives seeds for its own guests and bases, with the authorized client public key and distinct SSH host identities.

For each owner, the runtime root and its parents must be trusted directories owned by root or the operator. Require exclusive operator control of the root. A direct, trusted disk alias on a worker must also pass the checks along the resolved path. The ordinary path check accepts traversal for others. That mode alone neither protects files at known paths nor proves effective service access under an ACL.

For private VM storage the operator can preauthorize traversal on dedicated directories with mode `0710` and exactly `user::rwx,user:<uid>:--x,group::---,mask::--x,other::---`, without default entries. Use the local numeric UID from `id -u libvirt-qemu`. For example, on a newly allocated empty directory with no inherited ACL, use the following command only when authorized.

```sh
uid=$(id -u libvirt-qemu) && setfacl --set "u::rwx,u:$uid:--x,g::---,m::--x,o::---" -- "$runtime"
```

Never use this grant on a personal home. The service needs the VM disks, backing files and cloud-init media, which can contain guest credentials. Keep unrelated data outside its reach and protect other children of the storage directory. Continuum checks existing parents without changing their permissions. Use `umask 077` for private trial files. Continuum applies the same traversal ACL to new `.continuum` and `images` directories. Existing admitted caches keep their permissions.

New OS and classroom backing files grant read access. New writable base and guest disks and their cloud-init media grant read and write access to the owner and `libvirt-qemu`. An explicit operator read entry preserves access when libvirt changes the owner. Check numeric ACLs with `getfacl -n` because the group mode bits reflect the ACL mask. The owning group and other users receive no access from these grants.

1. Record the full source revision and clean status, physical hosts, exclusive roots, live inventory, protected guest identities and coordinator-assigned workload and base ranges. Check inventory, ARP and ping across the shared network. Silent addresses still need clearance. See [network checks](NETWORK.md). Run one invocation per Unix account per host across **all** workspaces. Fresh admission refuses same-account reclaim candidates and protected name or disk collisions. Preserve retained guests before new work.
2. Use `provider.config.external_physical_machines` for ordered authenticated worker logins. Optional `placement` maps every VM ID string to `local` or an exact worker entry. Every configured owner must receive guests. Use the same login and configured absolute workspace spelling across owners. Numeric UIDs may differ. Resolve storage aliases on their actual owners. Never change shared mounts to force identical physical paths.
3. The coordinator derives fresh workload and base reservations or retained workload-only reservations. It observes UID, machine identity, libvirt service UID and resolved root per owner, records `invocation.json` and rechecks under guard. Preserve the venv invocation path separately from executable/hash. Use the [dedicated cache policy](../architecture/qemu_cache_contract.md) and a separate private result root.
4. Hold local account exclusion and foreground SSH lock connections through phase transitions. A dropped connection can leave remote work running. Verify before further mutations. Cleanup attempts every owner independently and targets only exact UUIDs, disks and owned seeds on the correct host. Report uncertainty. The public `guest_known_hosts` snapshot survives normal teardown. Retained admission checks current owners and exact live guests.
5. For `cpu_pin`, require enough admitted per-owner representative physical cores before creation. Verify effective singleton masks before phase effects and on final and retained checks. Use `virsh schedinfo --live` on the exact UUID and compare positive per-vCPU quota and period with generator policy. Preserve native fields and private `cpu_affinity.jsonl` including failures. Stop on malformed observations or drift. These point checks exclude base guests, unpinned runs, unlimited quotas, ancestor caps, exclusive CPU claims and continuous enforcement.

### Planning physical runs on MCS

Prefer node4 for coordination, observation and offline work. Consider nodes 1–3 and 6–9 for execution. Each independent invocation needs a separate CLI host with the pinned environment, collections and guest inputs. Remote workers need supported system Python and authenticated SSH and file transfer. Verify tools, bridge, MTU, routes and clock on each host, plus Docker and registry inputs where used.

Qualify the workflow on the intended guest release. Start with DNS, package setup, SSH and teardown. Check Kubernetes, bidirectional Netperf, benchmark, registry cleanup and resume as needed. Recheck existing workloads, CPU model, physical cores, SMT, memory pressure, space and inodes. A quiet sample alone cannot establish availability. Use approved local storage such as a private allocation on `/mnt/sdb`, `/mnt/sdc` or `/home/shared`. Protect personal homes and shared mounts.

Run independent cases across projects in parallel when safe, including measurements. Use disjoint CLI and worker hosts, private paths and separate ports. Reserve guest and base ranges together and check them across all eight hosts. Admit each member before launch. Hold allocations through verified outcomes, teardown and fresh network and inventory checks. Preserve other workloads when investigating a failure.

Keep direct comparisons on the same hardware or separate results by host and state when scaling also changes hardware. Check shared network and storage load. Serialize dependent work, cases with relevant contention, explicit serial protocols and [candidate passes](#candidate-evidence). Investigate interference on concrete indications. Use necessary runs to measure elapsed time and overlap, including setup and cleanup. Report time saved only with a comparable baseline and state exclusions.

Reuse valid evidence, inputs and [isolated caches](../architecture/qemu_cache_contract.md) when conditions and protocol permit. Keep fresh keys, overlays, state and results separate. Automate repeated safeguards in development tooling and continue independent implementation during long runs.

### Managed guest Python

Use [python_bootstrap.py](../../modules/infrastructure/qemu/python_bootstrap.py) on the held allocation. The pinned runtime was built for Focal. Its [guest qualification](../development/rework_release_handoff.md#provisioning-and-teardown) on selected Focal and Jammy images is distinct from the host baseline. Verify live services and package tasks on each selected cohort. A local relocation test alone cannot qualify guest SSH, become, ELF or APT behavior.

Supply the archive and manifest as `provider.config.tools.guest_python_bundle` and `guest_python_manifest`. `prepare_bundle` verifies and freezes both inputs before transport. The base recipe fingerprints `continuum_guest_python_artifact_sha256`, `continuum_guest_python_manifest_sha256`, `continuum_guest_python_wrapper_sha256` and `continuum_guest_python_wrapper_mode`. Leave these coordinator-owned values untouched. Check [cache reuse limits](../architecture/qemu_cache_contract.md).

| Event | Required identity and failure behavior |
| --- | --- |
| Bootstrap | Under pinned SSH and actual guest login, check each base before its first Ansible module and each fresh clone before publishing infrastructure state. Recheck uploaded hashes and install under `/home/<guest-login>/.continuum/python/<archive-sha256>/`. Keep base names and slots separate from workload VM IDs. |
| Readiness | Use the fixed `0700` `ansible-python` wrapper with `-I -B`, no Python/loader overrides and the required playbook environment. Verify exact members, wrapper bytes, fresh interpreter, both APT extensions with `RTLD_NOW`, process maps and hashes, then scan again and verify guest and boot before publishing readiness. |
| Retained use | `verify_guest` reads the installation before resumed software mutation. Reject incomplete or changed members, wrapper or marker, and retained incoming directories. Preserve the prior lock, state and attempts. Recovery requires separate authority. |
| Evidence | Each success preserves `python-base-<name>.json` or `python-vm-<id>.json` including login, boot, UID, interpreter, wrapper, mapped files and applicable VM, UUID and disk bindings. Validate exact typed installations for all action VMs. Admit all inventories without nested `ansible_*` overrides before injecting `ansible_python_interpreter`. |
| Failure | Keep partial successes. Inspect `PythonBootstrapError` or cancellation notes for target, incoming locator and `effects_uncertain=True`. Assume uncertainty for unexpected bootstrap exceptions. A disconnected upload or mutation may continue remotely. Only successful bootstrap removes its own incoming files. Preserve the rest for authorized recovery. |

#### Bundle identity

The admitted archive SHA-256 is `b1bf05407a008b767d52014b4a17b4da2cba1c7339e2e086ca57c525de470976`. The member-manifest SHA-256 is `b47a8a4cc95eab881a7c3008813f24f160679a732673d5ec804a1593e215868e`. The archive contains 4,740 members and 101,149,117 regular-file bytes. An operator supplies the archive and manifest at local paths. `prepare_bundle(archive_path, manifest_path)` checks both fixed pins, validates manifest paths and expansion limits and freezes the bytes before transport. The guest verifies both uploads and checks every member during extraction. When changing pins, verify the pair together before use. A mismatch between two newly pinned files can surface at guest extraction. Cold-build equivalence requires separate evidence.

Use [SCOPE](../development/rework_release_handoff.md) `host-python-bundle/` for the retained copy. The archive is `bundle/python312-focal-apt-1.tar.gz` and its manifest is `bundle/member-manifest.json`. `preservation-receipt.json`, SHA-256 `fd58c4619e8a93157dfa157e7125f5bb6c637f465ad633f10e6b89cda7415a6f`, maps the original paths to 164 retained files with verified hashes. `bundle/bundle-receipt.json`, SHA-256 `3b2c007d420fe92aa1717fd85a2f21988f1dec9b96cb6b85d3f4a135f2bf894d`, retains build, packaging and relocated import evidence. The additive `bundle/bundle-provenance-addendum.json`, SHA-256 `4fc6fc0ee1ad9acc68c2c0c42a55d38bcd63a620dfda0c3af4e75ee71c71931b`, supplies the precise standalone-distribution attribution and preserves earlier receipts. Access requires authorization to the private evidence root. Publication requires separate approval.

The interpreter binary is Astral's third-party `python-build-standalone` distribution of CPython 3.12.16, release `20261026`, asset `cpython-3.12.16+20261026-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz`, SHA-256 `ce4f6d0a6cfdb3bed6e44c2f9affd85943c76a42e25ad3a259002f31d6fb8a20`. The recorded binary authority is Astral's release. Independent source builds and python.org binaries require their own provenance. The unchanged Focal Python-APT source is `2.0.1ubuntu0.20.04.1`, compiled against extracted `libapt-pkg-dev`/`libapt-pkg6.0` `2.0.11`. Public pre-ESM source attribution is recorded in the source receipt. The extensions use literal `$ORIGIN/../..` RUNPATH to the private libapt under `python/lib`. Transitive system libraries remain OS dependencies. Two compilation passes and two packaging passes matched on the same recorded host/environment. That evidence applies to those passes on that host and environment. Hermetic or independent-host reproducibility requires separate qualification. [Standalone release](https://github.com/astral-sh/python-build-standalone/releases/tag/20261026) · [Focal source](https://launchpad.net/ubuntu/+source/python-apt/2.0.1ubuntu0.20.04.1)

#### Rebuild from local inputs

To reproduce the pair, use a separate x86-64 Ubuntu 20.04 build environment. The recorded toolchain has `gcc-9` 9.4.0-1ubuntu1~20.04.2, `g++-7` and `libstdc++-7-dev` 7.5.0-6ubuntu2, `binutils` 2.34-6ubuntu1.11, `libc6-dev` 2.31-0ubuntu9.18, `zlib1g-dev` 1:1.2.11.dfsg-2ubuntu1.5 and `dpkg` 1.19.7ubuntu3.2. Run the [builder](../../modules/infrastructure/qemu/build_guest_python.py) as a normal user from the checkout using Python 3.12.16 with runtime zlib 1.3.2. The invoking interpreter also needs `PyYAML==6.0.3` from [requirements.txt](../../requirements.txt) to load the shared bundle verifier. Use the prepared project environment or include that package in the build environment. Guest and physical host selection stay unchanged.

Use the preserved `host-python-bundle/inputs/` or stage the five recorded inputs in a private directory. Name the [Astral archive](https://github.com/astral-sh/python-build-standalone/releases/download/20261026/cpython-3.12.16%2B20261026-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz) `python312.tar.gz`. Keep the original filenames of the [Python-APT source](https://archive.ubuntu.com/ubuntu/pool/main/p/python-apt/python-apt_2.0.1ubuntu0.20.04.1.tar.xz), [libapt headers](https://archive.ubuntu.com/ubuntu/pool/main/a/apt/libapt-pkg-dev_2.0.11_amd64.deb), [libapt library](https://archive.ubuntu.com/ubuntu/pool/main/a/apt/libapt-pkg6.0_2.0.11_amd64.deb) and [setuptools wheel](https://files.pythonhosted.org/packages/a3/dc/17031897dae0efacfea57dfd3a82fdd2a2aeb58e0ff71b77b87e44edc772/setuptools-80.9.0-py3-none-any.whl). The builder checks every size and SHA-256 before extraction or execution. It uses local files only. A changed input or toolchain can prevent an exact match. Keep the approved pins. Set `inputs` to that directory and `output` to a new directory under a private parent.

```sh
python3 -m modules.infrastructure.qemu.build_guest_python "$inputs" "$output"
```

GCC 7 embeds one header path in both extensions. A temporary header copy uses `#line` to reproduce that diagnostic without accessing the original build directory or modifying the installed headers. The command checks the resulting pair with `prepare_bundle` before writing either file. On success copy the two printed paths into the private environment’s `provider.config.tools`. Preserve any partial output on failure and use a fresh destination for a retry.

## Scenarios and retained results

The [six-input manifest](../../scripts/test/test_manifest.json.example) maps selected public experiment paths to private operator copies. Keep all six keys for `operational_regression`. For the wrapper scenario `benchmark_k8s_resume`, keep only the three benchmark entries. It runs the Python suite `--suite benchmark_smoke`. The [standalone CLI walkthrough](developer_walkthrough.md#resume-image-classification) needs no runner manifest. Replace each `experiment` locator with a canonical absolute path. The manifest allows only `include`, `exclude` and `experiments`, and each mapping accepts exactly `experiment`. The runner rejects missing mappings and mappings back to the public template. Review each selected copy before starting. The operational profiles retain the selected Focal guests even on a Jammy physical host. The [Kubernetes](../../configs/profiles/software/k8s.yaml) and [Kubernetes with endpoints](../../configs/profiles/software/k8s-endpoint-runtime.yaml) profiles include the seven stock pins and Flannel manifest hash. Keep them intact in private copies. Verify the two [Flannel pins and source manifest](../../modules/software/kubernetes/runtime_assets.py). Supply the managed Python bundle and manifest everywhere and include `regctl` and `flannel_manifest` only where consumed. The [shell wrapper](../../scripts/test/run_smoke_host.sh) uses the [same case list](../../scripts/test/support/scenarios.py) as the runner and saved-result reader. Each child rechecks its own runtime paths. Interrupting a matrix with `SIGINT` or `SIGTERM` requests cancellation of the current child and waits for it to exit. The [Python runner](../../scripts/test/run_tests.py) checks mappings, composition, consumed inputs, output paths and retained compatibility for its own selections before execution. A later child can still fail after earlier guests have run.

Precreate an empty, dedicated owner-controlled workspace for each child on every assigned host. Keep each sibling results path separate and private. Use the actual absolute base root selected above. The wrapper’s `--base-path` and `--delete-on-exit` are [assertions on composed inputs](../../scripts/test/support/e2e_utils.py). Set `provider.config` in the private environment profiles to match them.

| Manifest input | `base_path` under the selected root | `delete_on_exit` for this pass |
| --- | --- | --- |
| `infra_one_vm` | `infra_one_vm` | true |
| `software_k8s_two_vm` | `software_k8s_two_vm` | true |
| `network_netperf_two_vm` | `network_netperf_two_vm` | true |
| Benchmark legs 01, 02, 03 | `benchmark_k8s_resume` shared across the three legs | false, false, true in order |

- Preserve benchmark, protocol, frequency, duration, topology, resources and phases. Change only profile references and approved immutable workload locators in the experiments. Keep software IDs, types, assignments and all effective options equivalent, including Kubernetes and Flannel pins. Keep provider policy except for admitted base, address, worker and placement inputs, the isolated port below and requested fresh teardown. Supply the actual physical bridge/gateway where the selection leaves it open. Preserve explicit constraints and logical networking. Consumed tools must have the verified identity.
- For both infrastructure-only cases keep the [empty software profile](../../configs/profiles/software/none.yaml). The other four need the selected Kubernetes or Kubernetes/endpoint cohort, explicit platform pins and the consumed Flannel manifest. The ordinary CLI needs no runner manifest.
- For the four cases with images, the private environment may supply `provider.config.registry_port` if the selection omits it and neither profile specifies `registry_namespace`. Choose a free loopback port from 1024 through 65535 on the coordinator and guests. The default is 5000. Use the same port for all three retained legs. Leave existing registries alone. A shared namespace requires separate authorization.
- In the [classification experiment](../../configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml), replace both `/REPLACE_WITH_PRIVATE_INPUT/` paths with your [private MQTT exports](../applications/image_classification.md#build-and-verify). The publisher and subscriber were built at `04a91ccd`. Keep both manifest and config digests. The runner requires local archives and compares each role with the selected YAML before launch and during replay. Keep 1 Hz offered for 30 seconds and all declared CPU and memory values. Verify acquisition, staging and actual workload identities. Public distribution is pending.

Use the selected live checkout after admission. The first three commands inspect the setup. The fourth runs VMs.

```sh
sh scripts/test/run_smoke_host.sh list-suites
sh scripts/test/run_smoke_host.sh check-prereqs --suite smoke
sh scripts/test/run_smoke_host.sh check-prereqs --suite benchmark_smoke
sh scripts/test/run_smoke_host.sh operational_regression --manifest /absolute/private/test-manifest.json
```

An operational pass produces **four fresh summaries for six executions**. Inspect `infra_one_vm`, `software_k8s_two_vm` and `network_netperf_two_vm` with verified teardown, then `benchmark_k8s_resume` with ordered infrastructure, software and benchmark entries sharing one deployment. The first two retain guests. The final leg requests verified teardown. The benchmark suite requires all three legs in order. Use the individual `benchmark_k8s_resume_infra`, `benchmark_k8s_resume_software` or `benchmark_k8s_resume_application` scenario only for an intentional single leg with its required state. Check each predecessor state hash against live state before launch and again under guard. Preserve the paired UUID and lock handoff. Failures, cancellations, name collisions, missing proof and uncertain cleanup stop the sequence. Use a fresh admitted allocation and evidence location for the next pass.

Replay old summaries with their original revision, paths and operator profiles. The empty software profile and the new [MQTT pins](../../configs/experiments/benchmark_smoke/03_application_k8s_image_classification.yaml) changed public YAML hashes. Use the original A3 exports for the older classification evidence.

### Standalone cases

Run `sh scripts/test/run_smoke_host.sh <suite> --manifest /absolute/private/case.json` after the same admission checks. Use a separate manifest mapping the linked repository path to a private experiment. Set its base to `$CONTINUUM_SMOKE_BASE_ROOT/<suite>` or the corresponding default. These cases are separate from the six operational inputs.

- `network_validation` uses [three tiers and 4G shaping](../../configs/experiments/network_validation/bench_net_4g.yaml). Keep the empty software profile, enable Netperf and check [native observations](NETWORK.md). Set `delete_on_exit: true` for teardown or explicitly plan for retained guests.
- `qemu_k8s_nobench_parity` uses the [four-guest monitoring case](../../configs/experiments/parity/qemu_k8s_nobench/09_kubernetes_nobench.yaml). Preserve its software pins and `delete_on_exit: false` for [health and forwarding checks](#observability-checks).

### Inspect a result

```sh
sh scripts/test/run_smoke_host.sh storage-report
sh scripts/test/run_smoke_host.sh latest-result-summary benchmark_k8s_resume
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume stdout 2 --full
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume stderr 2 --full
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume metadata 2 --full
```

Use `list-suites` for current suites. Historical scenario names remain inspectable. Select the child and one-based result index. Aggregates have no retained root. Benchmark aliases share the benchmark child. Tail accepts `<scenario> [stdout|stderr|metadata] [result-index] [--full]` with defaults stdout, index 1 and 120 lines. Keep `--full` last for complete bytes. The two lines headed `LATEST_RESULT=` and `ARTIFACT=` precede the stored bytes.

Select a result directory without symlinks or `..` after a missing component. The runner checks existing path components before launch and again before writing. A version 2 summary and its metadata point to one copy of each output stream. Resolve the indexed files relative to the summary’s parent. The [inspector](../../scripts/test/support/result_files.py) checks the selected stream’s SHA-256 or the matching metadata before printing its bytes. You can move the summary and its sibling directory together for inspection. Keep original input and invocation paths for native replay. Unversioned summaries use their original absolute paths and inline copies when available. Preserve partial files on failure. Never substitute arbitrary paths or newer files for earlier evidence.

For each successful [scoped guest play](../../infrastructure/ansible.py), check `PLAY RECAP` in the CLI’s indexed stderr. Expect one row per admitted alias for that play. `failed`, `unreachable` and `ignored` must be zero. Only base installation can accept a rescue, with a matching failed task on the same host. A new base retains each play’s full output in a private `base-play-*.json` file. A cache hit skips installation. The wrapper forwards `ANSIBLE_LOG_PATH` to the runner, but guest plays clear inherited `ANSIBLE_` variables. An empty external log proves nothing about host outcomes. Record gaps in older results and use [VM diagnostics](vm_debugging_runbook.md) for missing observations.

Inspect an existing summary with `sh scripts/test/run_smoke_host.sh release-artifact-audit /absolute/test_results_TIMESTAMP.json`. The [reader](../../scripts/test/check_results.py) verifies the indexed logs and metadata, public and executed inputs, recomputed locks, UUIDs, receipts, outcomes and cleanup. It checks fresh and retained link observations against their respective baselines, embedded finite replay, R03 offsets and classification samples where applicable. For one summary with all three stock benchmark legs, it also compares predecessor locks, state snapshots, guest identities, guarded attempts and the final teardown transaction. Reordered or repeated legs in a benchmark triple fail. Single results and partial summaries establish only their individual outcomes. The audit cannot verify an absent recap or observe live guest deletion.

### Candidate evidence

A saved result alone establishes no candidate status.

For [final acceptance](../development/rework_milestone_release_plan.md#5-exact-candidate-acceptance), keep one clean live checkout. Record the full revision, hosts, allocation, commands and dates. Run `scripts/test/run_cloud_static_audit.sh --extended` and keep its absolute JSON path. The latest extended audit reserves its filename before the first check. A new extended attempt supersedes it even if interrupted. Routine checks leave it eligible. Before any other live gate, complete two consecutive `operational_regression --manifest …` passes. Give each a fresh private `CONTINUUM_SMOKE_BASE_ROOT` and its own six experiment mappings and profiles. Match each case’s base path to its child directory. Keep both sets of inputs and tools unchanged for readback.

```sh
sh scripts/test/run_smoke_host.sh release-artifact-audit --candidate "$AUDIT" "$PASS_ONE" "$PASS_TWO"
```

Supply absolute paths in execution order. Each child workspace must contain exactly one runner summary. Keep its invocation directories in the sibling `<child>-results` directory. The wrapper assigns one pass ID. Each invocation records the latest extended report’s SHA-256 before launch and the source and time on both sides. The check requires the same clean, completed extended report for all twelve executions, eight summaries, twelve distinct current invocations, ordered observations, both retained chains and guarded teardown. An older runner, missing Git context or a changed source cannot qualify.

Review actual launch records for continuity, unrelated activity, Ansible recaps, guest inventories and cleanup. The checker cannot observe intervening work on other hosts. Keep failed attempts separately. Inspect the remaining [case requirements](../development/reproduction_inventory.md) independently and run [retained Knative](configuration_reference.md#seven-vm-retained-knative-release-case) last. Keep the frozen checkout unchanged.

### Observability checks

For the [observability assignment](configuration_reference.md#monitoring), the software role waits up to 20 minutes each for Grafana deployment availability and both replicas of `Prometheus/k8s` in `monitoring`. It checks Grafana `/api/health` (HTTP 200 and database `ok`) and Prometheus `/-/ready` (HTTP 200) through [port forwards](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_port-forward/) bound to `127.0.0.1` inside the controller guest. Each HTTP check uses a five-second socket timeout and at most thirteen attempts with five-second retry delays. Response reads and overhead mean this is not a total HTTP elapsed-time deadline. The existing runner timeout and owned-process cleanup bound the workflow. Success records the health responses and verifies the selected forwarding PID's UID and exact command. This proves readiness at that point. Check continued availability, scrape coverage and timing separately.

Forwarding runs inside the cloudcontroller guest under the playbook's become identity. The role reuses one exact same-UID process or starts a missing forward. Duplicates, identity changes and failed health checks fail without killing or restarting other processes. Guest logs append to `/var/log/continuum-observability/grafana-port-forward.log` and `/var/log/continuum-observability/prometheus-port-forward.log` with mode 0600 inside a 0700 directory. Failure output preserves the original error and bounded resource/pod/PID diagnostics plus the final 80 log lines. Inspect and preserve those logs before diagnosing a retry. An older reused forward may have no earlier log because the previous role discarded its output. Record the actual installed kube-prometheus checkout and Kubernetes versions. Historical evidence and the configured release branch do not establish their exact installed revisions.

For a retained deployment use the two [SSH commands](https://man.openbsd.org/ssh.1#L) printed by the CLI. They connect to the controller’s actual IP and forward ports 3000 and 9090 between the two loopback interfaces. Run the tunnels only on a trusted client. Other users on that client can reach local TCP listeners. Close the tunnels when finished.

The module also checks actual deployed manifests, placement, images and readiness within its own 300-second window. Verify recorded software and Kubernetes revisions, both SSH access hints, forward identity and health at the selected checkpoint. The no-benchmark case supplies no application outcome.

## Cache and retained state

QEMU decides reuse per owner and profile. The runner rejects `--rebuild-base-images`, `--use-cache` and their obsolete configuration settings. An empty `base_images_rebuilt` field cannot establish a hit. Preserve ready markers, peer metadata, current YAML and failed paths, ownership, modes and ACLs for [cache diagnosis](../architecture/qemu_cache_contract.md).

Keep failed state until diagnosis. Only with explicit authority to remove that exact child, preserve compact evidence outside the child root, identify excluded disks and show the exact target. Deletion requires the explicit confirmation flag:

```bash
sh scripts/test/run_smoke_host.sh prune-scenario benchmark_k8s_resume --yes-delete-retained-state
```

This removes the named child’s retained state, including disks. Never select an aggregate suite. Evidence excluded from a snapshot cannot be claimed as preserved.

## Artifact retention review

Review when a checkpoint closes, a workflow is superseded or storage pressure warrants cleanup. Classify by remaining dependencies and value. Keeping a result never certifies another revision.

| Disposition | Guideline |
| --- | --- |
| Keep | The minimum complete evidence supporting current claims. Active or hash-bound inputs. Useful unresolved failures. And unique historical material required by a paper, reproduction scope, audit or still-open human decision. Preserve the source, configuration, environment and limitations needed to interpret it. |
| Archive | Useful superseded milestones and unique historical failures that are no longer daily working material. Use the existing durable evidence location or reachable Git history for tracked text, and keep one canonical copy rather than repeated working copies. |
| Eligible for removal | Unused temporary checkouts, duplicate exports and staging, intermediate helper revisions, and obsolete run data with no retained claim, scope obligation or unique diagnostic value. Confirm their consumers are finished and required canonical copies are complete before selecting them for removal. |

Before removal, identify the exact paths and owner, check that no active workflow or retained evidence depends on them, and preserve the required reference closure or explicitly record retirement of the dependent claim. Do not leave kept receipts pointing to files silently deleted by cleanup. Record the batch decision and reason in the existing handoff or evidence index, not a new Markdown file for every artifact.

Keep temporary work in the existing [local workspaces](../rework_kickoff.md#private-results). Check dependencies even for files in `/tmp/`. Leave unrelated project and Codex data alone.

Preserve unrelated workloads and evidence. These rules authorize no automatic purge, deletion, account change or privilege repair. See [retired hosts and wrappers](agent_sudo_boundaries.md#completed-migration).
