# QEMU base-image cache contract

QEMU keeps one cache slot per existing base-image name. The owning physical host checks, invalidates, cleans and atomically publishes its own schema-v1 ready marker. A marker is published only after all rebuilt base guests are confirmed stopped. Valid peers retain their files and metadata; no permission repair or cache generations are introduced.

A fresh canonical run can start in an empty dedicated workspace or one containing only its owner-local image cache. Cache reuse accepts the selected OS source and its existing markers, complete image and ready-marker pairs for that owner's planned base slots, and an optional empty private `tmp`. Base images must back onto the selected source in the same cache. Continuum verifies the cache paths and access policy on each owner and checks system libvirt for conflicting disk references before use. Prepare an isolated cache separately from any prior run's keys, overlays, seeds and state. The same recipe and source checks govern a cache hit.

New base disks record the selected OS filename relative to the base disk. An existing absolute backing path remains valid in its original cache. For a fresh functional run, copy only a verified, detached cache on the same host when the recipe and protocol allow reuse. Require separate files, matching hashes and access, and check that every backing path resolves inside the new cache. Leave the donor intact. Never edit a marker to force a hit.

Canonical QEMU accepts optional `provider.config.guest_release: "22.04"`; omission retains the existing Ubuntu 20.04 default, lock representation and cache identity. Explicit 22.04 selects the dated Jammy 20261020 image and SHA-256 in the [finite source table](../../modules/infrastructure/qemu/guest_images.py), with distinct source filenames and release-bound base metadata. Downloads must match the pin, and reuse checks a source receipt against both the selected identity and the converted qcow2 hash. Missing or mismatched receipts, altered bytes and residual download/resize artifacts in an otherwise fresh slot fail while preserving evidence. Bootstrap binds the selected Ubuntu release and system Python 3.10 target while retaining the existing bundle pin. Separate the source pin from signature and acquisition provenance. Use [guest and cache evidence](../development/rework_release_handoff.md#provisioning-and-teardown) for observed behavior. Check kernel, cgroup, Python, APT and actual workflow compatibility for each candidate.

For a valid peer preserve QCOW2 and cloud-init identity, owner, group, mode and ACL. Coordinated reprovisioning may change disk contents and invalidate and republish only the ready marker. For an invalid owner slot only the exact sidecar, QCOW2 and derived cloud-init disk are eligible for removal. Preserve current-run YAML and unrelated peers. Report the failing path, operation and operator remedy. Never repair permissions automatically.

## Baked inputs

QEMU seed policy 3 supplies each guest’s static address through [NoCloud network configuration](https://docs.cloud-init.io/en/latest/reference/datasources/nocloud.html#network-config) at boot. New guests use SSH keys with password login and root access over SSH disabled. The initial SSH check waits for cloud-init to finish before setup. Before shutdown a base removes `/etc/netplan/50-cloud-init.yaml` so clones start without the base address. Rebuild bases with an old or missing policy, including legacy bases. Never edit a marker to claim this work.

The marker compares the RM execution playbooks and sorted content hashes for:

- Those playbooks and the separately executed common base-install playbook.
- Active direct roles and their literal include_role/import_role dependencies. The current included dependencies are KubeEdge's Docker/containerd roles.
- Common netperf sources/defaults and, only when enabled, Mahimahi role files and its available cached source payload, excluding .git as the role does.
- The resolved containerd config.toml copied by the selected role, including KubeEdge's explicit Kubernetes source rather than a guessed stack-local path.
- The explicit local Kubernetes node archive when selected. Both the legacy override and the [instrumented recipes](../projects/columbo_on_continuum.md#explicit-software-inputs) require a source. Missing inputs stop recipe resolution before cache use.

The `base_recipe_inputs` mapping records the controller timezone, Mahimahi enablement and source availability, the registry endpoint where Docker or containerd uses it and KubeEdge's consumed repository version. Canonical recipes require an empty prefetch list and record `preloaded_images: []`. The legacy path fingerprints only images selected for that base by the pull operation. Kubernetes-family cloud and edge bases skip preloads. Endpoint bases use their tier requirements. A change in a mutable tag's manifest or config digest invalidates the slot. For a digest-pinned source a mismatched config digest stops recipe resolution before the cache comparison.

Every selected base recipe is preflighted before any owner-cache check or marker invalidation, even if the image is missing. Missing/malformed mandatory playbooks or role task entrypoints/static YAML, missing/unreadable required copied inputs, unavailable image identities and unreadable/non-symlink controller /etc/localtime fail clearly. The timezone is resolved once and reused for guest setup and publication. Mahimahi's absent source is the explicit first-fetch case: preflight records pending-fetch; successful publication after installation binds the then-available payload. Validation itself does not fetch Git or pull images. Old markers lacking the expanded fields are rebuilt through the normal owner-scoped flow, not hand-edited.

For the reviewed common-only, stock Kubernetes 1.27 and stock Kubernetes 1.35 source footprints, relocating an otherwise identical checkout preserves the cache identity. The marker keeps the actual copied-file fingerprints and all other baked variables. Changed or unknown sources and templated recipe values retain the full checkout path. An existing marker using an absolute checkout path can still match at its original path.

## Prepared classroom seed

For the [MPI lesson](../projects/mpi-classroom.md), give each allocation its own approved account, VM addresses, runtime workspace and private results. Reserve two guest addresses and one base address per allocation even on a cache hit. Agree on access and teardown with the instructor before provisioning. Run on a [prepared local QEMU host](../guides/smoke_runner_isolation.md#setup-and-verification) with Docker and the pinned registry image.

From the repository root, prepare three files in `/absolute/private`, replacing that path throughout with your private input directory.

1. Copy the [two-VM case](../../configs/experiments/smoke/software_k8s_two_vm.yaml) to `experiment.yaml`. Set `cores: 4` and `memory_gb: 16` in the VM spec. Keep both targets. Set `use.environment` to `./environment.yaml` and `use.software` to `./software.yaml`.
2. Copy the [Focal environment](../../configs/profiles/environment/local-qemu.yaml) to `environment.yaml`. Under `provider.config` keep `delete_on_exit: false`. Set [your host and network inputs](../guides/configuration_reference.md#configure-the-qemu-environment), including absolute paths to both guest Python files, `regctl` and `flannel_manifest`. Use an empty workspace under a writable parent on the same filesystem.
3. Copy the [stock Kubernetes profile](../../configs/profiles/software/k8s.yaml) to `software.yaml`. Add only `image_pins` and `flannel_manifest_sha256` from the [KubeEdge profile](../../configs/profiles/software/kubeedge-endpoint-runtime.yaml) to the `config` of `k8s-main`. Keep Kubernetes 1.27.0.

The [optional importer](../../projects/course/prepare_seed.py) accepts the sealed schema 2 donor from `360b2dca` under seed policy 3. It requires the baked registry `127.0.0.1:5000` and timezone `/usr/share/zoneinfo/Etc/UTC`. Set `provider.config.registry_port` to `5000` only when free and serialize registry use across accounts. If the baked inputs differ, skip import and build cold on an available port. Use a fresh workspace if a previous attempt left files.

Keep the four donor files together in a private directory. Obtain `COURSE_DONOR_SHA256` from the instructor independently of the copy. The importer checks original hashes, relative backing filename and destination recipe, copies without rebasing and verifies the copies before publishing the cache.

```bash
python3 -m projects.course.prepare_seed /absolute/private/experiment.yaml \
    --donor-receipt /absolute/private/donor/course-donor.json \
    --donor-receipt-sha256 "$COURSE_DONOR_SHA256" \
    --os-image /absolute/private/donor/ubuntu2004.qcow2 \
    --base-image /absolute/private/donor/course-base.qcow2 \
    --ready-marker /absolute/private/donor/original-ready.meta.json \
    --output-dir /absolute/private/import-results
```

Check `course-import.json` in the new invocation directory for `status: cache_published`. Launch with the same configuration for either route.

```bash
python3 continuum.py /absolute/private/experiment.yaml --output-dir /absolute/private/results
```

Require exit zero and `phase_leg.json` with `phase_completed: software` and `guests: intentionally-retained`. Verify actual cache use on the prepared route, fresh overlays and keys, student SSH access to the host and both guests, and two Ready nodes. After admitting the second allocation recheck the first cluster, disk bindings and access. The VMs stay live for class. Arrange [authorized cleanup](runtime_execution_pipeline.md#continuation-and-cleanup) against the exact UUIDs and disks after the lesson. [Source and tested limits](../development/rework_release_handoff.md#classroom-and-monitoring)

## Limits

This is a bounded recipe check, not a general Ansible interpreter or a bit-reproducibility guarantee. Literal included roles are followed conservatively; dynamic role names are unsupported. The existing Mahimahi and instrumented-binary conditions are handled explicitly. Unrelated benchmark frequency/duration, topology and Git revision are not baked inputs. The stock Kubernetes 1.27 runtime pins kubeadm, kubelet and kubectl to `1.27.0-2.1` and containerd.io to `1.7.27-1`; those recipe variables enter the cache identity. Legacy callers using role defaults need separate installed-version evidence. Selecting another `kube_version` does not qualify a new cohort; the separately pinned 1.35 cohort has its own qualification gates.

The default Ubuntu image/download provenance and mutable upstream apt/source contents remain limitations. Base/workload VM disks and cloud-init ISOs are not hashed. Concurrent external changes to recipe sources or registry tags during a build are not synchronized; do not mutate these inputs concurrently. Cache tests do not renew runtime or reproduction certification. See the [acceptance gates](../development/rework_milestone_release_plan.md#5-exact-candidate-acceptance).
