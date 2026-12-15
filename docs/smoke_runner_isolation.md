# Normal-user QEMU host workflow

Use this guide on authorized physical hosts only. Running repository code with libvirt, KVM or Docker access is high trust. Follow [standing MCS conditions](../AGENTS.md#mcs-physical-validation), [privilege boundaries](agent_sudo_boundaries.md) and [release policy](rework_milestone_release_plan.md). Check factual claims in `docs/release_certification_matrix.md`.

## Setup and verification

Run from the live reviewed checkout as a normal user. The operator provides system libvirt, read/write KVM access, `virsh`, QEMU and cloud-image tools, ACL tools, networking, SSH and a suitable Python. Docker access for cache priming is a separate capability. The separate smoke account, installed wrappers and dedicated checkout sync are retired.

The defaults are `$HOME/continuum_smoke` and `$HOME/venvs/continuum/bin/python3`. Use canonical absolute HOME and runtime paths. Set `CONTINUUM_SMOKE_BASE_ROOT` and `CONTINUUM_SMOKE_PYTHON` explicitly when using a nondefault root or launcher. Preserve those values for inspection. Historical node4 evidence used `/mnt/sdc/continuum_smoke` and `/home/matthijs/venvs/continuum/bin/python3`. The node3 retained root was `/mnt/sdb/continuum_smoke`. Those are evidence locators, never default allocations for new work.

```sh
sh scripts/test/setup_agent_host.sh show-config
```

For a **new default environment** only, use the commands below. The bootstrap defaults to `/usr/bin/python3.12` and accepts another existing absolute Python 3.12 path. Creation refuses an existing destination and does not install host packages.

```sh
CONTINUUM_BOOTSTRAP_PYTHON=/usr/bin/python3.12 sh scripts/test/setup_agent_host.sh create-venv
"$HOME/venvs/continuum/bin/python3" -m pip install -r requirements.txt
"$HOME/venvs/continuum/bin/ansible-galaxy" collection install -r collections/requirements.yml
```

Install `requirements-dev.txt` for development tooling. Preserve the matching freeze for historical evidence. Run `sh scripts/test/setup_agent_host.sh verify` with the selected environment. It checks Python 3.12, KVM, libvirt and prerequisites, may create artifact directories and starts no guests. Retained result inspection can use the recorded launcher.

The controller needs Python 3.12, ansible-core 2.21.6 and both required collections. Local physical inventory uses the current qualified executable, remote physical hosts use `/usr/bin/python3` in Core’s 3.9–3.14 range. Admission binds UID, machine and boot identity, executable and Core bytes, environment, OpenSSL and CA paths and hashes. A normal-user Core command and certificate-verified HTTPS HEAD qualify the configured Ubuntu image origin. Core `get_url` runs in check mode without credentials or body transfer. Recheck under the account guard within 300 seconds and certificate validity before workspace creation. Direct QEMU starts check before keys or staging. Exact-owned cleanup remains available after later failure.

The runner sanitizes the environment and pins Core’s default stdout callback with YAML formatting. Physical tasks need no Python-APT ABI. Managed guest Python and actual package installation require separate proof. Ubuntu 22.04 is the physical merge baseline. Verify selected workflows after the [node4 maintenance checkpoint](rework_milestone_release_plan.md#3-core-versus-modules). [Ansible support matrix](https://docs.ansible.com/projects/ansible/latest/reference_appendices/release_and_maintenance.html#ansible-core-support-matrix)

### Canonical multi-host admission

For remote workers verify each physical host key fingerprint through the console or administrator. Enroll the verified key under the exact configured hostname or IP in the operator’s OpenSSH known-hosts file (normally `~/.ssh/known_hosts`). Reverify after a rebuild or rotation. [Worker connections](../infrastructure/machine.py) require strict checking and fresh sessions. File transfers need an OpenSSH SFTP client on the coordinator and an SFTP subsystem on each worker. Keep physical trust separate from the invocation’s guest keys.

1. Record the full source revision and clean status, physical hosts, exclusive roots, live inventory, protected guest identities and coordinator-assigned workload and base ranges. Check inventory, ARP and ping across the shared network. Silent addresses still need clearance. See [network checks](NETWORK.md). Run one invocation per Unix account per host across **all** workspaces. Fresh admission refuses same-account reclaim candidates and protected name or disk collisions. Preserve retained guests before new work.
2. Use `provider.config.external_physical_machines` for ordered authenticated worker logins. Optional `placement` maps every VM ID string to `local` or an exact worker entry. Every configured owner must receive guests. Use the same login and configured absolute workspace spelling across owners. Numeric UIDs may differ. Resolve storage aliases on their actual owners. Never change shared mounts to force identical physical paths.
3. The coordinator derives fresh workload and base reservations or retained workload-only reservations. It observes UID, machine identity, libvirt service UID and resolved root per owner, records `invocation.json` and rechecks under guard. Preserve the venv invocation path separately from executable/hash. Use the [dedicated cache policy](qemu_cache_contract.md) and a separate private result root.
4. Hold local account exclusion and foreground SSH lock connections through phase transitions. A dropped connection can leave remote work running. Verify before further mutations. Cleanup attempts every owner independently and targets only exact UUIDs, disks and owned seeds on the correct host. Report uncertainty. The public `guest_known_hosts` snapshot survives normal teardown. Retained admission checks current owners and exact live guests.
5. For `cpu_pin`, require enough admitted per-owner representative physical cores before creation. Verify effective singleton masks before phase effects and on final and retained checks. Use `virsh schedinfo --live` on the exact UUID and compare positive per-vCPU quota and period with generator policy. Preserve native fields and private `cpu_affinity.jsonl` including failures. Stop on malformed observations or drift. These point checks exclude base guests, unpinned runs, unlimited quotas, ancestor caps, exclusive CPU claims and continuous enforcement.

### Managed guest Python

Use [python_bootstrap.py](../modules/infrastructure/qemu/python_bootstrap.py) on the held allocation. The pinned runtime was built for Focal. Its [guest qualification](rework_release_handoff.md#provisioning-and-teardown) on selected Focal and Jammy images is distinct from the host baseline. Verify live services and package tasks on each selected cohort. A local relocation test alone cannot qualify guest SSH, become, ELF or APT behavior.

Supply the archive and manifest as `provider.config.tools.guest_python_bundle` and `guest_python_manifest`. `prepare_bundle` verifies and freezes both inputs before transport. The base recipe fingerprints `continuum_guest_python_artifact_sha256`, `continuum_guest_python_manifest_sha256`, `continuum_guest_python_wrapper_sha256` and `continuum_guest_python_wrapper_mode`. Leave these coordinator-owned values untouched. Check [cache reuse limits](qemu_cache_contract.md).

| Event | Required identity and failure behavior |
| --- | --- |
| Bootstrap | Under pinned SSH and actual guest login, check each base before its first Ansible module and each fresh clone before publishing infrastructure state. Recheck uploaded hashes and install under `/home/<guest-login>/.continuum/python/<archive-sha256>/`. Keep base names and slots separate from workload VM IDs. |
| Readiness | Use the fixed `0700` `ansible-python` wrapper with `-I -B`, no Python/loader overrides and the required playbook environment. Verify exact members, wrapper bytes, fresh interpreter, both APT extensions with `RTLD_NOW`, process maps and hashes, then scan again and verify guest and boot before publishing readiness. |
| Retained use | `verify_guest` reads the installation before resumed software mutation. Reject incomplete or changed members, wrapper or marker, and retained incoming directories. Preserve the prior lock, state and attempts. Recovery requires separate authority. |
| Evidence | Each success preserves `python-base-<name>.json` or `python-vm-<id>.json` including login, boot, UID, interpreter, wrapper, mapped files and applicable VM, UUID and disk bindings. Validate exact typed installations for all action VMs. Admit all inventories without nested `ansible_*` overrides before injecting `ansible_python_interpreter`. |
| Failure | Keep partial successes. Inspect `PythonBootstrapError` or cancellation notes for target, incoming locator and `effects_uncertain=True`. Assume uncertainty for unexpected bootstrap exceptions. A disconnected upload or mutation may continue remotely. Only successful bootstrap removes its own incoming files. Preserve the rest for authorized recovery. |

#### Bundle identity

The admitted archive SHA-256 is `b1bf05407a008b767d52014b4a17b4da2cba1c7339e2e086ca57c525de470976`. The member-manifest SHA-256 is `b47a8a4cc95eab881a7c3008813f24f160679a732673d5ec804a1593e215868e`. The archive contains 4,740 members and 101,149,117 regular-file bytes. An operator supplies the archive and manifest at local paths. `prepare_bundle(archive_path, manifest_path)` checks their pins, archive members and expansion bounds, and freezes their bytes before transport. Preparation is a host operation. Cold-build equivalence requires separate evidence.

Use [SCOPE](rework_release_handoff.md) `host-python-bundle/` for the retained copy. The archive is `bundle/python312-focal-apt-1.tar.gz` and its manifest is `bundle/member-manifest.json`. `preservation-receipt.json`, SHA-256 `fd58c4619e8a93157dfa157e7125f5bb6c637f465ad633f10e6b89cda7415a6f`, maps the original paths to 164 retained files with verified hashes. `bundle/bundle-receipt.json`, SHA-256 `3b2c007d420fe92aa1717fd85a2f21988f1dec9b96cb6b85d3f4a135f2bf894d`, retains build, packaging and relocated import evidence. The additive `bundle/bundle-provenance-addendum.json`, SHA-256 `4fc6fc0ee1ad9acc68c2c0c42a55d38bcd63a620dfda0c3af4e75ee71c71931b`, supplies the precise standalone-distribution attribution and preserves earlier receipts. Access requires authorization to the private evidence root. Publication requires separate approval.

The interpreter binary is Astral's third-party `python-build-standalone` distribution of CPython 3.12.16, release `20261026`, asset `cpython-3.12.16+20261026-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz`, SHA-256 `ce4f6d0a6cfdb3bed6e44c2f9affd85943c76a42e25ad3a259002f31d6fb8a20`. The recorded binary authority is Astral's release. Independent source builds and python.org binaries require their own provenance. The unchanged Focal Python-APT source is `2.0.1ubuntu0.20.04.1`, compiled against extracted `libapt-pkg-dev`/`libapt-pkg6.0` `2.0.11`. Public pre-ESM source attribution is recorded in the source receipt. The extensions use literal `$ORIGIN/../..` RUNPATH to the private libapt under `python/lib`. Transitive system libraries remain OS dependencies. Two compilation passes and two packaging passes matched on the same recorded host/environment. That evidence applies to those passes on that host and environment. Hermetic or independent-host reproducibility requires separate qualification. [Standalone release](https://github.com/astral-sh/python-build-standalone/releases/tag/20261026) · [Focal source](https://launchpad.net/ubuntu/+source/python-apt/2.0.1ubuntu0.20.04.1)

## Scenarios and retained results

The [six-input manifest](../scripts/test/test_manifest.json.example) maps selected public experiment paths to private operator copies. Keep the six keys. Replace each `experiment` locator with a canonical absolute path. The manifest allows only `include`, `exclude` and `experiments`, and each mapping accepts exactly `experiment`. Review all six copies before starting. The operational profiles retain the selected Focal guests even on a Jammy physical host. Add the seven explicit stock Kubernetes pins from the approved inputs to the private software profiles where selected. Verify the two [Flannel pins and source manifest](../modules/software/kubernetes/runtime_assets.py). Supply the managed Python bundle and manifest everywhere and include `regctl` and `flannel_manifest` only where consumed. The [shell wrapper](../scripts/test/run_smoke_host.sh) invokes separate children. The [Python runner](../scripts/test/run_tests.py) checks mappings, composition, consumed inputs, output paths and retained compatibility for its own selections before execution. A later child can still fail after earlier guests have run.

Precreate an empty, dedicated owner-controlled workspace for each child on every assigned host. Keep each sibling results path separate and private. Use the actual absolute base root selected above. The wrapper’s `--base-path` and `--delete-on-exit` are [assertions on composed inputs](../scripts/test/support/e2e_utils.py). Set `provider.config` in the private environment profiles to match them.

| Manifest input | `base_path` under the selected root | `delete_on_exit` for this pass |
| --- | --- | --- |
| `infra_one_vm` | `infra_one_vm` | true |
| `software_k8s_two_vm` | `software_k8s_two_vm` | true |
| `network_netperf_two_vm` | `network_netperf_two_vm` | true |
| Benchmark legs 01, 02, 03 | `benchmark_k8s_resume` shared across the three legs | false, false, true in order |

- Preserve benchmark, protocol, frequency, duration, topology, resources and phases. Change only profile references and approved immutable workload locators in the experiments. Keep software IDs, types, assignments and non-image options equivalent. Keep provider policy except for admitted base, address, worker and placement inputs and requested fresh teardown. Supply the actual physical bridge/gateway where the selection leaves it open. Preserve explicit constraints and logical networking. Consumed tools must have the verified identity.
- Provide `$HOME/.continuum/configs/profiles/software/operational-none.yaml` with `schema_version: 1`, `kind: ContinuumSoftware` and `software: {modules: []}` for the two infrastructure-only cases. The other four keep the selected stock Kubernetes or Kubernetes/endpoint cohort, explicit platform pins and the consumed Flannel manifest. The ordinary CLI needs no private admission file.
- The classification template omits the private locators. Use owner-private `oci-archive:` exports with `config_digest` and the following A3 pins. Keep 1 Hz offered for 30 seconds and all declared CPU and memory values. Verify acquisition and staging. No public image location is implied.

| Role | Manifest | Config |
| --- | --- | --- |
| Publisher | `sha256:554ba1575dca03269db21dd9fceaff82ec33a590e4f2e3f6977773bb0cf44312` | `sha256:c3cd6df128cb39a3b1e0037b2e4084bfc05bb52b10de9f52e1f0ea07811d4d7f` |
| Subscriber | `sha256:144b42bc19b0a33b0b4718e901b9ea59bde451f65a9b43d05d1da94cea1e0d62` | `sha256:683376a55bf0f91731e17e12f99775b257bf4ec290548395c7339714a25f8359` |

Use the selected live checkout after admission. The first three commands inspect the setup. The fourth runs VMs.

```sh
sh scripts/test/run_smoke_host.sh list-suites
sh scripts/test/run_smoke_host.sh check-prereqs --suite smoke
sh scripts/test/run_smoke_host.sh check-prereqs --suite benchmark_smoke
sh scripts/test/run_smoke_host.sh operational_regression --manifest /absolute/private/test-manifest.json
```

An operational pass produces **four fresh summaries for six executions**. Inspect `infra_one_vm`, `software_k8s_two_vm` and `network_netperf_two_vm` with verified teardown, then `benchmark_k8s_resume` with ordered infrastructure, software and benchmark entries sharing one deployment. The first two retain guests. The final leg requests verified teardown. Check each predecessor state hash against live state before launch and again under guard. Preserve the paired UUID and lock handoff. Failures, cancellations, name collisions, missing proof and uncertain cleanup stop the sequence. Use a fresh admitted allocation and evidence location for the next pass.

### Inspect a result

```sh
sh scripts/test/run_smoke_host.sh storage-report
sh scripts/test/run_smoke_host.sh latest-result-summary benchmark_k8s_resume
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume stdout 2 --full
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume stderr 2 --full
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume metadata 2 --full
```

Choose the exact child and one-based result index. The aggregate suite has no retained root. Benchmark aliases share the benchmark child. Tail accepts `<scenario> [stdout|stderr|metadata] [result-index] [--full]` with defaults stdout, index 1 and 120 lines. Keep `--full` last for complete bytes. Only the selected entry in the latest summary can identify its regular file under that child’s canonical results directory. Never substitute arbitrary paths or newer artifacts for earlier evidence.

For raw Ansible recaps, optionally export `ANSIBLE_LOG_PATH` to a precreated `0600` file in an external `0700` directory. The cleared runner environment forwards nonempty values. Verify content and hash. Protect logs as possible secrets. Review every recap for failed or unreachable hosts. Use [VM diagnostics](vm_debugging_runbook.md) for missing observations.

### Candidate evidence

1. Preserve `Live checkout`, full `Git commit`, clean `Tree state` and date before launch. Keep the private experiment and both profile bytes, public selection and executed hashes separately, equivalence policy, invocation UUID, explicit receipt, lock, snapshots and streams. A configuration lock cannot prove framework revision. An archive without Git metadata cannot satisfy the clean live-source check.
2. Run `sh scripts/test/run_smoke_host.sh release-artifact-audit` for the evidence referenced by the [matrix](release_certification_matrix.md). The [reader](../scripts/test/check_release_evidence_artifacts.py) discovers primary paths in matrix-linked `docs/release_evidence_*.md` files. It recognizes test summaries on `PASS` or `Result summary path` lines or within the four-line `Result summary:` window. It does not search arbitrary private receipt directories. For discovered `canonical-v3` entries check recomputed lock bytes, identities, streams, metadata, state, predecessor continuity, copied software observations, attempts and cleanup. Require the explicit phase or retained receipt or portable bundle.
3. Re-extract native `samples.csv` and `measurement.json` and require per-component counts and publisher latency bounds. Preserve excluded negative cross-clock observations. Check directed network plans, native traffic control and netperf, including replay’s embedded finalized files where finite validation is required. Strict R03 needs raw operands and all six finite nonnegative offsets. Missing or nonfinite values fail.
4. For [final acceptance](rework_milestone_release_plan.md#5-exact-candidate-acceptance) record the exact normal-user `sh scripts/test/run_smoke_host.sh operational_regression --manifest …` command and all eight summary paths. Require two distinct pass roots, eight distinct summaries and twelve distinct invocation UUIDs for one source. The two-pass check activates only for an explicit operational command in discovered evidence. Verify which summaries it actually checked. A clean report can omit unlisted receipts. Keep the gate open for missing coverage, preserve private evidence and resolve the gap without editing the frozen candidate. Use the [case manifest](reproduction_inventory.md) for additional gates and [retained Knative](configuration_reference.md#seven-vm-retained-knative-release-case) last.

### Observability checks

For the [observability assignment](configuration_reference.md#monitoring), the software role waits up to 20 minutes each for Grafana deployment availability and both replicas of `Prometheus/k8s` in `monitoring`. It checks Grafana `/api/health` (HTTP 200 and database `ok`) and Prometheus `/-/ready` (HTTP 200) through their guest-local port-forwards on every distinct advertised controller address. Each HTTP check uses a five-second socket timeout and at most thirteen attempts with five-second retry delays. Response reads and overhead mean this is not a total HTTP elapsed-time deadline. The existing runner timeout and owned-process cleanup bound the workflow. Success records the health responses and verifies the selected forwarding PID's UID and exact command. This proves readiness at that point. Check continued availability, scrape coverage and timing separately.

Forwarding runs inside the cloudcontroller guest under the playbook's become identity. The role reuses one exact same-UID process or starts a missing forward. Duplicates, identity changes and failed health checks fail without killing or restarting other processes. Guest logs append to `/var/log/continuum-observability/grafana-port-forward.log` and `/var/log/continuum-observability/prometheus-port-forward.log` with mode 0600 inside a 0700 directory. Failure output preserves the original error and bounded resource/pod/PID diagnostics plus the final 80 log lines. Inspect and preserve those logs before diagnosing a retry. An older reused forward may have no earlier log because the previous role discarded its output. Record the actual installed kube-prometheus checkout and Kubernetes versions. Historical evidence and the configured release branch do not establish their exact installed revisions.

The module also checks actual deployed manifests, placement, images and readiness within its own 300-second window. Verify recorded software and Kubernetes revisions, both SSH access hints, forward identity and health at the selected checkpoint. The no-benchmark case supplies no application outcome.

## Cache and retained state

QEMU decides reuse per owner and profile. The runner rejects `--rebuild-base-images`, `--use-cache` and their obsolete configuration settings. An empty `base_images_rebuilt` field cannot establish a hit. Preserve ready markers, peer metadata, current YAML and failed paths, ownership, modes and ACLs for [cache diagnosis](qemu_cache_contract.md).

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

Keep temporary work in the existing [local workspaces](rework_kickoff.md#local-artifacts-outside-the-tracked-documentation). Check dependencies even for files in `/tmp/`. Leave unrelated project and Codex data alone.

Preserve unrelated workloads and evidence. These rules authorize no automatic purge, deletion, account change or privilege repair. See [retired hosts and wrappers](agent_sudo_boundaries.md#completed-migration).
