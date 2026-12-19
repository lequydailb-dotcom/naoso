"""Proof that a pinned skill asset was really read by the native engine.

The correlator gets an event stream: one session init, then for each read a native tool call, its
tool result and the broker's own observation. Only an exact three-way match inside that single
session counts as a proof. Everything here is synthetic; no SDK or model runs.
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

ASSET_TOOL = 'mcp__skill__skill_asset_read'
DECOY_TOOL = 'mcp__fixture__fixture_read'
SESSION_ID = 'session-a'
BLANK_HASH = '0' * 64

# Index of each event in the list built by `ReadEvidenceTests.one_read`.
CALL, RESULT, OBSERVATION = 0, 1, 2


def text_of(read):
    return read[RESULT]['content'][0]['text']


def replace_text(read, new_text):
    read[RESULT]['content'][0]['text'] = new_text


def session_init():
    return {'type': 'native_system', 'subtype': 'init', 'data': {'session_id': SESSION_ID}}


# Ways to spoil the call or result side of an otherwise valid read.
def point_call_at_decoy(read):
    read[CALL]['name'] = DECOY_TOOL


def change_view_argument(read):
    read[CALL]['input']['view_hash'] = BLANK_HASH


def pad_result_text(read):
    replace_text(read, text_of(read) + ' extra text')


def cut_result_text(read):
    replace_text(read, text_of(read)[:-3])


def swap_observation_id(read):
    real_id = read[OBSERVATION]['observation']['observation_id']
    replace_text(read, text_of(read).replace(real_id, BLANK_HASH))


SPOILED_CALLS = (
    ('name', point_call_at_decoy),
    ('input', change_view_argument),
    ('content', pad_result_text),
    ('truncated', cut_result_text),
    ('forged-id', swap_observation_id),
)

# Observation fields that, once changed, describe some other workspace or asset.
MISMATCHED_OBSERVATION = (
    ('trial_id', 'trial-b'),
    ('attempt', 3),
    ('input_hash', BLANK_HASH),
    ('asset_id', 'asset-b'),
    ('content_hash', BLANK_HASH),
)


def spoil_host_record(observation, field):
    """Break one piece of what the broker itself recorded about the read."""
    if field == 'request':
        observation['request']['asset_id'] = 'foreign'
    elif field == 'response_text':
        observation['response_text'] += '\n'
    else:
        observation['response_hash'] = BLANK_HASH


class ResourceReadEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(correlate_asset_reads, 'Actual native-read correlation is missing')
        self.manifest = fixtures.manifest()
        self.workspace = dict(trial_id='trial-a', attempt=2, input_hash=_hash(self.manifest))
        self.read_arguments = fixtures.request(self.manifest)
        self.broker = SkillAssetBroker(self.manifest, **self.workspace)

    def one_read(self, call_id='native-call-a', session=SESSION_ID):
        """Do a real broker read and return the [call, result, observation] events for it."""
        reply = self.broker.read(self.read_arguments)
        tool_call = dict(type='tool_call', id=call_id, name=ASSET_TOOL, session_id=session)
        tool_call['input'] = dict(self.read_arguments)
        tool_result = dict(type='tool_result', id=call_id, session_id=session)
        tool_result['content'] = [{'type': 'text', 'text': _json(reply)}]
        tool_result['is_error'] = False
        tool_result['native_is_error'] = False
        observed = dict(type='skill_asset_broker_observation', session_id=session)
        observed['observation'] = self.broker.observations[-1]
        return [tool_call, tool_result, observed]

    def stream(self, *reads):
        """Put the session init first and flatten the reads after it."""
        events = [session_init()]
        for read in reads:
            events.extend(read)
        return events

    def report(self, events):
        return correlate_asset_reads(self.manifest, self.workspace, events)

    def verdict(self, events):
        return self.report(events)['verdict']

    def assertNotPass(self, events):
        self.assertNotEqual(self.verdict(events), 'pass')

    def assertFails(self, events):
        self.assertEqual(self.verdict(events), 'fail')

    def test_matching_call_result_and_observation_yield_one_read_proof(self):
        outcome = self.report(self.stream(self.one_read()))
        self.assertEqual(outcome['verdict'], 'pass')
        self.assertEqual(len(outcome['proofs']), 1)
        (proof,) = outcome['proofs']
        expected_identity = dict(self.workspace)
        expected_identity.update(
            tool_use_id='native-call-a',
            session_id=SESSION_ID,
            content_hash=self.manifest['assets'][0]['hash'],
        )
        for key, value in expected_identity.items():
            self.assertEqual(proof[key], value)
        # A read is all it proves; nothing claims the model took the asset in.
        self.assertNotIn('understood', proof)

    def test_twin_reads_pair_up_by_response_body_not_by_position(self):
        first = self.one_read('call-a')
        second = self.one_read('call-b')
        # Cross the result bodies and scramble the order so position cannot drive the match.
        first_body = first[RESULT]['content']
        first[RESULT]['content'] = second[RESULT]['content']
        second[RESULT]['content'] = first_body
        scrambled = [first[CALL], second[CALL], first[RESULT], second[RESULT]]
        scrambled += [second[OBSERVATION], first[OBSERVATION]]

        outcome = self.report(self.stream(scrambled))
        self.assertEqual(outcome['verdict'], 'pass')
        call_ids = {proof['tool_use_id'] for proof in outcome['proofs']}
        self.assertEqual(call_ids, {'call-a', 'call-b'})
        self.assertEqual(len({proof['observation_id'] for proof in outcome['proofs']}), 2)

    def test_partial_evidence_is_never_a_proof(self):
        read = self.one_read()
        incomplete = (
            self.stream(),
            self.stream([read[OBSERVATION]]),
            self.stream(read[:OBSERVATION]),
        )
        for events in incomplete:
            with self.subTest(events=events):
                self.assertNotPass(events)

    def test_repeated_call_or_result_event_fails(self):
        read = self.one_read()
        for event in (read[CALL], read[RESULT]):
            with self.subTest(extra=event['type']):
                self.assertFails(self.stream(read + [copy.deepcopy(event)]))

    def test_repeated_observation_or_reused_reply_is_rejected(self):
        first = self.one_read('call-a')
        second = self.one_read('call-b')
        self.assertFails(self.stream(first + [copy.deepcopy(first[OBSERVATION])]))
        second[RESULT]['content'] = copy.deepcopy(first[RESULT]['content'])
        self.assertNotPass(self.stream(first, second))

    def test_unpaired_call_or_result_is_not_enough(self):
        read = self.one_read()
        no_call = self.stream([read[RESULT], read[OBSERVATION]])
        no_result = self.stream([read[CALL], read[OBSERVATION]])
        for events in (no_call, no_result):
            self.assertNotPass(events)

    def test_stray_result_spoils_an_otherwise_good_stream(self):
        read = self.one_read()
        stray = copy.deepcopy(read[RESULT])
        stray['id'] = 'orphan-result'
        self.assertNotPass(self.stream(read + [stray]))

    def test_reply_echoed_through_a_decoy_tool_is_rejected(self):
        read = self.one_read()
        decoy_call = copy.deepcopy(read[CALL])
        decoy_call.update(id='fixture-call', name=DECOY_TOOL)
        decoy_result = copy.deepcopy(read[RESULT])
        decoy_result['id'] = 'fixture-call'
        self.assertNotPass(self.stream(read + [decoy_call, decoy_result]))

    def test_session_init_must_appear_once_and_match_every_event(self):
        read = self.one_read()
        self.assertNotPass(read)
        with_init = self.stream(read)
        self.assertFails(with_init + [session_init()])
        for index in (CALL, RESULT, OBSERVATION):
            elsewhere = copy.deepcopy(read)
            elsewhere[index]['session_id'] = 'session-foreign'
            self.assertFails(self.stream(elsewhere))

    def test_observation_for_another_workspace_or_asset_fails(self):
        read = self.one_read()
        for key, wrong in MISMATCHED_OBSERVATION:
            altered = copy.deepcopy(read)
            altered[OBSERVATION]['observation'][key] = wrong
            with self.subTest(key=key):
                self.assertFails(self.stream(altered))
        altered = copy.deepcopy(read)
        altered[OBSERVATION]['observation']['effective_view']['binding_hash'] = BLANK_HASH
        self.assertFails(self.stream(altered))

    def test_spoiled_call_or_result_side_is_rejected(self):
        for label, spoil in SPOILED_CALLS:
            read = self.one_read()
            spoil(read)
            with self.subTest(change=label):
                self.assertNotPass(self.stream(read))

    def test_only_literal_false_error_flags_count_as_success(self):
        # Success needs a literal False on both flags; any other value is treated as an error.
        for flag in (True, None, 0, 'false'):
            read = self.one_read()
            read[RESULT].update(is_error=flag, native_is_error=flag)
            with self.subTest(value=flag):
                self.assertNotPass(self.stream(read))

    def test_damaged_broker_record_fails(self):
        for field in ('response_hash', 'response_text', 'request'):
            read = self.one_read()
            spoil_host_record(read[OBSERVATION]['observation'], field)
            with self.subTest(field=field):
                self.assertFails(self.stream(read))

    def test_report_is_detached_from_inputs_and_later_calls(self):
        events = self.stream(self.one_read())
        before = copy.deepcopy(events)
        first_report = self.report(events)
        self.assertEqual(events, before)
        first_report['proofs'][0]['asset_id'] = 'mutated'
        self.assertEqual(self.report(events)['proofs'][0]['asset_id'], 'asset-a')


if __name__ == '__main__':
    unittest.main()
