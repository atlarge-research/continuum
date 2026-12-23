"""\
Generate Ansible inventory files
"""

import json
from dataclasses import dataclass
import hashlib
import logging
import math
import os
import re
import shlex
import signal
import sys
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from infrastructure import orchestration_schema
from input.configuration import config_access
from modules.infrastructure.qemu.guest_images import guest_image


_PHYSICAL_ORIGIN = (
    "https://cloud-images.ubuntu.com/releases/focal/release/"
    "ubuntu-20.04-server-cloudimg-amd64.img"
)
_PHYSICAL_PROBE = r'''
import hashlib
import json
import os
import pathlib
import platform
import pwd
import ssl
import sys
import time
import urllib.parse
import urllib.request


def hashed(path, limit=16777216):
    path = pathlib.Path(path)
    if path.stat().st_size > limit:
        raise ValueError("identity file exceeds bound")
    return hashlib.sha256(path.read_bytes()).hexdigest()


started = time.time()
clock = time.monotonic()
paths = ssl.get_default_verify_paths()
ca = []
total = 0
for name in sorted(
    set(
        filter(
            None,
            [
                paths.cafile,
                paths.capath,
                paths.openssl_cafile,
                "/etc/pki/ca-trust/extracted/pem",
                "/etc/pki/tls/certs",
                "/usr/share/ca-certificates/cacert.org",
                "/etc/ansible",
            ],
        )
    )
):
    path = pathlib.Path(name)
    entry = {"path": name, "readable": os.access(name, os.R_OK), "exists": path.exists()}
    if path.is_file():
        entry["sha256"] = hashed(path)
        entry["size"] = path.stat().st_size
    if path.is_dir():
        entries = sorted(path.iterdir())
        if len(entries) > 2048:
            raise ValueError("CA directory count exceeds bound")
        members = []
        for child in entries:
            if child.is_file() and (
                name == paths.capath or child.suffix in (".pem", ".cer", ".crt")
            ):
                total += child.stat().st_size
                if total > 33554432:
                    raise ValueError("CA bytes exceed bound")
                members.append(
                    (child.name, str(child.resolve()), child.stat().st_size, hashed(child))
                )
        entry["members_sha256"] = hashlib.sha256(json.dumps(members).encode()).hexdigest()
    ca.append(entry)
environment = {
    k: os.environ.get(k)
    for k in (
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "PYTHONHOME",
        "PYTHONPATH",
        "LD_LIBRARY_PATH",
        "LD_PRELOAD",
    )
}
identity = {
    "uid": os.getuid(),
    "user": pwd.getpwuid(os.getuid()).pw_name,
    "platform": [platform.system(), platform.machine()],
    "os_release_sha256": hashed("/etc/os-release"),
    "machine_id": pathlib.Path("/etc/machine-id").read_text().strip(),
    "boot_id": pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    "executable": sys.executable,
    "canonical": str(pathlib.Path(sys.executable).resolve()),
    "sha256": hashed(sys.executable, 134217728),
    "version": list(sys.version_info[:3]),
    "openssl": ssl.OPENSSL_VERSION,
    "default_CA_paths": paths._asdict(),
    "CA": ca,
    "environment_sha256": hashlib.sha256(
        json.dumps(environment, sort_keys=True).encode()
    ).hexdigest(),
}
result = {"identity": identity, "time": started, "monotonic": clock, "TLS": [], "redirects": []}
if sys.argv[1] != "identity":
    if not (3, 9) <= sys.version_info[:2] <= (3, 14):
        raise ValueError("unsupported target Python")
    expected = urllib.parse.urlsplit(sys.argv[2])

    def approved(url):
        parsed = urllib.parse.urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname == expected.hostname
            and (parsed.port or 443) == 443
            and not parsed.username
            and not parsed.password
        )

    class Redirect(urllib.request.HTTPRedirectHandler):
        count = 0

        def redirect_request(self, request, fp, code, msg, headers, newurl):
            self.count += 1
            if self.count > 2 or not approved(newurl):
                raise ValueError("unapproved redirect")
            redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
            redirected.method = "HEAD"
            result["redirects"].append(
                {"source": request.full_url, "status": code, "target": newurl}
            )
            return redirected

    context = ssl.create_default_context()
    original = context.wrap_socket

    def observed(*args, **kwargs):
        connection = original(*args, **kwargs)
        if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            connection.close()
            raise ValueError("TLS verification disabled")
        cert = connection.getpeercert()
        start = ssl.cert_time_to_seconds(cert["notBefore"])
        end = ssl.cert_time_to_seconds(cert["notAfter"])
        if not start <= time.time() <= end:
            raise ValueError("certificate clock window")
        result["TLS"].append(
            {
                "hostname": kwargs.get("server_hostname"),
                "verify_mode": int(context.verify_mode),
                "check_hostname": context.check_hostname,
                "TLS_version": connection.version(),
                "not_before": start,
                "not_after": end,
                "certificate": cert,
                "DER_sha256": hashlib.sha256(connection.getpeercert(binary_form=True)).hexdigest(),
            }
        )
        return connection

    context.wrap_socket = observed
    opener = urllib.request.build_opener(Redirect(), urllib.request.HTTPSHandler(context=context))
    request = urllib.request.Request(sys.argv[2], method="HEAD")
    with opener.open(request, timeout=10) as response:
        if response.status != 200 or not approved(response.url):
            raise ValueError("HEAD origin/status")
        headers = dict(response.headers)
        if sum(len(k) + len(v) for k, v in headers.items()) > 32768:
            raise ValueError("HEAD headers")
        result["origin"] = {
            "source": sys.argv[2],
            "final": response.url,
            "headers": headers,
            "body_bytes": 0,
        }
    if not result["TLS"] or time.monotonic() - clock > 35:
        raise ValueError("HEAD time/handshake")
result["finished"] = time.time()
encoded = json.dumps(result, separators=(",", ":"))
if len(encoded.encode()) > 196608:
    raise ValueError("probe output bound")
print(encoded)
'''


@dataclass(frozen=True)
class PhysicalPythonProof:
    """One short-lived, host-bound physical Ansible prerequisite observation."""

    target: tuple
    interpreter: str
    core: str
    observation: str
    native_sha256: str
    native_output: str = ""


def _physical_interpreter(machine):
    candidate = sys.executable if machine.is_local else "/usr/bin/python3"
    if (not os.path.isabs(candidate) or re.search(r"[\x00-\x1f\x7f]", candidate)
        or (machine.is_local and (not os.path.isfile(candidate)
                                 or not os.access(candidate, os.X_OK)))):
        raise ValueError(f"{machine.name}: invalid physical Python executable")
    return candidate


def _playbook_bin():
    candidate = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    return candidate if os.path.isfile(candidate) and os.access(candidate, os.X_OK) else "ansible-playbook"


def _physical_core_identity():
    from ansible import release  # pylint: disable=import-outside-toplevel
    if sys.version_info[:2] != (3, 12) or release.__version__ != "2.21.6":
        raise ValueError("physical admission requires qualified Python 3.12 and Core 2.21.6")
    tool = _playbook_bin()
    if not os.path.isabs(tool):
        raise ValueError("physical admission requires interpreter-local ansible-playbook")
    root = Path(release.__file__).parent
    paths = (Path(sys.executable), Path(tool), root / "modules/get_url.py",
             root / "module_utils/urls.py", root / "module_utils/basic.py",
             root / "plugins/callback/default.py",
             root / "plugins/doc_fragments/result_format_callback.py",
             Path(release.__file__))
    return json.dumps([(str(path), str(path.resolve()), hashlib.sha256(path.read_bytes()).hexdigest())
                       for path in paths], separators=(",", ":"))


def _physical_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate physical probe key")
        value[key] = item
    return value


def _physical_observe(config, machine, interpreter, origin, *, identity_only=False):
    command = [interpreter, "-I", "-B", "-c", _PHYSICAL_PROBE,
               "identity" if identity_only else "TLS", origin]
    result = machine.process_on_owner(config, command, timeout_seconds=40)
    if len(result) != 1:
        raise ValueError("physical probe returned an unexpected result count")
    output, errors = result[0]
    raw = "\n".join(output)
    if errors or len(raw.encode()) > 196608:
        raise ValueError("physical probe failed or exceeded its output bound: "
                         + "\n".join(errors)[-2000:])
    value = json.loads(raw, object_pairs_hook=_physical_pairs)
    expected = {"identity", "time", "monotonic", "finished", "TLS", "redirects"}
    if not identity_only:
        expected.add("origin")
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("physical probe has an unexpected schema")
    identity = value["identity"]
    times = (value["time"], value["monotonic"], value["finished"])
    if (not all(type(item) in (int, float) and math.isfinite(item) for item in times)
        or not 0 <= value["finished"] - value["time"] <= 40
        or not isinstance(identity, dict)
        or identity["user"] != machine.user or type(identity["uid"]) is not int
        or identity["uid"] <= 0
        or not re.fullmatch(r"[0-9a-f]{32}", identity["machine_id"])
        or str(UUID(identity["boot_id"])) != identity["boot_id"]
        or UUID(identity["boot_id"]).int == 0
        or not isinstance(identity["version"], list) or len(identity["version"]) != 3
        or not all(type(part) is int for part in identity["version"])
        or not (3, 9) <= tuple(identity["version"][:2]) <= (3, 14)
        or identity["executable"] != interpreter
        or not os.path.isabs(identity["canonical"])
        or not re.fullmatch(r"[0-9a-f]{64}", identity["sha256"])):
        raise ValueError("physical probe identity/version differs from its target")
    if not identity_only:
        final = urlsplit(value["origin"]["final"])
        if (not isinstance(value["TLS"], list) or not 1 <= len(value["TLS"]) <= 3
            or value["origin"]["source"] != origin
            or type(value["origin"]["body_bytes"]) is not int
            or value["origin"]["body_bytes"] != 0
            or final.scheme != "https" or final.hostname != "cloud-images.ubuntu.com"
            or (final.port or 443) != 443 or final.username or final.password):
            raise ValueError("physical TLS proof lacks its exact HEAD origin")
        redirects = value["redirects"]
        if not isinstance(redirects, list) or len(redirects) > 2:
            raise ValueError("physical redirect history exceeds its bound")
        previous_url = origin
        for redirect in redirects:
            if (not isinstance(redirect, dict)
                or set(redirect) != {"source", "status", "target"}
                or redirect["source"] != previous_url
                or type(redirect["status"]) is not int
                or redirect["status"] not in (301, 302, 303, 307, 308)
                or not isinstance(redirect["target"], str)):
                raise ValueError("physical redirect history is invalid")
            destination = urlsplit(redirect["target"])
            if (destination.scheme != "https" or destination.hostname != "cloud-images.ubuntu.com"
                or (destination.port or 443) != 443 or destination.username or destination.password):
                raise ValueError("physical redirect history leaves its approved origin")
            previous_url = redirect["target"]
        if previous_url != value["origin"]["final"]:
            raise ValueError("physical redirect history differs from its final URL")
        for handshake in value["TLS"]:
            if (handshake["hostname"] != "cloud-images.ubuntu.com"
                or handshake["verify_mode"] != 2 or handshake["check_hostname"] is not True
                or not all(type(handshake[key]) in (int, float)
                           and math.isfinite(handshake[key])
                           for key in ("not_before", "not_after"))
                or not handshake["not_before"] <= value["time"]
                <= value["finished"] <= handshake["not_after"]):
                raise ValueError("physical TLS certificate clock/origin mismatch")
    return value


def _physical_native(config, machine, interpreter, origin):
    """Dispatch actual Core modules using only private prerequisite staging."""
    with tempfile.TemporaryDirectory(prefix="continuum-physical-python-") as directory:
        root = Path(directory)
        host = {"ansible_connection": "local" if machine.is_local else "ssh",
                "ansible_python_interpreter": interpreter, "ansible_become": False}
        if not machine.is_local:
            host.update(ansible_host=machine.ip, ansible_user=machine.user)
        (root / ".continuum").mkdir()
        (root / ".continuum/inventory").write_text(
            json.dumps({"all": {"hosts": {"physical": host}}}),
        )
        play = [{"hosts": "physical", "gather_facts": False, "become": False, "tasks": [
            {"ansible.builtin.command": {"argv": ["/bin/true"]}, "changed_when": False},
            {"ansible.builtin.get_url": {"url": origin,
                                        "dest": (str(root / "no-image") if machine.is_local
                                                 else "/tmp/" + root.name + ".head"),
                                        "validate_certs": True, "use_netrc": False, "use_proxy": True,
                                        "timeout": 10}, "check_mode": True,
             "changed_when": False},
        ]}]
        (root / "probe.json").write_text(json.dumps(play))
        probe_config = dict(config)
        probe_config["infrastructure"] = {"base_path": directory}
        keys = ("ANSIBLE_CONFIG", "ANSIBLE_LOCAL_TEMP", "ANSIBLE_REMOTE_TMP")
        previous = {key: os.environ.get(key) for key in keys}
        try:
            runner = AnsibleRunner(probe_config, (machine,))
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        runner.default_env["ANSIBLE_REMOTE_TMP"] = (
            str(root / "remote") if machine.is_local else "~/.continuum-physical-python/tmp"
        )
        environment = runner._env(scoped=True, physical=True)  # pylint: disable=protected-access
        command = runner._build_command(  # pylint: disable=protected-access
            str(root / "probe.json"), inventory="machine",
        )
        started = time.monotonic()
        with (root / "stdout").open("wb") as stdout, (root / "stderr").open("wb") as stderr:
            process = subprocess.Popen(command, env=environment, cwd=root,
                                       stdout=stdout, stderr=stderr, start_new_session=True)
            try:
                while process.poll() is None:
                    if (time.monotonic() - started > 45 or
                        sum((root / name).stat().st_size for name in ("stdout", "stderr")) > 262144):
                        raise ValueError("physical Core proof exceeded time/output bound")
                    time.sleep(0.05)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        streams = [(root / name).read_bytes() for name in ("stdout", "stderr")]
        evidence = b"".join(streams)
        output, error = (raw.decode(errors="replace").splitlines() for raw in streams)
        if (len(evidence) > 262144 or process.returncode or (root / "no-image").exists()
                or has_failed_hosts(output) or has_failed_hosts(error)
                or not _scoped_recap(output, ("physical",), row_pattern=_PROBE_HOST)):
            raise ValueError("physical Core module proof failed: "
                             + evidence.decode(errors="replace"))
        return hashlib.sha256(evidence).hexdigest(), evidence.decode(errors="replace")


def admit_physical_python(config, machines, *, proofs=None):
    """Admit or recheck exact physical targets before QEMU workload effects."""
    defaults = Path(config["base"]) / "roles/infrastructure/qemu_os_image/defaults/main.yml"
    # Read the owning source; arbitrary public origin/interpreter overrides are not an API.
    import yaml  # pylint: disable=import-outside-toplevel
    origin = yaml.safe_load(defaults.read_text())["qemu_os_image_source_url"]
    if origin != _PHYSICAL_ORIGIN:
        raise ValueError("physical TLS proof requires the approved configured image origin")
    selected = guest_image(config.get("infrastructure", {}).get("guest_release", "20.04"))
    if selected.release != "20.04":
        origin = selected.source_url
    core = _physical_core_identity()
    admitted = {}
    if proofs is not None and set(proofs) != {machine.name for machine in machines}:
        raise ValueError("physical Python proof coverage differs from the exact host set")
    for machine in machines:
        try:
            interpreter = _physical_interpreter(machine)
            target = (machine.name, machine.is_local, machine.user, machine.ip)
            old = None if proofs is None else proofs[machine.name]
            if old is not None:
                if not isinstance(old, PhysicalPythonProof):
                    raise ValueError("physical proof must have the core type")
                if (not isinstance(old.native_output, str) or not old.native_output
                    or old.native_sha256 != hashlib.sha256(old.native_output.encode()).hexdigest()):
                    raise ValueError("physical proof lacks its bound native module output")
            observed = _physical_observe(config, machine, interpreter, origin,
                                         identity_only=old is not None)
            if old is not None:
                previous = json.loads(old.observation)
                now = observed["time"]
                expiry = min(previous["time"] + 300,
                             *(item["not_after"] for item in previous["TLS"]))
                if (old.target != target or old.interpreter != interpreter or old.core != core
                    or previous["origin"]["source"] != origin
                    or observed["identity"] != previous["identity"]
                    or not previous["time"] <= now <= expiry
                    or not previous["monotonic"] <= observed["monotonic"] <= previous["monotonic"] + 300):
                    raise ValueError("physical Python/Core/trust/origin proof changed or expired")
                admitted[machine.name] = old
            else:
                native, native_output = _physical_native(config, machine, interpreter, origin)
                after = _physical_observe(config, machine, interpreter, origin, identity_only=True)
                expiry = min(observed["time"] + 300,
                             *(item["not_after"] for item in observed["TLS"]))
                if (observed["identity"] != after["identity"] or _physical_core_identity() != core
                    or not observed["time"] <= after["time"] <= expiry
                    or not observed["monotonic"] <= after["monotonic"] <= observed["monotonic"] + 300):
                    raise ValueError("physical identity/window changed during Core qualification")
                admitted[machine.name] = PhysicalPythonProof(
                    target, interpreter, core, json.dumps(observed, sort_keys=True), native,
                    native_output,
                )
        except (ValueError, OSError, KeyError, TypeError) as exc:
            raise ValueError(f"{machine.name}: physical Python/TLS prerequisite failed: {exc}") from exc
    return admitted


def _tmp_path(config, name):
    """Return the canonical generated-artifact path for one temp file."""
    root = config.get("tmp_dir", os.path.join(config.get("base", "."), ".tmp"))
    return os.path.join(root, name)


def scoped_ssh_options(known_hosts):
    """Pin guest SSH trust to the admitted run file and disable SSH multiplexing."""
    path = os.fspath(known_hosts)
    if not Path(path).is_absolute() or re.search(r'["\\%$\x00-\x1f\x7f]', path):
        raise ValueError("scoped SSH requires an unambiguous absolute known_hosts path")
    return (
        "-F", "/dev/null",
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "ForwardAgent=no",
        "-o", "HostKeyAlgorithms=ssh-ed25519",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f'UserKnownHostsFile="{path}"',
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "UpdateHostKeys=no",
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "-o", "ConnectTimeout=10",
    )


class AnsibleRunner:
    """Execute ansible-playbook commands with shared defaults."""

    def __init__(self, config, machines):
        """Initialize the runner and pin Ansible config resolution.

        Args:
            config (dict): Parsed Continuum configuration.
            machines (list[Machine]): Physical machine objects used for command execution.
        """
        self.config = config
        self.machines = machines
        self._executor = machines[0]
        self.repo_root = os.path.abspath(config["base"])
        self.base_path = config["infrastructure"]["base_path"]
        self.ansible_config = os.path.join(self.repo_root, "ansible.cfg")
        self.ansible_local_tmp = os.path.join(self.base_path, ".continuum", "ansible", "tmp")
        tmp_owner = re.sub(r"[^A-Za-z0-9_.-]", "_", str(config.get("username", "continuum")))
        # Ansible creates ``remote_tmp`` as the SSH user before privilege escalation.
        # Keep it under that user's home so resumed runs cannot get stuck on a stale
        # root-owned directory under /tmp from an earlier upload.
        self.ansible_remote_tmp = "~/.continuum-ansible-%s/tmp" % (tmp_owner)
        os.makedirs(self.ansible_local_tmp, exist_ok=True)
        self.ansible_playbook_bin = _playbook_bin()
        self.default_env = {
            "ANSIBLE_CONFIG": self.ansible_config,
            "ANSIBLE_LOCAL_TEMP": self.ansible_local_tmp,
            "ANSIBLE_REMOTE_TMP": self.ansible_remote_tmp,
        }

        # Ensure Ansible resolves roles/config consistently regardless of CWD.
        os.environ.update(self.default_env)

    def inventory_path(self, inventory="vms"):
        """Return the inventory path for a logical inventory type.

        Args:
            inventory (str): Inventory selector, e.g. ``vms`` or ``machine``.

        Returns:
            str: Absolute path to the inventory file under ``.continuum``.
        """
        if inventory in ("machine", "machines", "physical"):
            return os.path.join(self.base_path, ".continuum/inventory")
        return os.path.join(self.base_path, ".continuum/inventory_vms")

    def run_playbook(
        self,
        playbook_path,
        inventory="vms",
        extra_vars=None,
        check=True,
        env=None,
    ):
        """Execute one playbook and optionally validate output.

        Args:
            playbook_path (str): Playbook path to execute. Relative paths are
                resolved from the repository root.
            inventory (str): Inventory selector for ``-i``.
            extra_vars (dict|str|None): Extra vars payload for ``--extra-vars``.
            check (bool): If True, run ``check_output`` on the result.
            env (dict|None): Extra environment variables for the subprocess.

        Returns:
            tuple[list[str], list[str]]: stdout and stderr lines.
        """
        command = self._build_command(playbook_path, inventory=inventory, extra_vars=extra_vars)
        environment = self._env(env, physical=inventory in ('machine', 'machines', 'physical'))
        result = self._executor.process(self.config, command, env=environment)[0]
        if check:
            check_output(result)
        return result

    def run_playbooks(self, playbooks, inventory="vms", check=True, env=None):
        """Execute multiple playbooks in one process call.

        Args:
            playbooks (list[str]): Ordered list of playbooks to run.
            inventory (str): Inventory selector for all playbooks.
            check (bool): If True, validate each command output.
            env (dict|None): Extra environment variables for the subprocess.

        Returns:
            list[tuple[list[str], list[str]]]: Result per command.
        """
        commands = [self._build_command(playbook, inventory=inventory) for playbook in playbooks]
        environment = self._env(env, physical=inventory in ('machine', 'machines', 'physical'))
        results = self._executor.process(self.config, commands, env=environment)
        if check:
            for command, (output, error) in zip(commands, results):
                logging.debug("Check output for command [%s]", " ".join(command))
                check_output((output, error))
        return results

    def run_scoped_playbook(self, playbook_path, inventory_path, host_aliases, known_hosts,
                            *, check=True, allow_rescued=False):
        """Execute with exact inventory/SSH scope; optionally defer output validation."""
        if (
            not host_aliases
            or not all(re.fullmatch(r"vm_[1-9][0-9]*", alias) for alias in host_aliases)
            or len(set(host_aliases)) != len(host_aliases)
        ):
            raise ValueError("scoped Ansible requires unique canonical host aliases")
        if not Path(inventory_path).is_absolute():
            raise ValueError("scoped Ansible requires an absolute inventory path")
        root = Path(self.repo_root).resolve()
        playbook = (root / playbook_path).resolve()
        if not playbook.is_relative_to(root) or not playbook.is_file():
            raise ValueError("scoped Ansible playbook must resolve to a repository file")
        command = [
            self.ansible_playbook_bin,
            "-i", str(inventory_path),
            "--limit", ",".join(host_aliases),
            str(playbook),
        ]
        environment = {
            key: value for key, value in os.environ.items() if not key.startswith("ANSIBLE_")
        }
        environment.update(self.default_env)
        environment["ANSIBLE_HOST_KEY_CHECKING"] = "True"
        environment["ANSIBLE_SSH_ARGS"] = shlex.join(scoped_ssh_options(known_hosts))
        self._scoped_callback(environment)
        result = self._executor.process(
            self.config, command, env=environment, report_nonzero=True,
        )[0]
        if check:
            check_output(result, expected_hosts=host_aliases, allow_rescued=allow_rescued)
        return result

    def run_command(self, command, check=True, shell=False, env=None, *, timeout_seconds=None):
        """Run a raw command through the shared machine executor.

        Args:
            command (str|list): Command passed to ``Machine.process``.
            check (bool): If True, validate output with ``check_output``.
            shell (bool): Whether to execute using ``/bin/bash``.
            env (dict|None): Extra environment variables for the subprocess.
            timeout_seconds (float|None): Optional end-to-end process deadline.

        Returns:
            tuple[list[str], list[str]]: stdout and stderr lines.
        """
        options = {} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}
        result = self._executor.process(
            self.config, command, shell=shell, env=self._env(env), **options
        )[0]
        if check:
            check_output(result)
        return result

    def _build_command(self, playbook_path, inventory="vms", extra_vars=None):
        """Build an ansible-playbook command list.

        Args:
            playbook_path (str): Playbook path to execute. Relative paths are
                resolved from the repository root.
            inventory (str): Inventory selector for ``-i``.
            extra_vars (dict|str|None): Optional ``--extra-vars`` value.

        Returns:
            list[str]: Command list suitable for ``Machine.process``.
        """
        command = [
            self.ansible_playbook_bin,
            "-i",
            self.inventory_path(inventory),
            self._resolve_playbook_path(playbook_path),
        ]
        if extra_vars is None:
            return command

        if isinstance(extra_vars, dict):
            extra_vars = json.dumps(extra_vars, separators=(",", ":"), sort_keys=True)

        command.extend(["--extra-vars", str(extra_vars)])
        return command

    def _resolve_playbook_path(self, playbook_path):
        """Resolve playbook paths, allowing concise repo-relative references.

        Args:
            playbook_path (str): Absolute or repo-relative playbook path.

        Returns:
            str: Absolute playbook path.
        """
        if os.path.isabs(playbook_path):
            return playbook_path
        return os.path.join(self.repo_root, playbook_path)

    @staticmethod
    def _scoped_callback(environment):
        environment.update(ANSIBLE_NOCOLOR="1", ANSIBLE_FORCE_COLOR="0", ANSIBLE_NOCOWS="1",
                           ANSIBLE_STDOUT_CALLBACK="ansible.builtin.default",
                           ANSIBLE_CALLBACK_RESULT_FORMAT="yaml",
                           ANSIBLE_CALLBACK_FORMAT_PRETTY="False")

    def _physical_scope(self):
        proofs = self.config.get("physical_python_proofs")
        if proofs is None:
            return False
        if (not self.machines or not isinstance(proofs, dict)
            or set(proofs) != {machine.name for machine in self.machines}):
            raise ValueError("scoped physical callback requires exact core proof coverage")
        core = _physical_core_identity()
        for machine in self.machines:
            proof = proofs[machine.name]
            if (not isinstance(proof, PhysicalPythonProof)
                or proof.target != (machine.name, machine.is_local, machine.user, machine.ip)
                or proof.interpreter != _physical_interpreter(machine)
                or proof.core != core or not isinstance(proof.native_output, str)
                or not proof.native_output
                or proof.native_sha256 != hashlib.sha256(proof.native_output.encode()).hexdigest()):
                raise ValueError("scoped physical callback requires a bound core proof")
            try:
                observed = json.loads(proof.observation, object_pairs_hook=_physical_pairs)
                if (observed["identity"]["executable"] != proof.interpreter
                    or observed["identity"]["user"] != machine.user
                    or type(observed["identity"]["uid"]) is not int
                    or observed["identity"]["uid"] <= 0):
                    raise ValueError("physical callback identity differs from its target")
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("scoped physical callback requires a recorded core identity") from exc
        return True

    def _env(self, env=None, *, scoped=False, physical=False):
        if type(scoped) is not bool or type(physical) is not bool:
            raise ValueError("scoped execution marker must be internal boolean")
        pinned = self.config.get("ssh_pinned_host_keys")
        controlled = scoped or pinned or self._physical_scope() or physical
        merged = os.environ.copy()
        if controlled:
            merged = {key: value for key, value in merged.items() if not key.startswith("ANSIBLE_")}
        merged.update(self.default_env)
        if env:
            merged.update((key, value) for key, value in env.items()
                          if not physical or not key.startswith("ANSIBLE_"))
        if controlled:
            # Collection/callback search paths are never admitted through caller env either.
            merged = {key: value for key, value in merged.items()
                      if not key.startswith(("ANSIBLE_COLLECTIONS_", "ANSIBLE_CALLBACK_PLUGINS"))}
        if physical or pinned:
            merged["ANSIBLE_HOST_KEY_CHECKING"] = "True"
            if physical:
                # The physical probe runs before guest pins exist. Set the first SSH options.
                merged["ANSIBLE_BECOME"] = "False"
                merged['ANSIBLE_SSH_ARGS'] = shlex.join((
                    '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                    '-o', 'ControlMaster=no', '-o', 'ControlPath=none',
                    '-o', 'ConnectTimeout=10',
                ))
            else:
                merged["ANSIBLE_SSH_ARGS"] = shlex.join(
                    scoped_ssh_options(self.config["ssh_known_hosts_file"]),
                )
        if controlled:
            self._scoped_callback(merged)
        return merged


_PLAY_RECAP = re.compile(r"PLAY RECAP \*+")
# The prerequisite play runs exactly a command and a certificate-checked HEAD.
_PROBE_HOST = re.compile(
    r"(physical) +: +ok=2 +changed=0 +unreachable=0 +failed=0"
    r" +skipped=0 +rescued=(0) +ignored=0"
)
_RECAP_HOST = re.compile(
    r"(vm_[1-9][0-9]*) +: +ok=[0-9]+ +changed=[0-9]+ +unreachable=0 +failed=0"
    r" +skipped=[0-9]+ +rescued=([0-9]+) +ignored=0"
)
_FAILED_HOST = re.compile(r"fatal: \[(vm_[1-9][0-9]*)\]: FAILED! =>(?:\s|$)")
_RECAP_FAILURE = re.compile(
    r"(?:^|:)\s*(?:[a-z]+=[0-9]+\s+)*(?:failed|unreachable)=0*[1-9][0-9]*\b"
)


def has_failed_hosts(lines, *, expected_hosts=()):
    """Only scoped, reconciled task failures can be rescued. Host failures are final."""
    failed = False
    for line in lines:
        plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
        if "UNREACHABLE!" in plain or _RECAP_FAILURE.search(plain):
            return True
        if "FAILED!" in plain:
            failed = True
    return failed and not (expected_hosts and _scoped_recap(lines, expected_hosts))


def _scoped_recap(output, expected_hosts, *, row_pattern=_RECAP_HOST):
    """Return only the native recap after reconciling all admitted hosts and failures."""
    seen_failures = dict.fromkeys(expected_hosts, 0)
    recap = {}
    header = None
    for line in output:
        if "\x1b" in line or "UNREACHABLE!" in line or line.lstrip().startswith("...ignoring"):
            return ()
        line = line.rstrip()
        if not line:
            continue
        if line.lstrip().startswith("PLAY RECAP"):
            if header or not _PLAY_RECAP.fullmatch(line):
                return ()
            header = line
        elif header:
            row = row_pattern.fullmatch(line)
            if row is None:
                return ()
            host, rescued = row.groups()
            if host in recap or rescued != str(seen_failures.get(host)):
                return ()
            recap[host] = line
        elif "FAILED!" in line:
            failure = _FAILED_HOST.match(line)
            if failure is None or line.count("FAILED!") != 1 or failure[1] not in seen_failures:
                return ()
            seen_failures[failure[1]] += 1
    return (header, *recap.values()) if header and recap.keys() == seen_failures.keys() else ()


def check_output(out, *, expected_hosts=(), allow_rescued=False):
    """Check Ansible output and require an exact final recap for scoped guest plays.

    Scoped calls must report nonzero status in stderr. Only base installation may
    accept task failures reconciled with native rescue counts for each host.
    """
    output, error = out

    def _warnings_only(lines):
        in_warning = False
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(("[WARNING]", "[DEPRECATION WARNING]")):
                in_warning = True
                continue
            if in_warning:
                if stripped.startswith(("[", "ERROR!", "fatal:", "Traceback", "Command exited")):
                    return False
                continue
            return False
        return True

    def _tail(lines, limit=80):
        if not lines:
            return []
        if len(lines) <= limit:
            return lines
        trimmed = ["... (%i lines omitted) ..." % (len(lines) - limit)]
        trimmed.extend(lines[-limit:])
        return trimmed

    def _failed_stdout(lines):
        # Verbose task stdout can push its preceding stderr out of a plain tail.
        start = next((index for index, line in enumerate(lines) if "FAILED!" in line), None)
        if start is None or start >= len(lines) - 80:
            return _tail(lines)
        excerpt = ["... (%i lines before failed task omitted) ..." % start] if start else []
        excerpt.extend(lines[start:start + 60])
        excerpt.append("... (%i lines omitted) ..." % (len(lines) - start - 80))
        excerpt.extend(lines[-20:])
        return excerpt

    if not expected_hosts:
        # Legacy timing callbacks append their summary after a separator.
        for index, line in enumerate(output):
            if "==========" in line:
                logging.debug("\n%s", "\n".join(item.rstrip() for item in output[index + 1:]))
                break

    if error and (not _warnings_only(error) or has_failed_hosts(error)):
        failure_lines = ["Ansible command failed."]
        if output:
            failure_lines.append("stdout:")
            failure_lines.extend(_failed_stdout(output))
        if error:
            failure_lines.append("stderr:")
            failure_lines.extend(_tail(error))
        logging.error("\n".join(failure_lines))
        sys.exit(1)
    if has_failed_hosts(output, expected_hosts=expected_hosts if allow_rescued else ()):
        failure_lines = ["Ansible playbook reported FAILED!"]
        failure_lines.extend(_failed_stdout(output))
        if error:
            failure_lines.append("stderr:")
            failure_lines.extend(_tail(error))
        logging.error("\n".join(failure_lines))
        sys.exit(1)
    if expected_hosts:
        recap = _scoped_recap(output, expected_hosts)
        if not recap:
            logging.error("Invalid or missing Ansible recap for %s", ", ".join(expected_hosts))
            sys.exit(1)
        logging.info("%s", "\n".join(recap))


def create_inventory_machine(config, machines, *, placement_backed=False):
    """Create ansible inventory for creating VMs, so ssh to all physical machines is needed

    Remote workers must have verified host keys in the operator's OpenSSH trust store.

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
        placement_backed: Derive group presence from the populated placement buckets.
    """
    logging.info("Generate Ansible inventory file for physical machines")
    infra_only = config_access.infra_only(config)

    def base_for(machine, tier):
        if infra_only:
            return machine.base_names[0]
        for name in machine.base_names:
            if orchestration_schema.tier_from_base_name(name) == tier:
                return name
        raise ValueError(f"Missing {tier} base image for {machine.name}")

    if placement_backed:
        has_cloud = any(machine.cloud_controller or machine.clouds for machine in machines)
        has_edge = any(machine.edges for machine in machines)
        has_endpoint = any(machine.endpoints for machine in machines)
    else:
        has_cloud = config["infrastructure"]["cloud_nodes"]
        has_edge = config["infrastructure"]["edge_nodes"]
        has_endpoint = config["infrastructure"]["endpoint_nodes"]
    with open(_tmp_path(config, "inventory"), "w", encoding="utf-8") as f:
        # Shared variables between all groups
        f.write("[all:vars]\n")
        f.write("ansible_python_interpreter=/usr/bin/python3\n")
        f.write("ansible_host_key_checking=True\n")
        # A reused connection could have skipped worker host-key verification.
        f.write("ansible_ssh_common_args='-o StrictHostKeyChecking=yes -o ControlPath=none'\n")
        f.write("base_path=%s\n" % (config["infrastructure"]["base_path"]))
        f.write("username=%s\n" % (config["username"]))

        # All hosts group
        f.write("\n[all_hosts]\n")

        for machine in machines:
            base = ""
            if infra_only:
                base = "base=%s" % (machine.base_names[0])

            if machine.is_local:
                interpreter = _physical_interpreter(machine)
                proof = config.get("physical_python_proofs", {}).get(machine.name)
                if proof is not None and (
                    not isinstance(proof, PhysicalPythonProof) or proof.interpreter != interpreter
                ):
                    raise ValueError("physical inventory differs from admitted local Python")
                f.write(
                    "localhost ansible_connection=local ansible_python_interpreter=%s "
                    "username=%s %s\n" % (shlex.quote(interpreter), machine.user, base)
                )
            else:
                f.write(
                    "%s ansible_connection=ssh ansible_host=%s ansible_user=%s username=%s %s\n"
                    % (machine.name_sanitized, machine.ip, machine.user, machine.user, base)
                )

        # Specific cloud/edge/endpoint groups for installing RM software
        # For machines with cloud VMs
        if has_cloud:
            f.write("\n[clouds]\n")
            clouds = 0

            for machine in machines:
                if machine.cloud_controller + machine.clouds == 0:
                    continue

                base = base_for(machine, "cloud")

                if machine.is_local:
                    f.write(
                        "localhost ansible_connection=local cloud_controller=%i \
cloud_start=%i cloud_end=%i base_cloud=%s\n"
                        % (machine.cloud_controller, clouds, clouds + machine.clouds - 1, base)
                    )
                else:
                    f.write(
                        "%s ansible_connection=ssh ansible_host=%s ansible_user=%s \
cloud_controller=%i cloud_start=%i cloud_end=%i base_cloud=%s\n"
                        % (
                            machine.name_sanitized,
                            machine.ip,
                            machine.user,
                            machine.cloud_controller,
                            clouds,
                            clouds + machine.clouds - 1,
                            base,
                        )
                    )

                clouds += machine.clouds

        # For machines with edge VMs
        if has_edge:
            f.write("\n[edges]\n")
            edges = 0

            for machine in machines:
                if machine.edges == 0:
                    continue

                base = base_for(machine, "edge")

                if machine.is_local:
                    f.write(
                        "localhost ansible_connection=local edge_start=%i \
edge_end=%i base_edge=%s\n"
                        % (edges, edges + machine.edges - 1, base)
                    )
                else:
                    f.write(
                        "%s ansible_connection=ssh ansible_host=%s ansible_user=%s \
edge_start=%i edge_end=%i base_edge=%s\n"
                        % (
                            machine.name_sanitized,
                            machine.ip,
                            machine.user,
                            edges,
                            edges + machine.edges - 1,
                            base,
                        )
                    )

                edges += machine.edges

        # For machines with endpoint VMs
        if has_endpoint:
            f.write("\n[endpoints]\n")
            endpoints = 0
            for machine in machines:
                if machine.endpoints == 0:
                    continue

                base = base_for(machine, "endpoint")

                if machine.is_local:
                    f.write(
                        "localhost ansible_connection=local endpoint_start=%i \
endpoint_end=%i base_endpoint=%s\n"
                        % (endpoints, endpoints + machine.endpoints - 1, base)
                    )
                else:
                    f.write(
                        "%s ansible_connection=ssh ansible_host=%s ansible_user=%s \
endpoint_start=%i endpoint_end=%i base_endpoint=%s\n"
                        % (
                            machine.name_sanitized,
                            machine.ip,
                            machine.user,
                            endpoints,
                            endpoints + machine.endpoints - 1,
                            base,
                        )
                    )

                endpoints += machine.endpoints


def create_inventory_vm(config, machines, *, placement_backed=False):
    """Create inventory for installing and configuring software in VMs

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
        placement_backed: Derive group presence from the populated placement buckets.
    """
    logging.info("Generate Ansible inventory file for VMs")
    infra_only = config_access.infra_only(config)
    kube_version = None if "canonical_orchestrator" in config else str(
        config_access.orchestrator_overrides(config, ["kube_version"]).get(
            "kube_version",
            "v1.27.0",
        )
    )

    repo_root = config.get("base", "")
    if placement_backed:
        has_controller = bool(machines[0].cloud_controller_names)
        has_cloud = any(machine.cloud_names for machine in machines)
        has_edge = any(machine.edge_names for machine in machines)
        has_endpoint = any(machine.endpoint_names for machine in machines)
        has_base_cloud = has_cloud or has_controller
    else:
        has_base_cloud = config["mode"] in ("cloud", "edge")
        has_controller = (
            has_base_cloud and config_access.orchestrator_name(config) != "mist"
            and bool(machines[0].cloud_controller_ips_internal)
        )
        has_cloud = config["mode"] == "cloud"
        has_edge = config["mode"] == "edge"
        has_endpoint = config["infrastructure"]["endpoint_nodes"]

    with open(_tmp_path(config, "inventory_vms"), "w", encoding="utf-8") as f:
        f.write("[all:vars]\n")
        f.write("ansible_python_interpreter=/usr/bin/python3\n")
        if config.get("ssh_pinned_host_keys"):
            args = shlex.join(scoped_ssh_options(config["ssh_known_hosts_file"]))
            f.write(f"ansible_ssh_args={shlex.quote(args)}\n")
            f.write("ansible_host_key_checking=True\n")
        else:
            f.write("ansible_ssh_common_args='-o StrictHostKeyChecking=no'\n")
        f.write("ansible_ssh_private_key_file=%s\n" % (config["ssh_key"]))
        f.write("continuum_repo_root=%s\n" % (repo_root))
        f.write(
            "continuum_resource_manager_type=%s\n" % (config_access.orchestrator_name(config))
        )

        if "registry" in config:
            f.write("registry_ip=%s\n" % (config["registry"]))

        f.write(
            "continuum_home=%s\n"
            % (os.path.join(config["infrastructure"]["base_path"], ".continuum"))
        )

        # Tier specific groups
        if has_controller:
            f.write("cloud_ip=%s\n" % (machines[0].cloud_controller_ips_internal[0]))
            f.write("cloud_ip_external=%s\n" % (machines[0].cloud_controller_ips[0]))

            # Cloud controller (is always on machine 0)
            f.write("\n[cloudcontroller]\n")
            f.write(
                "%s ansible_connection=ssh ansible_host=%s ansible_user=%s \
username=%s cloud_mode=%i%s\n"
                % (
                    machines[0].cloud_controller_names[0],
                    machines[0].cloud_controller_ips[0],
                    orchestration_schema.guest_login_name(machines[0].cloud_controller_names[0]),
                    orchestration_schema.guest_login_name(machines[0].cloud_controller_names[0]),
                    config["mode"] == "cloud",
                    (" kubeversion=%s kubeversion_major=%s" %
                     (kube_version[1:], kube_version[:-2])) if kube_version is not None else "",
                )
            )

        # Cloud worker VM group
        if has_cloud:
            f.write("\n[clouds]\n")

            for machine in machines:
                for name, ip in zip(machine.cloud_names, machine.cloud_ips):
                    guest_user = orchestration_schema.guest_login_name(name)
                    f.write(
                        "%s ansible_connection=ssh ansible_host=%s \
ansible_user=%s username=%s\n"
                        % (name, ip, guest_user, guest_user)
                    )

        # Edge VM group
        if has_edge:
            f.write("\n[edges]\n")

            for machine in machines:
                for name, ip in zip(machine.edge_names, machine.edge_ips):
                    guest_user = orchestration_schema.guest_login_name(name)
                    f.write(
                        "%s ansible_connection=ssh ansible_host=%s \
ansible_user=%s username=%s\n"
                        % (name, ip, guest_user, guest_user)
                    )

        # Endpoint VM group
        if has_endpoint:
            f.write("\n[endpoints]\n")
            for machine in machines:
                for name, ip in zip(machine.endpoint_names, machine.endpoint_ips):
                    guest_user = orchestration_schema.guest_login_name(name)
                    f.write(
                        "%s ansible_connection=ssh ansible_host=%s \
ansible_user=%s username=%s\n"
                        % (name, ip, guest_user, guest_user)
                    )

        # Only include base VM logic if there are base VMs
        if not machines[0].base_ips:
            return

        # Make group with all base VMs for netperf installation
        f.write("\n[base]\n")
        for machine in machines:
            for name, ip in zip(machine.base_names, machine.base_ips):
                guest_user = orchestration_schema.guest_login_name(name)
                f.write(
                    "%s ansible_connection=ssh ansible_host=%s ansible_user=%s username=%s\n"
                    % (name, ip, guest_user, guest_user)
                )

        # Make specific groups for cloud/edge/endpoint base VM. Infra-only QEMU
        # can still use generic names like ``base0_user``; in that compatibility
        # path, infer base tier membership from the scheduled VM counts.
        if has_base_cloud:
            f.write("\n[base_cloud]\n")
            for machine in machines:
                for name, ip in zip(machine.base_names, machine.base_ips):
                    if "canonical_orchestrator" in config:
                        include = orchestration_schema.tier_from_base_name(name) == "cloud"
                    elif infra_only:
                        include = machine.cloud_controller + machine.clouds > 0
                    else:
                        include = "cloud" in name
                    if include:
                        guest_user = orchestration_schema.guest_login_name(name)
                        f.write(
                            "%s ansible_connection=ssh ansible_host=%s \
ansible_user=%s username=%s%s\n"
                            % (
                                name,
                                ip,
                                guest_user,
                                guest_user,
                                (" kubeversion=%s kubeversionstrp=%s kubeversion_major=%s" %
                                 (kube_version[1:], kube_version.replace(".", ""),
                                  kube_version[:-2])) if kube_version is not None else "",
                            )
                        )

        if has_edge:
            f.write("\n[base_edge]\n")
            for machine in machines:
                for name, ip in zip(machine.base_names, machine.base_ips):
                    if "canonical_orchestrator" in config:
                        include = orchestration_schema.tier_from_base_name(name) == "edge"
                    elif infra_only:
                        include = machine.edges > 0
                    else:
                        # The resource manager "kubeedge" has "edge" in the name,
                        # so cloud_kubeedge may be caught as "edge", filter this out.
                        # Only occurs for Qemu, because GCP doesn't really use base images.
                        # And: Mist computing uses kubeedge base images
                        occurences = len([i.start() for i in re.finditer("edge", name)])
                        is_qemu_kubeedge = int(
                            config["infrastructure"]["provider"] == "qemu"
                            and config_access.orchestrator_name(config) in ("kubeedge", "mist")
                        )
                        include = occurences == 1 + is_qemu_kubeedge

                    if include:
                        guest_user = orchestration_schema.guest_login_name(name)
                        f.write(
                            "%s ansible_connection=ssh ansible_host=%s \
ansible_user=%s username=%s\n"
                            % (name, ip, guest_user, guest_user)
                        )

        if not infra_only and has_endpoint:
            f.write("\n[base_endpoint]\n")
            for machine in machines:
                for name, ip in zip(machine.base_names, machine.base_ips):
                    if (orchestration_schema.tier_from_base_name(name) == "endpoint"
                        if "canonical_orchestrator" in config else "endpoint" in name):
                        guest_user = orchestration_schema.guest_login_name(name)
                        f.write(
                            "%s ansible_connection=ssh ansible_host=%s \
ansible_user=%s username=%s\n"
                            % (name, ip, guest_user, guest_user)
                        )


def copy(config, machines):
    """Copy Ansible files to the local machine, base_path directory
    Machines other than the local one don't need Ansible files, Ansible itself will make it work.

    Args:
        config (dict): Parsed configuration
        machines (list(Machine object)): List of machine objects representing physical machines
    """
    logging.info("Start copying Ansible files to all nodes")

    dest = os.path.join(config["infrastructure"]["base_path"], ".continuum/")
    out = []

    # Copy inventory files
    if any("base" in base_name for base_name in machines[0].base_names):
        out.append(
            machines[0].copy_files(config, _tmp_path(config, "inventory"), dest)
        )

    out.append(
        machines[0].copy_files(config, _tmp_path(config, "inventory_vms"), dest)
    )

    # Phase C: playbooks and roles run directly from the repository through AnsibleRunner.
    # Keep copy() focused on generated runtime artifacts only (inventory and related files).

    for output, error in out:
        if error:
            logging.error("".join(error))
            sys.exit(1)
        elif output:
            logging.error("".join(output))
            sys.exit(1)


def _write_group_vars(path, variables):
    """Write one group_vars YAML-like file to disk.

    Args:
        path (str): Target file path.
        variables (dict): Variables to serialize.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as filep:
        json.dump(variables, filep, indent=2, sort_keys=True)
        filep.write("\n")


def generate_group_vars(config, machines, inventory_dir):
    """Generate group_vars files for future inventory-directory migration.

    Args:
        config (dict): Parsed Continuum configuration.
        machines (list[Machine]): Machine objects with resolved IP/name data.
        inventory_dir (str): Target inventory directory where ``group_vars`` is created.
    """
    continuum_home = os.path.join(config["infrastructure"]["base_path"], ".continuum")
    repo_root = config.get("base", "")
    kube_version = None if "canonical_orchestrator" in config else str(
        config_access.orchestrator_overrides(config, ["kube_version"]).get(
            "kube_version",
            "v1.27.0",
        )
    )

    all_vars = {
        "ansible_python_interpreter": "/usr/bin/python3",
        "ansible_ssh_common_args": "-o StrictHostKeyChecking=no",
        "ansible_ssh_private_key_file": config["ssh_key"],
        "continuum_base_path": config["infrastructure"]["base_path"],
        "continuum_home": continuum_home,
        "continuum_repo_root": repo_root,
        "continuum_resource_manager_type": config_access.orchestrator_name(config),
        "continuum_mode": config["mode"],
        "continuum_username": config["username"],
    }
    if kube_version is not None:
        all_vars.update({
            "continuum_kubeversion": kube_version[1:] if kube_version.startswith("v") else kube_version,
            "continuum_kubeversion_major": kube_version[:-2] if len(kube_version) > 2 else kube_version,
            "continuum_kubeversionstrp": kube_version.replace(".", ""),
        })
    if config.get("ssh_pinned_host_keys"):
        del all_vars["ansible_ssh_common_args"]
        all_vars["ansible_host_key_checking"] = True
        all_vars["ansible_ssh_args"] = shlex.join(
            scoped_ssh_options(config["ssh_known_hosts_file"]),
        )

    if "registry" in config:
        all_vars["continuum_registry_ip"] = config["registry"]

    if machines and machines[0].cloud_controller_ips_internal:
        all_vars["continuum_cloud_ip"] = machines[0].cloud_controller_ips_internal[0]
    if machines and machines[0].cloud_controller_ips:
        all_vars["continuum_cloud_ip_external"] = machines[0].cloud_controller_ips[0]

    group_vars_dir = os.path.join(inventory_dir, "group_vars")
    logging.info("Generate group_vars files in %s", group_vars_dir)
    _write_group_vars(os.path.join(group_vars_dir, "all.yml"), all_vars)

    group_defaults = {
        "cloudcontroller": {
            "continuum_role_group": "cloudcontroller",
            "continuum_cloud_mode": int(config["mode"] == "cloud"),
        },
        "clouds": {"continuum_role_group": "clouds"},
        "edges": {"continuum_role_group": "edges"},
        "endpoints": {"continuum_role_group": "endpoints"},
        "base": {"continuum_role_group": "base"},
        "base_cloud": {"continuum_role_group": "base_cloud"},
        "base_edge": {"continuum_role_group": "base_edge"},
        "base_endpoint": {"continuum_role_group": "base_endpoint"},
    }

    for group, variables in group_defaults.items():
        _write_group_vars(os.path.join(group_vars_dir, "%s.yml" % (group)), variables)
