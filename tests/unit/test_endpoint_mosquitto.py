"""Check release-specific endpoint package pins against retained guest state."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from modules.software.endpoint_runtime import runtime


class EndpointMosquittoTests(unittest.TestCase):
    """Pin the guest release, independently of the physical host distribution."""

    def test_retained_pin_comes_from_authenticated_prior_guest_release(self):
        """A Jammy guest never passes by presenting the otherwise valid Focal broker pin."""
        guest = SimpleNamespace(vm_id=1, name="endpoint1_matthijs")
        context = SimpleNamespace(targets=((SimpleNamespace(tier="endpoint"), guest),))
        for release, observed, accepted in (("20.04", "1.6.9-1", True),
            ("22.04", "2.0.11-1ubuntu1.2", True), ("22.04", "1.6.9-1", False)):
            prior = SimpleNamespace(prior=SimpleNamespace(experiment=SimpleNamespace(
                provider=SimpleNamespace(config={"guest_release": release}))))

            def query(_context, _guest, arguments, version=observed, **_kwargs):
                if arguments[0] == "systemctl":
                    return ["active" if arguments[1] == "is-active" else "enabled"]
                if arguments[0] == "dpkg-query":
                    return [version]
                return [json.dumps({"ID": "owned-daemon", "OSType": "linux",
                    "Architecture": "amd64", "Name": guest.name.replace("_", "")})]

            with self.subTest(release=release, observed=observed), \
                 patch.object(runtime, "retained_query", side_effect=query):
                if accepted:
                    runtime.verify_retained(context, prior)
                else:
                    with self.assertRaisesRegex(ValueError, "Mosquitto package differs"):
                        runtime.verify_retained(context, prior)
