# Normal-User QEMU Smoke Host Workflow

The separate `continuum-smoke` execution account, installed wrappers and dedicated repository copy are retired as the active workflow by the approved 2026-10-27 migration. This is a high-trust physical-host workflow, not a sandbox. Current policy is `docs/rework_milestone_release_plan.md`; factual claims and historical runs are in `docs/release_certification_matrix.md`.

## Setup and verification

Run repository scripts as your normal Unix user, never through sudo. Host package installation and group membership are operator prerequisites: libvirt/KVM access, read/write `/dev/kvm`, `virsh`, QEMU/cloud-image tools, ACL tools, networking tools, SSH and the Python/Ansible dependencies in `requirements.txt`. Docker access is needed only for cache priming and is itself high trust. Do not add blanket sudo or run repository code as root.

The generic defaults are `$HOME/continuum_smoke` and `$HOME/venvs/continuum/bin/python3`. HOME and runtime roots must be canonical absolute paths; root execution and missing/noncanonical HOME are rejected.

```bash
sh scripts/test/setup_agent_host.sh show-config
CONTINUUM_BOOTSTRAP_PYTHON=/usr/bin/python3.12 sh scripts/test/setup_agent_host.sh create-venv
$HOME/venvs/continuum/bin/python3 -m pip install -r requirements.txt
$HOME/venvs/continuum/bin/ansible-galaxy collection install -r collections/requirements.yml
sh scripts/test/setup_agent_host.sh verify
```

`create-venv` requires Python 3.12, defaults to `/usr/bin/python3.12`, refuses existing destinations and does not install packages. Set `CONTINUUM_BOOTSTRAP_PYTHON` to an existing absolute Python 3.12 executable when the operator provides it elsewhere; the script never installs or replaces host Python. `CONTINUUM_SMOKE_PYTHON` still selects the resulting venv's `bin/python3`. Creation and verification check the version explicitly, including when Python optimization is enabled. A historical-run migration should instead install the reviewed matching freeze to preserve attribution, not silently upgrade dependencies. `verify` checks the Python 3.12 venv, KVM/libvirt and smoke/benchmark prerequisites; it does not start VMs. It may create prerequisite artifact dirs. Retained evidence inspection commands do not require a Python 3.12 launcher.

`requirements.txt` pins the controller to maintained `ansible-core` 2.21.6 and keeps explicit Python 3.12 compatibility pins for the existing analysis libraries. Install the two collections from `collections/requirements.yml` as the same normal user; the core package does not bundle them. For development tools, install `requirements-dev.txt`, which includes the controller requirements and pins the lint/format toolset. No hook installation is part of setup. [Ansible maintenance and Python support](https://docs.ansible.com/projects/ansible/latest/reference_appendices/release_and_maintenance.html#ansible-core-support-matrix)

The controller interpreter, physical host interpreter and guest interpreter have separate contracts. Physical inventory binds a local host to the exact current qualified controller executable and keeps remote physical hosts on `/usr/bin/python3`. Physical admission requires Python 3.12 with core 2.21.6 on the controller and an actual target Python in core 2.21’s supported 3.9–3.14 range. It records host UID, machine and boot identity, executable bytes, Core sources, OpenSSL, CA paths and hashes, and environment identity. A normal-user Core command and certificate-verified HTTPS HEAD qualify the configured Ubuntu image origin through the selected interpreter. Core `get_url` runs in check mode with credentials disabled for that public origin and reads no image body. The proof lasts at most 300 seconds within the certificate validity window. Canonical preparation admits it before workload effects, and deployment rechecks it under the account guard before creating the workspace. Direct QEMU starts perform the same admission before keys or staging. Existing exact-owned cleanup remains available after a later failure. The current physical task closure uses standard Core modules and needs no Python-APT ABI. [Ansible support matrix](https://docs.ansible.com/projects/ansible/latest/reference_appendices/release_and_maintenance.html#ansible-core-support-matrix)

The recorded local Focal prerequisite proof covers development module dispatch and bounded HTTPS metadata at its recorded time. Ubuntu 22.04 is the physical merge baseline. Verify actual selected workflows and physical interpreters there, including the upgraded node4 after the reviewed maintenance checkpoint. Ubuntu 24.04 physical cold-image and mixed 22.04/24.04 gates are deferred. Focal guest-image, managed-interpreter and package/workload qualification remain separate requirements. [Platform scope](rework_plan_stack.md#platform-and-teaching-qualifications)

Admitted physical and guest execution uses Core’s built-in default stdout callback with supported YAML result formatting. The scoped runner pins that callback after sanitizing the Ansible environment and applying caller settings. External role collections retain their separate installation and source qualification requirements.

### Staged Focal guest Python bundle

The HOST bootstrap API in `modules/infrastructure/qemu/python_bootstrap.py` admits one locally supplied, content-pinned runtime for Ubuntu 20.04 amd64 guests. It is staged independently from the normal CLI, base/workload inventories, provider cache and launcher requirements. The caller must hold the allocation guard and verify the exact domain bindings before and after bootstrap or verification. Domain ownership and availability require the caller's exact binding and live checks. Base guest receipts identify their actual name, assigned address and derived login. Workload VM IDs apply only to actual workload `GuestBinding` objects. Workload callers must associate the returned target receipt with the actual admitted `GuestBinding`.

The admitted archive SHA-256 is `b1bf05407a008b767d52014b4a17b4da2cba1c7339e2e086ca57c525de470976`. The member-manifest SHA-256 is `b47a8a4cc95eab881a7c3008813f24f160679a732673d5ec804a1593e215868e`. The archive contains 4,740 members and 101,149,117 regular-file bytes. An operator supplies the archive and manifest at local paths. `prepare_bundle(archive_path, manifest_path)` checks their pins, archive members and expansion bounds, and freezes their bytes before transport. Preparation is a host operation. Cold-build equivalence requires separate evidence.

The private retained copy is `/mnt/sdc/matthijs/continuum-br23-scope-20261107.vD7drwN2/host-python-bundle/`, also reachable through the requested `/mnt/sdb` alias on node4. The archive is `bundle/python312-focal-apt-1.tar.gz` and its manifest is `bundle/member-manifest.json`. `preservation-receipt.json`, SHA-256 `fd58c4619e8a93157dfa157e7125f5bb6c637f465ad633f10e6b89cda7415a6f`, maps the original paths to 164 retained files with verified hashes. `bundle/bundle-receipt.json`, SHA-256 `3b2c007d420fe92aa1717fd85a2f21988f1dec9b96cb6b85d3f4a135f2bf894d`, retains build, packaging and relocated import evidence. The additive `bundle/bundle-provenance-addendum.json`, SHA-256 `4fc6fc0ee1ad9acc68c2c0c42a55d38bcd63a620dfda0c3af4e75ee71c71931b`, supplies the precise standalone-distribution attribution and preserves earlier receipts. Access requires authorization to the private evidence root. Publication requires separate approval.

The interpreter binary is Astral's third-party `python-build-standalone` distribution of CPython 3.12.16, release `20261026`, asset `cpython-3.12.16+20261026-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz`, SHA-256 `ce4f6d0a6cfdb3bed6e44c2f9affd85943c76a42e25ad3a259002f31d6fb8a20`. The recorded binary authority is Astral's release. Independent source builds and python.org binaries require their own provenance. The unchanged Focal Python-APT source is `2.0.1ubuntu0.20.04.1`, compiled against extracted `libapt-pkg-dev`/`libapt-pkg6.0` `2.0.11`. Public pre-ESM source attribution is recorded in the source receipt. The extensions use literal `$ORIGIN/../..` RUNPATH to the private libapt under `python/lib`. Transitive system libraries remain OS dependencies. Two compilation passes and two packaging passes matched on the same recorded host/environment. That evidence applies to those passes on that host and environment. Hermetic or independent-host reproducibility requires separate qualification. [Standalone release](https://github.com/astral-sh/python-build-standalone/releases/tag/20261026) · [Focal source](https://launchpad.net/ubuntu/+source/python-apt/2.0.1ubuntu0.20.04.1)

`bootstrap_guest` uses the exact pinned SSH identity and bounded transport as the normal guest login. Initial inspection/extraction uses Focal's existing Python 3.8 before modern Ansible runs. It creates a private incoming directory and installs beneath `/home/<guest-login>/.continuum/python/<archive-sha256>/`. Both uploaded hashes are checked again before extraction. The framework also installs one fixed `ansible-python` wrapper outside `python/` in the private prefix, with mode 0700 and exact bytes/hash bound into the ready marker and installation receipt. It executes the raw bundled interpreter with `-I -B`, strips Python/loader override variables, and preserves legitimate playbook environment such as `KUBECONFIG`. The final marker is published only after member verification, a fresh bundled interpreter with `-I -B`, explicit `RTLD_NOW` imports of both APT extensions, process-map/hash checks, a second member scan and stable target/boot checks. Receipts identify the executable (this standalone distribution embeds libpython), exact private extensions/libapt, and observed system dependency paths/hashes. Compatible system dependency bytes may differ from the build host. Loader/import failure rejects the installation.

Verification reads an existing complete installation, including an exact wrapper content/mode/hash check before and after the runtime probe. Prefix membership allows only the pinned archive members, current metadata and this fixed wrapper. An installation must have the current wrapper and ready marker to pass verification. Recovery of older installations requires explicit authority. `verify_guest` performs read-only verification. An incomplete/tampered prefix or retained incoming directory fails closed. `PythonBootstrapError` carries the target, incoming locator when applicable, and effect uncertainty. Cancellation or an unexpected exception during the effectful bootstrap section retains its original type and identity and adds a standard exception note containing the target, exact incoming locator and `effects_uncertain=True`. Callers must inspect these notes or conservatively treat every bootstrap `BaseException` as uncertain. A disconnected operation may continue remotely. Preserve its failure and obtain explicit recovery authority before another mutation or removal of incoming evidence. Successful bootstrap removes only that invocation's known incoming files. The API's effects cover its private guest prefix and upload staging. Ansible APT tasks, package updates, guest sudo and host package changes remain separate operations requiring their applicable qualification and authorization.

The staged pilot admission requires canonical local file paths in `guest_python_bundle` and `guest_python_manifest`. The coordinator prepares their pinned bytes once before transport or creation of invocation evidence. Core-owned base recipes include `continuum_guest_python_artifact_sha256`, `continuum_guest_python_manifest_sha256`, `continuum_guest_python_wrapper_sha256` and `continuum_guest_python_wrapper_mode`. Existing canonical recipe metadata fingerprints these four fixed values. Software modules must leave these reserved values to the coordinator. The operator's artifact paths belong to admission and do not enter the cache identity.

The base installer bootstraps each authenticated held base slot before its first Ansible module. Fresh deployment and retained preparation bootstrap every workload clone under its distinct login before publishing the infrastructure lock and state. Retained software continuation verifies each existing workload installation inside the held admission context before starting a phase attempt. Missing or changed Python installations reject that continuation while preserving its previous persistent lock, state and attempt receipts.

Each successful base bootstrap, workload bootstrap or retained verification publishes one private `python-base-<name>.json` or `python-vm-<vm-id>.json` observation in the existing invocation directory. It includes the typed installation's interpreter, wrapper identity, boot, UID and mapped-file hashes. Workload observations also carry the actual admitted VM ID, UUID and disk binding. Partial successes remain available when a later target fails. Every bootstrap exception marks that exact target uncertain in coordinator progress and preserves the original primary failure for independent cleanup and reporting.

Software execution requires a trusted-caller collection of typed `PythonInstallation` receipts covering exactly the union of guests in its software actions. Core checks the target name, address, derived login, canonical prefix, raw interpreter and wrapper paths, fixed identities, wrapper mode, nonzero boot UUID and positive guest UID. All module inventories retain their three original transport fields during admission. After validating every original nested inventory, core copies the snapshots and adds `ansible_python_interpreter` from the validated receipt. Nested module-supplied `ansible_*` overrides reject before any playbook. The interpreter is one exact executable path. The fixed wrapper supplies `-I -B` and preserves bytecode-free subsequent verification.

The retained proof covers normal-user local relocation and inert module imports. Guest SSH transport, guest become, actual package tasks and cold guest ELF compatibility still need physical qualification. This staged integration preserves the existing launcher requirements and requires the caller's held exact QEMU allocation. The pure receipt validator establishes consistency with that supplied authority.

For the approved node4 migration, run from `/home/matthijs/continuum` with:

```bash
export CONTINUUM_SMOKE_BASE_ROOT=/mnt/sdc/continuum_smoke
export CONTINUUM_SMOKE_PYTHON=/home/matthijs/venvs/continuum/bin/python3
sh scripts/test/setup_agent_host.sh verify
```

Keep these exports for every command in the same operator session. The existing `/home/matthijs/continuum_smoke` directory is not replaced by a symlink. On node3, use canonical `/mnt/sdb/continuum_smoke` when referring to its retained root; `/mnt/sdc` there is a symlink. Physical external execution is `matthijs@node3`, configured in `scripts/test/test_config.json`, not special framework code. The controller runs from the live reviewed checkout; no installed wrapper or dedicated-repo sync/install step remains.

## Scenarios and retained results

```bash
sh scripts/test/run_smoke_host.sh list-suites
sh scripts/test/run_smoke_host.sh check-prereqs --suite smoke
sh scripts/test/run_smoke_host.sh check-prereqs --suite benchmark_smoke
sh scripts/test/run_smoke_host.sh operational_regression
sh scripts/test/run_smoke_host.sh storage-report
sh scripts/test/run_smoke_host.sh latest-result-summary benchmark_k8s_resume
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume stdout
```

Artifact inspection accepts exactly this order:

```text
latest-result-tail <scenario> [stdout|stderr|metadata] [result-index] [--full]
```

Defaults are stdout, one-based result index 1, and the final 120 lines. `--full` prints the complete selected artifact without decoding or truncation; it must be last. Kind and index may be omitted. For example, inspect every entry in a three-phase benchmark result with indexes 1, 2 and 3:

```bash
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume stdout 2 --full
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume stderr 2 --full
sh scripts/test/run_smoke_host.sh latest-result-tail benchmark_k8s_resume metadata 2 --full
```

Only the selected entry of the latest summary JSON supplies the artifact path. The inspector rejects invalid indexes/order, arbitrary path arguments, parent traversal, symlink escapes and missing/unreadable/nonregular artifacts. Canonical artifact paths must stay inside that child's canonical test-results directory.

The script retains the existing named suite/scenario mapping, including local and multi-host OpenFaaS, Columbo trace and Kata startup paths. `list-suites` describes configured suites; availability is not runtime certification. `operational_regression` chains the three smoke children and `benchmark_k8s_resume`. It has no retained root of its own. Inspect `infra_one_vm`, `software_k8s_two_vm`, `network_netperf_two_vm` and `benchmark_k8s_resume` beneath the selected root. Benchmark phase aliases map to that same benchmark child directory.

Registry priming runs as the normal user with existing Docker access:

```bash
sh scripts/test/run_smoke_host.sh prime-registry-cache --suite qemu_openfaas_image_parity
sh scripts/test/run_smoke_host.sh prime-registry-cache --check-only --suite qemu_openfaas_image_parity
sh scripts/test/run_smoke_host.sh check-prereqs --suite qemu_openfaas_image_parity
sh scripts/test/run_smoke_host.sh qemu_openfaas_image_parity
```

The available foundation scenarios include `qemu_infra_parity`, `network_validation`, `qemu_k8s_image_parity`, `qemu_endpoint_image_parity` and `qemu_k8s_nobench_parity` scenarios alongside `operational_regression`. Select release runs from the [agreed case manifest](reproduction_inventory.md#br23-projects-and-case-manifest). Image scenarios require their checked local registry images; tc/netperf and the guest package/image repositories must be available where configured. The no-benchmark scenario installs Kubernetes, endpoint runtime and observability; it supplies no image-classification application evidence. Most profiles retain guests; endpoint image, all-tier infrastructure parity and the final benchmark resume phase request teardown. Scenario directories preserve files. Fresh infrastructure startup stops verified old transient Continuum guests of the Unix account on the controller and scheduled workers, including guests from earlier base paths. A protected name collision or protected guest disk in the new run's image directory stops startup. Preserve earlier workspace files and use resume to continue an existing deployment. The composite phase smoke matrix requests and verifies teardown for each of its three children. Standalone child commands still retain guests by default.

When observability is enabled, its software role waits up to 20 minutes each for Grafana deployment availability and both replicas of `Prometheus/k8s` in `monitoring`. It checks Grafana `/api/health` (HTTP 200 and database `ok`) and Prometheus `/-/ready` (HTTP 200) through their guest-local port-forwards on every distinct advertised controller address. Each HTTP check uses a five-second socket timeout and at most thirteen attempts with five-second retry delays. Response reads and overhead mean this is not a total HTTP elapsed-time deadline; the existing runner timeout and owned-process cleanup bound the workflow. Success records the health responses and verifies the selected forwarding PID's UID and exact command. This proves readiness at that point, not continued availability, complete scrape coverage or accurate cross-guest timing.

Forwarding runs inside the cloudcontroller guest under the playbook's become identity. The role reuses one exact same-UID process or starts a missing forward; duplicates, identity changes and failed health checks fail without killing or restarting other processes. Guest logs append to `/var/log/continuum-observability/grafana-port-forward.log` and `/var/log/continuum-observability/prometheus-port-forward.log` with mode 0600 inside a 0700 directory. Failure output preserves the original error and bounded resource/pod/PID diagnostics plus the final 80 log lines. Inspect and preserve those logs before diagnosing a retry; an older reused forward may have no earlier log because the previous role discarded its output. Record the actual installed kube-prometheus checkout and Kubernetes versions; historical evidence and the configured release branch do not establish their exact installed revisions.

Inspect complete result JSONs, stdout/stderr/metadata and raw Ansible recaps; verify final state/lock source and resume bindings. For application cases, count actual per-publisher outcomes (or processing and latency records for combined endpoint containers) and inspect current CSVs/manifests. For enabled network checks, inspect timestamped NDJSON and the existing verifier result; for observability, retain point-in-time HTTP health and exact forwarding identity evidence. Whole suites overwrite intermediate state/lock bytes, so inspect final files together with each entry's detectors and full logs. Current development results, sources, receipts and guest-retention transitions are in `docs/rework_release_handoff.md`.

Record observed versions: configured Kubernetes versions are not an exact patch pin, guest Docker versions can differ and Netperf version output does not pin its build commit. The network verifier's expected-rate rule above 100 Mbps requires finite positive throughput, so a pass alone does not prove configured 1000-Mbps fidelity. The foundation pinned-edge live XML query missed its window and no generated XML survives; there is no direct vcpupin/hardware-isolation proof. Compact evidence excludes disks, private keys, Ansible temporary trees and full journals. Backing existence/current sizes do not establish live-byte invariance. Functional counts and finite metrics do not certify sustained frequency or synchronized cross-guest timing.

Use the active packet's scenario and resource boundaries. For the group's MCS cluster, a user-authorized task time budget activates the [standing physical validation approval](../AGENTS.md#mcs-physical-validation). Before host execution, record clean HEAD/status, prerequisites, exclusive workspace ownership and current guest inventory. The coordinator assigns non-overlapping static guest and base blocks across the shared network through the existing allocation records, then writes explicit configurations and admission receipts. Check available inventory, ARP and ping proportionally and fail on detected conflicts. Missing ping responses alone provide insufficient availability evidence. Keep deterministic mapping and allocation search outside Continuum. Cloud-provider addresses come from the provider. Run only one active Continuum invocation per Unix account on each physical host, even across base paths. Concurrent runs use distinct base paths. A cache belongs to one stable runner identity.

Use Ubuntu 22.04 for final physical-host acceptance. Near the end of development, prepare the reviewed node4 maintenance checkpoint, preserve existing durable evidence and concise resume instructions, and push the reviewed branch as the authorized source backup. Pause for the user's upgrade confirmation, then verify actual workflows and refresh affected acceptance evidence. [Maintenance authority](rework_milestone_release_plan.md#3-core-versus-modules)

For raw Ansible task and recap evidence, optionally export the standard `ANSIBLE_LOG_PATH` to an absolute path outside the checkout before a suite or single-config run. Use a private pre-existing `0700` evidence directory and a precreated `0600` log file. The runner forwards only a nonempty value through its otherwise unchanged cleared environment; unset/empty values are omitted. Ansible logs can contain secrets: never commit them. Verify the log is nonempty and contains the expected play recaps before recording its hash as evidence; an empty file proves no host outcome. Default logging behavior is unchanged.

QEMU validates each owning host/profile slot and decides reuse or rebuilding. The runner does not delete guessed base images: `--rebuild-base-images`, `--use-cache`, and the root/suite test-config keys `base_image_rebuild_frequency`, `rebuild_base_images`, `use_cache` are retired and rejected. The retained result field `base_images_rebuilt: []` makes no claim about QEMU's runtime decisions. Invalid-cache cleanup removes only its ready sidecar, QCOW2 and derived cloud-init disk, not the current run's user-data YAML. Inspection/access failures abort with path, numeric ownership/mode and ACL context; no permission repair is automatic. Existing peer disks skipped by creation keep their mode and ACLs unchanged.

Keep failed state until diagnosis. Before pruning, preserve compact evidence outside the child root, identify excluded disks and show the exact target. Deletion requires the explicit confirmation flag:

```bash
sh scripts/test/run_smoke_host.sh prune-scenario benchmark_k8s_resume --yes-delete-retained-state
```

This removes that child's retained state, including disks, not an aggregate suite. Evidence excluded from a snapshot cannot be claimed as preserved.

## Artifact retention review

Review retention when a checkpoint closes, a workflow or relevant implementation is superseded, or storage pressure requires a cleanup. Use relevance and dependencies rather than age alone. A different commit does not make every historical result useless, but a run whose relevant code or configuration has been replaced and which has no remaining research, diagnostic or provenance value need not be kept indefinitely. Keeping historical evidence never makes it validation of a newer revision.

| Disposition | Guideline |
| --- | --- |
| Keep | The minimum complete evidence supporting current claims; active or hash-bound inputs; useful unresolved failures; and unique historical material required by a paper, reproduction scope, audit or still-open human decision. Preserve the source, configuration, environment and limitations needed to interpret it. |
| Archive | Useful superseded milestones and unique historical failures that are no longer daily working material. Use the existing durable evidence location or reachable Git history for tracked text, and keep one canonical copy rather than repeated working copies. |
| Eligible for removal | Unused temporary checkouts, duplicate exports and staging, intermediate helper revisions, and obsolete run data with no retained claim, scope obligation or unique diagnostic value. Confirm their consumers are finished and required canonical copies are complete before selecting them for removal. |

Before removal, identify the exact paths and owner, check that no active workflow or retained evidence depends on them, and preserve the required reference closure or explicitly record retirement of the dependent claim. Do not leave kept receipts pointing to files silently deleted by cleanup. Record the batch decision and reason in the existing handoff or evidence index, not a new Markdown file for every artifact.

Temporary development files belong in the existing ignored execution workspace or appropriate outside-repository artifact storage, not the tracked source tree. Use the [navigation page's storage map](rework_kickoff.md#local-artifacts-outside-the-tracked-documentation) to distinguish source documentation, scratch, durable evidence, VM disks and Codex-wide application data. Do not create another storage hierarchy merely to organize old copies.

This guideline introduces no automatic age-based purge, cleanup script or permission to delete current artifacts. Keep failed state until diagnosis, preserve unrelated users' files, and use the existing owner-scoped pruning command and required authorization for retained VM state. Review obsolete material at each completed milestone instead of either keeping everything forever or deleting all older commits' results indiscriminately.

## Direct diagnostics and completed retirement

The temporary framework-owned diagnostic replay command and its dedicated playbook are removed after the completed QEMU diagnosis and exact multi-host verification. Use the summary/indexed-full tail above, retained logs/state/lock, and ordinary SSH/operator tools against the exact affected host. See `docs/vm_debugging_runbook.md`; no replacement command runner is provided.

Historical evidence documents retain their original account and commands. Their runs are not renewed by this migration. Both old accounts/private groups and installed helpers are retired after verified normal-user local/external validation, private snapshots and exact UID/GID/ACL auditing. Old data/helpers remain recoverable in root-private /var/lib/continuum-retired-20261027-node4 and the node3 counterpart; normal identities and preexisting grants are unchanged. See `docs/rework_release_handoff.md` for the evidence checkpoint. Never use runtime recursive chown, broad permission repair or an automatic fallback to sudo.
