"""Regression cases for the bounds of the private hundred-Pod producer replay."""

# pylint: disable=protected-access
import base64
import gzip
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from input.configuration.runtime_receipt import canonical_json
from modules.benchmarks.wasm_memory import dense_producer_replay as replay
from modules.benchmarks.analysis import sha

_IDENTITY = {'node': 'worker', 'node_uid': 'bound-node'}
_ENDPOINT = 'https://192.0.2.3:10250/metrics/resource'
_BODY = b'node_cpu_usage_seconds_total 1 2\nnode_memory_working_set_bytes 1024 2\n'
_REF = {'ordinal': 1, 'node_uid': 'bound-node', 'sha256': sha(_BODY)}


def _source(ordinal, status='decoder_input'):
    row = {**_IDENTITY, 'ordinal': ordinal, 'request_time_ns': 1, 'observed_time_ns': 2,
           'status': status, 'decoder_input_bytes': 0}
    if status == 'decoder_input':
        row.update(endpoint=_ENDPOINT, http_status=200,
                   decoder_input_bytes=len(_BODY), decoder_input_sha256=sha(_BODY),
                   decoder_input_gzip=base64.b64encode(gzip.compress(_BODY)).decode('ascii'))
    return row


def _selection(ref):
    point = {'decoder_input': ref}
    return {'kind': 'metrics_selection', 'selection_ordinal': 1,
            'selection': {'kind': 'NodeMetrics', 'name': 'worker', 'query_uid': 'bound-node',
                          'status': 'recorded_pair', 'latest': point, 'previous': point,
                          'storage_timestamp_ns': 2, 'storage_created_ns': 2,
                          'output_window_ns': 1, 'cpu': '0', 'memory': '1Ki'}}


class DenseProducerLedgerTests(unittest.TestCase):
    """Check the native interleaving and source references of bounded capture."""

    def decode(self, *records):
        """Feed a complete original JSON Lines prefix into the bounded decoder."""
        snapshot = SimpleNamespace(identity=_IDENTITY,
            body=b''.join(canonical_json(row)+b'\n' for row in records))
        return replay._decode_ledger(snapshot, _ENDPOINT)

    def test_independent_quota_markers_keep_the_other_stream(self):
        """A quota ends its own stream and leaves the other stream available."""
        marker = {'kind': 'metrics_selection_limit'}
        record_limit = _source(3, 'record_limit')
        selection = _selection(_REF)
        with patch.object(replay, '_MAX_SELECTIONS', 1), patch.object(replay, '_MAX_SCRAPES', 2):
            for order in ((selection, marker, _source(2), record_limit),
                          (_source(2), record_limit, selection, marker)):
                inputs, _values, receipt = self.decode(_source(1), *order)
                self.assertEqual(set(inputs), {1, 2})
                self.assertEqual(receipt, {'decoder_inputs': 2, 'selections': 1,
                    'selection_limit': True, 'scrape_gaps': [record_limit]})

    def test_early_selection_limit_is_held(self):
        """A marker cannot announce the limit before all permitted selections."""
        with self.assertRaisesRegex(ValueError, 'selection limit misplaced'):
            self.decode(_source(1), {'kind': 'metrics_selection_limit'})

    def test_forward_or_foreign_storage_operands_are_held(self):
        """The storage reference must identify an earlier row from the bound worker."""
        with self.assertRaisesRegex(ValueError, 'missing, changed or forward'):
            self.decode(_selection(_REF), _source(1))
        with self.assertRaisesRegex(ValueError, 'missing, changed or forward'):
            self.decode(_source(1), _selection({**_REF, 'node_uid': 'foreign'}))

    def test_scrape_limit_uses_exact_next_scrape_ordinal(self):
        """The record-limit marker belongs at the first excluded scrape ordinal."""
        with self.assertRaisesRegex(ValueError, 'scrape ledger identity, limit or order'):
            self.decode(_source(1), _source(2, 'record_limit'))

    def test_empty_uid_unbound_capture_preserves_other_input(self):
        """The pinned scraper can record an unbound target without decoder bytes."""
        unbound = {**_source(2, 'unbound_target'), 'node_uid': ''}
        inputs, _values, receipt = self.decode(_source(1), unbound)
        self.assertEqual(set(inputs), {1})
        self.assertEqual(receipt['scrape_gaps'], [unbound])
