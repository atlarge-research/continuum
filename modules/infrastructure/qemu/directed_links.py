"""Apply the explicit link plan only inside a fresh QEMU deployment's guard."""

from dataclasses import asdict
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import time

from infrastructure.ansible import scoped_ssh_options
from infrastructure.directed_links import (
    NetperfObservation, collect_observations, plan_netperf, render_tc,
)
from infrastructure.orchestration_schema import guest_login_name
from input.configuration.runtime_receipt import canonical_json, write_private_receipt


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

    def __init__(self, deployment, guest, budget, records):
        self.record = {"vm_id": guest.vm_id, "cleanup": "unverified"}
        records.append(self.record)
        argv = ["/usr/bin/ssh", *scoped_ssh_options(deployment.known_hosts), "-T",
                "-i", str(deployment.ssh_key), "--",
                f"{guest_login_name(guest.name)}@{guest.ip}",
                shlex.join(["/usr/bin/python3", "-I", "-c", _SERVER, guest.ip,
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


def _measure(launch, deployment, report, command):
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
                servers.append(_Netserver(deployment, guest, len(probes) * 35 + 30,
                                          report["netservers"]))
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


def apply(launch, deployment):
    """Inspect every route before applying shaping; retain failed as well as successful data.

    The caller owns these newly created guests and destroys them on failure. This
    function deliberately provides no retained-guest repair or qdisc adoption.
    """
    workspace = Path(launch.config["infrastructure"]["base_path"])
    path = workspace / ".continuum/network_validation.json"
    guests = {guest.vm_id: guest for guest in deployment.allocations}
    if any(guests.get(guest.vm_id) != guest for link in launch.links
           for guest in (link.source, link.target)):
        raise ValueError("network plan differs from the exact deployment allocations")
    report = {
        "schema_version": 1, "status": "incomplete",
        "allocations": [asdict(guest) for guest in deployment.allocations],
        "bindings": [asdict(guest) for guest in deployment.bindings],
        "links": [asdict(link) for link in launch.links], "interfaces": {},
        "commands": [], "effective_tc": {}, "effective_tc_comparison": "not_performed",
        "probes": [], "measurements": [],
    }

    def command(vm_id, argv, timeout=30):
        guest = guests[vm_id]
        record = {"vm_id": vm_id, "argv": argv, "stdout": [], "stderr": []}
        report["commands"].append(record)
        output, errors = launch.owner.process(
            launch.config, argv, ssh=f"{guest_login_name(guest.name)}@{guest.ip}",
            timeout_seconds=timeout,
        )[0]
        record.update(stdout=output, stderr=errors)
        if errors:
            raise RuntimeError(f"VM {vm_id}: {'; '.join(errors)}")
        return "\n".join(output)

    failure = None
    try:
        interfaces = {}
        for link in launch.links:
            if link.profile is None and not launch.config["qemu_netperf"]:
                continue
            routes = json.loads(command(link.source.vm_id, [
                "ip", "-j", "route", "get", link.target.ip,
            ]))
            if (not isinstance(routes, list) or len(routes) != 1
                or routes[0].get("prefsrc", routes[0].get("src")) != link.source.ip
                or not isinstance(routes[0].get("dev"), str)
                or "multipath" in routes[0]):
                raise ValueError(f"VM {link.source.vm_id}: ambiguous or mismatched guest route")
            device = routes[0]["dev"]
            if interfaces.setdefault(link.source.vm_id, device) != device:
                raise ValueError(f"VM {link.source.vm_id}: destinations use different devices")
        report["interfaces"] = interfaces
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
        for vm_id in commands:
            observed = report["effective_tc"][vm_id] = {}
            for kind in ("qdisc", "class", "filter"):
                # Focal tc supports qdisc JSON but emits plain class/filter text
                # even with -j. Preserve those native observations without
                # claiming that command success verifies the configured plan.
                json_flags = ["-j"] if kind == "qdisc" else []
                output = command(vm_id, [
                    "tc", *json_flags, kind, "show", "dev", interfaces[vm_id],
                ])
                observed[kind] = {"format": "json" if json_flags else "text", "raw": output}
                if json_flags:
                    observed[kind]["data"] = json.loads(output)
        if launch.config["qemu_netperf"]:
            _measure(launch, deployment, report, command)
        report["status"] = "complete"
    except BaseException as error:
        failure = error
        report.update(status="failed", failure=f"{type(error).__name__}: {error}")
        raise
    finally:
        # Binding paths belong to the deployment and remain literal evidence.
        payload = json.loads(json.dumps(report, default=str))
        try:
            write_private_receipt(path, canonical_json(payload) + b"\n", "guest link validation")
        except BaseException as evidence_error:
            if failure is None:
                raise
            # pylint: disable-next=no-member
            failure.add_note(f"Could not preserve guest link evidence: {evidence_error}")
    return path
