#!/bin/bash
set -euo pipefail
umask 077

mapfile -t hosts < <(awk 'NF {print $1}' /etc/mpi/hostfile)
if (( ${#hosts[@]} != 4 )); then
    echo 'Expected four worker Pods in the MPI hostfile' >&2
    exit 1
fi

identity=/home/mpiuser/.ssh/id_rsa
host_key=$(ssh-keygen -y -f "$identity")
known_hosts=$(mktemp /tmp/mpi-classroom-hosts.XXXXXX)
trap 'rm -f "$known_hosts"' EXIT
for host in "${hosts[@]}"; do
    if [[ ! $host =~ ^[a-z0-9][a-z0-9.-]*$ ]]; then
        echo 'Invalid MPI worker hostname' >&2
        exit 1
    fi
    printf '[%s]:2222 %s\n' "$host" "$host_key" >>"$known_hosts"
done
if [[ $(sort -u "$known_hosts" | wc -l) != 4 ]]; then
    echo 'Expected four distinct MPI worker Pods' >&2
    exit 1
fi

ssh_options=(-F /dev/null -p 2222 -i "$identity" -o IdentitiesOnly=yes -o BatchMode=yes
    -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null
    -o "UserKnownHostsFile=$known_hosts" -o ConnectTimeout=3)
deadline=$((SECONDS + 90))
for host in "${hosts[@]}"; do
    until ssh "${ssh_options[@]}" "$host" true; do
        if (( SECONDS >= deadline )); then
            printf 'Worker readiness deadline exceeded for %s\n' "$host" >&2
            exit 1
        fi
        sleep 1
    done
done

time -p mpirun -np 4 --hostfile /etc/mpi/hostfile --map-by ppr:1:node \
    --display map --output tag --prtemca plm_ssh_no_tree_spawn 1 \
    --prtemca plm_ssh_args "${ssh_options[*]}" /home/mpiuser/mpi_array
