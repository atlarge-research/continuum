# MPI classroom lesson

[Lesson files](../../projects/mpi-classroom) · [Classroom seed](../architecture/qemu_cache_contract.md#prepared-classroom-seed) · [Development evidence and holds](../development/rework_release_handoff.md#classroom-and-monitoring)

Compare four ranks on one VM, split across two VMs, then split with delay. Each VM has four vCPUs and 16 GiB. [Blaise Barney’s C program](../../projects/mpi-classroom/mpi_array.c) updates and sums a 16-million-element array in partitions. Retain the [license](../../projects/mpi-classroom/LICENSE) and [original attribution](https://github.com/atlarge-research/continuum/tree/db466d9ee50b771d411d18de17e3dcb720540ffa).

## Instructor preparation

On the approved image builder, build `projects/mpi-classroom/` for `linux/amd64`. The [Dockerfile](../../projects/mpi-classroom/Dockerfile) selects the verified base leaf and obtains compiler inputs from the fixed Debian snapshot. It keeps Open MPI at `5.0.7-1`. Record the verified manifest and config digests after the private build. Give students the qualified image by digest, a cluster context, an exclusive namespace and the two node labels.

The [snapshot](https://snapshot.debian.org/archive/debian/20260703T000000Z/) needs the [ISRG Root X1 certificate](https://letsencrypt.org/certs/isrgrootx1.pem) in the build context. The Dockerfile checks its digest, mounts it read-only and uses it only for the snapshot host. Preserve TLS and Debian signature verification.

The [launcher](../../projects/mpi-classroom/launch.sh) derives worker host trust from the current MPIJob SSH secret. The pinned worker `sshd` uses that key. Verify four distinct worker hosts with one slot each. The 90-second SSH readiness check precedes the timed command. Prepare student allocation keys for the host and VMs separately. [Operator SSH implementation](https://github.com/kubeflow/mpi-operator/blob/07a32d9a8cb5e667d754a107cfb0629712811619/pkg/controller/mpi_job_controller.go)

### Install the operator

Only an authorized instructor should do this on a fresh two-VM teaching cluster. The [v0.7.0 manifest](https://github.com/kubeflow/mpi-operator/blob/07a32d9a8cb5e667d754a107cfb0629712811619/deploy/v2beta1/mpi-operator.yaml) creates nine resources including cluster-wide roles, a binding and the MPIJob resource definition. Keep the administrator context separate from the students’ context. In a fresh Bash session set `CLASS_ADMIN_CONTEXT` to that cluster and `LESSON_DIR` to an existing absolute private directory outside the checkout.

```bash
set -euo pipefail
umask 077
admin=(kubectl --context="${CLASS_ADMIN_CONTEXT:?}")
work=$(mktemp -d "${LESSON_DIR:?}/operator.XXXXXXXX")
cd "$work"
commit=07a32d9a8cb5e667d754a107cfb0629712811619
curl -fsS -o upstream.yaml "https://raw.githubusercontent.com/kubeflow/mpi-operator/$commit/deploy/v2beta1/mpi-operator.yaml"
echo '507d5dc8e12bcef43be5b9c89bc93c450581fedb316c62282d7831720ef7b5c4  upstream.yaml' | sha256sum -c -
operator=docker.io/mpioperator/mpi-operator@sha256:8215654a81b488a6a1f27205aa6c46dc64c98128ff50b46b411fccebc8890bb0
sed "s|image: mpioperator/mpi-operator:0[.]7[.]0$|image: $operator|" upstream.yaml > operator.yaml
grep -Fx "        image: $operator" operator.yaml
"${admin[@]}" get nodes -o wide
"${admin[@]}" get -f operator.yaml --ignore-not-found -o name
```

Check that the two expected nodes are Ready and the last command lists no existing resources. Review `operator.yaml` before [creating the resources](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_create/). If any step fails, stop and inspect what was created before attempting recovery.

```bash
"${admin[@]}" create -f operator.yaml
"${admin[@]}" wait --for=condition=Established --timeout=75s crd/mpijobs.kubeflow.org
"${admin[@]}" -n mpi-operator rollout status deployment/mpi-operator --timeout=150s
"${admin[@]}" -n mpi-operator get pods -l app=mpi-operator \
    -o 'custom-columns=IMAGE:.spec.containers[*].image,READY:.status.containerStatuses[*].ready,ID:.status.containerStatuses[*].imageID'
```

Expect one Ready operator Pod. Check the [image digest](https://kubernetes.io/docs/concepts/containers/images/#image-names) in both `IMAGE` and `ID`. The development lesson ran on Kubernetes v1.27.0 with the same digest from a private mirror. The operator [uses client-go v0.34.1](https://github.com/kubeflow/mpi-operator/blob/07a32d9a8cb5e667d754a107cfb0629712811619/go.mod). Verify the lesson on the selected course cluster before handing it to students. The public reference above requires guest access to Docker Hub. Verify access to the lesson image from both VMs and assign each allocation its own namespace. Retire the operator with the disposable cluster.

## Run the two placement exercises

In a fresh Bash session from `projects/mpi-classroom/` set `CLASS_CONTEXT` and `NAMESPACE` to your assignment. Use the instructor’s `MPI_IMAGE`, an existing private `LESSON_DIR` outside the checkout and the exact `CONTROLLER` and `WORKER` hostname labels. Check the context and both Ready nodes before submission.

```bash
set -euo pipefail
umask 077
test -n "$CLASS_CONTEXT"
test -d "$LESSON_DIR"
[[ $NAMESPACE =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]]
k=(kubectl --context="$CLASS_CONTEXT" --namespace="$NAMESPACE")
"${k[@]}" get nodes -L kubernetes.io/hostname
[[ $MPI_IMAGE =~ ^[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}$ ]]
for node in "$CONTROLLER" "$WORKER"; do
    [[ $node =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]]
done
test "$CONTROLLER" != "$WORKER"
out=$(mktemp -d "$LESSON_DIR/mpi.XXXXXXXX")
sed -e "s|MPI_LESSON_IMAGE|$MPI_IMAGE|g" -e "s|MPI_SINGLE_NODE|$WORKER|g" single.yaml > "$out/single.yaml"
sed -e "s|MPI_LESSON_IMAGE|$MPI_IMAGE|g" \
    -e "s|MPI_CONTROLLER_NODE|$CONTROLLER|g" -e "s|MPI_WORKER_NODE|$WORKER|g" \
    distributed.yaml > "$out/distributed.yaml"
```

Start with `single.yaml`. For the second placement use `distributed.yaml` after cleanup. For the delay exercise arrange [both distributed launches](#compare-with-delay) with the instructor **before submission**.

```bash
file="$out/single.yaml"
job=$("${k[@]}" create -f "$file" -o jsonpath='{.metadata.name}{" "}{.metadata.uid}')
read -r name job_uid <<< "$job"
printf '%s\n' "$job" > "$out/$job_uid.created"
"${k[@]}" get mpijobs.kubeflow.org "$name" -o yaml
"${k[@]}" get jobs,pods -o wide
"${k[@]}" get jobs,pods -o 'custom-columns=NAME:.metadata.name,UID:.metadata.uid,OWNERS:.metadata.ownerReferences[*].uid'
```

If creation fails or the name is in use, stop and leave the existing resources alone. Follow the MPIJob conditions until `Succeeded` or `Failed`. The launcher Job belongs to this MPIJob UID and the launcher Pod belongs to that Job. Identify the four worker Pods owned by the MPIJob. Repeat the queries until you can match the owners. Set `LAUNCHER` to the verified launcher Pod name or leave it empty if none started. Save the observations even on failure.

```bash
"${k[@]}" get mpijobs.kubeflow.org "$name" -o yaml > "$out/$job_uid.yaml"
"${k[@]}" get jobs,pods -o wide > "$out/$job_uid.placement"
if [[ -n ${LAUNCHER:-} ]]; then
    "${k[@]}" logs "$LAUNCHER" -c mpi-launcher > "$out/$job_uid.log" || echo 'Launcher logs unavailable' >&2
fi
```

Match each `Data for node` and `Process rank` from the [rank map](https://docs.open-mpi.org/en/v5.0.7/man-openmpi/man1/mpirun.1.html) to the worker Pod and VM. Expect ranks 0–3 once each, all on the worker VM for single placement and two per VM for distributed placement. Compare the four `mysum` values and `Final sum` across runs. The program reduces single-precision floats. Record `real` seconds for the whole `mpirun` command, including startup.

After saving results and confirming any traffic rules are restored, [delete](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_delete/) only the created MPIJob with its original [UID precondition](https://kubernetes.io/docs/reference/kubernetes-api/definitions/delete-options-v1-meta/). A conflict means stop. Wait for this MPIJob, launcher Job and all five Pods to disappear before reuse.

```bash
[[ $name == teach-mpi-single-vm || $name == teach-mpi-distributed ]]
[[ $job_uid =~ ^[a-f0-9-]{36}$ ]]
uri="/apis/kubeflow.org/v2beta1/namespaces/$NAMESPACE/mpijobs/$name"
printf '{"apiVersion":"v1","kind":"DeleteOptions","propagationPolicy":"Foreground","preconditions":{"uid":"%s"}}\n' "$job_uid" |
    kubectl --context="$CLASS_CONTEXT" delete --raw "$uri" -f -
"${k[@]}" get mpijobs.kubeflow.org,jobs,pods
```

## Compare with delay

Use the distributed template twice, first without shaping and then with it. The stock launcher starts immediately. For this assisted pair the instructor replaces only the launcher container’s `command` in the rendered copy with a shell wrapper like the one below. The operator and image stay the same.

```yaml
command: [/bin/sh, -c]
args:
  - |
    set -eu
    wait_for() {
        left=180
        until test -f "$1"; do
            test "$left" -gt 0 || exit 124
            sleep 1
            left=$((left - 1))
        done
    }
    wait_for /tmp/mpi-start
    status=0
    /usr/local/bin/mpi-classroom-launch || status=$?
    printf '%s\n' "$status" > /tmp/mpi-status.tmp
    mv /tmp/mpi-status.tmp /tmp/mpi-status
    wait_for /tmp/mpi-cleaned
    exit "$status"
```

1. Before each start, the instructor confirms placement, Pod UIDs and IPs. For the shaped case use authorized access inside the five assigned Pod network namespaces. After checking the default `noqueue` state on all five `eth0` interfaces, direct only opposite-VM lesson peers by exact destination IP to a `netem` class with 100 ms delay and 20 ms jitter. Keep other traffic on the unshaped band. Stop before starting if any queue is nondefault or uncertain.
2. Record the shaped class counters before release. Within the launcher container create `/tmp/mpi-start` to release SSH readiness and execution. Watch for `/tmp/mpi-status`. A successful launcher waits for the cleanup acknowledgment.
3. On success or failure compare the counters against the starting values, remove only the owned rules and verify all five original queues while the Pods are live. Confirm access to the other allocation. Create `/tmp/mpi-cleaned` in the launcher and collect the terminal result. Each wait allows about three minutes. A timeout requires inspection and cleanup.

In a development pair, both runs across two VMs printed `2.608458e+14`. Unshaped and shaped elapsed times were 1.57 and 17.14 seconds. The rule also affected cross-VM startup traffic. These single observations illustrate the comparison.
