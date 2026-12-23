"""Legacy provider options, temporary files and unpinned QEMU SSH discovery."""

import logging
import os
import shutil
import subprocess
import sys
import time


def add_options(config):
    """[INTERFACE] Add config options for a particular module

    Args:
        config (ConfigParser): ConfigParser object

    Returns:
        object: Options from provider add_options.
    """
    return config["module"]["provider"].add_options(config)


def verify_options(parser, config):
    """[INTERFACE] Verify the config from the module's requirements

    Args:
        parser (ArgumentParser): Argparse object
        config (ConfigParser): ConfigParser object
    """
    config["module"]["provider"].verify_options(parser, config)


def create_tmp_dir(config, machines):
    """Recreate the legacy parser's temporary directory under the configured workspace."""
    logging.info("Create a temporary directory for generated files")
    tmp_path = os.path.join(config["infrastructure"]["base_path"], ".continuum", "tmp")
    config["tmp_dir"] = tmp_path
    try:
        shutil.rmtree(tmp_path, ignore_errors=True)
        os.makedirs(tmp_path, exist_ok=True)
    except OSError as exc:
        logging.error("Could not prepare temp workspace %s: %s", tmp_path, exc)
        sys.exit(1)


def add_ssh(config, machines, base=None):
    """Add SSH keys for generated VMs to known_hosts file
    Since all VMs are connected via a network bridge,
    only touch the known_hosts file of the main physical machine

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
        base (list, optional): Base image ips to check. Defaults to None
    """
    logging.info(
        "Start adding ssh keys to the known_hosts file for each VM (base=%s)",
        base == [] or base is None,
    )

    # Get IPs of all (base) machines
    if base:
        ips = base
    else:
        ips = (
            config["control_ips"]
            + config["cloud_ips"]
            + config["edge_ips"]
            + config["endpoint_ips"]
        )

    known_hosts_path = config.get(
        "ssh_known_hosts_file",
        os.path.join(config["home"], ".ssh", "known_hosts"),
    )
    os.makedirs(os.path.dirname(known_hosts_path), exist_ok=True)
    with open(known_hosts_path, "a", encoding="utf-8"):
        pass

    # Check if old keys are still in the known hosts file
    for ip in ips:
        command = ["ssh-keygen", "-f", known_hosts_path, "-R", ip]
        _, error = machines[0].process(config, command)[0]

        if error and not any("not found in" in err for err in error):
            logging.error("".join(error))
            sys.exit(1)

    # One discovery budget covers every guest; a hung probe must also be bounded.
    started = time.monotonic()
    deadline = started + 600
    for ip in ips:
        logging.info("Wait for VM to have started up")
        last_error = "No host keys returned"
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                message = "SSH key discovery failed for %s after %.1fs: %s" % (
                    ip, time.monotonic() - started, last_error
                )
                logging.error(message)
                raise RuntimeError(message)
            try:
                result = subprocess.run(
                    ["ssh-keyscan", ip], capture_output=True, text=True,
                    timeout=min(5, remaining), check=False,
                )
                keys = [line for line in result.stdout.splitlines()
                        if len(line.split()) >= 3 and not line.startswith("#")
                        and line.split()[1].startswith(("ssh-", "ecdsa-", "sk-"))]
                if result.returncode == 0 and keys:
                    with open(known_hosts_path, "a", encoding="utf-8") as filep:
                        filep.write("\n".join(keys) + "\n")
                    break
                last_error = result.stderr.strip() or "No host keys returned (exit %s)" % (
                    result.returncode
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                last_error = str(exc)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(5, remaining))

    logging.info("SSH keys have been added")
