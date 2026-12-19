"""The strict owner request parser, fed through real bounded ASGI request streams.

Nothing here starts main, opens storage or runs an engine. `contract()` and `bodies()` are also
used as sample request bodies by the trial API tests, so both names stay.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# NAOTA reads these folders at import time, so they must point into scratch space first.
SCRATCH = Path(tempfile.mkdtemp(prefix='trial-request-test-'))
for env_name, child in (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAIN_PATH', 'brain'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('SOURCES_PATH', 'sources'),
):
    os.environ[env_name] = str(SCRATCH / child)

from starlette.requests import Request

R = (
    importlib.import_module('improvement_trial_requests')
    if importlib.util.find_spec('improvement_trial_requests')
    else None
)

INVALID = 'invalid_trial_request'
UNAVAILABLE = 'trial_request_unavailable'
RECOVER = 'recover_trials'
SOURCE_REF = 'brain-file:reports/input.csv'
EVENT_KEY = 'request-event-01'


def contract():
    shape = dict(
        id='shape',
        category='mandatory',
        critical=True,
        description='A value object.',
        kind='json_keys',
        config={'path': 'answer.json', 'keys': ['value']},
    )
    owner_check = dict(
        id='business',
        category='business',
        critical=True,
        description='Owner confirmation.',
        kind='owner_confirm',
        config={'path': 'answer.json'},
    )
    return dict(
        event_key='request-contract',
        objective='Summarize an authorized fixture.',
        output={'kind': 'text', 'path': 'answer.json', 'media_type': 'application/json'},
        criteria=[shape, owner_check],
        primary_metric=dict(criterion_id='business', direction='higher', aggregation='all_pass'),
        unknown_conditions=['missing_artifact'],
    )


def bodies():
    """One valid body per closed operation, each a fresh copy."""

    def keyed(**fields):
        return {'event_key': EVENT_KEY, **fields}

    selection = dict(
        source_ref=SOURCE_REF,
        timezone='UTC',
        data_period='2026-10',
        cutoff='2026-10-23T00:00:00+00:00',
        schema='text/csv',
    )
    case = dict(
        id='case-1',
        family_key='family-1',
        split='qualification',
        task='Return JSON.',
        snapshot_ids=['is_snapshot'],
        answer={'expected': [1, True, None]},
    )
    return {
        'create_context': keyed(
            surface={'kind': 'dashboard', 'session_id': 'session:1', 'language': 'vi'},
            target_ids=['it_target'],
            source_selections=[selection],
        ),
        'revoke_context': keyed(expected_generation=1),
        'capture_snapshot': keyed(source_ref=SOURCE_REF),
        'create_contract': contract(),
        'create_case_set': keyed(contract_id='ic_contract', seed=47, cases=[case]),
        'create_bundle': keyed(revision_ids=['ir_revision']),
        'start_trial': keyed(
            experiment_id='experiment-1',
            contract_id='ic_contract',
            case_set_id='ics_cases',
            case_id='case-1',
            base_bundle_id='ib_base',
            candidate_bundle_id='ib_candidate',
            variant='baseline',
            repeat=1,
            timeout_seconds=300,
            expected_context_generation=1,
        ),
        'cancel_trial': keyed(expected_generation=1),
        'recover_trials': keyed(),
        'record_owner_decision': keyed(
            criterion_id='business',
            verdict='unknown',
            output_hash='a' * 64,
            contract_hash='b' * 64,
            expected_generation=1,
        ),
        'reevaluate': keyed(expected_generation=1),
    }


def body_for(operation, **changes):
    value = bodies()[operation]
    value.update(changes)
    return value


def encoded(value):
    return json.dumps(value, ensure_ascii=False).encode()


class RequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(R, 'Strict owner request parser is missing')

    def request(self, raw, *, fragments=None, content_length=None, receive_error=None):
        """A Starlette request that streams `raw` (or `fragments`) and counts every receive."""
        pending = [raw] if fragments is None else list(fragments)
        self.received = 0

        async def receive():
            self.received += 1
            if receive_error is not None:
                raise receive_error
            body = pending.pop(0) if pending else b''
            return {'type': 'http.request', 'body': body, 'more_body': bool(pending)}

        headers = [(b'content-type', b'application/json')]
        if content_length is not None:
            headers.append((b'content-length', f'{content_length}'.encode()))
        scope = {'type': 'http', 'method': 'POST', 'path': '/', 'headers': headers}
        return Request(scope, receive)

    async def parse(self, operation, value):
        return await R.parse_body(self.request(encoded(value)), operation)

    async def refusal(self, request, operation=RECOVER):
        """Parse and return the TrialRequestError that must come out of it."""
        with self.assertRaises(R.TrialRequestError) as caught:
            await R.parse_body(request, operation)
        return caught.exception

    async def invalid(self, operation, value):
        with self.assertRaises(R.TrialRequestError) as caught:
            await self.parse(operation, value)
        self.assertEqual(caught.exception.code, INVALID)
        self.assertEqual(str(caught.exception), INVALID)

    # accepted shapes

    async def test_every_operation_round_trips_its_valid_body(self):
        for operation, value in bodies().items():
            with self.subTest(operation=operation):
                self.assertEqual(await self.parse(operation, value), value)

    async def test_checks_never_open_storage_adapters_or_processes(self):
        import improvement_cases as IC
        import improvement_claude as native
        import resonance_store

        def tripwire(message):
            return AssertionError(message)

        with (
            patch.object(IC.CaseStore, '__init__', side_effect=tripwire('storage created')),
            patch.object(
                resonance_store.GoalStore, '__init__', side_effect=tripwire('ledger created')
            ),
            patch.object(native, 'ClaudeTrialAdapter', side_effect=tripwire('adapter created')),
            patch('config.read_settings', side_effect=tripwire('decrypted settings read')),
            patch('subprocess.run', side_effect=tripwire('command dispatched')),
            patch('subprocess.Popen', side_effect=tripwire('process dispatched')),
        ):
            for operation, value in bodies().items():
                with self.subTest(operation=operation):
                    self.assertEqual(await self.parse(operation, value), value)

    # streaming and size limits

    async def test_byte_by_byte_unicode_stream_parses_and_cached_body_is_capped(self):
        value = {'event_key': 'nguyên-bản-123'}
        raw = encoded(value)
        trickle = [raw[offset : offset + 1] for offset in range(len(raw))]
        self.assertEqual(await R.parse_body(self.request(raw, fragments=trickle), RECOVER), value)

        preloaded = self.request(b'unused')
        preloaded._body = b'x' * (R.MAX_BODY_BYTES + 1)
        self.assertEqual((await self.refusal(preloaded)).status_code, 413)
        self.assertEqual(self.received, 0)

    async def test_oversized_header_or_first_chunk_stops_before_json(self):
        too_big = R.MAX_BODY_BYTES + 1
        for request in (
            self.request(b'{}', content_length=too_big),
            self.request(b'', fragments=[b'x' * too_big, b'must-not-read']),
        ):
            no_json = patch.object(
                R.json, 'loads', side_effect=AssertionError('JSON must not parse overflow')
            )
            with self.subTest(), no_json:
                error = await self.refusal(request)
                self.assertEqual(error.code, 'trial_request_too_large')
                self.assertEqual(error.status_code, 413)

    async def test_small_content_length_cannot_hide_a_large_stream(self):
        liar = self.request(b'x' * (R.MAX_BODY_BYTES + 1), content_length=1)
        self.assertEqual((await self.refusal(liar)).status_code, 413)

    async def test_read_errors_become_a_fixed_reason_and_cancellation_passes_through(self):
        broken = self.request(b'', receive_error=RuntimeError('PRIVATE /secret/path/body'))
        self.assertEqual(str(await self.refusal(broken)), UNAVAILABLE)
        with self.assertRaises(asyncio.CancelledError):
            await R.parse_body(self.request(b'', receive_error=asyncio.CancelledError()), RECOVER)

    # JSON syntax and structure

    async def test_broken_or_ambiguous_json_is_refused(self):
        for raw in (
            b'',
            b'[]',
            b'{} {}',
            b'{"event_key":"abcdefgh","event_key":"ijklmnop"}',
            b'{"event_key":"abcdefgh","extra":{"a":1,"a":2}}',
            b'{"event_key":NaN}',
            b'{"event_key":1e999}',
            b'{"event_key":"\xff"}',
            b'{"event_key":"\\ud800"}',
            b'{"event_key":' + b'9' * 5000 + b'}',
        ):
            with (
                self.subTest(raw_length=len(raw)),
                self.assertRaises(R.TrialRequestError) as caught,
            ):
                await R.parse_body(self.request(raw), RECOVER)
            self.assertEqual(str(caught.exception), INVALID)

    async def test_nesting_depth_is_checked_before_decoding_and_quoted_brackets_are_fine(self):
        depth = R.MAX_JSON_DEPTH + 1
        nested = b'[' * depth + b'0' + b']' * depth
        with patch.object(R.json, 'loads', side_effect=AssertionError('deep JSON parsed')):
            await self.refusal(self.request(nested))
        harmless = {'event_key': 'bracket-[]{}-\\"'}
        self.assertEqual(await self.parse(RECOVER, harmless), harmless)

    async def test_node_count_limit_refuses_wide_json(self):
        with patch.object(R, 'MAX_JSON_NODES', 10), self.assertRaises(R.TrialRequestError):
            await self.parse('create_case_set', bodies()['create_case_set'])

    async def test_unknown_operation_or_bad_event_key_is_refused_up_front(self):
        await self.refusal(self.request(b'{}'), 'engine_start')
        self.assertEqual(self.received, 0)
        await self.invalid(RECOVER, {})
        for event_key in ('short', 'x' * 161):
            await self.invalid(RECOVER, {'event_key': event_key})

    # field-level validation

    async def test_extra_keys_are_refused_at_every_level(self):
        for operation, valid in bodies().items():
            with_actor = copy.deepcopy(valid)
            with_actor['actor'] = 'owner'
            await self.invalid(operation, with_actor)
        surface_extra = bodies()['create_context']
        surface_extra['surface']['project_id'] = 'foreign'
        await self.invalid('create_context', surface_extra)
        selection_extra = bodies()['create_context']
        selection_extra['source_selections'][0].update(permission_version=1, source_hash='a' * 64)
        await self.invalid('create_context', selection_extra)

    async def test_integers_ranges_and_lists_are_never_coerced(self):
        integer_fields = (
            ('revoke_context', 'expected_generation'),
            ('start_trial', 'repeat'),
            ('start_trial', 'timeout_seconds'),
            ('start_trial', 'expected_context_generation'),
            ('create_case_set', 'seed'),
        )
        for operation, field in integer_fields:
            for wrong in (True, '1', 2**64):
                await self.invalid(operation, body_for(operation, **{field: wrong}))
        for field in ('repeat', 'timeout_seconds', 'expected_context_generation'):
            await self.invalid('start_trial', body_for('start_trial', **{field: 0}))
        await self.invalid('start_trial', body_for('start_trial', timeout_seconds=301))
        for operation, field in (
            ('create_context', 'target_ids'),
            ('create_bundle', 'revision_ids'),
        ):
            doubled = bodies()[operation]
            doubled[field] = doubled[field] * 2
            await self.invalid(operation, doubled)

    async def test_float_integers_are_refused_and_seed_range_is_signed_64_bit(self):
        for seed in (-(2**63), 2**63 - 1):
            parsed = await self.parse('create_case_set', body_for('create_case_set', seed=seed))
            self.assertEqual(parsed['seed'], seed)
        await self.invalid('start_trial', body_for('start_trial', repeat=1.0))

    async def test_list_limits_are_exact_and_never_truncate(self):
        for operation, field, limit in (
            ('create_context', 'target_ids', 20),
            ('create_bundle', 'revision_ids', 100),
        ):
            value = body_for(operation, **{field: [f'id-{n}' for n in range(limit)]})
            self.assertEqual(len((await self.parse(operation, value))[field]), limit)
            value[field].append('id-over-limit')
            await self.invalid(operation, value)
        oversized = contract()
        oversized['criteria'] = oversized['criteria'] * 7
        await self.invalid('create_contract', oversized)

    async def test_sources_and_owner_file_scope_are_checked_without_reading_files(self):
        for change in (
            {'source_ref': 'brain-file:../private.txt'},
            {'source_ref': 'brain-file:.env'},
            {'source_ref': 'https://live.invalid'},
            {'timezone': 'Unknown/Zone'},
            {'cutoff': '2026-10-23T00:00:00'},
            {'freshness_policy': 'snapshot_version'},
        ):
            value = bodies()['create_context']
            value['source_selections'][0].update(change)
            await self.invalid('create_context', value)
        repeated = bodies()['create_context']
        repeated['source_selections'] = repeated['source_selections'] * 2
        await self.invalid('create_context', repeated)

    async def test_source_metadata_failure_reports_no_private_path(self):
        failing_metadata = patch(
            'improvement_trial_file_sources._metadata',
            side_effect=OSError('PRIVATE /owner/source/timezone'),
        )
        with failing_metadata, self.assertRaises(R.TrialRequestError) as caught:
            await self.parse('create_context', bodies()['create_context'])
        self.assertEqual(str(caught.exception), UNAVAILABLE)

    # cases

    async def test_private_case_answers_survive_and_evaluator_refs_are_refused(self):
        parsed = await self.parse('create_case_set', bodies()['create_case_set'])
        self.assertEqual(parsed['cases'][0]['answer'], {'expected': [1, True, None]})
        for change in (
            {'evaluator_refs': ['forged-checker']},
            {'split': 'test'},
            {'snapshot_ids': ['is_x', 'is_x']},
        ):
            value = bodies()['create_case_set']
            value['cases'][0].update(change)
            await self.invalid('create_case_set', value)
        duplicated = bodies()['create_case_set']
        duplicated['cases'].append(dict(duplicated['cases'][0], id='case-2'))
        await self.invalid('create_case_set', duplicated)

    async def test_answer_size_follows_the_canonical_asset_limit(self):
        from improvement_blobs import MAX_ASSET_BYTES

        value = bodies()['create_case_set']
        value['cases'][0]['answer'] = 'a' * MAX_ASSET_BYTES
        await self.invalid('create_case_set', value)

    # contracts

    async def test_structural_checker_configs_are_closed_and_bounded(self):
        for kind, config in (
            ('file_exists', {'path': 'answer.json'}),
            ('file_contains', {'path': 'answer.json', 'min_chars': 1, 'must_contain': ['value']}),
            ('json_keys', {'path': 'answer.json', 'keys': ['value']}),
        ):
            value = contract()
            value['criteria'][0].update(kind=kind, config=config)
            self.assertEqual(await self.parse('create_contract', value), value)
        for change in (
            {'kind': 'file_contains', 'config': {'path': 'answer.json', 'min_chars': True}},
            {'kind': 'json_keys', 'config': {'path': 'answer.json', 'keys': ['x'] * 21}},
            {'kind': 'file_exists', 'config': {'path': '../escape'}},
            {'kind': 'owner_confirm', 'config': {'target': 'file'}},
            {'kind': 'file_exists', 'config': {'path': 'answer.json', 'command': 'forbidden'}},
        ):
            value = contract()
            value['criteria'][0].update(change)
            await self.invalid('create_contract', value)

    async def test_host_checker_pins_come_from_the_host_and_never_run(self):
        from improvement_evaluation import EVALUATOR_PIN

        value = contract()
        value['criteria'][1].update(kind='host_checker', config={'checker_id': 'fixture'})
        public = await self.parse('create_contract', value)

        def must_not_run(*_args):
            self.fail('checker executed during parsing')

        registry = {'fixture': {'version': '1', 'hash': 'a' * 64, 'check': must_not_run}}
        projected = R.project_contract(public, checker_registry=registry)
        self.assertEqual(projected['evaluator'], EVALUATOR_PIN)
        self.assertEqual(projected['output_hash_policy'], 'raw_sha256')
        self.assertEqual(
            projected['criteria'][1]['config'],
            {'checker_id': 'fixture', 'version': '1', 'hash': 'a' * 64},
        )
        self.assertNotIn('event_key', projected)
        forged_pin = {'checker_id': 'fixture', 'version': 'forged', 'hash': 'b' * 64}
        for kind in ('host_checker', 'command_ok'):
            value['criteria'][1].update(kind=kind, config=forged_pin)
            await self.invalid('create_contract', value)
        with self.assertRaises(R.TrialRequestError) as caught:
            R.project_contract(public, checker_registry={})
        self.assertEqual(str(caught.exception), 'trial_checker_unavailable')

    async def test_host_owned_contract_fields_cannot_be_supplied(self):
        forged_metric = dict(criterion_id='shape', direction='higher', aggregation='all_pass')
        for change in (
            {'version': 1},
            {'evaluator': {}},
            {'output_hash_policy': 'raw_sha256'},
            {'primary_metric': forged_metric},
        ):
            value = contract()
            value.update(change)
            await self.invalid('create_contract', value)


if __name__ == '__main__':
    unittest.main()
