"""Apply the explicit link plan only inside a fresh QEMU deployment's guard."""

from dataclasses import asdict
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import stat
import time

from infrastructure.ansible import scoped_ssh_options
from infrastructure.directed_links import (
    NetperfObservation, collect_observations, plan_netperf, render_tc,
)
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.runtime_receipt import canonical_json, write_private_receipt
from input.configuration.validation_utils import is_int
from modules.infrastructure.qemu import tc_policy


_TC_SOURCE = Path(__file__).with_name('tc_observation.py').read_text(encoding='utf-8')


# The SSH stdin is a lease, with an independent finite guest-side backstop. The
# supervisor creates one session and terminates that exact session before acking
# cleanup. No existing daemon, PID file, or default listener is adopted.
_SERVER = r'''
import json,os,signal,socket,subprocess,sys,tempfile,time
ip,port,budget=sys.argv[1],int(sys.argv[2]),int(sys.argv[3])
def expire(_signum,_frame):
    raise TimeoutError("netserver lease expired")
signal.signal(signal.SIGALRM,expire)
signal.signal(signal.SIGTERM,expire)
signal.alarm(budget)
with tempfile.TemporaryFile() as log:
    probe=socket.socket()
    probe.bind((ip,port))
    probe.close()
    child=subprocess.Popen(["netserver","-D","-N","-4","-L",ip,"-p",str(port)],
        stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
    try:
        start=open("/proc/%s/stat"%child.pid).read().rsplit(")",1)[1].split()[19]
        deadline=time.monotonic()+5
        while True:
            if child.poll() is not None:
                raise RuntimeError("owned netserver exited before readiness")
            sockets=set()
            for entry in os.scandir("/proc/%s/fd"%child.pid):
                try:
                    target=os.readlink(entry.path)
                except FileNotFoundError:
                    continue
                if target.startswith("socket:["):
                    sockets.add(target[8:-1])
            with open("/proc/net/tcp") as table:
                ready=any(len(row.split())>9 and row.split()[3]=="0A"
                    and row.split()[1].endswith(":%04X"%port) and row.split()[9] in sockets
                    for row in table)
            if ready:
                break
            if time.monotonic()>deadline:
                raise TimeoutError("owned netserver listener was not ready")
            time.sleep(.05)
        print(json.dumps({"pid":child.pid,"start_ticks":start,"ready":True}),flush=True)
        if sys.stdin.readline()!="stop\n":
            raise RuntimeError("netserver lease disconnected")
    finally:
        signal.alarm(0)
        # The session ID was created by this exact unreused Popen child. Signal
        # its group even if the leader exited, to include TCP_STREAM workers.
        try:
            os.killpg(child.pid,signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid,signal.SIGKILL)
            child.wait(timeout=2)
    print(json.dumps({"stopped":True}),flush=True)
'''


class _Netserver:  # pylint: disable=too-few-public-methods
    """Own one foreground guest netserver through a finite SSH lease."""

    def __init__(self, deployment, guest, budget, records, *, listener_address=None):
        listener_address = guest.ip if listener_address is None else listener_address
        self.record = {"vm_id": guest.vm_id, "cleanup": "unverified",
                       "listener_address": listener_address}
        records.append(self.record)
        argv = ["/usr/bin/ssh", *scoped_ssh_options(deployment.known_hosts), "-T",
                "-i", str(deployment.ssh_key), "--",
                f"{guest_login_name(guest.name)}@{guest.ip}",
                shlex.join(["/usr/bin/python3", "-I", "-c", _SERVER, listener_address,
                            "12865", str(budget)])]
        self.process = subprocess.Popen(  # pylint: disable=consider-using-with
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            header = bytearray()
            deadline = time.monotonic() + 10
            while not header.endswith(b"\n"):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                    raise TimeoutError("guest netserver readiness timed out")
                chunk = os.read(self.process.stdout.fileno(), 1)
                if not chunk or len(header) >= 4096:
                    raise RuntimeError("guest netserver did not report readiness")
                header.extend(chunk)
            ready = json.loads(header)
            if ready.get("ready") is not True:
                raise RuntimeError("invalid guest netserver readiness")
            self.record.update(ready)
        except BaseException as error:
            try:
                self.close()
            except BaseException as cleanup:
                error.add_note(f"Netserver startup cleanup: {cleanup}")  # pylint: disable=no-member
            raise

    def close(self):
        """Request cleanup and require an acknowledgement from the exact supervisor."""
        try:
            output, errors = self.process.communicate(b"stop\n", timeout=8)
            self.record.update(stdout=output.decode(errors="replace"),
                               stderr=errors.decode(errors="replace"))
            if self.process.returncode or errors or json.loads(output).get("stopped") is not True:
                raise RuntimeError("guest netserver cleanup was not acknowledged")
            self.record["cleanup"] = "verified"
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=2)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()


def _measure(launch, deployment, report, command, *, listener_addresses=None):
    probes = plan_netperf(launch.links)
    if not probes:
        raise ValueError("netperf requires at least one planned directed guest link")
    report["probes"] = [asdict(probe) for probe in probes]
    report["netservers"] = []
    servers, observations, failure = [], [], None
    try:
        targets = {probe.target_vm_id for probe in probes}
        for guest in deployment.allocations:
            if guest.vm_id in targets:
                options = ({"listener_address": listener_addresses[guest.vm_id]}
                           if listener_addresses and guest.vm_id in listener_addresses else {})
                servers.append(_Netserver(deployment, guest, len(probes) * 35 + 30,
                                          report["netservers"], **options))
        for probe in probes:
            output = command(probe.source_vm_id, list(probe.argv), timeout=30)
            observation = NetperfObservation(
                probe.source_vm_id, probe.target_vm_id, probe.metric, 0, output, "",
            )
            observations.append(observation)
            report["observations"] = [asdict(row) for row in observations]
        report["measurements"] = [
            asdict(row) for row in collect_observations(probes, observations)
        ]
    except BaseException as error:
        failure = error
        raise
    finally:
        cleanup_failures = []
        for server in reversed(servers):
            try:
                server.close()
            except BaseException as cleanup:
                cleanup_failures.append(cleanup)
        if cleanup_failures:
            if failure is not None:
                for cleanup in cleanup_failures:
                    failure.add_note(f"Netserver cleanup: {cleanup}")  # pylint: disable=no-member
            else:
                raise RuntimeError("guest netserver cleanup failed") from cleanup_failures[0]


def _report(launch, deployment):
    guests = {guest.vm_id: guest for guest in deployment.allocations}
    if (len(guests) != len(deployment.allocations)
        or any(guests.get(guest.vm_id) != guest for link in launch.links
               for guest in (link.source, link.target))):
        raise ValueError("network plan differs from the exact deployment allocations")
    return json.loads(json.dumps({
        "schema_version": 1, "status": "incomplete",
        "allocations": [asdict(guest) for guest in deployment.allocations],
        "bindings": [asdict(guest) for guest in deployment.bindings],
        "links": [asdict(link) for link in launch.links], "interfaces": {},
        "commands": [], "effective_tc": {}, "effective_tc_comparison": "not_performed",
        "probes": [], "measurements": [],
    }, default=str))


def _command(launch, deployment, report):
    guests = {guest.vm_id: guest for guest in deployment.allocations}

    def command(vm_id, argv, timeout=30):
        guest = guests[vm_id]
        record = {"vm_id": vm_id, "argv": argv, "stdout": [], "stderr": []}
        report["commands"].append(record)
        output, errors = launch.owner.process(
            launch.config, [shlex.quote(argument) for argument in argv],
            ssh=f"{guest_login_name(guest.name)}@{guest.ip}",
            timeout_seconds=timeout,
        )[0]
        record.update(stdout=output, stderr=errors)
        if errors:
            raise RuntimeError(f"VM {vm_id}: {'; '.join(errors)}")
        return "\n".join(output)

    return command


def _interfaces(launch, command):
    interfaces = {}
    for link in launch.links:
        if link.profile is None and not launch.config["qemu_netperf"]:
            continue
        routes = json.loads(command(link.source.vm_id, [
            "ip", "-j", "route", "get", link.target.ip,
        ]))
        if (not isinstance(routes, list) or len(routes) != 1
            or routes[0].get("prefsrc", routes[0].get("src")) != link.source.ip
            or not isinstance(routes[0].get("dev"), str) or "multipath" in routes[0]):
            raise ValueError(f"VM {link.source.vm_id}: ambiguous or mismatched guest route")
        device = routes[0]["dev"]
        if interfaces.setdefault(link.source.vm_id, device) != device:
            raise ValueError(f"VM {link.source.vm_id}: destinations use different devices")
    return interfaces


def _capture_tc(commands, interfaces, report, command):
    for vm_id in commands:
        observed = report["effective_tc"][str(vm_id)] = {}
        for kind in ("qdisc", "class", "filter"):
            # Focal supports qdisc JSON but class/filter remain native text.
            flags = ["-j"] if kind == "qdisc" else []
            output = command(vm_id, ["tc", *flags, kind, "show", "dev", interfaces[vm_id]])
            observed[kind] = {"format": "json" if flags else "text", "raw": output}
            if flags:
                observed[kind]["data"] = json.loads(output)
                if (not isinstance(observed[kind]["data"], list)
                    or not observed[kind]["data"]):
                    raise ValueError("Missing native qdisc observation")
        raw = command(vm_id, ['python3', '-I', '-c', _TC_SOURCE, interfaces[vm_id]])
        native = {'raw': raw}
        report.setdefault('native_tc', {})[str(vm_id)] = native
        native['data'] = json.loads(raw, object_pairs_hook=_unique_pairs)
        comparison = tc_policy.compare(commands[vm_id], interfaces[vm_id], native['data'],
                                       observed['filter']['raw'])
        try:
            json_identities = [(row['kind'], tc_policy.parse_handle(row['handle']),
                                0xffffffff if row.get('root') is True else
                                tc_policy.parse_handle(row['parent']))
                               for row in observed['qdisc']['data']]
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError('Malformed native JSON qdisc identity') from error
        kernel_identities = [(row['kind'], row['handle'], row['parent'])
                             for row in comparison['qdiscs']]
        if sorted(json_identities) != sorted(kernel_identities):
            raise ValueError('Native TC JSON/kernel qdisc identities differ')
        report.setdefault('effective_tc_fields', {})[str(vm_id)] = comparison
    report['effective_tc_comparison'] = (
        'passed_selected_policy_fields' if commands else 'not_applicable_no_shaped_links')


def _publish_report(path, report, failure):
    try:
        write_private_receipt(path, canonical_json(report) + b"\n", "guest link validation")
    except BaseException as evidence_error:
        if failure is None:
            raise
        failure.add_note(f"Could not preserve guest link evidence: {evidence_error}")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate native network field")
        result[key] = value
    return result


def _route_observations(launch, report):
    """Bind one complete native route-get observation to every selected directed link."""
    expected = {(link.source.vm_id, ("ip", "-j", "route", "get", link.target.ip))
                for link in launch.links
                if link.profile is not None or launch.config["qemu_netperf"]}
    routes = {}
    for row in report["commands"]:
        argv = row["argv"]
        if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
            raise ValueError("Malformed retained network command")
        if argv[:4] != ["ip", "-j", "route", "get"]:
            continue
        if not is_int(row.get("vm_id")):
            raise ValueError("Malformed route observation guest")
        key = row["vm_id"], tuple(argv)
        lines = row["stdout"]
        if (key not in expected or key in routes or row.get("stderr") != []
            or not isinstance(lines, list) or not all(isinstance(line, str) for line in lines)):
            raise ValueError("Extra, duplicate or malformed retained route observation")
        parsed = json.loads("\n".join(lines), object_pairs_hook=_unique_pairs)
        if not isinstance(parsed, list) or len(parsed) != 1 or not isinstance(parsed[0], dict):
            raise ValueError("Missing retained route observation")
        routes[key] = canonical_json(parsed)
    if routes.keys() != expected:
        raise ValueError("Incomplete retained route observations")
    return routes


def _tc_comparison(snapshot):
    """Keep all policy fields, separating only HTB's observed direct-packet counter."""
    comparable = deepcopy(snapshot)
    counters = {}
    if not isinstance(comparable, dict):
        raise ValueError("Invalid retained native traffic-control observations")
    for vm_id, observed in comparable.items():
        qdisc = observed["qdisc"]
        if (qdisc.get("format") != "json" or not isinstance(qdisc.get("data"), list)
            or canonical_json(json.loads(qdisc["raw"], object_pairs_hook=_unique_pairs))
            != canonical_json(qdisc["data"])):
            raise ValueError("Native qdisc raw/parsed observations differ")
        # Raw bytes remain in the receipt. Compare parsed JSON so the isolated counter
        # change need not discard any configured field or retain a duplicate raw equality.
        del qdisc["raw"]
        for ordinal, row in enumerate(qdisc["data"]):
            options = row.get("options", {})
            if row.get("kind") == "htb" and "direct_packets_stat" in options:
                value = options["direct_packets_stat"]
                if not is_int(value) or value < 0:
                    raise ValueError("Invalid native HTB packet counter")
                counters[(vm_id, ordinal, row.get("handle"))] = value
                # Keep the key so one-sided missing counters still fail equality.
                options["direct_packets_stat"] = None
    return comparable, counters


def apply(launch, deployment):
    """Apply an exact link plan only to fresh guests, retaining actual native observations."""
    path = Path(launch.config["infrastructure"]["base_path"]) / ".continuum/network_validation.json"
    report = _report(launch, deployment)
    command = _command(launch, deployment, report)
    failure = None
    try:
        interfaces = _interfaces(launch, command)
        report["interfaces"] = {str(key): value for key, value in interfaces.items()}
        commands = render_tc(launch.links, interfaces)
        for vm_id in commands:
            rows = json.loads(command(vm_id, [
                "tc", "-j", "qdisc", "show", "dev", interfaces[vm_id],
            ]))
            if (not isinstance(rows, list) or len(rows) != 1 or not rows[0].get("root")
                or rows[0].get("kind") not in {"fq_codel", "pfifo_fast", "noqueue"}):
                raise ValueError(f"VM {vm_id}: existing qdisc is not a stock default")
        for vm_id, rows in commands.items():
            for argv in rows:
                command(vm_id, list(argv))
        _capture_tc(commands, interfaces, report, command)
        if launch.config["qemu_netperf"]:
            _measure(launch, deployment, report, command)
        report["status"] = "complete"
    except BaseException as error:
        failure = error
        report.update(status="failed", failure=f"{type(error).__name__}: {error}")
        raise
    finally:
        _publish_report(path, report, failure)
    return path


def verify_retained(launch, deployment, prior_raw, output):
    """Compare current routes/TC to caller-authenticated seed bytes, without policy repair.

    The coordinator must first bind these bytes to its successful predecessor receipt and
    workspace copy. Equality here is with prior observations, not a formal plan/TC comparison.
    Requested netperf creates only the existing explicitly leased test-owned netservers.
    """
    output = Path(output)
    if (not output.is_absolute() or output.resolve() != output
        or output.parent.resolve() != output.parent):
        raise ValueError("Retained network output requires a canonical private invocation path")
    parent = output.parent.stat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
        or stat.S_IMODE(parent.st_mode) != 0o700):
        raise ValueError("Retained network output requires a private invocation directory")
    if os.path.lexists(output):
        raise FileExistsError(output)
    report = _report(launch, deployment)
    report.update(mode="retained", retained_tc_comparison="not_performed")
    command = _command(launch, deployment, report)
    failure = None
    try:
        if not isinstance(prior_raw, bytes) or len(prior_raw) > 32 * 1024**2:
            raise ValueError("Invalid retained network baseline bytes")
        prior = json.loads(prior_raw, object_pairs_hook=_unique_pairs)
        if (not isinstance(prior, dict) or not is_int(prior.get("schema_version"))
            or prior["schema_version"] != 1 or prior.get("status") != "complete"):
            raise ValueError("Invalid retained network baseline")
        if (canonical_json(prior) + b"\n" != prior_raw
            or any(prior.get(key) != report[key] for key in ("allocations", "bindings", "links"))):
            raise ValueError("Retained network baseline differs from the exact plan and guests")
        report["prior_validation_sha256"] = "sha256:" + hashlib.sha256(prior_raw).hexdigest()
        prior_routes = _route_observations(launch, prior)
        interfaces = _interfaces(launch, command)
        report["interfaces"] = {str(key): value for key, value in interfaces.items()}
        if _route_observations(launch, report) != prior_routes:
            raise ValueError("Retained native route observations changed")
        report["retained_route_comparison"] = "identical_prior_observations"
        if report["interfaces"] != prior.get("interfaces"):
            raise ValueError("Retained guest route interfaces changed")
        commands = render_tc(launch.links, interfaces)
        _capture_tc(commands, interfaces, report, command)
        expected, prior_counters = _tc_comparison(prior.get("effective_tc"))
        actual, current_counters = _tc_comparison(report["effective_tc"])
        if expected != actual or prior_counters.keys() != current_counters.keys():
            raise ValueError("Retained native traffic-control observations changed")
        report["ignored_tc_counters"] = [{"vm_id": key[0], "qdisc_ordinal": key[1],
            "handle": key[2], "field": "htb.options.direct_packets_stat",
            "prior": value, "current": current_counters[key]}
            for key, value in prior_counters.items()]
        report["retained_tc_comparison"] = ("prior_observations_except_htb_packet_counter"
            if prior_counters else "identical_prior_observations")
        if launch.config["qemu_netperf"]:
            _measure(launch, deployment, report, command)
        report["status"] = "complete"
    except BaseException as error:
        failure = error
        report.update(status="failed", failure=f"{type(error).__name__}: {error}")
        raise
    finally:
        _publish_report(output, report, failure)
    return output
