"""Engine setup must leave the process environment alone when the client is owned.

The owned transport seals its own environment, so the engine may not set timeouts in
os.environ first. The legacy default client still gets its startup timeout.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import os
import unittest
from unittest.mock import patch

import test_improvement_claude as claude_fixture

TIMEOUT_VARIABLES = ('CLAUDE_CODE_STREAM_CLOSE_TIMEOUT', 'NAOTA_CLAUDE_INIT_TIMEOUT')


class _ClientConstructionReached(Exception):
    """Stops the query as soon as a client would be built."""


def _clear_timeouts():
    for variable in TIMEOUT_VARIABLES:
        os.environ.pop(variable, None)


def _changed_keys(before, after):
    return sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))


class EngineEnvironmentTests(unittest.TestCase):
    _profile_tests = claude_fixture.ProfileTests
    setUp = _profile_tests.setUp
    profile = _profile_tests.profile
    engine = _profile_tests.engine

    def run_until_client(self, engine, default_client):
        async def drive():
            with (
                patch.object(engine, 'is_available', return_value=True),
                patch('claude_agent_sdk.ClaudeSDKClient', side_effect=default_client),
            ):
                return [signal async for signal in engine.query('Pinned input')]

        with self.assertRaises(_ClientConstructionReached):
            asyncio.run(drive())

    def test_owned_factory_observes_exact_environment_before_any_db_conn(self):
        for configured in (None, '900'):
            with self.subTest(configured=configured), patch.dict(os.environ):
                _clear_timeouts()
                if configured is not None:
                    os.environ['NAOTA_CLAUDE_INIT_TIMEOUT'] = configured
                expected = dict(os.environ)
                seen_by_factory = []

                def owned_factory(options):
                    seen_by_factory.append(dict(os.environ))
                    raise _ClientConstructionReached()

                profile = self.profile()
                profile.create_client = owned_factory
                self.run_until_client(self.engine(profile), AssertionError('factory bypass'))

                self.assertEqual(len(seen_by_factory), 1)
                # Neither what the factory saw nor what is left afterwards may differ.
                for environment in (seen_by_factory[0], dict(os.environ)):
                    self.assertEqual(
                        _changed_keys(expected, environment),
                        [],
                        'engine altered environment before owned transport construction',
                    )

    def test_legacy_profile_retains_startup_timeout_before_default_constructor(self):
        with patch.dict(os.environ):
            _clear_timeouts()
            timeout_seen = []

            def default_client(*, options):
                timeout_seen.append(os.environ.get('CLAUDE_CODE_STREAM_CLOSE_TIMEOUT'))
                raise _ClientConstructionReached()

            self.run_until_client(self.engine(self.profile()), default_client)
            self.assertEqual(timeout_seen, ['300000'])


if __name__ == '__main__':
    unittest.main()
