"""Finite local workload lifecycle with lightweight process and inference fixtures."""

from contextlib import redirect_stdout
import importlib.util
import io
import itertools
import json
import multiprocessing
import os
from pathlib import Path
import queue
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, mock_open, patch


SOURCE = Path(__file__).resolve().parents[2] / (
    'application/image_classification/src/combined/src/combined.py')


def component():
    spec = importlib.util.spec_from_file_location('combined_classification_fixture', SOURCE)
    module = importlib.util.module_from_spec(spec)
    modules = {'numpy': SimpleNamespace(), 'PIL': SimpleNamespace(Image=Mock()),
               'tflite_runtime': SimpleNamespace(interpreter=Mock()),
               'tflite_runtime.interpreter': Mock()}
    with patch.dict('sys.modules', modules), patch.dict(os.environ, {
            'CPU_THREADS': '1', 'FREQUENCY': '1', 'DURATION': '1'}):
        spec.loader.exec_module(module)
    return module


def finite_producer(work, frequency, duration):
    for index in range(frequency * duration):
        work.put(index)
    work.put(None)


def finite_consumer(work, _threads, processed):
    while (item := work.get()) is not None:
        time.sleep(0.01)
        processed.value += 1


def failed_producer(_work, _frequency, _duration):
    os._exit(9)


def failed_consumer(_work, _threads, _processed):
    os._exit(7)


def incomplete_consumer(work, _threads, processed):
    while work.get() is not None:
        pass
    processed.value = 1


def blocked_consumer(_work, _threads, _processed):
    time.sleep(30)


class CombinedClassificationTests(unittest.TestCase):
    def test_invalid_inputs_fail_before_child_or_queue_creation(self):
        module = component()
        with patch.object(module.multiprocessing, 'Queue') as create:
            for args, options in (((0, 1, 1), {}), ((True, 1, 1), {}),
                                  ((1, 1.5, 1), {}), ((1, 1, 1), {'timeout': float('nan')}),
                                  ((1, 1, 1), {'start_delay': float('inf')})):
                with self.subTest(args=args, options=options), self.assertRaises(ValueError):
                    module.run_pipeline(*args, **options)
        create.assert_not_called()

    def test_failed_processing_child_cannot_report_configured_count_as_success(self):
        module = component()
        failed = Mock(pid=123, exitcode=7)
        failed.is_alive.return_value = False
        generated = Mock(pid=124, exitcode=0)
        generated.is_alive.return_value = False
        output = io.StringIO()
        with patch.object(module.multiprocessing, 'Process', side_effect=[failed, generated]), \
             patch.object(module.multiprocessing, 'Queue'), \
             patch.object(module.multiprocessing, 'Value', return_value=SimpleNamespace(value=0)), \
             patch.object(module.time, 'sleep'), patch.dict(os.environ, {
                 'CPU_THREADS': '1', 'FREQUENCY': '1', 'DURATION': '1'}), \
             redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, 'child.*7'):
                module.main()
        self.assertNotIn('Finished, processed', output.getvalue())

    def test_finite_pipeline_drains_all_items_and_reaps_both_real_children(self):
        module = component()
        before = {child.pid for child in multiprocessing.active_children()}
        self.assertEqual(module.run_pipeline(4, 1, 1, producer=finite_producer,
            consumer=finite_consumer, start_delay=0, timeout=5), 4)
        self.assertEqual({child.pid for child in multiprocessing.active_children()}, before)

    def test_either_child_failure_or_missing_completion_count_fails_and_reaps(self):
        module = component()
        for producer, consumer, message in (
                (failed_producer, finite_consumer, 'child.*9'),
                (finite_producer, failed_consumer, 'child.*7'),
                (finite_producer, incomplete_consumer, 'processed count')):
            with self.subTest(message=message):
                before = {child.pid for child in multiprocessing.active_children()}
                with self.assertRaisesRegex(RuntimeError, message):
                    module.run_pipeline(4, 1, 1, producer=producer, consumer=consumer,
                                        start_delay=0, timeout=5)
                self.assertEqual({child.pid for child in multiprocessing.active_children()}, before)

    def test_timeout_stops_an_owned_blocked_child(self):
        module = component()
        before = {child.pid for child in multiprocessing.active_children()}
        with self.assertRaisesRegex(TimeoutError, 'completion timed out'):
            module.run_pipeline(4, 1, 1, producer=finite_producer, consumer=blocked_consumer,
                                start_delay=0, timeout=0.2)
        self.assertEqual({child.pid for child in multiprocessing.active_children()}, before)

    def test_generator_keeps_unsorted_selected_jpeg_order_and_sends_one_final_sentinel(self):
        module = component()
        work = queue.Queue()
        image = Mock()
        with patch.dict('sys.modules', {'PIL': SimpleNamespace(Image=image)}), \
             patch.object(module.os, 'listdir', return_value=['b.JPEG', 'a.JPEG', 'notice.txt']), \
             patch.object(module.time, 'time_ns', side_effect=itertools.count(step=10**9)), \
             patch.object(module, '_line'):
            module.generate(work, 3, 1)
        items = [work.get_nowait() for _ in range(4)]
        self.assertIsNone(items[-1])
        self.assertTrue(work.empty())
        self.assertEqual([(item[2], item[3]) for item in items[:-1]],
                         [(0, 'b.JPEG'), (1, 'a.JPEG'), (2, 'b.JPEG')])

    def test_processing_reuses_one_interpreter_and_counts_completed_inference_records(self):
        module = component()
        class Scores:
            def argsort(self):
                return [0, 1, 2]
            def __getitem__(self, index):
                return [1, 20, 200][index]
        interpreter = Mock()
        interpreter.get_input_details.return_value = [
            {'dtype': 'uint8', 'shape': [1, 2, 2, 3], 'index': 0}]
        interpreter.get_output_details.return_value = [{'index': 0}]
        factory = Mock(return_value=interpreter)
        numpy = SimpleNamespace(float32=object(), expand_dims=Mock(return_value='tensor'),
                                squeeze=Mock(return_value=Scores()))
        work = queue.Queue()
        for index in range(2):
            work.put([time.time_ns() - 10**6, Mock(), index, f'fixture-{index}.JPEG'])
        work.put(None)
        counter = SimpleNamespace(value=0)
        with patch.dict('sys.modules', {'numpy': numpy,
                'ai_edge_litert': SimpleNamespace(interpreter=SimpleNamespace(Interpreter=factory))}), \
             patch('builtins.open', mock_open(read_data='low\nmid\nhigh\n')), \
             patch.object(module, '_line') as output:
            module.process(work, 1, counter)
        self.assertEqual(counter.value, 2)
        factory.assert_called_once_with(model_path='model.tflite', num_threads=1)
        interpreter.allocate_tensors.assert_called_once()
        self.assertEqual(interpreter.invoke.call_count, 2)
        rows = [json.loads(call.args[0].removeprefix('LOCAL_RESULT '))
                for call in output.call_args_list if call.args[0].startswith('LOCAL_RESULT ')]
        self.assertEqual([row['sequence'] for row in rows], [0, 1])
        self.assertEqual([row['sample'] for row in rows], ['fixture-0.JPEG', 'fixture-1.JPEG'])
        self.assertTrue(all([p['index'] for p in row['predictions']] == [2, 1, 0] for row in rows))
        self.assertTrue(all(row['completed_ns'] >= row['processing_started_ns'] >=
                            row['generated_ns'] for row in rows))
