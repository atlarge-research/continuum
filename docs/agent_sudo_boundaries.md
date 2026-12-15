# Continuum Host Privilege Boundary

Current execution runs repository scripts as the normal user, never root. See `docs/smoke_runner_isolation.md` for setup and commands and `docs/rework_milestone_release_plan.md` for approved scope. Factual runtime claims remain in `docs/release_certification_matrix.md`.

The previous separate smoke account, dedicated repo sync and installed `continuum-hostctl`/`run-continuum-smoke` workflow is retired as an active interface. Do not regenerate, reinstall or add replacement privileged wrappers. Historical evidence keeps its original commands; it is not a current procedure.

## Ordinary runtime

Use `sh scripts/test/setup_agent_host.sh verify` and `sh scripts/test/run_smoke_host.sh <scenario>` as your normal user. These scripts create no account, sudoers rule or installed helper and perform no privilege escalation. Libvirt/KVM and Docker access are high trust. Treat the operator’s home and credentials as exposed to code the user runs.

Do not grant blanket sudo, sudo shell/interpreter access, CAP_FOWNER or automatic recursive ownership repair. Never execute mutable repository Python/shell/Ansible code as root. Guest provisioning's existing privilege model is distinct from controller-side script execution.

## Completed migration

On node4 and node3, replacement verification, private snapshots and scoped numeric UID/GID and ACL audits preceded retirement of the old smoke accounts, private groups and installed helpers. Root-private backups were recorded under `/var/lib/continuum-retired-20261027-node4` and the node3 counterpart. Protected container-store references were out of scope. See `git show 8373ad2:docs/rework_release_handoff.md` around line 1821. This one-time authorization is spent.

Any new administrative action requires separate authority. Before an identity change preserve numeric path metadata, ownership, modes, named and default ACLs, archive checksums, verified contents and disk exclusions. Check every process and domain that could depend on the exact identity. Residual UID or ACL grants can become active on UID reuse. Keep this operator work outside the framework.

## Sandbox differences

If host and sandbox disagree about ownership, groups, setuid or mount access, inspect both contexts before changing host permissions. A sandbox denial is not evidence that sudoers or filesystem permissions need broadening. Use a narrowly justified host escalation only for actions already authorized. Otherwise report the exact blocked action. Do not weaken sandbox or sudoers policy to make an unattended goal proceed.

Private keys, archives, logs, generated runtime state and machine overrides stay outside Git. Removal records must state exact targets and recoverability.
