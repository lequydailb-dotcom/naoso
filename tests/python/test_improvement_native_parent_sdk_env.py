"""The real SDK builder and owned transport produce the parent's query environment.

Capture and IO are faked; no native child process starts.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import os
import sys
import unittest

import test_improvement_native_sdk as sdk_fixture

_RUNS_HERE = os.name == 'nt' and sys.flags.isolated


async def _ignore_user_write(*_args, **_kwargs):
    pass


@unittest.skipUnless(_RUNS_HERE, 'actual owned SDK builder requires isolated Windows driver')
class ParentSDKEnvironmentTests(unittest.IsolatedAsyncioTestCase):
    # Borrow the SDK fixture piece by piece so its own tests are not collected here.
    _sdk_tests = sdk_fixture.NativeSDKTests
    asyncSetUp = _sdk_tests.asyncSetUp
    asyncTearDown = _sdk_tests.asyncTearDown
    preflight = _sdk_tests.preflight
    options = _sdk_tests.options
    policy = _sdk_tests.policy
    connect = _sdk_tests.connect

    def query_entry(self):
        return next(entry for entry in self.owner._entries if entry['purpose'] == 'query')

    async def test_actual_owned_sdk_query_dispatch_matches_purpose_specific_parent_environment(
        self,
    ):
        from improvement_native_parent import _dispatch

        await self.preflight()
        transport = self.owner.transport(
            self.options(), query_policy=self.policy(), on_user_write=_ignore_user_write
        )
        await self.connect(transport)
        query = self.query_entry()

        # The borrowed fixture pins its source policy separately from its runtime pin,
        # so only that one parent input is aligned here. The argv, environment and
        # captured dispatch the SDK produced are passed through untouched.
        pin = {**self.owner._pin, 'profile_hash': self.owner._source_hash}
        observed = {
            'purpose': 'query',
            'dispatch': copy.deepcopy(query['dispatch']),
            'image': {'comparison': {'selected': {'sha256': pin['cli_hash']}}},
        }

        child_environment = query['environment']
        self.assertNotEqual(query['dispatch']['environment_hash'], self.m._hash(self.env))
        self.assertEqual(child_environment['CLAUDE_CODE_ENTRYPOINT'], 'sdk-py')
        self.assertEqual(child_environment['PWD'], self.cwd)
        self.assertIsNone(_dispatch(observed, pin, self.env, self.cwd, self.policy()))


if __name__ == '__main__':
    unittest.main()
