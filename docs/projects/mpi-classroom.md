# MPI classroom lesson

[Lesson files](../../projects/mpi-classroom) · [Classroom seed](../architecture/qemu_cache_contract.md#prepared-classroom-seed) · [Development evidence and holds](../development/rework_release_handoff.md#classroom-and-monitoring)

Compare four ranks on one VM, split across two VMs, then split with delay. Each VM has four vCPUs and 16 GiB. [Blaise Barney’s C program](../../projects/mpi-classroom/mpi_array.c) updates and sums a 16-million-element array in partitions. Retain the [license](../../projects/mpi-classroom/LICENSE) and [original attribution](https://github.com/atlarge-research/continuum/tree/db466d9ee50b771d411d18de17e3dcb720540ffa).

## Instructor preparation

On the approved image builder, build `projects/mpi-classroom/` for `linux/amd64`. The [Dockerfile](../../projects/mpi-classroom/Dockerfile) selects the verified base leaf and obtains compiler inputs from the fixed Debian snapshot. It keeps Open MPI at `5.0.7-1`. Record the verified manifest and config digests after the private build. Give students the approved image reference by digest once the image and deployment have been qualified. [Debian snapshot archive](https://snapshot.debian.org/archive/debian/20260703T000000Z/) · [Open MPI 5.0.7 launcher](https://docs.open-mpi.org/en/v5.0.7/man-openmpi/man1/mpirun.1.html)

The pinned base has APT `3.0.3` without the normal CA bundle. The build mounts the official ISRG Root X1 certificate read-only for the compiler step and verifies its 1,939 bytes against SHA-256 `22b557a27055b33606b6559f37703928d3e4ad79f110b407d04986e1843543d1`. Both APT operations use `Acquire::https::snapshot.debian.org::CaInfo` for that host only, following the pinned method's host-qualified lookup. TLS peer/hostname checks and Debian archive signature checks stay enabled. An update failure stops before installation. The public CA never enters an image layer, and the temporary source and package lists are removed after installation. [Official certificate](https://letsencrypt.org/certs/isrgrootx1.pem) · [CA provenance](https://letsencrypt.org/certificates/) · [APT 3.0.3 method lookup](https://salsa.debian.org/apt-team/apt/-/blob/3.0.3/methods/aptmethod.h)

The selected operator is MPI Operator v0.7.0 at `07a32d9a8cb5e667d754a107cfb0629712811619`. Its upstream manifest SHA-256 is `507d5dc8e12bcef43be5b9c89bc93c450581fedb316c62282d7831720ef7b5c4`, and its selected amd64 controller leaf is `sha256:8215654a81b488a6a1f27205aa6c46dc64c98128ff50b46b411fccebc8890bb0`. Before classroom use, the instructor must verify the manifest, install it through the approved operator workflow and qualify the exact operator on the course’s Kubernetes 1.27 cluster. Upstream v0.7.0 uses Kubernetes 1.34 dependencies. [Operator release](https://github.com/kubeflow/mpi-operator/releases/tag/v0.7.0) · [Pinned manifest](https://github.com/kubeflow/mpi-operator/blob/07a32d9a8cb5e667d754a107cfb0629712811619/deploy/v2beta1/mpi-operator.yaml)

The [launcher](../../projects/mpi-classroom/launch.sh) derives worker host trust from the current MPIJob SSH secret. The pinned worker `sshd` uses that key. Verify four distinct worker hosts with one slot each. The 90-second SSH readiness check precedes the timed command. Prepare student allocation keys for the host and VMs separately. [Operator SSH implementation](https://github.com/kubeflow/mpi-operator/blob/07a32d9a8cb5e667d754a107cfb0629712811619/pkg/controller/mpi_job_controller.go)

## Run the two placement exercises

From `projects/mpi-classroom/` use `kubectl get nodes -L kubernetes.io/hostname` in the assigned course cluster. Set `CONTROLLER` and `WORKER` to those exact labels, `MPI_IMAGE` to the instructor’s digest reference and `LESSON_DIR` to an existing empty private directory outside the checkout.

```bash
set -eu
test -d "$LESSON_DIR"
printf '%s\n' "$MPI_IMAGE" | grep -Eq '^[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}$' || exit 1
for node in "$CONTROLLER" "$WORKER"; do
    printf '%s\n' "$node" | grep -Eq '^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$' || exit 1
done
test "$CONTROLLER" != "$WORKER" || exit 1
sed -e "s|MPI_LESSON_IMAGE|$MPI_IMAGE|g" -e "s|MPI_SINGLE_NODE|$WORKER|g" single.yaml > "$LESSON_DIR/lesson-single.yaml"
sed -e "s|MPI_LESSON_IMAGE|$MPI_IMAGE|g" \
    -e "s|MPI_CONTROLLER_NODE|$CONTROLLER|g" -e "s|MPI_WORKER_NODE|$WORKER|g" \
    distributed.yaml > "$LESSON_DIR/lesson-distributed.yaml"
```

1. Submit `lesson-single.yaml` only in the assigned namespace. Check the launcher and four workers with `kubectl get pods -o wide`. Expect all four workers on the worker VM. Both templates declare placement, tolerate the control-plane taint and keep workers until job deletion. Save the actual placement, rank map, four partial sums, final sum and `real` elapsed time before deleting the exact MPIJob. Verify deletion.
2. Repeat with `lesson-distributed.yaml`. Require two workers on each VM. Compare results across placements and explain any elapsed difference. Timing includes MPI startup. Floating-point accumulation can differ from exact arithmetic.
3. For the delayed pair arrange instructor assistance first. The supplied launcher starts as soon as SSH is ready. Use matching gates for both distributed runs and preserve the timed command. Apply 100 ms delay and 20 ms jitter only to opposite-VM lesson peers inside the allocated Pod network namespaces. Verify placement and counters. Restore and verify all five default queues while the Pods are alive. Check exact deletion and the other allocation’s availability.
