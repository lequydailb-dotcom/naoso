"""The dummy qualification environment helper, checked purely in memory.

Nothing here does I/O, starts a runtime, reads an account or launches anything.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib
import importlib.util
import unittest
from unittest.mock import patch

from improvement_native_protocol import _ENV_FIXED, _ENV_PATHS

MODULE = 'improvement_qualification_environment'
ENDPOINT = 'http://127.0.0.1:15432'
DUMMY_KEY = 'naota-native-qualification-dummy'

# Anything other than plain http on 127.0.0.1 with a canonical port and nothing after it.
REJECTED_ENDPOINTS = (
    'https://127.0.0.1:15432',
    'http://localhost:15432',
    'http://127.1:15432',
    'http://2130706433:15432',
    'http://127.0.0.2:15432',
    'http://[::1]:15432',
    'http://0.0.0.0:15432',
    'http://example.com:15432',
    'http://127.0.0.1',
    'http://127.0.0.1:0',
    'http://127.0.0.1:65536',
    'http://127.0.0.1:015432',
    'http://127.0.0.1:+15432',
    'http://127.0.0.1:15432/',
    'http://127.0.0.1:15432/v1',
    'http://127.0.0.1:15432?query',
    'http://127.0.0.1:15432#fragment',
    'http://user@127.0.0.1:15432',
    'http://user:password@127.0.0.1:15432',
    'HTTP://127.0.0.1:15432',
    'http://127.0.0.1:15432\n',
    'http://127.0.0.1:15432\x00',
    None,
    True,
    15432,
)
# Names the caller's base environment may never carry in.
FORBIDDEN_BASE_NAMES = (
    'ANTHROPIC_API_KEY',
    'ANTHROPIC_BASE_URL',
    'CLAUDE_CONFIG_DIR',
    'HTTP_PROXY',
    'HTTPS_PROXY',
    'ALL_PROXY',
    'NO_PROXY',
    'NAOTA_NATIVE_QUALIFICATION',
    'PYTHONPATH',
)
BROKEN_FIXED_VALUES = (
    {'ENABLE_TOOL_SEARCH': 'true'},
    {'DISABLE_TELEMETRY': True},
    {'HOME': ''},
    {'TMP': 'bad\x00path'},
)
FINAL_SUBSTITUTIONS = (
    {'ANTHROPIC_API_KEY': 'real-key'},
    {'ANTHROPIC_BASE_URL': 'http://external.example:15432'},
    {'CLAUDE_CONFIG_DIR': 'foreign'},
    {'HTTPS_PROXY': 'foreign'},
)


def _without(mapping, name):
    trimmed = dict(mapping)
    trimmed.pop(name)
    return trimmed


class QualificationEnvironmentTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.find_spec(MODULE)
        self.assertIsNotNone(spec, 'canonical dummy-only environment helper missing')
        self.m = importlib.import_module(MODULE)
        base = dict.fromkeys(_ENV_PATHS, 'C:\\isolated\\qualification')
        base.update(_ENV_FIXED)
        self.base = base
        self.endpoint = ENDPOINT

    def build(self, base=None, endpoint=ENDPOINT):
        return self.m.dummy_environment(self.base if base is None else base, endpoint=endpoint)

    def assert_build_refused(self, base=None, endpoint=ENDPOINT):
        with self.assertRaises(ValueError):
            self.build(base, endpoint)

    def test_exact_literal_dummy_augmentation_and_defensive_validation_without_ambient_environment(
        self,
    ):
        untouched = copy.deepcopy(self.base)
        ambient = {'ANTHROPIC_API_KEY': 'ambient-must-never-read', 'HTTPS_PROXY': 'ambient-proxy'}
        with patch.dict('os.environ', ambient, clear=True):
            built = self.build()
            validated = self.m.validate_dummy_environment(built)
        self.assertEqual(self.base, untouched)
        expected = dict(untouched, ANTHROPIC_API_KEY=DUMMY_KEY, ANTHROPIC_BASE_URL=ENDPOINT)
        self.assertEqual(built, expected)
        # Validation hands back an equal but separate dict.
        self.assertEqual(validated, built)
        self.assertIsNot(validated, built)
        validated['HOME'] = 'caller-mutation'
        self.assertNotEqual(built['HOME'], validated['HOME'])

    def test_only_canonical_numeric_ipv4_loopback_http_endpoint_and_port_are_allowed(self):
        for endpoint in REJECTED_ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                self.assert_build_refused(endpoint=endpoint)
        for port in (1, 80, 65535):
            url = 'http://127.0.0.1:%d' % port
            self.assertEqual(self.build(endpoint=url)['ANTHROPIC_BASE_URL'], url)

    def test_base_rejects_secrets_auth_proxy_mode_knobs_and_malformed_fixed_values(self):
        for name in FORBIDDEN_BASE_NAMES:
            with self.subTest(name=name):
                self.assert_build_refused({**self.base, name: 'foreign'})
        for changes in BROKEN_FIXED_VALUES:
            with self.subTest(changes=changes):
                self.assert_build_refused({**self.base, **changes})
        for name in self.base:
            with self.subTest(missing=name):
                self.assert_build_refused(_without(self.base, name))

    def test_final_environment_cannot_substitute_key_endpoint_or_add_auth_authority(self):
        built = self.build()
        validate = self.m.validate_dummy_environment
        for changes in FINAL_SUBSTITUTIONS:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate({**built, **changes})
        for name in ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL'):
            with self.subTest(missing=name), self.assertRaises(ValueError):
                validate(_without(built, name))

    def test_production_startup2_still_refuses_dummy_environment_without_an_explicit_new_protocol(
        self,
    ):
        from improvement_native_protocol import validate_startup2
        import test_improvement_native_protocol as wire

        startup = wire.startup('trial')
        startup['environment'] = self.build()
        with self.assertRaises(ValueError):
            validate_startup2(startup)


if __name__ == '__main__':
    unittest.main()
