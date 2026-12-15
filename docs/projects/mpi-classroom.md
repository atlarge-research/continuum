# MPI classroom lesson

[Source directory](../../projects/mpi-classroom) · [Documentation index](../README.md)

Run the same four-rank array computation with all workers on one VM, then with two workers on each of the two course VMs. The selected course uses two 4-vCPU, 16-GiB guests. The C program sums the values of a 16-million-element array after updating each partition. The source retains Blaise Barney’s attribution from the original tutorial. [Original lesson and license](https://github.com/atlarge-research/continuum/tree/db466d9ee50b771d411d18de17e3dcb720540ffa)

## Instructor preparation

On the approved image builder, build `projects/mpi-classroom/` for `linux/amd64`. The Dockerfile selects the verified base leaf and obtains compiler inputs from the fixed Debian snapshot. It keeps Open MPI at `5.0.7-1`. Record the verified manifest and config digests after the private build. Give students the approved image reference by digest once the image and deployment have been qualified. [Debian snapshot archive](https://snapshot.debian.org/archive/debian/20260703T000000Z/) · [Open MPI 5.0.7 launcher](https://docs.open-mpi.org/en/v5.0.7/man-openmpi/man1/mpirun.1.html)

The pinned base has APT `3.0.3` without the normal CA bundle. The build mounts the official ISRG Root X1 certificate read-only for the compiler step and verifies its 1,939 bytes against SHA-256 `22b557a27055b33606b6559f37703928d3e4ad79f110b407d04986e1843543d1`. Both APT operations use `Acquire::https::snapshot.debian.org::CaInfo` for that host only, following the pinned method's host-qualified lookup. TLS peer/hostname checks and Debian archive signature checks stay enabled. An update failure stops before installation. The public CA never enters an image layer, and the temporary source and package lists are removed after installation. [Official certificate](https://letsencrypt.org/certs/isrgrootx1.pem) · [CA provenance](https://letsencrypt.org/certificates/) · [APT 3.0.3 method lookup](https://salsa.debian.org/apt-team/apt/-/blob/3.0.3/methods/aptmethod.h)

The selected operator is MPI Operator v0.7.0 at `07a32d9a8cb5e667d754a107cfb0629712811619`. Its upstream manifest SHA-256 is `507d5dc8e12bcef43be5b9c89bc93c450581fedb316c62282d7831720ef7b5c4`, and its selected amd64 controller leaf is `sha256:8215654a81b488a6a1f27205aa6c46dc64c98128ff50b46b411fccebc8890bb0`. Before classroom use, the instructor must verify the manifest, install it through the approved operator workflow and qualify the exact operator on the course’s Kubernetes 1.27 cluster. Upstream v0.7.0 uses Kubernetes 1.34 dependencies. [Operator release](https://github.com/kubeflow/mpi-operator/releases/tag/v0.7.0) · [Pinned manifest](https://github.com/kubeflow/mpi-operator/blob/07a32d9a8cb5e667d754a107cfb0629712811619/deploy/v2beta1/mpi-operator.yaml)

The launcher verifies the worker host key derived from the current MPIJob’s SSH secret. Workers use that job’s key in their pinned image’s `sshd` configuration. The instructor provisions this trust inside the lesson Pods. Student SSH to the physical host and to each course VM uses the separately prepared allocation keys. [Operator SSH secret implementation](https://github.com/kubeflow/mpi-operator/blob/07a32d9a8cb5e667d754a107cfb0629712811619/pkg/controller/mpi_job_controller.go)

## Run the two placement exercises

Run the following commands from `projects/mpi-classroom/` with the prepared course cluster and namespace. Get the two node hostname labels with `kubectl get nodes -L kubernetes.io/hostname`. Set `CONTROLLER` and `WORKER` to those exact labels and `MPI_IMAGE` to the instructor’s pinned lesson image. Use the worker for the single-VM case.

```bash
printf '%s\n' "$MPI_IMAGE" | grep -Eq '^[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}$' || exit 1
for node in "$CONTROLLER" "$WORKER"; do
    printf '%s\n' "$node" | grep -Eq '^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$' || exit 1
done
test "$CONTROLLER" != "$WORKER" || exit 1
sed -e "s|MPI_LESSON_IMAGE|$MPI_IMAGE|g" -e "s|MPI_SINGLE_NODE|$WORKER|g" single.yaml > lesson-single.yaml
sed -e "s|MPI_LESSON_IMAGE|$MPI_IMAGE|g" \
    -e "s|MPI_CONTROLLER_NODE|$CONTROLLER|g" -e "s|MPI_WORKER_NODE|$WORKER|g" \
    distributed.yaml > lesson-distributed.yaml
```

Create `lesson-single.yaml` in the assigned namespace. Observe the launcher and four workers with `kubectl get pods -o wide`. The application logs include a rank map, four partial sums, the final sum and `real` elapsed time. Save the observed Pod placement and logs before deleting the exact job. Repeat with `lesson-distributed.yaml` after the first job is gone. The expected worker placement is four on the selected VM for the first job and two on each VM for the second. Verify placement from the Pods and rank map. Compare the same numerical result across placements and explain the difference in elapsed time. The program uses floating-point accumulation, so its printed sum can differ from a real-arithmetic calculation.

The maintained manifests set placement explicitly and retain the worker Pods until job deletion so their placement can be checked. Both apply any control-plane toleration to the lesson Pods themselves. The launcher reports elapsed time for `mpirun`, including MPI startup. For the delay exercise the instructor configures 100 ms delay and 20 ms jitter in the allocated lesson Pod network namespaces, selecting only opposite-VM lesson peer IPs. The paired run uses the same launcher gates for both exercises and preserves the timed command. After the delayed computation, restore the default queues while the Pods remain alive, then verify exact Job deletion. Development evidence covers the pinned build, MPI Operator on Kubernetes 1.27, the single-VM lesson, both distributed lessons, rule removal and sampled second-allocation availability. [Course development evidence](../rework_release_handoff.md#classroom-and-monitoring)
