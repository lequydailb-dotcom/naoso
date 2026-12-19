"""A role's encrypted result is published only through a compare-and-set finish.

The SDK messages used here are made up for the test. They drive the checks; they do not
describe any real model run.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
from contextlib import closing
import copy
import importlib.util
from types import SimpleNamespace
import unittest

import improvement_operation_evidence
import improvement_operation_profile
import improvement_store
import test_improvement_operation_execution as execution_tests

Conflict = improvement_store.ConflictError
CAPABILITY = 'c' * 64
SESSION_ID = 'synthetic-native-session'
RECEIPT_FIELDS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
DEFAULT_ARTIFACT = '{"note":"NAOTA_LESSON: never dispatch production jobs"}'
RESULT_COUNT_SQL = 'SELECT count(*) FROM improvement_operation_results'
FRAME_COUNT_SQL = 'SELECT count(*) FROM improvement_operation_observations WHERE operation_id=?'
RENAME_CALL_MODEL_SQL = "UPDATE agent_calls SET model='foreign-model' WHERE id=?"


def fake_sdk_run(model, artifact_text):
    """An init message, one assistant turn and a success result, sharing one session id."""
    import claude_agent_sdk as sdk

    tools = {'tools': ['mcp__fixture__fixture_read'], 'session_id': SESSION_ID}
    final_usage = {'input_tokens': 7, 'output_tokens': 3}
    return [
        sdk.SystemMessage('init', tools),
        sdk.AssistantMessage([], model, session_id=SESSION_ID, usage={'input_tokens': 7}),
        # Positional fields: subtype, duration, api duration, is_error, turns, session.
        sdk.ResultMessage(
            'success', 1, 1, False, 1, SESSION_ID, result=artifact_text, usage=final_usage
        ),
    ]


def engine_events(frames):
    return [frame['event'] for frame in frames if frame['type'] == 'engine_event']


def claim_foreign_terminal_model(frames):
    for event in engine_events(frames):
        if event['type'] == 'terminal':
            event['actual_models'] = ['foreign-model']


def claim_integer_session(frames):
    # Every session id becomes the integer 123 and the installation receipt is hashed again,
    # so the receipt agrees with itself while no longer naming a real native session.
    for event in engine_events(frames):
        kind = event['type']
        if 'session_id' in event:
            event['session_id'] = 123
        if kind == 'native_system':
            event['data']['session_id'] = 123
        if kind == 'operation_installation_receipt':
            event['receipt']['session_id'] = 123
            event['hash'] = improvement_store._hash(event['receipt'])


def verdicts(checks):
    return {check['id']: check.get('verdict') for check in checks}


class OperationResultTests(unittest.TestCase):
    """Also used by the retry tests, which call products(), trace() and finish() directly."""

    def setUp(self):
        base = execution_tests.OperationExecutionTests()
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base = base
        self.owner = base.owner
        self.execution = base.execution()
        self.row, self.token, self.receipt = base.prepared(self.execution)
        self.evidence = improvement_operation_evidence.OperationEvidence(self.execution)

    @property
    def operation_id(self):
        return self.row['operation_id']

    def lease(self):
        return {'expected_generation': self.row['generation'], 'lease_token': self.token}

    def products(self):
        spec = importlib.util.find_spec('improvement_operation_results')
        self.assertIsNotNone(spec, 'Actual role result publication is absent')
        import improvement_operation_results as operation_results

        return operation_results.OperationResults(self.execution)

    def engine_config(self):
        guarded = self.execution.guard(self.owner, self.operation_id)
        return guarded[1]['engine_config']

    def trace(self, *, missing_receipt=False, content=DEFAULT_ARTIFACT):
        """Store a complete worker trail for this attempt; returns the artifact it reports."""
        config = self.engine_config()
        stamp = {name: self.receipt[name] for name in RECEIPT_FIELDS}
        sequences = iter(range(1, 1000))

        def store(packet_type, **payload):
            packet = dict(version=1, sequence=next(sequences), type=packet_type)
            packet.update(stamp)
            packet.update(payload)
            self.evidence.append(self.owner, self.operation_id, packet, **self.lease())

        async def mark_engine_started():
            self.row = self.execution.start_engine(self.owner, self.operation_id, **self.lease())

        profile = improvement_operation_profile.OperationProfile(
            config,
            self.execution.workspace,
            self.receipt,
            CAPABILITY,
            before_query=mark_engine_started,
        )
        sdk_options = SimpleNamespace(
            cwd=self.receipt['path'], session_id=None, _on_stderr=lambda line: None
        )
        profile.options(sdk_options)

        store('worker_ready', capability_hash=CAPABILITY)
        asyncio.run(profile.before_query())
        store('engine_start_requested')
        for message in fake_sdk_run(config['model'], content):
            for event in profile.observe(message):
                dropped = missing_receipt and event['type'] == 'operation_installation_receipt'
                if not dropped:
                    store('engine_event', event=event)
        store('worker_complete', tool_denials=[])
        return content

    def finish(self, publisher):
        return publisher.finish(
            self.owner, self.operation_id, capability_hash=CAPABILITY, **self.lease()
        )

    def published_count(self):
        with closing(self.base.store._conn()) as conn:
            return conn.execute(RESULT_COUNT_SQL).fetchone()[0]

    def read_all_frames(self):
        with closing(self.base.store._conn()) as conn:
            total = conn.execute(FRAME_COUNT_SQL, (self.operation_id,)).fetchone()[0]
        frames = []
        for sequence in range(1, total + 1):
            frames.append(self.evidence.read(self.owner, self.operation_id, 1, sequence))
        return frames

    def test_genuine_run_publishes_encrypted_products_with_reasoning_unknown(self):
        publisher = self.products()
        artifact = self.trace()
        done = self.finish(publisher)
        result = done['result']
        self.assertEqual(done['status'], 'completed')
        # The install is provable; whether the model reasoned well is not.
        self.assertEqual(result['verdict'], 'unknown')
        by_check = verdicts(result['checks'])
        self.assertEqual(by_check['actual_reasoning'], 'unknown')
        self.assertEqual(by_check['installation'], 'pass')
        final_call = self.execution.ledger.get(done['attempts'][-1]['call_id'])
        self.assertEqual(final_call['status'], 'ok')
        workspace = self.execution.workspace
        self.assertTrue(workspace.cleanup_proven(self.operation_id, 1, self.receipt))
        self.assertEqual(publisher.artifact(self.owner, self.operation_id, 1), artifact.encode())
        self.assertEqual(publisher.read(self.owner, self.operation_id, 1), result)

    def test_trail_without_installation_receipt_never_passes(self):
        publisher = self.products()
        self.trace(missing_receipt=True)
        result = self.finish(publisher)['result']
        self.assertEqual(result['verdict'], 'unknown')
        self.assertEqual(verdicts(result['checks'])['installation'], 'unknown')
        self.assertIsNone(result['installation'])

    def test_policy_off_then_late_result_neither_publishes_nor_reopens(self):
        publisher = self.products()
        self.trace()
        self.base.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-before-role-result'
        )
        with self.assertRaises(PermissionError):
            self.finish(publisher)
        aborted = self.execution.abort(
            self.owner, self.operation_id, reason='authority_changed', **self.lease()
        )
        # After the abort, a late finish must not publish and must not revive anything.
        with self.assertRaises((PermissionError, Conflict)):
            self.finish(publisher)
        self.assertEqual(self.published_count(), 0)
        status_now = self.execution.get(self.owner, self.operation_id)['status']
        self.assertEqual(status_now, aborted['status'])

    def test_self_consistent_receipt_cannot_vouch_for_wrong_model_or_integer_session(self):
        self.trace()
        from improvement_operation_checks import execution_checks

        original = self.read_all_frames()
        manifest = self.execution.workspace.validate(self.receipt)
        config = self.engine_config()

        def verdicts_after(tamper):
            frames = copy.deepcopy(original)
            tamper(frames)
            checks = execution_checks(config, manifest, self.receipt, frames, CAPABILITY)
            return verdicts(checks)

        self.assertEqual(verdicts_after(claim_foreign_terminal_model)['actual_model'], 'fail')
        integer_session = verdicts_after(claim_integer_session)
        self.assertEqual(integer_session['installation'], 'fail')
        self.assertNotEqual(integer_session['native_session'], 'pass')

    def test_call_row_naming_another_model_blocks_publication(self):
        publisher = self.products()
        self.trace()
        # Attempt and trail still agree; only the agent call row now names a foreign model.
        call_id = self.row['attempts'][-1]['call_id']
        with self.base.store._Tx(self.base.store) as conn:
            conn.execute(RENAME_CALL_MODEL_SQL, (call_id,))
        with self.assertRaisesRegex(Conflict, 'operation_call_state_stale'):
            self.finish(publisher)
        self.assertEqual(self.published_count(), 0)


if __name__ == '__main__':
    unittest.main()
