"""The real engine query builds its client through the profile's trusted factory.

A scripted client stands in for the SDK, so no native process or network request runs.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import test_improvement_claude as claude_fixture

PINNED_INPUT = 'Pinned input'
FINAL_TEXT = 'Exact final\r\n'


class _FactoryFailure(Exception):
    pass


class _ScriptedClient:
    """Records each lifecycle step in a shared list and answers with one result."""

    def __init__(self, steps):
        self.steps = steps

    async def connect(self):
        self.steps.append('connect')

    async def query(self, prompt):
        self.steps.append(('query', prompt))

    async def receive_response(self):
        from claude_agent_sdk import ResultMessage

        yield ResultMessage('success', 0, 0, False, 1, 'session', result=FINAL_TEXT)

    async def disconnect(self):
        self.steps.append('disconnect')


class NativeClientFactoryTests(unittest.TestCase):
    # Borrowed from ProfileTests one by one so its own tests are not collected again.
    _profile_tests = claude_fixture.ProfileTests
    setUp = _profile_tests.setUp
    profile = _profile_tests.profile
    engine = _profile_tests.engine

    def run_query(self, profile):
        async def collect_signals():
            engine = self.engine(profile)
            default_client_used = AssertionError('default client bypassed native factory')
            with (
                patch.object(engine, 'is_available', return_value=True),
                patch('claude_agent_sdk.ClaudeSDKClient', side_effect=default_client_used),
                patch('claude_token_gate.xep_hang', new=AsyncMock(return_value='')),
            ):
                return [signal async for signal in engine.query(PINNED_INPUT)]

        return asyncio.run(collect_signals())

    def profile_recording_to(self, steps, factory):
        async def acknowledge_accounting():
            steps.append('accounting_ack')

        profile = self.profile(acknowledge_accounting)
        profile.create_client = factory
        return profile

    def test_actual_query_uses_profile_factory_before_connect_and_accounting_receipt(self):
        steps = []
        options_given = []

        def build_client(options):
            steps.append('factory')
            options_given.append(options)
            return _ScriptedClient(steps)

        profile = self.profile_recording_to(steps, build_client)
        signals = self.run_query(profile)

        # Factory first; the accounting receipt lands after connect and before the query.
        self.assertEqual(
            steps, ['factory', 'connect', 'accounting_ack', ('query', 'Pinned input'), 'disconnect']
        )
        self.assertEqual(len(options_given), 1)
        options = options_given[0]
        self.assertEqual(
            (options.model, options.effort, options.system_prompt),
            (profile.pin['model'], profile.pin['reasoning'], profile.system_prompt),
        )
        artifacts = [signal['content'] for signal in signals if signal['type'] == 'artifact']
        self.assertEqual(artifacts, ['Exact final\r\n'])
        usage_signal = next(signal for signal in signals if signal['type'] == 'usage')
        self.assertIsNone(usage_signal['usage'])

    def test_factory_failure_never_falls_back_or_starts_accounted_query(self):
        steps = []

        def failing_factory(options):
            steps.append('factory')
            raise _FactoryFailure('owned native transport unavailable')

        profile = self.profile_recording_to(steps, failing_factory)
        with self.assertRaises(_FactoryFailure):
            self.run_query(profile)
        self.assertEqual(steps, ['factory'])


if __name__ == '__main__':
    unittest.main()
