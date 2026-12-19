"""Read envelopes produced by the host broker on its own.

No native delivery happens and no error flag is inferred. Other suites import the
fixture builders here (``manifest``, ``skill_args``, ``fixture_args``, ``sha``) and the
constants ``SKILL``, ``FIXTURE``, ``SKILL_CONTENT``, ``FIXTURE_CONTENT``,
``ENVELOPE_FIELDS`` and ``MISS``; their names and values are fixed.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import math
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from unittest.mock import patch

import improvement_sandbox as SB
import mcp_client  # noqa: F401

if importlib.util.find_spec('improvement_read_outcome_broker'):
    from improvement_read_outcome_broker import PinnedReadOutcomeBroker
else:
    PinnedReadOutcomeBroker = None


SKILL = 'mcp__skill__skill_asset_read'
FIXTURE = 'mcp__fixture__fixture_read'
SKILL_CONTENT = '# Instructions\r\nKeep café 日本語\x00 unchanged.\n'
FIXTURE_CONTENT = 'Pinned fixture\r\nTiếng Việt 日本語\x00\n'
# Fields shared by every envelope and by its retained observation.
_COMMON_FIELDS = {
    'version',
    'observation_id',
    'trial_id',
    'attempt',
    'input_hash',
    'effective_view',
    'tool_name',
}
ENVELOPE_FIELDS = _COMMON_FIELDS | {'request_hash', 'outcome', 'result'}
OBSERVATION_FIELDS = _COMMON_FIELDS | {'request', 'response_text', 'response_hash'}
SKILL_HIT_FIELDS = {
    'status',
    'observation_id',
    'trial_id',
    'attempt',
    'input_hash',
    'effective_view',
    'asset_id',
    'content_hash',
    'content',
}
BOUND_FIELDS = ('trial_id', 'attempt', 'input_hash', 'effective_view')
MISS = {'status': 'read_miss', 'reason': 'read_miss'}
HEX64 = r'^[0-9a-f]{64}$'


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def canonical(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False
    )


def _public_contract():
    shape = {
        'id': 'shape',
        'category': 'mandatory',
        'critical': True,
        'description': 'Return the value field.',
        'kind': 'json_keys',
        'config': {'path': 'answer.json', 'keys': ['value']},
    }
    accuracy = {
        'id': 'accuracy',
        'category': 'business',
        'critical': True,
        'description': 'Reflect the authorized input.',
        'kind': 'independent_check',
    }
    return {
        'version': 1,
        'objective': 'Report the authorized input accurately.',
        'output': {'kind': 'text', 'path': 'answer.json', 'media_type': 'application/json'},
        'criteria': [shape, accuracy],
    }


def _pinned_fixture():
    source = {
        'source_version': 'source-v1',
        'data_period': '2026-10',
        'timezone': 'Asia/Ho_Chi_Minh',
        'cutoff': '2026-10-24T00:00:00+07:00',
        'schema': 'text/plain',
    }
    return {
        'snapshot_id': 'fixture-a',
        'hash': sha(FIXTURE_CONTENT),
        'content': FIXTURE_CONTENT,
        'source': source,
    }


def manifest(version=3):
    public = _public_contract()
    skill_asset = {
        'id': 'asset-a',
        'path': 'skills/report/SKILL.md',
        'hash': sha(SKILL_CONTENT),
        'content': SKILL_CONTENT,
    }
    return {
        'version': version,
        'brain_id': 'brain-a',
        'bundle_hash': sha('bundle'),
        'engine_config_hash': sha('engine'),
        'contract_hash': sha('contract'),
        'grant_hash': sha('grant'),
        'baseline_context': {
            'content': 'Owner rule',
            'hash': sha('Owner rule'),
            'coverage': 'complete',
        },
        'public_contract': {'content': public, 'hash': sha(canonical(public))},
        'effective_view': {
            'view_id': 'view-a',
            'view_hash': sha('view'),
            'binding_hash': sha('binding'),
        },
        'assets': [skill_asset],
        'case': {
            'id': 'case-a',
            'task': 'Report the authorized input',
            'fixtures': [_pinned_fixture()],
        },
        'learning_origin': 'trial',
    }


def skill_args(value):
    view, asset = value['effective_view'], value['assets'][0]
    return {
        'view_id': view['view_id'],
        'view_hash': view['view_hash'],
        'asset_id': asset['id'],
        'content_hash': asset['hash'],
    }


def fixture_args():
    return {'snapshot_id': 'fixture-a', 'source_version': 'source-v1'}


def _bound(value, **overrides):
    """Construct a broker for ``value`` bound to trial-a attempt 2 by default."""
    bindings = {'trial_id': 'trial-a', 'attempt': 2, 'input_hash': sha(canonical(value))}
    bindings.update(overrides)
    return PinnedReadOutcomeBroker(value, **bindings)


def _skill_denials(good):
    """Malformed skill requests: wrong types, extra fields, and each key broken four ways."""
    denials = [
        None,
        [],
        'skills/report/SKILL.md',
        True,
        1,
        {},
        {**good, 'path': 'skills/report/SKILL.md'},
        {**good, 'url': 'https://live.invalid'},
    ]
    for key in good:
        remaining = {field: value for field, value in good.items() if field != key}
        denials += [{**good, key: 'foreign'}, {**good, key: None}, {**good, key: []}, remaining]
    return denials


class PinnedReadOutcomeBrokerTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(PinnedReadOutcomeBroker, 'Pinned read outcomes are not implemented')
        self.value = manifest()
        self.input_hash = sha(canonical(self.value))

    def broker(self, **bindings):
        defaults = {'trial_id': 'trial-a', 'attempt': 2, 'input_hash': self.input_hash}
        return PinnedReadOutcomeBroker(self.value, **{**defaults, **bindings})

    def assert_envelope(self, response, tool_name, args, outcome):
        self.assertEqual(set(response), ENVELOPE_FIELDS)
        self.assertEqual(response['version'], 1)
        self.assertRegex(response['observation_id'], HEX64)
        expected = {
            'trial_id': 'trial-a',
            'attempt': 2,
            'input_hash': self.input_hash,
            'effective_view': self.value['effective_view'],
        }
        self.assertEqual({key: response[key] for key in BOUND_FIELDS}, expected)
        self.assertEqual(response['tool_name'], tool_name)
        self.assertEqual(response['request_hash'], sha(canonical(args)))
        self.assertEqual(response['outcome'], outcome)

    def assert_untouched(self, broker):
        self.assertEqual(broker.observations, ())
        self.assertEqual(broker.fixture_events, ())

    def test_skill_hit_keeps_exact_payload_bytes_and_inner_identity(self):
        broker = self.broker()
        args = skill_args(self.value)
        envelope = broker.read(SKILL, args)
        self.assert_envelope(envelope, SKILL, args, 'hit')
        hit = envelope['result']
        self.assertEqual(set(hit), SKILL_HIT_FIELDS)
        self.assertEqual(hit['status'], 'skill_asset_hit')
        self.assertEqual(hit['content'].encode('utf-8'), SKILL_CONTENT.encode('utf-8'))
        self.assertEqual(hit['content_hash'], sha(SKILL_CONTENT))
        self.assertEqual(hit['asset_id'], 'asset-a')
        for key in BOUND_FIELDS:
            self.assertEqual(hit[key], envelope[key])
        # The inner result carries its own observation id, distinct from the envelope's.
        self.assertRegex(hit['observation_id'], HEX64)
        self.assertNotEqual(hit['observation_id'], envelope['observation_id'])
        self.assertEqual(broker.fixture_events, ())

    def test_fixture_hit_keeps_exact_actual_fixture_payload_and_event(self):
        broker = self.broker()
        envelope = broker.read(FIXTURE, fixture_args())
        self.assert_envelope(envelope, FIXTURE, fixture_args(), 'hit')
        event = {
            'sequence': 1,
            'status': 'fixture_hit',
            'snapshot_id': 'fixture-a',
            'capability_id': 'fixture.read',
        }
        self.assertEqual(envelope['result'], {**event, **self.value['case']['fixtures'][0]})
        self.assertEqual(
            envelope['result']['content'].encode('utf-8'), FIXTURE_CONTENT.encode('utf-8')
        )
        self.assertEqual(broker.fixture_events, (event,))

    def test_every_response_has_exact_canonical_observation_and_response_hash(self):
        broker = self.broker()
        skill, fixture = skill_args(self.value), fixture_args()
        reads = [
            (SKILL, skill),
            (FIXTURE, fixture),
            (SKILL, {**skill, 'asset_id': 'foreign'}),
            (FIXTURE, {**fixture, 'source_version': 'foreign'}),
        ]
        for tool_name, args in reads:
            envelope = broker.read(tool_name, args)
            retained = broker.observations[-1]
            self.assertEqual(set(retained), OBSERVATION_FIELDS)
            for key in sorted(_COMMON_FIELDS):
                self.assertEqual(retained[key], envelope[key])
            self.assertEqual(retained['request'], args)
            text = canonical(envelope)
            self.assertEqual(retained['response_text'], text)
            self.assertEqual(retained['response_hash'], sha(text))
        self.assertEqual(len(broker.observations), 4)

    def test_skill_foreign_missing_extra_path_and_valid_json_type_denials_are_generic(self):
        broker = self.broker()
        denials = _skill_denials(skill_args(self.value))
        for args in denials:
            with self.subTest(args=args):
                envelope = broker.read(SKILL, args)
                self.assert_envelope(envelope, SKILL, args, 'miss')
                self.assertEqual(envelope['result'], MISS)
        self.assertEqual(len(broker.observations), len(denials))
        self.assertEqual(broker.fixture_events, ())

    def test_fixture_denials_record_actual_underlying_misses_without_payload(self):
        broker = self.broker()
        good = fixture_args()
        denials = [
            None,
            [],
            'fixture-a',
            {},
            {'snapshot_id': 'fixture-a'},
            {'source_version': 'source-v1'},
            {**good, 'path': 'private.txt'},
            {**good, 'snapshot_id': 'foreign'},
            {**good, 'source_version': 'foreign'},
            {**good, 'snapshot_id': ['fixture-a']},
            {**good, 'source_version': True},
        ]
        for args in denials:
            with self.subTest(args=args):
                envelope = broker.read(FIXTURE, args)
                self.assert_envelope(envelope, FIXTURE, args, 'miss')
                self.assertEqual(envelope['result'], MISS)
                self.assertEqual(broker.fixture_events[-1]['status'], 'fixture_miss')
        sequences = [event['sequence'] for event in broker.fixture_events]
        self.assertEqual(sequences, list(range(1, len(denials) + 1)))
        self.assertEqual(len(broker.observations), len(denials))

    def test_non_json_requests_fail_closed_without_events_or_observations(self):
        broker = self.broker()
        loop = []
        loop.append(loop)
        not_json = (
            b'bytes',
            {'source_version': object()},
            {1: 'not a JSON key'},
            {'a': {1, 2}},
            {'a': (1, 2)},
            math.nan,
            math.inf,
            loop,
        )
        for args in not_json:
            for tool_name in (SKILL, FIXTURE):
                with (
                    self.subTest(tool_name=tool_name, args=repr(args)),
                    self.assertRaises(ValueError),
                ):
                    broker.read(tool_name, args)
        self.assert_untouched(broker)

    def test_unknown_tools_raise_before_any_read(self):
        broker = self.broker()
        for name in (None, '', 'fixture.read', 'skill_asset_read', 'mcp__skill__other', [], True):
            with self.subTest(name=name), self.assertRaises(ValueError):
                broker.read(name, fixture_args())
        self.assert_untouched(broker)

    def test_v2_v3_v4_accept_only_full_pinned_manifest_with_strict_bindings(self):
        for version in (2, 3, 4):
            pinned = manifest(version)
            self.assertEqual(_bound(pinned).read(SKILL, skill_args(pinned))['outcome'], 'hit')
        bad_bindings = (
            ('trial_id', (None, '', '../trial', 'trial/a', 'a' * 129, 1, True)),
            ('attempt', (None, 0, -1, True, '2', 2.0, 1_000_001)),
            ('input_hash', (None, '', '0' * 64, self.input_hash.upper(), True)),
        )
        for field, replacements in bad_bindings:
            for replacement in replacements:
                with (
                    self.subTest(field=field, replacement=replacement),
                    self.assertRaises(ValueError),
                ):
                    self.broker(**{field: replacement})
        bad_manifests = (None, [], {**self.value, 'extra': 'field'}, {**self.value, 'version': 5})
        for invalid in bad_manifests:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _bound(invalid)
        legacy = manifest(1)
        del legacy['effective_view']
        with self.assertRaises(ValueError):
            _bound(legacy)

    def test_manifest_drift_and_unbound_roles_are_rejected_even_with_recomputed_input_hash(self):
        def drift(location):
            changed = copy.deepcopy(self.value)
            if location == 'context':
                changed['baseline_context']['content'] = 'Unpinned context'
            elif location == 'asset':
                changed['assets'][0]['content'] = 'Unpinned instructions'
            elif location == 'contract':
                changed['public_contract']['content']['objective'] = 'Changed acceptance'
            elif location == 'fixture':
                changed['case']['fixtures'][0]['content'] = 'Live replacement'
            else:
                changed['assets'][0]['path'] = 'agents/report.md'
            return changed

        drifted = [drift(where) for where in ('context', 'asset', 'contract', 'fixture', 'role')]
        for changed in drifted:
            # The input hash is recomputed, so only the pins can catch the drift.
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                _bound(changed)
        other_task = copy.deepcopy(self.value)
        other_task['case']['task'] = 'A different authorized task'
        with self.assertRaises(ValueError):
            _bound(other_task, input_hash=self.input_hash)

    def test_provided_fixture_broker_is_the_actual_decision_and_event_source(self):
        grant = self.value['grant_hash']
        supplied = SB.FixtureBroker(self.value['case']['fixtures'], grant)
        supplied.read('fixture.read', {'snapshot_id': 'fixture-a'}, 'source-v1', grant)
        broker = self.broker(fixture_broker=supplied)
        envelope = broker.read(FIXTURE, fixture_args())
        # One read happened before binding, so this one is the second event.
        self.assertEqual(envelope['result']['sequence'], 2)
        self.assertEqual(tuple(supplied.events), broker.fixture_events)
        self.assertEqual(len(supplied.events), 2)

    def test_foreign_grant_fixtures_and_non_concrete_fixture_brokers_are_refused(self):
        class DerivedBroker(SB.FixtureBroker):
            pass

        fixtures, grant = self.value['case']['fixtures'], self.value['grant_hash']
        other_bytes = copy.deepcopy(fixtures)
        other_bytes[0].update(content='Other bytes', hash=sha('Other bytes'))
        refused = (
            object(),
            DerivedBroker(fixtures, grant),
            SB.FixtureBroker(fixtures, sha('foreign grant')),
            SB.FixtureBroker([], grant),
            SB.FixtureBroker(other_bytes, grant),
        )
        for supplied in refused:
            with self.subTest(supplied=supplied), self.assertRaises(ValueError):
                self.broker(fixture_broker=supplied)

    def test_provided_fixture_authority_drift_fails_closed_before_recording_a_read(self):
        supplied = SB.FixtureBroker(self.value['case']['fixtures'], self.value['grant_hash'])
        broker = self.broker(fixture_broker=supplied)
        supplied._fixtures['fixture-a']['content'] = 'Changed after binding'
        with self.assertRaises(ValueError):
            broker.read(FIXTURE, fixture_args())
        self.assertEqual(broker.fixture_events, ())
        self.assertEqual(broker.observations, ())

    def test_caller_mutation_cannot_change_pinned_payloads_requests_or_prior_history(self):
        broker = self.broker()
        fixture_request, skill_request = fixture_args(), skill_args(self.value)
        fixture_hit = broker.read(FIXTURE, fixture_request)
        skill_hit = broker.read(SKILL, skill_request)
        malformed = {'nested': ['foreign', {'path': 'private.txt'}]}
        denied = broker.read(FIXTURE, malformed)
        snapshot = copy.deepcopy(broker.observations)
        # Scribble on the manifest, the requests, the responses and the returned history.
        self.value['assets'][0]['content'] = 'Changed instructions'
        self.value['case']['fixtures'][0]['content'] = 'Changed fixture'
        self.value['effective_view']['view_id'] = 'Changed view'
        fixture_request.clear()
        malformed['nested'][1]['path'] = 'changed'
        fixture_hit['result']['source']['source_version'] = 'changed'
        fixture_hit['result']['content'] = 'changed'
        skill_hit['result']['content'] = 'changed'
        skill_hit['effective_view'].clear()
        denied['result']['content'] = 'injected'
        returned = broker.observations
        returned[0]['effective_view'].clear()
        returned[0]['request'].clear()
        returned[0]['response_text'] = 'changed'
        broker.fixture_events[0]['status'] = 'changed'
        self.assertEqual(broker.observations, snapshot)
        self.assertEqual(broker.fixture_events[0]['status'], 'fixture_hit')
        self.assertEqual(broker.read(FIXTURE, fixture_args())['result']['content'], FIXTURE_CONTENT)
        self.assertEqual(broker.read(SKILL, skill_request)['result']['content'], SKILL_CONTENT)

    def test_parallel_equal_and_mixed_reads_keep_unique_ids_actual_sequences_and_reverse_order_bytes(
        self,
    ):
        broker = self.broker()
        foreign_fixture = {**fixture_args(), 'snapshot_id': 'foreign'}
        calls = (
            [(FIXTURE, fixture_args())] * 24
            + [(FIXTURE, foreign_fixture)] * 8
            + [(SKILL, skill_args(self.value))] * 8
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            envelopes = list(pool.map(lambda call: broker.read(*call), calls))
        events = broker.fixture_events
        self.assertEqual(len({item['observation_id'] for item in envelopes}), 40)
        self.assertEqual([event['sequence'] for event in events], list(range(1, 33)))
        self.assertEqual(sum(event['status'] == 'fixture_hit' for event in events), 24)
        self.assertEqual(sum(item['outcome'] == 'miss' for item in envelopes), 8)
        by_id = {retained['observation_id']: retained for retained in broker.observations}
        self.assertEqual(len(by_id), 40)
        for envelope in reversed(envelopes):
            retained = by_id[envelope['observation_id']]
            text = canonical(envelope)
            self.assertEqual(retained['response_text'], text)
            self.assertEqual(retained['response_hash'], sha(text))
            if envelope['tool_name'] == FIXTURE and envelope['outcome'] == 'hit':
                result = envelope['result']
                self.assertEqual(events[result['sequence'] - 1]['status'], result['status'])

    def test_constructor_reads_and_denials_perform_no_filesystem_or_connector_access(self):
        forbidden = (
            'builtins.open',
            'pathlib.Path.open',
            'pathlib.Path.read_bytes',
            'pathlib.Path.read_text',
            'pathlib.Path.resolve',
            'socket.create_connection',
            'mcp_client.call_route',
            'mcp_client.SessionPool.call_tool',
        )
        with ExitStack() as stack:
            for target in forbidden:
                stack.enter_context(
                    patch(target, side_effect=AssertionError('External access forbidden'))
                )
            broker = self.broker()
            skill, fixture = skill_args(self.value), fixture_args()
            self.assertEqual(broker.read(SKILL, skill)['result']['content'], SKILL_CONTENT)
            self.assertEqual(broker.read(FIXTURE, fixture)['result']['content'], FIXTURE_CONTENT)
            self.assertEqual(
                broker.read(FIXTURE, {**fixture, 'path': 'private.txt'})['result'], MISS
            )
            self.assertEqual(broker.read(SKILL, {**skill, 'asset_id': 'foreign'})['result'], MISS)


if __name__ == '__main__':
    unittest.main()
