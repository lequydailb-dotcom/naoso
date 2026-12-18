"""Correlating native tool calls with broker observations to prove an immutable asset was read.

Every record is synthetic: there is no SDK and no model. A read only counts when the native call,
its result and the broker's own observation line up exactly, inside the one initialised session.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib.util
import unittest

from improvement_skill_asset_broker import SkillAssetBroker
from improvement_store import _hash, _json
import test_improvement_skill_asset_broker as fixtures

if importlib.util.find_spec('improvement_skill_asset_proof'):
    from improvement_skill_asset_proof import correlate_asset_reads
else:
    correlate_asset_reads = None

TOOL = 'mcp__skill__skill_asset_read'
OTHER_TOOL = 'mcp__fixture__fixture_read'
SESSION = 'session-a'
ZERO_HASH = '0' * 64
# Position of each record inside the triple returned by `_read_triple`.
CALL, RESULT, OBSERVATION = 0, 1, 2


def _result_text(triple):
    return triple[RESULT]['content'][0]['text']


def _set_result_text(triple, text):
    triple[RESULT]['content'][0]['text'] = text


def _rename_tool(triple):
    triple[CALL]['name'] = OTHER_TOOL


def _alter_arguments(triple):
    triple[CALL]['input']['view_hash'] = ZERO_HASH


def _append_to_result(triple):
    _set_result_text(triple, _result_text(triple) + ' extra text')


def _truncate_result(triple):
    _set_result_text(triple, _result_text(triple)[:-3])


def _forge_observation_id(triple):
    observation_id = triple[OBSERVATION]['observation']['observation_id']
    _set_result_text(triple, _result_text(triple).replace(observation_id, ZERO_HASH))


CALL_TAMPERING = {
    'name': _rename_tool,
    'input': _alter_arguments,
    'content': _append_to_result,
    'truncated': _truncate_result,
    'forged-id': _forge_observation_id,
}
FOREIGN_OBSERVATION_FIELDS = (
    ('trial_id', 'trial-b'),
    ('attempt', 3),
    ('input_hash', ZERO_HASH),
    ('asset_id', 'asset-b'),
    ('content_hash', ZERO_HASH),
)


def _corrupt_host_record(observation, field):
    if field == 'response_hash':
        observation[field] = ZERO_HASH
    elif field == 'response_text':
        observation[field] += '\n'
    else:
        observation[field]['asset_id'] = 'foreign'


class ResourceReadEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(correlate_asset_reads, 'Actual native-read correlation is missing')
        self.manifest = fixtures.manifest()
        self.workspace = {'trial_id': 'trial-a', 'attempt': 2, 'input_hash': _hash(self.manifest)}
        self.read_arguments = fixtures.request(self.manifest)
        self.broker = SkillAssetBroker(self.manifest, **self.workspace)

    def _read_triple(self, call_id='native-call-a', session=SESSION):
        """Perform one real broker read and describe it as call, result and observation events."""
        response = self.broker.read(self.read_arguments)
        call = {
            'type': 'tool_call',
            'id': call_id,
            'name': TOOL,
            'input': dict(self.read_arguments),
            'session_id': session,
        }
        result = {
            'type': 'tool_result',
            'id': call_id,
            'content': [{'type': 'text', 'text': _json(response)}],
            'is_error': False,
            'native_is_error': False,
            'session_id': session,
        }
        observation = {
            'type': 'skill_asset_broker_observation',
            'observation': self.broker.observations[-1],
            'session_id': session,
        }
        return [call, result, observation]

    def _stream(self, *groups):
        """Prefix the events with the single session init record the correlator expects."""
        init = {'type': 'native_system', 'subtype': 'init', 'data': {'session_id': SESSION}}
        return [init] + [event for group in groups for event in group]

    def _correlate(self, events):
        return correlate_asset_reads(self.manifest, self.workspace, events)

    def _verdict(self, events):
        return self._correlate(events)['verdict']

    def test_exact_native_call_result_and_broker_response_prove_only_a_read(self):
        report = self._correlate(self._stream(self._read_triple()))
        self.assertEqual(report['verdict'], 'pass')
        self.assertEqual(len(report['proofs']), 1)
        proof = report['proofs'][0]
        for field in ('trial_id', 'attempt', 'input_hash'):
            self.assertEqual(proof[field], self.workspace[field])
        self.assertEqual(proof['tool_use_id'], 'native-call-a')
        self.assertEqual(proof['session_id'], SESSION)
        self.assertEqual(proof['content_hash'], self.manifest['assets'][0]['hash'])
        # The proof is about reading, never about the model having understood the asset.
        self.assertNotIn('understood', proof)

    def test_parallel_equal_arguments_join_by_unique_response_not_recording_order(self):
        read_a, read_b = self._read_triple('call-a'), self._read_triple('call-b')
        # Swap the results and shuffle the order: matching must follow the response, not position.
        read_a[RESULT]['content'], read_b[RESULT]['content'] = (
            read_b[RESULT]['content'],
            read_a[RESULT]['content'],
        )
        interleaved = [
            read_a[CALL],
            read_b[CALL],
            read_a[RESULT],
            read_b[RESULT],
            read_b[OBSERVATION],
            read_a[OBSERVATION],
        ]
        report = self._correlate(self._stream(interleaved))
        self.assertEqual(report['verdict'], 'pass')
        self.assertEqual({p['tool_use_id'] for p in report['proofs']}, {'call-a', 'call-b'})
        self.assertEqual(len({p['observation_id'] for p in report['proofs']}), 2)

    def test_available_or_broker_success_alone_does_not_prove_native_read(self):
        triple = self._read_triple()
        partial_streams = (
            self._stream(),
            self._stream([triple[OBSERVATION]]),
            self._stream(triple[:OBSERVATION]),
        )
        for events in partial_streams:
            with self.subTest(events=events):
                self.assertNotEqual(self._verdict(events), 'pass')

    def test_duplicate_native_call_or_result_cannot_pass(self):
        triple = self._read_triple()
        for repeated in triple[:OBSERVATION]:
            with self.subTest(extra=repeated['type']):
                events = self._stream(triple + [copy.deepcopy(repeated)])
                self.assertEqual(self._verdict(events), 'fail')

    def test_duplicate_broker_observation_or_replayed_response_cannot_pass(self):
        read_a, read_b = self._read_triple('call-a'), self._read_triple('call-b')
        doubled_observation = self._stream(read_a + [copy.deepcopy(read_a[OBSERVATION])])
        self.assertEqual(self._verdict(doubled_observation), 'fail')
        read_b[RESULT]['content'] = copy.deepcopy(read_a[RESULT]['content'])
        self.assertNotEqual(self._verdict(self._stream(read_a, read_b)), 'pass')

    def test_result_without_call_and_call_without_result_do_not_pass(self):
        triple = self._read_triple()
        result_only = self._stream(triple[RESULT:])
        call_only = self._stream([triple[CALL], triple[OBSERVATION]])
        for events in (result_only, call_only):
            self.assertNotEqual(self._verdict(events), 'pass')

    def test_valid_read_plus_orphan_result_cannot_pass(self):
        triple = self._read_triple()
        orphan = copy.deepcopy(triple[RESULT]) | {'id': 'orphan-result'}
        self.assertNotEqual(self._verdict(self._stream(triple + [orphan])), 'pass')

    def test_valid_read_plus_response_replay_through_other_tool_cannot_pass(self):
        triple = self._read_triple()
        other_call = copy.deepcopy(triple[CALL]) | {'id': 'fixture-call', 'name': OTHER_TOOL}
        replayed_result = copy.deepcopy(triple[RESULT]) | {'id': 'fixture-call'}
        events = self._stream(triple + [other_call, replayed_result])
        self.assertNotEqual(self._verdict(events), 'pass')

    def test_missing_or_duplicate_init_and_foreign_sessions_do_not_pass(self):
        triple = self._read_triple()
        self.assertNotEqual(self._verdict(triple), 'pass')
        events = self._stream(triple)
        self.assertEqual(self._verdict(events + [copy.deepcopy(events[0])]), 'fail')
        for position in (CALL, RESULT, OBSERVATION):
            foreign = copy.deepcopy(triple)
            foreign[position]['session_id'] = 'session-foreign'
            self.assertEqual(self._verdict(self._stream(foreign)), 'fail')

    def test_foreign_view_attempt_input_or_asset_in_host_observation_fails(self):
        triple = self._read_triple()
        for field, wrong_value in FOREIGN_OBSERVATION_FIELDS:
            tampered = copy.deepcopy(triple)
            tampered[OBSERVATION]['observation'][field] = wrong_value
            with self.subTest(key=field):
                self.assertEqual(self._verdict(self._stream(tampered)), 'fail')
        tampered = copy.deepcopy(triple)
        tampered[OBSERVATION]['observation']['effective_view']['binding_hash'] = ZERO_HASH
        self.assertEqual(self._verdict(self._stream(tampered)), 'fail')

    def test_wrong_call_name_arguments_or_response_content_cannot_pass(self):
        for change, tamper in CALL_TAMPERING.items():
            triple = self._read_triple()
            tamper(triple)
            with self.subTest(change=change):
                self.assertNotEqual(self._verdict(self._stream(triple)), 'pass')

    def test_native_error_missing_flag_or_wrong_typed_flag_is_not_success(self):
        # Only a literal False on both flags means success; truthy, missing or mistyped do not.
        for flag in (True, None, 0, 'false'):
            triple = self._read_triple()
            triple[RESULT]['is_error'] = flag
            triple[RESULT]['native_is_error'] = flag
            with self.subTest(value=flag):
                self.assertNotEqual(self._verdict(self._stream(triple)), 'pass')

    def test_host_response_text_hash_or_request_corruption_fails(self):
        for field in ('response_hash', 'response_text', 'request'):
            triple = self._read_triple()
            _corrupt_host_record(triple[OBSERVATION]['observation'], field)
            with self.subTest(field=field):
                self.assertEqual(self._verdict(self._stream(triple)), 'fail')

    def test_returned_proofs_do_not_mutate_inputs_or_later_checks(self):
        events = self._stream(self._read_triple())
        snapshot = copy.deepcopy(events)
        report = self._correlate(events)
        self.assertEqual(events, snapshot)
        report['proofs'][0]['asset_id'] = 'mutated'
        self.assertEqual(self._correlate(events)['proofs'][0]['asset_id'], 'asset-a')


if __name__ == '__main__':
    unittest.main()
