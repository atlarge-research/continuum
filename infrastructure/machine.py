"""\
Define Machine object and functions to work with this object
The Machine object represents a physical machine used to run this benchmark
"""

import fcntl  # Linux-only, which is OK for Continuum deployments
import getpass
import logging
import math
import os
import random
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time

from infrastructure.ansible import scoped_ssh_options

_RESUME_SSH_MARKER = "CONTINUUM_RESUME_SSH_READY_V1"
_SYNTHETIC_NONZERO_MARKER = "Command exited with non-zero return code"
_PROCESS_CLEANUP_GRACE_SECONDS = 2
_VERIFIED_WORKER_OPTIONS = ["-o", "StrictHostKeyChecking=yes", "-o", "ControlPath=none"]

# -----------------------------
# Helper utilities
# -----------------------------


def _ssh_connection_options(config):
    return [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=%s" % config.get("ssh_connect_timeout", 10),
        "-o", "ServerAliveInterval=%s" % config.get("ssh_server_alive_interval", 5),
        "-o", "ServerAliveCountMax=%s" % config.get("ssh_server_alive_count_max", 3),
    ]


def _sftp_path(path):
    """Quote one SFTP batch operand."""
    if any(char in path for char in "\r\n\0"):
        raise ValueError("SFTP paths cannot contain a line break or NUL")
    if path.startswith("-"):
        path = "./" + path
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def physical_ssh_arguments(config, target, argv):
    """Use the existing verified physical-host policy for a foreground connection."""
    return ['/usr/bin/ssh', *_ssh_connection_options(config), *_VERIFIED_WORKER_OPTIONS,
            '--', target, shlex.join(argv)]


def _shlex_join(argv):
    """Fallback for shlex.join() on Python <3.8

    Args:
        argv (list(str)): List of arguments to join

    Returns:
        str: Joined arguments
    """
    try:
        return shlex.join(argv)
    except AttributeError:
        return " ".join(shlex.quote(a) for a in argv)


def _normalize_commands(command, shell):
    """Normalize 'command' into a list of commands.

    Returned format:
      - list[str] if shell==True  (each element is a shell command string)
      - list[list[str]] if shell==False (each element is argv list)

    Args:
        command (str or list(str)): Command to normalize
        shell (bool): If True, return a list of shell commands

    Returns:
        list(str) or list(list(str)): Normalized command
    """
    if command is None:
        return []

    # Single command string
    if isinstance(command, str):
        if shell:
            return [command]
        # shell=False: split if needed (safe default; preserves single-word too)
        return [shlex.split(command) if any(c.isspace() for c in command) else [command]]

    # Already a list
    if not isinstance(command, list) or len(command) == 0:
        return []

    # A flat string list is one argv command. Token contents never determine command shape.
    if all(isinstance(x, str) for x in command) and not shell:
        return [command]

    # Otherwise it's a list of commands (each element either str or argv list)
    normalized = []
    for c in command:
        if isinstance(c, str):
            if shell:
                normalized.append(c)
            else:
                normalized.append(shlex.split(c) if any(ch.isspace() for ch in c) else [c])
        elif isinstance(c, list) and all(isinstance(x, str) for x in c):
            if shell:
                normalized.append(_shlex_join(c))
            else:
                normalized.append(c)
        else:
            raise TypeError(f"Unsupported command element type: {type(c)}")
    return normalized


def _ssh_target_host(target):
    """Return host/IP component from ssh target.

    Args:
        target (str): SSH target

    Returns:
        str: Host/IP component from ssh target
    """
    if not target:
        return None
    return target.split("@")[-1]


def _is_accepted_ssh_host_notice(line, target):
    """Recognize one complete OpenSSH acceptance notice for this managed target."""
    host = _ssh_target_host(target)
    if not host:
        return False
    pattern = (
        r"Warning: Permanently added '" + re.escape(host)
        + r"(?:,[^\s,']+)?' \([A-Za-z0-9][A-Za-z0-9@._+-]*\) "
        r"to the list of known hosts\.\r?"
    )
    return re.fullmatch(pattern, line) is not None


def _classify_ssh_error(stderr_lines, stdout_lines):
    """Classify SSH error type based primarily on stderr (fallback to stdout).

    Args:
        stderr_lines (list(str)): List of stderr lines
        stdout_lines (list(str)): List of stdout lines

    Returns:
        str: SSH error type
    """
    lines = (stderr_lines or []) + (stdout_lines or [])
    if not lines:
        return None

    combined = " ".join(lines).lower()

    # Host key issues
    hostkey_patterns = [
        "remote host identification has changed",
        "host key verification failed",
        "possible dns spoofing detected",
        "offending key",
        "offending ecdsa key",
        "offending ed25519 key",
    ]
    if any(p in combined for p in hostkey_patterns):
        return "hostkey"

    # Auth issues
    auth_patterns = [
        "permission denied",
        "publickey",
        "authentication failed",
        "too many authentication failures",
    ]
    if any(p in combined for p in auth_patterns):
        return "auth"

    # Transient connectivity issues
    transient_patterns = [
        "connection timed out",
        "connection reset by peer",
        "broken pipe",
        "no route to host",
        "connection closed",
        "connection refused",
        "network is unreachable",
        "could not resolve hostname",
        "operation timed out",
        "kex_exchange_identification",
        "connection aborted",
    ]
    if any(p in combined for p in transient_patterns):
        return "transient"

    return None


def _locked_known_hosts_update(known_hosts_path, fn):
    """Acquire an exclusive lock on known_hosts while mutating it.

    Args:
        known_hosts_path (str): Path to known_hosts file
        fn (function): Function to execute with the lock
    """
    os.makedirs(os.path.dirname(known_hosts_path), exist_ok=True)
    # a+ ensures file exists
    with open(known_hosts_path, "a+", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            fn()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _repair_known_hosts(known_hosts_path, host):
    """Remove stale known_hosts entry and re-scan host key.

    Note: We keep this as a pragmatic 'self-healing' step, but we do it under a file lock
    and without shell=True to reduce surprises/races.

    Args:
        known_hosts_path (str): Path to known_hosts file
        host (str): Host to remove and re-scan
    """
    if not host:
        return

    def _do():
        subprocess.run(
            ["ssh-keygen", "-f", known_hosts_path, "-R", host],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        scan = subprocess.run(
            ["ssh-keyscan", "-H", host],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if scan.stdout:
            with open(known_hosts_path, "a", encoding="utf-8") as out:
                out.write(scan.stdout.decode("utf-8", errors="replace"))

    _locked_known_hosts_update(known_hosts_path, _do)


def _async_reap(process, desc=""):
    """Reap a child process without blocking the caller.

    Args:
        process (subprocess.Popen): Process to reap
        desc (str): Description of the process
    """

    def _waiter():
        try:
            process.wait()
        except Exception as e:
            logging.debug("Async reap failed for %s: %s", desc, e)

    t = threading.Thread(target=_waiter, daemon=True)
    t.start()


def _terminate_bounded_process(process):
    """Kill the owned local session and reap its leader within a fixed cleanup grace."""
    deadline = time.monotonic() + _PROCESS_CLEANUP_GRACE_SECONDS
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        return process.communicate(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as exc:
        # An escaped descendant may hold capture pipes. Never wait indefinitely on it.
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        process.wait(timeout=max(0, deadline - time.monotonic()))
        raise RuntimeError("Timed-out command capture pipes did not close during cleanup") from exc


def _run_bounded_command(command, shell, executable, env, timeout_seconds):
    """Execute one command with a local process-group lifetime and bounded cleanup."""
    deadline = time.monotonic() + timeout_seconds
    # Explicit lifetime management avoids Popen.__exit__'s unbounded wait.
    process = subprocess.Popen(  # pylint: disable=consider-using-with
        command, shell=shell, executable=executable, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    try:
        timed_out = False
        try:
            stdout, stderr = process.communicate(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            stdout, stderr = _terminate_bounded_process(process)
        except BaseException:
            try:
                _terminate_bounded_process(process)
            except Exception:  # pylint: disable=broad-except
                logging.exception("Could not clean up cancelled command %s", process.pid)
            raise
        output = stdout.decode("utf-8", errors="replace").splitlines() if stdout else []
        errors = stderr.decode("utf-8", errors="replace").splitlines() if stderr else []
        if timed_out:
            errors.append("Command timed out after %.3fs: %s" % (timeout_seconds, command))
        elif process.returncode:
            errors.append("Command exited with non-zero return code %s: %s" % (
                process.returncode, command
            ))
        return [[output, errors]]
    finally:
        # Popen.__exit__ waits without a timeout; cleanup here must never do that.
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def _backoff_seconds(attempt, cap=30.0):
    """Exponential backoff with jitter; attempt starts at 1.

    Args:
        attempt (int): Attempt number
        cap (float): Maximum backoff time

    Returns:
        float: Backoff time in seconds
    """
    base = min(cap, 2**attempt)
    jitter = random.uniform(0, 0.25 * base)
    return base + jitter


# -----------------------------
# Machine class
# -----------------------------


class Machine:
    """The Machine object represent one physical machine Continuum runs on.
    The object includes all information about the machine, mainly info on
    the virtual machines that run on that particular physical machine.
    """

    def __init__(self, name, is_local):
        """Initialize the object

        Args:
            name (str): Name of this node, also functions as ssh target
            is_local (bool): Is this the machine on which the benchmark is started by the user
        """
        self.name = name
        self.is_local = is_local

        # Name with only alphanumeric characters
        self.name_sanitized = re.sub(r"\W+", "", name)

        # Assume user@ip as name for remote nodes
        if is_local:
            self.user = str(getpass.getuser())
            self.ip = ""
        else:
            self.user = name.split("@")[0]
            self.ip = name.split("@")[1]

        # Cores on this machine
        self.cores = 0

        # VM info
        self.cloud_controller = 0
        self.clouds = 0
        self.edges = 0
        self.endpoints = 0

        self.cloud_controller_ips = []
        self.cloud_ips = []
        self.edge_ips = []
        self.endpoint_ips = []
        self.base_ips = []

        # Internal IPs, used for communication between VMs
        self.cloud_controller_ips_internal = []
        self.cloud_ips_internal = []
        self.edge_ips_internal = []
        self.endpoint_ips_internal = []

        self.cloud_controller_names = []
        self.cloud_names = []
        self.edge_names = []
        self.endpoint_names = []
        self.base_names = []

    def __repr__(self):
        """Returns this string when called as print(machine_object)"""
        return """
[ MACHINE NAME: %20s ]
IS_LOCAL                    %s
NAME_SANITIZED              %s
USER                        %s
IP                          %s
CORES                       %i
CLOUD_CONTROLLER            %i
CLOUDS                      %i
EDGES                       %i
ENDPOINTS                   %i
CLOUD_CONTROLLER_IPS (int)  %s (%s)
CLOUD_IPS (int)             %s (%s)
EDGE_IPS (int)              %s (%s)
ENDPOINT_IPS (int)          %s (%s)
BASE_IPS                    %s
CLOUD_CONTROLLER_NAMES      %s
CLOUD_NAMES                 %s
EDGE_NAMES                  %s
ENDPOINT_NAMES              %s
BASE_NAMES                  %s""" % (
            self.name,
            str(self.is_local),
            self.name_sanitized,
            self.user,
            self.ip,
            self.cores,
            self.cloud_controller,
            self.clouds,
            self.edges,
            self.endpoints,
            ", ".join(self.cloud_controller_ips),
            ", ".join(self.cloud_controller_ips_internal),
            ", ".join(self.cloud_ips),
            ", ".join(self.cloud_ips_internal),
            ", ".join(self.edge_ips),
            ", ".join(self.edge_ips_internal),
            ", ".join(self.endpoint_ips),
            ", ".join(self.endpoint_ips_internal),
            ", ".join(self.base_ips),
            ", ".join(self.cloud_controller_names),
            ", ".join(self.cloud_names),
            ", ".join(self.edge_names),
            ", ".join(self.endpoint_names),
            ", ".join(self.base_names),
        )

    def process(
        self,
        config,
        command,
        shell=False,
        env=None,
        ssh=None,
        ssh_key=True,
        retryonoutput=False,
        wait=True,
        timeout_seconds=None,
        *,
        report_nonzero=False,
    ):
        """Execute a process using subprocess, return the output/error of the process.

        Managed SSH to this machine's physical address uses the operator's verified host keys.

        Args:
            command (str or list): command(s) to be executed
            config (dict): Parsed configuration
            shell (bool): run locally via /bin/bash if True
            env (dict): env vars
            ssh (str or list[str]): SSH target(s) for guest or physical host commands
            ssh_key (bool): Use the custom SSH key for VMs
            retryonoutput (bool): Retry on empty output
            wait (bool): If False, return immediately (used for nohup/& patterns)
            timeout_seconds (float | None): Opt-in single waited command budget, no retries
                or host-key repair; timeout/cancellation cleanup has a separate two-second grace.
            report_nonzero (bool): Report nonzero status even with an explicit stdout failure.

        Returns:
            list([output_lines, error_lines]) one per command
        """
        operation_guard = self.__dict__.get('_continuum_operation_guard')
        if operation_guard is None:
            operation_guard = config.get('_qemu_guard_check')
        if operation_guard is not None:
            operation_guard()
        executable = "/bin/bash" if shell else None

        if timeout_seconds is not None:
            if (isinstance(timeout_seconds, bool)
                    or not isinstance(timeout_seconds, (int, float))
                    or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
                raise ValueError("timeout_seconds must be finite and > 0")
            if not wait:
                raise ValueError("timeout_seconds requires wait=True")

        commands = _normalize_commands(command, shell=shell)
        if not commands:
            if timeout_seconds is not None:
                raise ValueError("timeout_seconds requires exactly one command")
            return [] if not wait else []

        # Expand ssh targets to per-command list
        ssh_targets = [None] * len(commands)
        if ssh is not None:
            if isinstance(ssh, str):
                ssh = [ssh]
            if len(ssh) == 1 and len(commands) > 1:
                ssh = ssh * len(commands)
            if len(commands) == 1 and len(ssh) > 1:
                commands = commands * len(ssh)
                ssh_targets = [None] * len(commands)

            # Guest trust may be scoped to the run. Physical owners use OpenSSH's trust store.
            home = config.get("home", os.path.expanduser("~"))
            known_hosts = config.get(
                "ssh_known_hosts_file",
                os.path.join(home, ".ssh", "known_hosts"),
            )

            guest_key_policy = config.get("ssh_strict_host_key_checking", "accept-new")

            for i, (c, s) in enumerate(zip(commands, ssh)):
                if s is None:
                    continue
                if self.is_local and s == self.name:
                    # can't ssh to the machine you're already on
                    continue

                physical_host = s == self.name
                pinned = config.get("ssh_pinned_host_keys") and not physical_host
                # IMPORTANT: options MUST come before destination
                if pinned:
                    if not ssh_key:
                        raise ValueError("Pinned guest SSH requires the run identity key")
                    ssh_argv = ["ssh", *scoped_ssh_options(config["ssh_known_hosts_file"])]
                elif physical_host:
                    ssh_argv = ["ssh", *_ssh_connection_options(config)]
                    ssh_argv += _VERIFIED_WORKER_OPTIONS
                else:
                    ssh_argv = [
                        "ssh", *_ssh_connection_options(config),
                        "-o",
                        f"UserKnownHostsFile={known_hosts}",
                        "-o",
                        f"StrictHostKeyChecking={guest_key_policy}",
                    ]
                if ssh_key and s != self.name:
                    ssh_argv += ["-i", config["ssh_key"]]
                if physical_host or pinned:
                    ssh_argv.append("--")

                # remote command portion
                if shell:
                    # local shell=True => entire local command must be a string
                    remote_cmd = c if isinstance(c, str) else _shlex_join(c)
                    full_argv = ssh_argv + [s, remote_cmd]
                    commands[i] = _shlex_join(full_argv)  # safe string for local bash
                else:
                    # local shell=False => argv list
                    remote_argv = (
                        c
                        if isinstance(c, list)
                        else (shlex.split(c) if any(ch.isspace() for ch in c) else [c])
                    )
                    commands[i] = ssh_argv + [s] + remote_argv

                ssh_targets[i] = s

        if timeout_seconds is not None:
            if len(commands) != 1:
                raise ValueError("timeout_seconds requires exactly one effective command")
            result = _run_bounded_command(commands[0], shell, executable, env, timeout_seconds)
            if ssh_targets[0] and not result[0][1]:
                return result
            # Preserve the same narrow accepted-host-notice filtering for successful SSH.
            if ssh_targets[0] and all(
                _is_accepted_ssh_host_notice(line, ssh_targets[0]) for line in result[0][1]
            ):
                for line in result[0][1]:
                    logging.info("SSH host acceptance for %s: %s", ssh_targets[0], line)
                result[0][1] = []
            return result

        # Execute all commands, max 100 at a time
        batchsize = 100
        outputs = [None] * len(commands)
        rcs = [None] * len(commands)

        def _run_indices(indices, do_wait):
            """Run a batch of commands.

            Args:
                indices (list(int)): List of indices to run
                do_wait (bool): If True, wait for the commands to complete
            """
            for i in range(0, len(indices), batchsize):
                batch_indices = indices[i : i + batchsize]
                processes = []

                for idx in batch_indices:
                    c = commands[idx]
                    logging.debug("Start subprocess: %s", c)
                    p = subprocess.Popen(
                        c,
                        shell=shell,
                        executable=executable,
                        env=env,
                        stdout=subprocess.PIPE if do_wait else subprocess.DEVNULL,
                        stderr=subprocess.PIPE if do_wait else subprocess.DEVNULL,
                    )
                    processes.append((idx, p))

                if not do_wait:
                    # Do not block, but ensure children are reaped eventually
                    for idx, p in processes:
                        _async_reap(p, desc=str(commands[idx])[:80])
                    continue

                for idx, p in processes:
                    stdout, stderr = p.communicate()
                    rcs[idx] = p.returncode

                    out_lines = (
                        stdout.decode("utf-8", errors="replace").split("\n") if stdout else []
                    )
                    err_lines = (
                        stderr.decode("utf-8", errors="replace").split("\n") if stderr else []
                    )

                    if out_lines and out_lines[-1] == "":
                        out_lines = out_lines[:-1]
                    if err_lines and err_lines[-1] == "":
                        err_lines = err_lines[:-1]

                    outputs[idx] = [out_lines, err_lines]

        all_indices = list(range(len(commands)))
        _run_indices(all_indices, do_wait=wait)

        if not wait:
            # preserve current semantics: fire-and-forget returns empty list
            return []

        # Retry policy (configurable via config keys, but defaults keep behavior compact)
        max_transient_retries = int(config.get("ssh_transient_retries", 3))
        max_hostkey_retries = (
            0 if config.get("ssh_pinned_host_keys") else int(config.get("ssh_hostkey_retries", 2))
        )
        max_auth_retries = int(config.get("ssh_auth_retries", 1))
        max_output_retries = int(config.get("output_retries", 5))

        transient_counts = {i: 0 for i in all_indices}
        hostkey_counts = {i: 0 for i in all_indices}
        auth_counts = {i: 0 for i in all_indices}
        output_counts = {i: 0 for i in all_indices}

        while True:
            retry_indices = []
            max_attempt_for_sleep = 0
            any_sleep = False

            for idx in all_indices:
                out, err = outputs[idx]
                rc = rcs[idx]

                # Only retry failures (except retryonoutput behaviour)
                is_failure = (rc is None) or (rc != 0)

                # Retry on empty output (even if rc==0) when explicitly requested
                if retryonoutput and (not out) and output_counts[idx] < max_output_retries:
                    output_counts[idx] += 1
                    retry_indices.append(idx)
                    any_sleep = True
                    max_attempt_for_sleep = max(max_attempt_for_sleep, output_counts[idx])
                    continue

                # SSH-specific retries
                target = ssh_targets[idx]
                if not target or not is_failure:
                    continue

                err_type = _classify_ssh_error(err, out)
                if not err_type:
                    continue

                host = _ssh_target_host(target)

                if err_type == "transient" and transient_counts[idx] < max_transient_retries:
                    transient_counts[idx] += 1
                    retry_indices.append(idx)
                    any_sleep = True
                    max_attempt_for_sleep = max(max_attempt_for_sleep, transient_counts[idx])

                elif (
                    err_type == "hostkey"
                    and target != self.name
                    and hostkey_counts[idx] < max_hostkey_retries
                ):
                    hostkey_counts[idx] += 1
                    # Repair known_hosts for this host and retry
                    home = config.get("home", os.path.expanduser("~"))
                    known_hosts = config.get(
                        "ssh_known_hosts_file",
                        os.path.join(home, ".ssh", "known_hosts"),
                    )
                    logging.warning("SSH hostkey issue for %s; repairing %s", host, known_hosts)
                    _repair_known_hosts(known_hosts, host)
                    retry_indices.append(idx)
                    any_sleep = True
                    max_attempt_for_sleep = max(max_attempt_for_sleep, hostkey_counts[idx])

                elif err_type == "auth" and auth_counts[idx] < max_auth_retries:
                    auth_counts[idx] += 1
                    # One retry only; if it keeps failing, surface it clearly.
                    logging.warning(
                        "SSH auth issue for %s; retrying (%d/%d)",
                        host,
                        auth_counts[idx],
                        max_auth_retries,
                    )
                    retry_indices.append(idx)
                    any_sleep = True
                    max_attempt_for_sleep = max(max_attempt_for_sleep, auth_counts[idx])

            if not retry_indices:
                break

            sleep_s = _backoff_seconds(max_attempt_for_sleep, cap=30.0) if any_sleep else 0.0
            logging.warning(
                "Retrying %d command(s) in %.1fs (attempt=%d)",
                len(retry_indices),
                sleep_s,
                max_attempt_for_sleep,
            )
            time.sleep(sleep_s)

            _run_indices(retry_indices, do_wait=True)

        for idx in all_indices:
            out, err = outputs[idx]
            rc = rcs[idx]
            if rc == 0 and ssh_targets[idx]:
                command_errors = []
                for line in err:
                    if _is_accepted_ssh_host_notice(line, ssh_targets[idx]):
                        logging.info("SSH host acceptance for %s: %s", ssh_targets[idx],
                                     line.rstrip("\r"))
                    else:
                        command_errors.append(line)
                outputs[idx] = [out, command_errors]
            if rc in (None, 0):
                continue

            if not report_nonzero and any("FAILED!" in line for line in out):
                continue

            command_text = commands[idx] if shell else _shlex_join(commands[idx])
            err = list(err)
            synthetic = "Command exited with non-zero return code %s: %s" % (rc, command_text)
            if synthetic not in err:
                err.append(synthetic)
            outputs[idx] = [out, err]

        return outputs

    def process_on_owner(self, config, command, *, timeout_seconds=None):
        """Run argv on this physical host, preserving literal remote arguments."""
        if self.is_local:
            return self.process(config, command, timeout_seconds=timeout_seconds)
        return self.process(
            config, [shlex.quote(argument) for argument in command],
            ssh=self.name, ssh_key=False, timeout_seconds=timeout_seconds,
        )

    def copy_to_worker(self, config, sources, destination):
        """Send exact files to this verified worker, preserving source modes."""
        if self.is_local:
            raise ValueError("Worker copy requires a remote owner")
        target = _sftp_path(destination)
        if not sources:
            return [[], []]
        with tempfile.TemporaryDirectory(prefix="continuum-sftp-") as staging:
            batch = os.path.join(staging, "batch")
            with open(batch, "w", encoding="utf-8") as stream:
                for index, source in enumerate(sources):
                    operand = _sftp_path(source)
                    remote_path = target
                    if any(char in source for char in "*?[]\\"):
                        # SFTP globs the local operand even when it was quoted.
                        # Use a literal alias so another matching file is never sent.
                        alias = os.path.join(staging, str(index))
                        os.symlink(os.path.abspath(source), alias)
                        operand = _sftp_path(alias)
                        remote_path = _sftp_path(
                            os.path.join(destination, os.path.basename(source))
                        )
                    stream.write(f"@put -p {operand} {remote_path}\n")
            argv = [
                "sftp", *_ssh_connection_options(config), *_VERIFIED_WORKER_OPTIONS,
                "-b", batch, "--", self.name,
            ]
            return self.process(config, argv, timeout_seconds=120)[0]

    def check_hardware(self, config):
        """Get the amount of physical cores for this machine. This automatically functions as
        reachability check for this machine.

        Args:
            config (dict): Parsed configuration
        """
        # Cloud providers have seemingly unlimited cores
        if config["infrastructure"]["provider"] in ["gcp", "aws"]:
            self.cores = 100000
            return

        logging.info("Check hardware of node %s", self.name)
        cmd = "lscpu"

        if self.is_local:
            output, error = self.process(config, [cmd])[0]
        else:
            output, error = self.process(config, [cmd], ssh=self.name, ssh_key=False)[0]

        if not output:
            logging.error("".join(error))
            sys.exit(1)

        threads = -1
        threads_per_core = -1
        for line in output:
            if line.startswith("CPU(s):"):
                threads = int(line.split(":")[-1])
            if line.startswith("Thread(s) per core:"):
                threads_per_core = int(line.split(":")[-1])

        if threads == -1 or threads_per_core == -1:
            logging.error("Command did not produce the expected output: %s", "".join(output))
            sys.exit(1)

        logging.debug("Threads: %s | Threads_per_core: %s", threads, threads_per_core)
        self.cores = int(threads / threads_per_core)

    def copy_files(self, config, source, dest, recursive=False):
        """Copy files from host machine to destination machine.

        Args:
            config (dict): Parsed configuration
            source (str): Source file or directory
            dest (str): Destination file or directory
            recursive (bool, optional): Copy recursively. Defaults to False

        Returns:
            list(list(str), list(str)): Return a list of [output, error] lists, one per command.
        """
        rec = ""
        if recursive:
            rec = "-r "

        if self.is_local:
            command = ["cp " + rec + source + " " + dest]
        else:
            command = ["scp " + rec + source + " " + dest]

        return self.process(config, command, shell=True)[0]


def make_machine_objects(config):
    """Initialize machine objects

    Args:
        config (dict): Parsed configuration

    Returns:
        list(Machine object): List of machine objects representing physical machines
    """
    logging.info("Initialize machine objects")
    return [Machine("local", True)] + [
        Machine(name, False) for name in config["infrastructure"]["external_physical_machines"]
    ]


def remove_idle(machines, nodes_per_machine):
    """Remove (physical) machines that won't be used.

    Args:
        machines (list(Machine object)): List of machine objects representing physical machines
        nodes_per_machine (list(set)): List of 'cloud', 'edge', 'endpoint' sets containing
            the number of those machines per physical node

    Returns:
        tuple(list(Machine object), list(set)): Tuple containing the updated list of physical
            machines and the updated list of 'cloud', 'edge', 'endpoint' sets containing the number
            of those machines per physical node
    """
    logging.info("Update machine list based on whether they will actually be used")
    new_machines = []
    new_nodes_per_machine = []
    for machine, nodes in zip(machines, nodes_per_machine):
        if nodes["cloud"] + nodes["edge"] + nodes["endpoint"] > 0:
            new_machines.append(machine)
            new_nodes_per_machine.append(nodes)

    m1 = "" if len(machines) <= 1 else "s"
    m2 = "" if len(new_machines) <= 1 else "s"
    logging.debug(
        "User offered %i machine%s, we will use %i machine%s",
        len(machines),
        m1,
        len(new_machines),
        m2,
    )
    return (new_machines, new_nodes_per_machine)


def gather_ssh(config, machines):
    """Get a list of all VM name@ip for SSH, save to config for easy access

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
    """
    logging.debug("Get SSH targets of controllers/workers")

    config["cloud_ssh"] = []
    config["edge_ssh"] = []
    config["endpoint_ssh"] = []

    for machine in machines:
        for name, ip in zip(
            machine.cloud_controller_names + machine.cloud_names,
            machine.cloud_controller_ips + machine.cloud_ips,
        ):
            config["cloud_ssh"].append(name + "@" + ip)

        for name, ip in zip(machine.edge_names, machine.edge_ips):
            config["edge_ssh"].append(name + "@" + ip)

        for name, ip in zip(machine.endpoint_names, machine.endpoint_ips):
            config["endpoint_ssh"].append(name + "@" + ip)

    logging.debug("Cloud SSH: %s", ", ".join(config["cloud_ssh"]))
    logging.debug("Edge SSH: %s", ", ".join(config["edge_ssh"]))
    logging.debug("Endpoint SSH: %s", ", ".join(config["endpoint_ssh"]))


def validate_resume_ssh_reachability(config, machines):
    """Require positive SSH reachability evidence from every managed guest.

    ``Machine.process`` supplies the bounded SSH retry policy. This function invokes it once
    for all expected targets and validates its ordered per-target results without adding a
    second retry layer.

    Args:
        config (dict): Parsed configuration restored from state.
        machines (list(Machine)): Physical owners and managed guests reconstructed from state.

    Returns:
        list(str): Managed SSH targets in deterministic state order.

    Raises:
        RuntimeError: If state topology is malformed or any target lacks exact marker evidence.
    """
    target_fields = (
        ("cloud controller", "cloud_controller_names", "cloud_controller_ips", "cloud_controller"),
        ("cloud", "cloud_names", "cloud_ips", "clouds"),
        ("edge", "edge_names", "edge_ips", "edges"),
        ("endpoint", "endpoint_names", "endpoint_ips", "endpoints"),
    )
    targets = []
    seen_pairs = {}
    seen_names = {}
    seen_ips = {}
    reconstructed_totals = {"cloud": 0, "edge": 0, "endpoint": 0}
    for owner_index, owner in enumerate(machines):
        for category, names_field, ips_field, count_field in target_fields:
            names = getattr(owner, names_field, None)
            ips = getattr(owner, ips_field, None)
            count = getattr(owner, count_field, None)
            if not isinstance(names, list):
                raise RuntimeError(
                    "resume state %s names for owner %d must be a list"
                    % (category, owner_index)
                )
            if not isinstance(ips, list):
                raise RuntimeError(
                    "resume state %s IPs for owner %d must be a list"
                    % (category, owner_index)
                )
            if len(names) != len(ips):
                raise RuntimeError(
                    "resume state %s topology length mismatch for owner %d: %d names, %d IPs"
                    % (category, owner_index, len(names), len(ips))
                )
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise RuntimeError(
                    "resume state %s count for owner %d must be a non-negative integer"
                    % (category, owner_index)
                )
            if count != len(names):
                raise RuntimeError(
                    "resume state %s count mismatch for owner %d: recorded %d, reconstructed %d"
                    % (category, owner_index, count, len(names))
                )
            if category == "cloud controller":
                reconstructed_totals["cloud"] += count
            elif category in reconstructed_totals:
                reconstructed_totals[category] += count
            for name, ip in zip(names, ips):
                if (
                    not isinstance(name, str)
                    or not name.strip()
                    or not isinstance(ip, str)
                    or not ip.strip()
                ):
                    raise RuntimeError(
                        "resume state %s topology has an invalid guest name or IP for owner %d"
                        % (category, owner_index)
                    )
                location = "%s owner %d" % (category, owner_index)
                pair = (name, ip)
                if pair in seen_pairs:
                    raise RuntimeError(
                        "resume state has duplicate managed guest pair %s@%s in %s; "
                        "first seen in %s"
                        % (name, ip, location, seen_pairs[pair])
                    )
                if name in seen_names:
                    raise RuntimeError(
                        "resume state has duplicate guest name %s in %s; first seen in %s"
                        % (name, location, seen_names[name])
                    )
                if ip in seen_ips:
                    raise RuntimeError(
                        "resume state has duplicate guest IP %s in %s; first seen in %s"
                        % (ip, location, seen_ips[ip])
                    )
                seen_pairs[pair] = location
                seen_names[name] = location
                seen_ips[ip] = location
                target = "%s@%s" % (name, ip)
                targets.append(target)

    infrastructure_config = config.get("infrastructure")
    if not isinstance(infrastructure_config, dict):
        raise RuntimeError("resume configuration is missing infrastructure counts")
    for category, config_field in (
        ("cloud", "cloud_nodes"),
        ("edge", "edge_nodes"),
        ("endpoint", "endpoint_nodes"),
    ):
        configured_count = infrastructure_config.get(config_field)
        if (
            isinstance(configured_count, bool)
            or not isinstance(configured_count, int)
            or configured_count < 0
        ):
            raise RuntimeError(
                "resume configuration %s must be a non-negative integer" % (config_field,)
            )
        if configured_count != reconstructed_totals[category]:
            raise RuntimeError(
                "resume configuration %s count mismatch: configured %d, reconstructed %d"
                % (config_field, configured_count, reconstructed_totals[category])
            )

    if not targets:
        raise RuntimeError("resume state contains no managed guests to validate")

    try:
        results = machines[0].process(
            config,
            ["printf", _RESUME_SSH_MARKER],
            ssh=targets,
        )
    except Exception as exc:
        raise RuntimeError(
            "SSH preflight raised while probing managed guests %s: %s"
            % (", ".join(targets), exc)
        ) from exc

    if not isinstance(results, list):
        raise RuntimeError("SSH preflight returned malformed results for all managed guests")

    failures = []
    for index, target in enumerate(targets):
        if index >= len(results):
            failures.append("%s (missing result)" % (target,))
            continue
        result = results[index]
        if not isinstance(result, (list, tuple)) or len(result) != 2:
            failures.append("%s (malformed result)" % (target,))
            continue
        output, error = result
        if not isinstance(output, list) or not isinstance(error, list):
            failures.append("%s (malformed output)" % (target,))
            continue
        if any(_SYNTHETIC_NONZERO_MARKER in str(line) for line in error):
            failures.append("%s (command failed)" % (target,))
            continue
        if output != [_RESUME_SSH_MARKER]:
            failures.append("%s (missing exact marker)" % (target,))

    if len(results) > len(targets):
        failures.append("unexpected extra result entries")

    if failures:
        raise RuntimeError(
            "SSH preflight failed for managed guest(s): %s" % (", ".join(failures),)
        )

    return targets


def gather_ips(config, machines):
    """Get a list of all VM ips, save to config for easy access

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
    """
    logging.debug("Get IP addresses of controllers/workers")

    config["control_ips"] = [ip for machine in machines for ip in machine.cloud_controller_ips]
    config["cloud_ips"] = [ip for machine in machines for ip in machine.cloud_ips]
    config["edge_ips"] = [ip for machine in machines for ip in machine.edge_ips]
    config["endpoint_ips"] = [ip for machine in machines for ip in machine.endpoint_ips]
    config["base_ips"] = [ip for machine in machines for ip in machine.base_ips]

    config["control_ips_internal"] = [
        ip for machine in machines for ip in machine.cloud_controller_ips_internal
    ]
    config["cloud_ips_internal"] = [ip for machine in machines for ip in machine.cloud_ips_internal]
    config["edge_ips_internal"] = [ip for machine in machines for ip in machine.edge_ips_internal]
    config["endpoint_ips_internal"] = [
        ip for machine in machines for ip in machine.endpoint_ips_internal
    ]

    logging.debug("Control IPs: %s", ", ".join(config["control_ips"]))
    logging.debug("Cloud IPs: %s", ", ".join(config["cloud_ips"]))
    logging.debug("Edge IPs: %s", ", ".join(config["edge_ips"]))
    logging.debug("Endpoint IPs: %s", ", ".join(config["endpoint_ips"]))
    logging.debug("Base IPs: %s", ", ".join(config["base_ips"]))


def print_schedule(machines):
    """Print the VM to physical machine scheduling"""
    logging.info("-" * 78)
    logging.info("Schedule of VMs and containers on physical machines")
    logging.info("-" * 78)

    logging.info("%-30s %-15s %-15s %-15s", "Machine", "Cloud nodes", "Edge nodes", "Endpoints")

    for machine in machines:
        logging.info(
            "%-30s %-15s %-15s %-15s",
            machine.name,
            machine.cloud_controller + machine.clouds,
            machine.edges,
            machine.endpoints,
        )

    logging.info("-" * 78)
