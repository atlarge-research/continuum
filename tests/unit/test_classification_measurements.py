"""Isolated native measurement parsing and execution of subscriber function ASTs."""

import ast
import contextlib
import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from modules.benchmarks.image_classification.measurements import extract, publisher_fields


STAMP = "2026-11-07T00:00:00.000000001Z"


def component(role, raw, *, vm_id=2, cri=False):
    """Synthetic authenticated-caller binding, never physical run evidence."""
    return {
        "role": role, "vm_id": vm_id, "container_id": "c" * 64,
        "image": {"role": role, "vm_id": vm_id, "source_ref": "source@sha256:" + "a" * 64,
                  "staged_ref": "staged@sha256:" + "a" * 64,
                  "manifest_digest": "sha256:" + "a" * 64,
                  "config_digest": "sha256:" + "b" * 64, "observed_image_id": "sha256:" + "b" * 64},
        "artifact": f"benchmark/{role}.{'cri' if cri else 'stdout'}",
        "raw": raw, "format": "cri" if cri else "docker",
    }


def worker(values=(900, 100), queue=()):
    records = []
    for index, value in enumerate(values):
        records.extend((f"[ForkPoolWorker-1] Latency (ns): {value}",
                        f"[ForkPoolWorker-1] Processing (ns): {value}"))
        if index < len(queue):
            records.append(f"[ForkPoolWorker-1] Queue wait (ns): {queue[index]}")
    return b"".join(f"{STAMP} stdout F {line}\n".encode() for line in records)


class ClassificationMeasurementTests(unittest.TestCase):
    def test_publisher_fields_keep_joined_observations_independent(self):
        """A missing newline must never let a latency borrow the following payload size."""
        payload = "Sending data (bytes): 104664"
        sent = ("Sending data", "bytes", 104664)
        self.assertEqual(list(publisher_fields("Latency (ns): 3644463497" + payload)),
                         [("Latency", "ns", 3644463497), sent])
        for bad in ("", "bad", "1.5", "123junk", "12 34"):
            with self.subTest(bad=bad), self.assertLogs(level="WARNING"):
                self.assertEqual(list(publisher_fields(f"Latency (ns): {bad}" + payload)), [sent])

    def test_malformed_payload_with_mqtt_callback_is_quiet_and_excluded(self):
        """Only the standalone malformed send in this pair emits a warning."""
        line = "Sending data (bytes): bad"
        with self.assertLogs(level="WARNING"):
            self.assertEqual(list(publisher_fields(line)), [])
        with self.assertNoLogs(level="WARNING"):
            self.assertEqual(list(publisher_fields(line + "[ 16 ] Received PUBLISH")), [])

    def test_multiple_subscribers_keep_distinct_native_series_and_queue_coverage(self):
        """Equal values on different workers remain independent components."""
        components = [component('subscriber', worker(queue=(100, 200)), vm_id=vm_id, cri=True)
                      for vm_id in (2, 3)]
        components[1]['container_id'] = 'd' * 64
        components[1]['artifact'] = 'benchmark/worker.3/subscriber.cri'
        data, metadata, metrics = extract(components, {'subscriber.2': 2, 'subscriber.3': 2})
        self.assertEqual(set(metadata['components']), {'subscriber.2', 'subscriber.3'})
        self.assertTrue(metadata['direct_queue_complete'])
        self.assertEqual(metrics, {'subscriber.2.queue_wait_avg_ms': .0001,
                                   'subscriber.3.queue_wait_avg_ms': .0001})
        rows = list(csv.DictReader(io.StringIO(data.decode())))
        self.assertEqual({row['component'] for row in rows}, {'subscriber.2', 'subscriber.3'})
        _data, missing, partial = extract(components[:1], {'subscriber.2': 2, 'subscriber.3': 2})
        self.assertFalse(missing['direct_queue_complete'])
        self.assertFalse(missing['marginal_records_complete'])
        self.assertNotIn('subscriber.3.queue_wait_avg_ms', partial)
        with self.assertRaises(ValueError):
            extract(components, {'subscriber': 4})

    def capture(self, raw, expected=2):
        data, metadata, metrics = extract((component("subscriber", raw, cri=True),),
                                          {"subscriber": expected})
        return list(csv.DictReader(io.StringIO(data.decode()))), metadata, metrics

    def test_raw_order_integer_values_and_independent_historical_trim(self):
        rows, metadata, _ = self.capture(worker())
        service = [row for row in rows if row["metric"] == "service"]
        self.assertEqual([row["raw_value"] for row in service], ["900", "100"])
        self.assertEqual([row["ordinal"] for row in service], ["1", "2"])
        self.assertEqual([row["retained_by_historical_trim"] for row in service], ["False", "True"])
        series = metadata["series"]["subscriber.service"]
        self.assertEqual((series["raw_count"], series["valid_count"], series["retained_count"]), (2, 2, 1))
        self.assertEqual(series["round_before_sort_decimal_ms"], 4)
        self.assertIn("ordinal", metadata["limitations"][0])

    def test_equal_values_are_distinct_records_and_singleton_trim_is_incomplete(self):
        rows, _, _ = self.capture(worker((100, 100)))
        self.assertEqual(sum(row["metric"] == "service" for row in rows), 2)
        _, metadata, metrics = self.capture(worker((100,), (50,)), 1)
        self.assertFalse(metadata["series"]["subscriber.queue_wait"]["complete"])
        self.assertEqual(metrics, {})

    def test_old_image_missing_queue_is_successful_data_with_explicit_unavailability(self):
        _, metadata, metrics = self.capture(worker())
        self.assertFalse(metadata["direct_queue_complete"])
        self.assertEqual(metrics, {})
        self.assertEqual(metadata["series"]["subscriber.queue_wait"]["unavailable_reason"],
                         "missing_records")
        self.assertFalse(metadata["study_data_complete"])
        self.assertEqual(metadata["producer_source_model_data"]["status"], "not_observed")

    def test_complete_nonnegative_queue_adds_only_finite_direct_metric(self):
        rows, metadata, metrics = self.capture(worker(queue=(100, 200)))
        self.assertTrue(metadata["direct_queue_complete"])
        self.assertEqual(metrics, {"subscriber.queue_wait_avg_ms": 0.0001})
        queue = [row for row in rows if row["metric"] == "queue_wait"]
        self.assertTrue(all(row["clock_domain"] == "guest_kernel_monotonic" for row in queue))

    def test_wrong_units_malformed_negative_duplicate_and_count_mismatch_are_explicit(self):
        variants = ((b"Queue wait (us): 10", "invalid_unit"),
                    (b"Queue wait (ns): wrong", "invalid_integer"),
                    (b"Queue wait (ns): -1", "negative_duration"))
        for field, reason in variants:
            raw = worker(queue=(100, 200)).replace(b"Queue wait (ns): 100", field)
            with self.subTest(reason=reason):
                rows, metadata, metrics = self.capture(raw)
                self.assertIn(reason, [row["exclusion_reason"] for row in rows])
                self.assertFalse(metadata["direct_queue_complete"])
                self.assertEqual(metrics, {})
        for raw in (worker(queue=(100,)), worker(queue=(100, 200)) + worker((300,), (300,))):
            _, metadata, metrics = self.capture(raw)
            self.assertFalse(metadata["direct_queue_complete"])
            self.assertEqual(metrics, {})

    def test_negative_cross_clock_sample_is_kept_as_excluded_evidence(self):
        rows, metadata, _ = self.capture(worker((-1, 100)))
        row = next(row for row in rows if row["metric"] == "one_way")
        self.assertEqual(row["raw_value"], "-1")
        self.assertEqual(row["exclusion_reason"], "negative_cross_clock")
        self.assertEqual(metadata["series"]["subscriber.one_way"]["excluded_count"], 1)

    def test_cri_fragments_keep_native_locators_and_ignore_stderr(self):
        raw = (f"{STAMP} stdout P [ForkPoolWorker-1] Queue ".encode() + b"\n"
               + f"{STAMP} stderr F Processing (ns): 999\n".encode()
               + f"{STAMP} stdout F wait (ns): 42\n".encode())
        rows, metadata, _ = self.capture(raw)
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["native_records"]), [1, 3])
        self.assertEqual(rows[0]["recorder_timestamp"], STAMP)
        self.assertEqual(rows[0]["process"], "ForkPoolWorker-1")
        self.assertEqual(metadata["components"]["subscriber"]["image"]["manifest_digest"],
                         "sha256:" + "a" * 64)
        partial_rows, metadata, metrics = self.capture(raw + f"{STAMP} stdout P incomplete\n".encode())
        self.assertEqual(len(partial_rows), 1)
        self.assertIn("partial", metadata["components"]["subscriber"]["native_parse_error"])
        self.assertFalse(metadata["direct_queue_complete"])
        self.assertEqual(metrics, {})

    def test_worker_rounding_precedes_stable_sort_and_trim_bounds_are_exact(self):
        rows, _, _ = self.capture(worker((10049, 10001)))
        selected = [row for row in rows if row["metric"] == "service"]
        self.assertEqual([row["retained_by_historical_trim"] for row in selected], ["True", "False"])
        rows, metadata, _ = self.capture(worker(tuple(range(20))), 20)
        selected = [int(row["ordinal"]) for row in rows if row["metric"] == "service"
                    and row["retained_by_historical_trim"] == "True"]
        self.assertEqual(selected, list(range(2, 19)))
        self.assertEqual(metadata["series"]["subscriber.service"]["retained_count"], 17)

    def test_interleaved_processes_and_clock_window_unavailability(self):
        raw = (f"{STAMP} stdout F [ForkPoolWorker-1] Queue wait (ns): 1"
               "[ForkPoolWorker-2] Queue wait (ns): 2\n").encode()
        rows, _, metrics = self.capture(raw)
        self.assertEqual([row["process"] for row in rows], ["ForkPoolWorker-1", "ForkPoolWorker-2"])
        self.assertEqual(metrics, {"subscriber.queue_wait_avg_ms": 0.000001})
        for stamps in ((STAMP, STAMP), (None, None),
                       ("2026-11-07T00:00:01Z", "2026-11-07T00:00:00Z")):
            raw = "".join(f"{stamp + ' ' if stamp else ''}Sending data (bytes): 1\n"
                          for stamp in stamps).encode()
            _, metadata, _ = extract((component("publisher", raw, vm_id=3),), {"publisher.3": 2})
            window = metadata["components"]["publisher.3"]["recorder_windows"]["send"]
            self.assertIn("unavailable_reason", window)
            self.assertNotIn("rate_per_second", window)

    def test_unbound_native_input_and_nonfinite_queue_never_become_metrics(self):
        _, metadata, metrics = extract((), {"subscriber": 2})
        self.assertEqual(metadata["unavailable_components"],
                         {"subscriber": "authenticated_native_observation_missing"})
        self.assertEqual(metrics, {})
        binding = component("subscriber", worker(), cri=True)
        binding["image"]["vm_id"] = 99
        with self.assertRaisesRegex(ValueError, "bindings"):
            extract((binding,), {"subscriber": 2})
        _, metadata, metrics = self.capture(worker(queue=(10**400, 10**400)))
        self.assertFalse(metadata["direct_queue_complete"])
        self.assertEqual(metrics, {})

    def test_publisher_concurrent_suffixes_native_windows_and_coalesced_unavailable(self):
        raw = (f"{STAMP} Sending data (bytes): 100\n"
               "2026-11-07T00:00:01.000000001Z Latency (ns): 300Published data\n"
               "2026-11-07T00:00:02.000000001Z Sending data (bytes): 120\n"
               "2026-11-07T00:00:03.000000001Z Latency (ns): 500\n"
               f"{STAMP} Preparation and preprocessing (ns): 20\n"
               f"{STAMP} Preparation and preprocessing (ns): 10\n").encode()
        _, metadata, _ = extract((component("publisher", raw, vm_id=3),), {"publisher.3": 2})
        windows = metadata["components"]["publisher.3"]["recorder_windows"]
        self.assertEqual(windows["send"]["rate_per_second"], 0.5)
        self.assertEqual(windows["return"]["rate_per_second"], 0.5)
        self.assertEqual(windows["send"]["kind"], "recorder_observed_event_spacing")
        raw = raw.replace(b"2026-11-07T00:00:02.000000001Z", STAMP.encode())
        _, metadata, _ = extract((component("publisher", raw, vm_id=3),), {"publisher.3": 2})
        self.assertEqual(metadata["components"]["publisher.3"]["recorder_windows"]
                         ["send"]["unavailable_reason"], "timestamps_not_strictly_increasing")


class SubscriberProductionTests(unittest.TestCase):
    def test_actual_functions_preserve_network_bytes_and_service_timer_with_one_queue_sample(self):
        import numpy as np  # The app's numerical package only; no app/module initialization.
        path = Path(__file__).resolve().parents[2] / (
            "application/image_classification/src/subscriber/src/subscriber.py")
        tree = ast.parse(path.read_bytes(), filename=str(path))
        functions = ast.Module(body=[node for node in tree.body
                                     if isinstance(node, ast.FunctionDef)], type_ignores=[])
        events, output, items = [], [], []
        wall = iter((1010, 1030, 2000, 2500, 3000))
        monotonic = iter((500, 510, 550, 600))
        def clock(name, values):
            events.append(name)
            return next(values)
        def put(item):
            items.append(item)
        def get(**_kwargs):
            if items:
                events.append("get")
                return items.pop(0)
            raise StopIteration("fake queue finished")
        queue = SimpleNamespace(put=put, get=get)
        client = Mock()
        interpreter = Mock()
        interpreter.get_input_details.return_value = [{"dtype": np.float32,
                                                       "shape": (1, 1, 1, 3), "index": 0}]
        interpreter.get_output_details.return_value = [{"index": 1}]
        interpreter.get_tensor.return_value = np.array([[0.1, 0.2, 0.3, 0.4, 0.5]])
        image = SimpleNamespace()
        image.resize = lambda _size: image
        image.convert = lambda **_kwargs: np.zeros((1, 1, 3), dtype=np.uint8)
        shared = lambda value: SimpleNamespace(value=value, get_lock=contextlib.nullcontext)
        def printing(*args, **_kwargs):
            line = " ".join(map(str, args))
            events.append("print:" + line)
            output.append(line)
        image_open = Mock(return_value=image)
        namespace = {
            "io": io, "time": SimpleNamespace(time_ns=lambda: clock("wall", wall),
                monotonic_ns=lambda: clock("monotonic", monotonic)),
            "work_queue": queue, "print": printing,
            "multiprocessing": SimpleNamespace(current_process=lambda: SimpleNamespace(name="ForkPoolWorker-1")),
            "open": lambda *_args, **_kwargs: io.StringIO("a\nb\nc\nd\ne\n"),
            "tflite": SimpleNamespace(Interpreter=lambda **_kwargs: interpreter),
            "np": np, "Image": SimpleNamespace(open=image_open),
            "mqtt": SimpleNamespace(Client=Mock(return_value=client), MQTTv311="MQTTv311",
                                    CallbackAPIVersion=SimpleNamespace(VERSION2="VERSION2")),
            "endpoints_connected": shared(1), "images_processed": shared(0),
            "MQTT_TOPIC_PUB": "image-classification-pub",
        }
        exec(compile(functions, str(path), "exec"), namespace)  # Exact production function bodies.
        stamp = b"00000000000000001000"
        payload = b"\xffjpeg" + stamp + b"------192.0.2.3"
        namespace["on_message"](None, None, SimpleNamespace(payload=payload))
        namespace["on_message"](None, None, SimpleNamespace(payload=b"1"))
        self.assertEqual(items[0], [1010, payload, 500])
        self.assertEqual(items[1], [1030, b"1", 510])
        with self.assertRaisesRegex(StopIteration, "fake queue"):
            namespace["do_tflite"](queue)
        self.assertEqual(sum("Queue wait (ns): 50" in line for line in output), 1)
        self.assertEqual(sum("Queue wait" in line for line in output), 1)
        self.assertTrue(any("Processing (ns): 500" in line for line in output))
        sample_index = next(i for i, event in enumerate(events) if "Queue wait" in event)
        processing_index = next(i for i, event in enumerate(events) if "Processing (ns)" in event)
        self.assertLess(processing_index, sample_index)
        self.assertEqual(events[processing_index - 1], "wall")
        for index, event in enumerate(events):
            if event == "get":
                self.assertEqual(events[index + 1:index + 3], ["wall", "monotonic"])
        client.publish.assert_called_once_with("image-classification-pub", stamp, qos=0)
        client.connect.assert_called_once_with("192.0.2.3", port=1883, keepalive=120)
        self.assertEqual(image_open.call_args.args[0].getvalue(), b"\xffjpeg")
        self.assertEqual(namespace["images_processed"].value, 1)
        self.assertEqual(namespace["endpoints_connected"].value, 0)
