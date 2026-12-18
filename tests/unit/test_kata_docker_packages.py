"""Verify the installed Docker packages on a synthetic Kata worker."""

import hashlib
from pathlib import Path
import unittest
from unittest import mock

from modules.software.kubecontrol.node_artifact import NodeArtifact
from tests.unit.kata_fixtures import PACKAGES, kata_context, kata_query


class KataDockerPackageTests(unittest.TestCase):
    """Reject version drift before proceeding to configuration checks."""

    def test_worker_package_readback_precedes_delegated_config_check_and_rejects_drift(self):
        """The existing capture boundary sees actual versions even when config validation fails."""
        fixture, runtime, context = kata_context(self)
        node = NodeArtifact(
            Path('/private/node'), 'a' * 64, {'version': 'v1.27.0'}, {}, {})
        calls, drift = [], [False]
        expected = PACKAGES
        arguments = ['/usr/bin/dpkg-query', '--show', '--showformat=${Package}=${Version}\\n',
                     'containerd.io', 'docker-ce', 'docker-ce-cli']

        def query(_context, guest, args, **kwargs):
            calls.append((guest.vm_id, args))
            if args[0] == '/usr/bin/dpkg-query':
                return ['containerd.io=2.3.0', *expected[:-1]] if drift[0] else sorted(expected)
            return kata_query(fixture, context, _context, guest, args, **kwargs)

        with mock.patch.object(runtime.artifact, 'verify_archive', return_value=Path('/kata')), \
                mock.patch.object(runtime.kubecontrol, 'verify_node_artifact', return_value=node), \
                mock.patch.object(runtime, 'retained_query', side_effect=query), \
                mock.patch.object(runtime.kubecontrol.kubernetes, 'retained_query',
                                  side_effect=query), \
                mock.patch.object(runtime.kubecontrol.kubernetes, '_check_guest_images',
                                  side_effect=ValueError('effective config failed')) as check, \
                mock.patch('modules.software.kubernetes.runtime_assets.FLANNEL_MANIFEST_SHA256',
                           hashlib.sha256(fixture.flannel_source).hexdigest()):
            prepared = runtime.prepare(context)
            with self.assertRaisesRegex(ValueError, 'effective config failed'):
                prepared.after_action(2)
            self.assertEqual(calls[0], (2, arguments))
            check.assert_called_once()
            check.reset_mock()
            drift[0] = True
            with self.assertRaisesRegex(ValueError, 'package versions'):
                prepared.after_action(2)
            check.assert_not_called()


if __name__ == '__main__':
    unittest.main()
