"""Procedure-local marginal observations from already authenticated native logs.

The caller owns container/image admission. Ordinals locate independent series;
they do not match messages across components or prove unique completion.
"""

import calendar
import csv
from datetime import datetime
import hashlib
import io
import json
import logging
import math
import re
import statistics


_LABELS = {
    "subscriber": {"Latency": ("one_way", "ns", "publisher_and_worker_wall"),
                   "Processing": ("service", "ns", "worker_wall"),
                   "Queue wait": ("queue_wait", "ns", "guest_kernel_monotonic")},
    "publisher": {"Latency": ("source_stamp_reply", "ns", "publisher_wall"),
                  "Preparation and preprocessing": ("preparation", "ns", "publisher_wall"),
                  "Sending data": ("payload", "bytes", "none")},
}
_MARKER = re.compile(
    r"(?:\[(?P<process>ForkPoolWorker-[0-9]+)\]\s*)?"
    r"(?P<label>Preparation and preprocessing|Sending data|Queue wait|Processing|Latency)\b"
)
_METRIC_VALUE = re.compile(
    r"\s*\(([^)]*)\):\s*([+-]?[0-9]+)\s*"
    r"(?:(?:Published data\b|\[\s*16\s*\]\s+Received PUBLISH\b).*)?"
)
_STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)$")
_COLUMNS = (
    "component", "role", "vm_id", "container_id", "process", "metric", "ordinal",
    "unit", "raw_value", "raw_text", "clock_domain", "valid", "exclusion_reason",
    "retained_by_historical_trim", "historical_value", "native_artifact", "native_sha256",
    "logical_line", "native_records", "text_start", "text_end", "recorder_timestamp",
    "image_manifest_digest", "image_config_digest",
)


def log_time(line):
    """Match the original local wall time at microsecond precision."""
    stamp = _STAMP.fullmatch(line.partition(" ")[0])
    if not stamp or not stamp[2]:
        raise ValueError("Missing timestamp with fractional seconds")
    return datetime.fromisoformat(f"{stamp[1]}.{stamp[2]}")


def publisher_fields(line):
    """Read each named endpoint metric, including concurrent callback suffixes."""
    fields = re.split(
        r"(Preparation and preprocessing|Preparation, preprocessing and processing|"
        r"Sending data|Latency)",
        line,
    )
    for metric, value in zip(fields[1::2], fields[2::2]):
        match = _METRIC_VALUE.fullmatch(value)
        if match is None:
            # Preserve the existing suppression for malformed sending/MQTT output.
            if not ("Sending data" in line and "Received PUBLISH" in line):
                logging.warning(
                    "Got an error while parsing line: %s. Exception: %s",
                    line,
                    "expected an integer metric value",
                )
            continue

        unit, number = match.groups()
        yield metric, unit, int(number)


def _records(raw, kind):
    """Keep physical native record numbers, including interleaved CRI fragments."""
    if not isinstance(raw, bytes):
        raise ValueError("Native measurements require original bytes")
    if kind == "docker":
        for index, line in enumerate(raw.splitlines(), 1):
            text = line.decode("utf-8")
            stamp, separator, payload = text.partition(" ")
            if not separator or not _STAMP.fullmatch(stamp):
                stamp, payload = None, text
            yield payload, stamp, [index]
        return
    if kind != "cri":
        raise ValueError("Unknown native measurement log format")
    if raw and not raw.endswith(b"\n"):
        raise ValueError("Incomplete CRI measurement record")
    pending = {}
    for index, line in enumerate(raw.split(b"\n")[:-1], 1):
        try:
            stamp, stream, flag, payload = line.split(b" ", 3)
        except ValueError as exc:
            raise ValueError("Invalid CRI measurement record") from exc
        if stream not in (b"stdout", b"stderr") or flag not in (b"P", b"F"):
            raise ValueError("Invalid CRI measurement stream or flag")
        first, fragments, indices = pending.setdefault(stream, (stamp, bytearray(), []))
        fragments.extend(payload)
        indices.append(index)
        if flag == b"F":
            if stream == b"stdout":
                yield fragments.decode("utf-8"), first.decode("ascii"), indices
            del pending[stream]
    if pending:
        raise ValueError("Incomplete CRI partial measurement record")


def _timestamp_ns(value):
    match = _STAMP.fullmatch(value or "")
    if match is None:
        return None
    try:
        date, fraction, offset = match.groups()
        instant = datetime.fromisoformat(date + offset.replace("Z", "+00:00"))
        seconds = calendar.timegm(instant.utctimetuple())
        return seconds * 1_000_000_000 + int((fraction or "").ljust(9, "0"))
    except (ValueError, OverflowError):
        return None


def _window(rows):
    result = {"kind": "recorder_observed_event_spacing", "count": len(rows),
              "exact_publish_or_ack_rate": "not_observed"}
    stamps = [_timestamp_ns(row["recorder_timestamp"]) for row in rows]
    reason = None
    if len(rows) < 2:
        reason = "fewer_than_two_records"
    elif any(stamp is None for stamp in stamps):
        reason = "missing_or_invalid_recorder_timestamp"
    elif any(second <= first for first, second in zip(stamps, stamps[1:])):
        reason = "timestamps_not_strictly_increasing"
    if reason:
        result["unavailable_reason"] = reason
    else:
        duration = stamps[-1] - stamps[0]
        result.update({"first_timestamp": rows[0]["recorder_timestamp"],
                       "last_timestamp": rows[-1]["recorder_timestamp"],
                       "duration_ns": duration, "rate_per_second": (len(rows) - 1) * 1e9 / duration})
    return result


def _sample(text, match, end, binding, logical_line, stamp, indices, ordinal):
    metric, expected_unit, clock = _LABELS[binding["role"]][match["label"]]
    tail = text[match.end():end]
    parsed = _METRIC_VALUE.fullmatch(tail)
    unit_match = re.match(r"\s*\(([^)]*)\)", tail)
    unit = unit_match[1] if unit_match else ""
    number, historical, reason = None, None, "invalid_integer"
    if parsed:
        try:
            number = int(parsed[2])
            reason = ""
        except ValueError:
            pass
    if unit != expected_unit:
        reason = "invalid_unit"
    elif number is not None and number < 0:
        reason = ("negative_cross_clock" if metric == "one_way" else
                  "negative_size" if metric == "payload" else "negative_duration")
    if not reason:
        try:
            historical = round(number / 1e6, 4) if metric in {"service", "one_way"} else number
        except OverflowError:
            reason = "numeric_overflow"
    if metric == "queue_wait" and not match["process"]:
        reason = reason or "missing_process_label"
    return {
        "component": binding["component"], "role": binding["role"], "vm_id": binding["vm_id"],
        "container_id": binding["container_id"], "process": match["process"], "metric": metric,
        "ordinal": ordinal, "unit": unit, "raw_value": number,
        "raw_text": text[match.start():end], "clock_domain": clock,
        "valid": not reason, "exclusion_reason": reason,
        "retained_by_historical_trim": False, "historical_value": historical,
        "native_artifact": binding["artifact"], "native_sha256": binding["native_sha256"],
        "logical_line": logical_line, "native_records": json.dumps(indices, separators=(",", ":")),
        "text_start": match.start(), "text_end": end, "recorder_timestamp": stamp,
        "image_manifest_digest": binding["image"]["manifest_digest"],
        "image_config_digest": binding["image"]["config_digest"],
    }


def _series(rows, expected, metric):
    valid = [row for row in rows if row["valid"]]
    ordered = sorted(valid, key=lambda row: row["historical_value"])
    retained = ordered if metric == "payload" else ordered[len(valid) * 5 // 100:len(valid) * 90 // 100]
    for row in retained:
        row["retained_by_historical_trim"] = True
    reason = ("missing_records" if not rows else "count_mismatch" if len(rows) != expected
              else "excluded_records" if len(valid) != len(rows)
              else "empty_trim" if not retained else None)
    result = {"raw_count": len(rows), "valid_count": len(valid),
              "excluded_count": len(rows) - len(valid), "retained_count": len(retained),
              "expected_count": expected, "complete": reason is None,
              "unit": "bytes" if metric == "payload" else "ns",
              "trim": "untrimmed" if metric == "payload" else "sorted[floor(.05*N):floor(.90*N)]",
              "round_before_sort_decimal_ms": 4 if metric in {"service", "one_way"} else None,
              "std_ddof": 0}
    if reason:
        result["unavailable_reason"] = reason
    return result


def extract(components, expected_counts, *, configured_demand=None,
            procedure_id='image_classification'):
    """Return CSV, completeness metadata and optional complete direct-queue metrics.

    Bindings come exclusively from the procedure's admitted native container and
    image observations. This parser cannot authenticate a user-supplied log.
    """
    bindings, rows, series, optional = {}, [], {}, {}
    if any(not isinstance(name, str) for name in expected_counts):
        raise ValueError('Unknown measurement component identity')
    if ('subscriber' in expected_counts and any(name.startswith('subscriber.')
                                               for name in expected_counts)):
        raise ValueError('Cannot mix legacy and per-worker subscriber identities')
    if any(name != 'subscriber' and not re.fullmatch(r'(subscriber|publisher)\.[1-9][0-9]*', name)
           for name in expected_counts):
        raise ValueError('Unknown measurement component identity')
    for component in components:
        role, vm_id = component["role"], component["vm_id"]
        name = ('subscriber' if role == 'subscriber' and 'subscriber' in expected_counts
                else f'{role}.{vm_id}')
        image = component["image"]
        if (role not in _LABELS or name not in expected_counts or name in bindings
            or type(vm_id) is not int or image["role"] != role or image["vm_id"] != vm_id
            or not re.fullmatch(r"[0-9a-f]{64}", component["container_id"])):
            raise ValueError("Measurements require exact unique native component bindings")
        binding = {key: value for key, value in component.items() if key not in {"raw", "format"}}
        binding.update({"component": name, "native_sha256": hashlib.sha256(component["raw"]).hexdigest(),
                        "native_format": component["format"]})
        bindings[name] = binding
        ordinals = {}
        try:
            records = _records(component["raw"], component["format"])
            for logical_line, (text, stamp, indices) in enumerate(records, 1):
                matches = list(_MARKER.finditer(text))
                for index, match in enumerate(matches):
                    if match["label"] not in _LABELS[role]:
                        continue
                    metric = _LABELS[role][match["label"]][0]
                    ordinals[metric] = ordinals.get(metric, 0) + 1
                    end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
                    rows.append(_sample(text, match, end, binding, logical_line, stamp,
                                        indices, ordinals[metric]))
        except (ValueError, UnicodeError) as exc:
            binding["native_parse_error"] = str(exc)
    for name, expected in expected_counts.items():
        if type(expected) is not int or expected < 1:
            raise ValueError("Measurement expectations must be positive configured counts")
        role = name.partition('.')[0]
        for metric, _unit, _clock in _LABELS[role].values():
            selected = [row for row in rows if row["component"] == name and row["metric"] == metric]
            series[f"{name}.{metric}"] = _series(selected, expected, metric)
            if "native_parse_error" in bindings.get(name, {}):
                series[f"{name}.{metric}"].update({
                    "complete": False, "unavailable_reason": "native_parse_error",
                })
        if name in bindings and role == "publisher":
            bindings[name]["recorder_windows"] = {
                direction: _window([row for row in rows if row["component"] == name
                                    and row["metric"] == metric and row["valid"]])
                for direction, metric in (("send", "payload"), ("return", "source_stamp_reply"))
            }
            for direction, metric in (("send", "payload"), ("return", "source_stamp_reply")):
                if not series[f"{name}.{metric}"]["complete"]:
                    bindings[name]["recorder_windows"][direction] = {
                        "kind": "recorder_observed_event_spacing",
                        "unavailable_reason": "incomplete_event_records",
                        "exact_publish_or_ack_rate": "not_observed",
                    }
    queues = {name: series[name + '.queue_wait'] for name in expected_counts
              if name.partition('.')[0] == 'subscriber'}
    for name, queue in queues.items():
        if queue['complete']:
            values = [row['raw_value'] for row in rows if row['component'] == name
                      and row['metric'] == 'queue_wait' and row['retained_by_historical_trim']]
            try:
                average = statistics.mean(values) / 1e6
                if not math.isfinite(average):
                    raise OverflowError('nonfinite queue mean')
                optional[name + '.queue_wait_avg_ms'] = average
            except OverflowError:
                queue.update(complete=False, unavailable_reason='numeric_overflow')
    metadata = {
        "schema_version": 1, "procedure": procedure_id, "components": bindings,
        "expected_component_counts": dict(expected_counts),
        "unavailable_components": {name: "authenticated_native_observation_missing"
                                   for name in expected_counts if name not in bindings},
        "series": series, "direct_queue_complete": bool(queues) and all(
            queue['complete'] for queue in queues.values()),
        "marginal_records_complete": all(item["complete"] for item in series.values()),
        "study_data_complete": False,
        "study_unavailable_reasons": ["producer_source_model_data_not_observed",
                                      "cross_host_wall_clock_synchronization_not_observed"],
        "producer_source_model_data": {"status": "not_observed", "reason":
            "Image source refs and observed digests do not identify producer source/model/data receipts"},
        "image_binding_definitions": {
            "source_ref": "declared immutable OCI source reference, not a producer Git revision",
            "staged_ref": "admitted staged OCI leaf reference",
            "observed_image_id": "native runtime image observation admitted by the procedure",
        },
        "configured_demand": configured_demand,
        "locator_coordinates": {
            "native_records": "one-based physical lines in the SHA256-bound native artifact",
            "logical_line": "one-based reconstructed stdout record; CRI partials join per stream",
            "text_start_end": "zero-based Unicode offsets, upper exclusive, in reconstructed payload excluding recorder framing",
        },
        "definitions": {
            "one_way": "worker wall handoff stamp minus publisher wall source stamp; excludes queue",
            "service": "existing worker wall interval after get through classification/output; excludes reply setup",
            "queue_wait": "same guest kernel monotonic handoff to post-get observation; includes IPC/serialization and clock-read overhead",
            "source_stamp_reply": "publisher wall source stamp to reply; excludes pre-stamp file read",
            "preparation": "publisher wall loop start through publish return; overlaps source-stamp-to-reply",
        },
        "limitations": [
            "Each ordinal is a marginal-series locator, not a message ID or cross-component pairing",
            "Counts do not prove unique message completion or absence of duplicates/substitution",
            "Independent marginal trims and component means do not form a trimmed end-to-end decomposition",
            "Nonnegative cross-host wall samples do not establish clock synchronization",
            "Recorder timestamps describe logging observations, not exact publish/arrival/ack events",
            "Whole-container totals include startup/idle/control/polling and are not service-capacity or traffic windows",
            "New queue source adds a clock read inside the preserved service boundary and post-service output before reply; no numeric equivalence or image qualification claim",
            "No CPU-usage, exact achieved offer rate, historical paper binary provenance or residual-as-direct-queue claim",
        ],
    }
    if not metadata['direct_queue_complete']:
        metadata["study_unavailable_reasons"].append("direct_queue_incomplete")
    if not metadata["marginal_records_complete"]:
        metadata["study_unavailable_reasons"].append("marginal_records_incomplete")
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode(), metadata, optional
