"""QEMU address sequencing, traffic control profiles and Netperf command arguments."""

import json
import logging


def next_configured_ip(config, middle_ip, postfix_ip):
    """Advance within the configured half-open address window."""
    postfix_ip += 1
    if postfix_ip == config["postfixIP_upper"]:
        middle_ip += 1
        postfix_ip = config["postfixIP_lower"]

    return middle_ip, postfix_ip


def generate_tc_commands(values, ips, ordinal, *, interface):
    """Share one HTB class across the exact destinations on the observed interface."""
    delay, jitter, rate = values
    class_id = f"1:{ordinal}"
    commands = []
    if ordinal == 1:
        commands.append(
            ["sudo", "tc", "qdisc", "add", "dev", interface, "root", "handle", "1:", "htb"]
        )
    commands.append([
        "sudo", "tc", "class", "add", "dev", interface, "parent", "1:",
        "classid", class_id, "htb", "rate", f"{rate}mbit",
    ])
    for ip in ips:
        commands.append([
            "sudo", "tc", "filter", "add", "dev", interface, "parent", "1:",
            "protocol", "ip", "prio", str(ordinal), "u32", "flowid", class_id,
            "match", "ip", "dst", ip,
        ])
    if delay > 0:
        netem = [
            "sudo", "tc", "qdisc", "add", "dev", interface, "parent", class_id,
            "handle", f"{ordinal}0:", "netem", "delay", f"{delay}ms",
        ]
        if jitter > 0:
            netem.extend([f"{jitter}ms", "distribution", "normal"])
        commands.append(netem)
    return commands


def tc_values(wireless_preset, overrides):
    """Select core delays and rates, then apply per-field overrides in tier order."""
    if wireless_preset in ("4g", "5g"):
        rate = 7.21 if wireless_preset == "4g" else 29.66
        cloud_endpoint = (45, 5, rate)
        edge_endpoint = (7.5, 2.5, rate)
    else:
        # Cellular trace capacity comes from replay. Only shape the core here.
        cloud_endpoint = {
            "eu_central_1": (3.125, 0.01, 10000),
            "us_east_1": (45, 0.01, 10000),
            "eu_west_3": (7.5, 0.01, 10000),
        }.get(overrides.get("cloud_location"), (0, 0, 1000))
        edge_endpoint = (
            (0.07, 0.01, 10000) if overrides.get("edge_location") == "aws_vodafone_edge"
            else (0, 0, 1000)
        )

    def profile(name, defaults):
        values = list(defaults)
        for index, field in enumerate(("latency_avg", "latency_var", "throughput")):
            value = overrides.get(f"{name}_{field}", -1)
            if value != -1:
                values[index] = value
        return values

    return (
        profile("cloud", (0, 0, 1000)),
        profile("edge", (7.5, 2.5, 1000)),
        profile("cloud_edge", (7.5, 2.5, 1000)),
        profile("cloud_endpoint", cloud_endpoint),
        profile("edge_endpoint", edge_endpoint),
    )


def netperf_commands(target_ips):
    """Generate latency or throughput commands for netperf

    Args:
        target_ips (list(str)): List of ips to use netperf to

    Returns:
        list(str): List of netperf commands
    """
    lat_commands = []
    tp_commands = []
    for ip in target_ips:
        lat_commands.append(
            [
                "netperf",
                "-H",
                ip,
                "-t",
                "TCP_RR",
                "--",
                "-O",
                "min_latency,mean_latency,max_latency,stddev_latency,\
transaction_rate,p50_latency,p90_latency,p99_latency",
            ]
        )

        tp_commands.append(["netperf", "-H", ip, "-t", "TCP_STREAM"])

    return lat_commands, tp_commands


def _write_network_record(artifact_file, results_path, record):
    try:
        rendered = json.dumps(record, allow_nan=False, sort_keys=True)
        artifact_file.write(rendered + "\n")
        artifact_file.flush()
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError(
            "Failed to write network validation artifact %s: %s" % (results_path, exc)
        ) from exc


def benchmark_output(config, machine, pair, artifact_file, results_path):
    """Execute and persist exactly one latency and throughput invocation for a pair."""
    lat_commands, tp_commands = netperf_commands([pair["target_ip"]])
    commands = (("latency", lat_commands[0]), ("throughput", tp_commands[0]))
    for direction, command in commands:
        output, error = machine.process(config, command, ssh=pair["source_ssh"])[0]
        rendered_output = "\n".join(output)
        rendered_error = "\n".join(error)
        logging.info(
            "From %s %s to %s %s: %s",
            pair["source"],
            pair["source_ssh"],
            pair["target"],
            pair["target_ip"],
            command,
        )
        logging.info("\n%s", rendered_output)
        logging.info("\n%s", rendered_error)
        entry = {
            "kind": "ContinuumNetperfInvocation",
            "schema_version": 1,
            "timestamp": config["timestamp"],
            **pair,
            "direction": direction,
            "command": command,
            "output": rendered_output,
            "error": rendered_error,
        }
        _write_network_record(artifact_file, results_path, entry)
