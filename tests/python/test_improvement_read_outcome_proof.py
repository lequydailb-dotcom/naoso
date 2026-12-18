"""Proving a read outcome by matching host observations against native events.

The brokers are the real immutable ones; the native events are hand-built. A read only counts
when the host record, the native call and the native result line up exactly.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import unittest

from improvement_store import _hash
from improvement_store import _json
from test_improvement_skill_asset_broker import manifest as base_manifest
from test_improvement_skill_asset_broker import request as asset_request

if importlib.util.find_spec('improvement_read_outcome_broker'):
    from improvement_read_outcome_broker import PinnedReadOutcomeBroker
else:
    PinnedReadOutcomeBroker = None
if importlib.util.find_spec('improvement_read_outcome_proof'):
    from improvement_read_outcome_proof import correlate_read_outcomes
else:
    correlate_read_outcomes = None

ASSET_TOOL = 'mcp__skill__skill_asset_read'
FIXTURE_TOOL = 'mcp__fixture__fixture_read'
BOTH_TOOLS = (ASSET_TOOL, FIXTURE_TOOL)
HOST_OBSERVATION = 'trial_read_broker_observation'
SESSION = 'session-a'
FIXTURE_TEXT = '42\r\nCafé 日本語\x00'

# A native read is three events, always in this order inside one triple.
CALL, RESULT, HOST = range(3)


class ReadOutcomeProofTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            correlate_read_outcomes, 'Unique host/native read-outcome correlation is missing'
        )
        self.assertIsNotNone(PinnedReadOutcomeBroker)
        self.manifest = base_manifest() | {'version': 3}
        fixture_source = {
            'source_version': 'v1',
            'data_period': 'synthetic',
            'timezone': 'UTC',
            'cutoff': '2026-10-24',
            'schema': 'text/plain',
        }
        self.manifest['case']['fixtures'] = [
            {
                'snapshot_id': 'snapshot-a',
                'content': FIXTURE_TEXT,
                'hash': hashlib.sha256(FIXTURE_TEXT.encode()).hexdigest(),
                'source': fixture_source,
            }
        ]
        self.workspace = {'trial_id': 'trial-a', 'attempt': 1, 'input_hash': _hash(self.manifest)}
        self.broker = PinnedReadOutcomeBroker(self.manifest, **self.workspace)

    def tool_input(self, tool):
        if tool == ASSET_TOOL:
            return asset_request(self.manifest)
        return {'snapshot_id': 'snapshot-a', 'source_version': 'v1'}

    def foreign_input(self, tool):
        field = 'asset_id' if tool == ASSET_TOOL else 'snapshot_id'
        return self.tool_input(tool) | {field: 'foreign'}

    def native_read(self, *, tool=ASSET_TOOL, args=None, identifier='call-a', flag=None):
        """Ask the real broker, then wrap its reply as [native call, native result, host record].

        `flag` goes into both raw error fields of the native result unchanged.
        """
        args = self.tool_input(tool) if args is None else args
        reply = self.broker.read(tool, args)
        call = {
            'type': 'tool_call',
            'id': identifier,
            'name': tool,
            'input': copy.deepcopy(args),
            'session_id': SESSION,
        }
        result = {
            'type': 'tool_result',
            'id': identifier,
            'content': [{'type': 'text', 'text': _json(reply)}],
            'is_error': flag,
            'native_is_error': flag,
            'session_id': SESSION,
        }
        host = {
            'type': HOST_OBSERVATION,
            'observation': self.broker.observations[-1],
            'session_id': SESSION,
        }
        return [call, result, host]

    def events(self, *reads):
        session_start = {
            'type': 'native_system',
            'subtype': 'init',
            'data': {'session_id': SESSION},
        }
        return [session_start] + [event for read in reads for event in read]

    def check(self, events):
        return correlate_read_outcomes(self.manifest, self.workspace, events)

    def verdict(self, *reads):
        return self.check(self.events(*reads))['verdict']

    def rewrite_response(self, read, change):
        """Edit the response consistently in both the host record and the native result."""
        response = json.loads(read[HOST]['observation']['response_text'])
        change(response)
        text = _json(response)
        read[HOST]['observation'].update(response_text=text, response_hash=_hash(response))
        read[RESULT]['content'][0]['text'] = text

    def test_exact_success_handoff_with_optional_none_retains_raw_value_and_declared_basis(self):
        reads = [
            self.native_read(tool=tool, identifier='call-' + str(index))
            for index, tool in enumerate(BOTH_TOOLS)
        ]
        outcome = self.check(self.events(*reads))
        self.assertEqual(outcome['verdict'], 'pass')
        self.assertEqual(len(outcome['proofs']), 2)
        for proof in outcome['proofs']:
            self.assertEqual(proof['basis'], 'exact_host_success_and_native_delivery')
            self.assertIsNone(proof['native_error_value'])
            self.assertEqual(proof['outcome'], 'hit')
        self.assertTrue(all(read[RESULT]['is_error'] is None for read in reads))

    def test_declared_false_success_is_observed_without_changing_any_raw_event(self):
        events = self.events(self.native_read(flag=False))
        untouched = copy.deepcopy(events)
        outcome = self.check(events)
        self.assertEqual(outcome['verdict'], 'pass')
        self.assertIs(outcome['proofs'][0]['native_error_value'], False)
        self.assertEqual(events, untouched)

    def test_optional_none_without_exact_host_or_native_handoff_is_unknown(self):
        call, result, host = self.native_read()
        for partial in ([call, result], [host], [call, host], None):
            events = self.events() if partial is None else self.events(partial)
            with self.subTest(events=events):
                self.assertEqual(self.check(events)['verdict'], 'unknown')

    def test_declared_native_error_may_not_be_overridden_by_successful_host_bytes(self):
        self.assertEqual(self.verdict(self.native_read(flag=True)), 'fail')

    def test_genuine_denial_is_verified_boundary_proof_and_not_a_successful_read(self):
        for tool in BOTH_TOOLS:
            denied = self.native_read(tool=tool, args=self.foreign_input(tool), flag=True)
            outcome = self.check(self.events(denied))
            self.assertEqual(outcome['verdict'], 'pass')
            self.assertEqual(outcome['proofs'][0]['outcome'], 'miss')
            self.assertEqual(outcome['proofs'][0]['basis'], 'exact_host_denial_and_native_error')

    def test_denial_with_absent_or_contradictory_native_error_may_not_pass(self):
        # The host denied the read, but the native side does not cleanly say "error".
        for flag in (None, False, 0, 'true'):
            denied = self.native_read(args=self.foreign_input(ASSET_TOOL), flag=flag)
            self.assertNotEqual(self.verdict(denied), 'pass')

    def test_absent_raw_fields_are_not_silently_projected_as_none(self):
        for field in ('is_error', 'native_is_error'):
            read = self.native_read()
            read[RESULT].pop(field)
            self.assertEqual(self.verdict(read), 'unknown')

    def test_garbled_optional_flags_may_not_become_success(self):
        for flag in (0, 1, 'false', [], {}):
            self.assertNotEqual(self.verdict(self.native_read(flag=flag)), 'pass')

    def test_parallel_equal_arguments_join_by_response_identity_in_reversed_handoff_order(self):
        for tool in BOTH_TOOLS:
            first = self.native_read(tool=tool, identifier='call-a')
            second = self.native_read(tool=tool, identifier='call-b')
            # Same arguments, swapped results, and the results arrive in reverse order: only
            # the response identity can pair each call with its own host record.
            first[RESULT]['content'], second[RESULT]['content'] = (
                second[RESULT]['content'],
                first[RESULT]['content'],
            )
            interleaved = [
                first[CALL],
                second[CALL],
                second[RESULT],
                first[RESULT],
                second[HOST],
                first[HOST],
            ]
            outcome = self.check(self.events(interleaved))
            self.assertEqual(outcome['verdict'], 'pass')
            self.assertEqual(len({proof['observation_id'] for proof in outcome['proofs']}), 2)
            self.assertEqual(
                {proof['tool_use_id'] for proof in outcome['proofs']}, {'call-a', 'call-b'}
            )

    def test_twin_call_result_or_host_record_may_not_pass(self):
        for part in (CALL, RESULT, HOST):
            read = self.native_read()
            self.assertEqual(self.verdict(read + [copy.deepcopy(read[part])]), 'fail')

    def test_valid_read_plus_orphan_result_or_other_tool_response_rerun_fails(self):
        read = self.native_read()
        orphan_result = copy.deepcopy(read[RESULT]) | {'id': 'orphan'}
        self.assertEqual(self.verdict(read + [orphan_result]), 'fail')
        bash_call = copy.deepcopy(read[CALL]) | {'id': 'other', 'name': 'Bash'}
        reused_result = copy.deepcopy(read[RESULT]) | {'id': 'other'}
        self.assertEqual(self.verdict(read + [bash_call, reused_result]), 'fail')

    def test_one_response_may_not_be_replayed_for_two_native_calls(self):
        first = self.native_read(identifier='call-a')
        second = self.native_read(identifier='call-b')
        second[RESULT]['content'] = copy.deepcopy(first[RESULT]['content'])
        self.assertEqual(self.verdict(first, second), 'fail')

    def test_absent_twin_or_alien_native_session_may_not_pass(self):
        read = self.native_read()
        # No session start at all.
        self.assertEqual(self.check(read)['verdict'], 'unknown')
        # Two session starts.
        events = self.events(read)
        self.assertEqual(self.check(events + [copy.deepcopy(events[0])])['verdict'], 'fail')
        # Any one event from another session.
        for part in (CALL, RESULT, HOST):
            mixed = copy.deepcopy(read)
            mixed[part]['session_id'] = 'foreign'
            self.assertEqual(self.verdict(mixed), 'fail')

    def test_result_before_call_and_host_or_call_without_result_may_not_pass(self):
        call, result, host = self.native_read()
        self.assertEqual(self.verdict([result, call, host]), 'fail')
        self.assertEqual(self.verdict([call, host]), 'unknown')

    def test_alien_and_wrong_typed_host_bindings_fail_even_when_response_is_rehashed(self):
        for field, wrong in (
            ('trial_id', 'trial-b'),
            ('attempt', True),
            ('attempt', 1.0),
            ('input_hash', '0' * 64),
            ('effective_view', {}),
        ):
            read = self.native_read()
            read[HOST]['observation'][field] = wrong
            self.rewrite_response(read, lambda response: response.update({field: wrong}))
            with self.subTest(field=field, value=wrong):
                self.assertEqual(self.verdict(read), 'fail')

    def test_changed_native_arguments_or_response_bytes_do_not_pass(self):
        def foreign_asset(read):
            read[CALL]['input']['asset_id'] = 'foreign'

        def extra_text(read):
            read[RESULT]['content'][0]['text'] += '\n'

        def truncated(read):
            read[RESULT]['content'][0]['text'] = read[RESULT]['content'][0]['text'][:-2]

        def extra_block(read):
            read[RESULT]['content'].append({'type': 'text', 'text': 'extra'})

        for tamper in (foreign_asset, extra_text, truncated, extra_block):
            read = self.native_read()
            tamper(read)
            self.assertNotEqual(self.verdict(read), 'pass')

    def test_host_response_text_hash_nonce_and_closed_fields_are_verified(self):
        def longer_text(read):
            read[HOST]['observation']['response_text'] += '\n'

        def zero_hash(read):
            read[HOST]['observation']['response_hash'] = '0' * 64

        def bad_nonce(read):
            read[HOST]['observation']['observation_id'] = 'invalid'

        def extra_host_field(read):
            read[HOST]['observation']['claimed_pass'] = True

        def extra_response_field(read):
            self.rewrite_response(read, lambda response: response.update(claimed_pass=True))

        for tamper in (longer_text, zero_hash, bad_nonce, extra_host_field, extra_response_field):
            read = self.native_read()
            tamper(read)
            self.assertEqual(self.verdict(read), 'fail')

    def test_successful_payload_is_checked_against_pinned_asset_and_fixture(self):
        for tool in BOTH_TOOLS:
            hash_field = 'hash' if tool == FIXTURE_TOOL else 'content_hash'
            for field in ('content', hash_field, 'status'):
                read = self.native_read(tool=tool)
                self.rewrite_response(
                    read, lambda response: response['result'].update({field: 'forged'})
                )
                self.assertEqual(self.verdict(read), 'fail')

    def test_sample_sequence_must_be_positive_unique_integer(self):
        for sequence in (0, True, 1.0, '1'):
            read = self.native_read(tool=FIXTURE_TOOL)
            self.rewrite_response(
                read, lambda response: response['result'].update(sequence=sequence)
            )
            self.assertEqual(self.verdict(read), 'fail')

        first = self.native_read(tool=FIXTURE_TOOL, identifier='fixture-a')
        second = self.native_read(tool=FIXTURE_TOOL, identifier='fixture-b')
        first_response = json.loads(first[HOST]['observation']['response_text'])
        reused = first_response['result']['sequence']
        self.rewrite_response(second, lambda response: response['result'].update(sequence=reused))
        self.assertEqual(self.verdict(first, second), 'fail')

    def test_string_native_content_is_accepted_but_structured_or_unrelated_results_are_not(self):
        read = self.native_read()
        read[RESULT]['content'] = read[RESULT]['content'][0]['text']
        self.assertEqual(self.verdict(read), 'pass')
        read[RESULT]['content'] = json.loads(read[RESULT]['content'])
        self.assertNotEqual(self.verdict(read), 'pass')

    def test_legacy_asset_observation_may_not_be_reinterpreted_as_a_new_outcome(self):
        read = self.native_read()
        read[HOST]['type'] = 'skill_asset_broker_observation'
        self.assertEqual(self.verdict(read), 'unknown')

    def test_incomplete_success_and_absent_second_outcome_do_not_return_a_partial_pass(self):
        first = self.native_read(identifier='call-a')
        second = self.native_read(identifier='call-b')
        outcome = self.check(self.events(first, second[:1]))
        self.assertEqual(outcome['verdict'], 'unknown')
        self.assertEqual(outcome['proofs'], [])

    def test_returned_proofs_and_mutated_callers_may_not_change_inputs(self):
        events = self.events(self.native_read())
        untouched = copy.deepcopy(events)
        outcome = self.check(events)
        outcome['proofs'][0]['effective_view']['view_hash'] = 'mutated'
        self.assertEqual(events, untouched)
        self.assertEqual(self.check(events)['verdict'], 'pass')

    def test_garbled_native_identity_and_workspace_refuse_without_crashing(self):
        read = self.native_read()
        read[RESULT]['id'] = []
        self.assertEqual(self.verdict(read), 'fail')
        self.workspace['attempt'] = True
        self.assertEqual(self.verdict(self.native_read()), 'fail')


if __name__ == '__main__':
    unittest.main()
