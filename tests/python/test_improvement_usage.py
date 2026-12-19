"""Trial usage flows through the existing event log, usage index and call ledger.

Nothing here invents a Team bill: every number checked comes from the same pipeline the rest of
NAOTA uses. The operation usage suite borrows `execution` and `ImprovementUsageTests.setUp`
(with its `root`) from this module, so those names stay.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import importlib.util
import json
import sqlite3
import os
import tempfile
import time
import unittest
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import patch

# Point every state and log folder at scratch space before the usage modules are imported.
SCRATCH = Path(tempfile.mkdtemp(prefix='improvement-usage-'))
for env_name, child in (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_CLAUDE_PROJECTS_DIR', 'empty-claude'),
    ('NAOTA_CODEX_SESSIONS_DIR', 'empty-codex'),
):
    os.environ[env_name] = str(SCRATCH / child)

import turn_context as TC
import usage_store as US
import usage_index as UI
import resonance_store as RS
import quota_scheduler as QS
from agent_ledger import CallLedger


def optional_module(name):
    return importlib.import_module(name) if importlib.util.find_spec(name) else None


IU = optional_module('improvement_usage')
IT = optional_module('improvement_telemetry')

PROVIDER = 'anthropic-cli'
MODEL = 'unpriced-selected-model'
BRAIN = 'brain-a'
NO_LEDGER = 'Raw native telemetry is not bound to the host ledger'
UNBOUND = 'trial_usage_call_unbound'
UTC = timezone.utc


def execution(trial='trial-1', **changes):
    identity = dict(
        experiment_id='experiment-1',
        trial_id=trial,
        case_id='case-1',
        variant='baseline',
        repeat=1,
        attempt=1,
        execution_id=f'improvement_trial:{trial}',
        role='solver',
        purpose='improve_probe',
        learning_origin='trial',
    )
    identity.update(changes)
    return identity


def tokens(tokens_in, tokens_out, cache_read=0, cache_create=0):
    """A usage block in the shape Claude reports it."""
    return {
        'input_tokens': tokens_in,
        'output_tokens': tokens_out,
        'cache_read_input_tokens': cache_read,
        'cache_creation_input_tokens': cache_create,
    }


def claude_log_line(session, request, usage, cwd):
    """One assistant line of a raw Claude CLI session log."""
    entry = {
        'type': 'assistant',
        'entrypoint': 'sdk-cli',
        'isSidechain': False,
        'sessionId': session,
        'cwd': cwd,
        'timestamp': datetime.now(UTC).isoformat(),
        'message': {'id': request, 'model': MODEL, 'usage': usage},
    }
    return json.dumps(entry) + '\n'


def index_row(request, tokens_in, tokens_out, session, source):
    """A raw usage row as the index would have parsed it from a CLI log."""
    return dict(
        provider='claude',
        source=source,
        activity='background',
        model=MODEL,
        project='synthetic-trial',
        day=US._today(),
        ts=int(time.time()),
        input=tokens_in,
        output=tokens_out,
        cache_read=0,
        cache_create=0,
        turns=1,
        request_id=request,
        session_id=session,
    )


def insert_index_rows(file_key, rows):
    connection = UI._connect()
    try:
        UI._insert_events(connection, file_key, rows)
        connection.commit()
    finally:
        connection.close()


def index_scalar(sql):
    connection = UI._connect()
    try:
        return connection.execute(sql).fetchone()[0]
    finally:
        connection.close()


def tpm(**window):
    return QS.used(PROVIDER, MODEL, **window)


def claude_kpi():
    return UI.summary('today', provider='claude')['kpi']


def improvement_coverage():
    return UI.summary('today')['coverage']['improvement']['status']


def at_time(seconds):
    return patch('time.time', return_value=seconds)


def feed(recorder, events, *, first=1):
    for sequence, event in enumerate(events, first):
        recorder.observe(event, sequence=sequence)


class ExecutionMetadataTests(unittest.TestCase):
    def test_trial_identity_has_no_team_and_loses_prompt_and_secret_fields(self):
        identity = execution()
        noisy = dict(identity, prompt='private', api_key='private')
        self.assertEqual(TC.execution_metadata(noisy), identity)
        self.assertNotIn('team_id', identity)
        bound = TC.bind(TC.make('improvement', execution=identity))
        try:

            async def read_from_worker_thread():
                return await asyncio.to_thread(TC.current)

            seen = asyncio.run(read_from_worker_thread())
            self.assertEqual(seen['execution'], identity)
            seen['execution']['trial_id'] = 'caller-mutation'
            self.assertEqual(TC.current()['execution'], identity)
        finally:
            TC.reset(bound)

    def test_incomplete_or_malformed_trial_identity_is_dropped(self):
        for changes in (
            {'attempt': True},
            {'repeat': 0},
            {'learning_origin': 'production'},
            {'trial_id': '../outside'},
            {'execution_id': 'unrelated-execution'},
            {'purpose': 'reply'},
            {'team_id': 'invented-team'},
            {'case_id': None},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(TC.execution_metadata(execution(**changes)))


class ImprovementUsageTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IU, 'Improvement views are not bound to the existing usage pipeline')
        self.root = Path(tempfile.mkdtemp(prefix='case-', dir=SCRATCH))
        events_file = self.root / 'events.jsonl'
        redirects = (
            patch.object(US, '_PATH', self.root / 'usage.json'),
            patch.object(US, '_EVENTS_PATH', events_file),
            patch.object(US, '_TELEMETRY_ERRORS', {}),
            patch.object(UI, '_EVENTS_PATH', events_file),
            patch.object(UI, 'DB_PATH', self.root / 'usage-index.db'),
            patch.object(UI, '_claude_dir', return_value=str(self.root / 'raw-claude')),
            patch.object(UI, '_codex_dir', return_value=str(self.root / 'empty-codex')),
        )
        for redirect in redirects:
            redirect.start()
            self.addCleanup(redirect.stop)
        QS.reset()
        self.addCleanup(QS.reset)

    # helpers; other suites only rely on setUp and root

    def record(self, tin=100, tout=15, **changes):
        cost = changes.pop('cost', None)
        identity = changes.pop('execution', execution())
        US.record(
            PROVIDER,
            MODEL,
            tin,
            tout,
            cost=cost,
            execution=identity,
            source_id='improvement-native',
            **changes,
        )

    def summary(self, trial='trial-1'):
        return IU.trial_usage('experiment-1', trial)

    def totals(self, trial='trial-1'):
        view = self.summary(trial)
        return view['tokens_in'], view['tokens_out'], view['requests']

    def raw_request(self, sid, rid, tin, tout, read=0, create=0):
        log = self.root / 'raw-claude' / 'project' / f'{sid}.jsonl'
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open('a', encoding='utf-8') as stream:
            stream.write(
                claude_log_line(sid, rid, tokens(tin, tout, read, create), str(log.parent))
            )
        return log

    def ledger(self):
        return CallLedger(RS.GoalStore(self.root / 'resonance.sqlite3'))

    def recorder(self, ledger, call):
        return IT.NativeUsageRecorder(
            ledger, call, execution(), brain_id=BRAIN, provider=PROVIDER, model=MODEL
        )

    def native_recorder(self, *, marked=True):
        self.assertIsNotNone(IT, NO_LEDGER)
        ledger = self.ledger()
        call = ledger.reserve(
            purpose='improve_probe',
            reason_ref='improvement_trial:trial-1',
            brain_id=BRAIN,
            context_ref='improvement:experiment-1',
            mirror_ref='improvement_trial:trial-1',
            obligation=True,
        )
        if marked:
            ledger.mark_engine(call, PROVIDER, MODEL)
        return self.recorder(ledger, call), ledger, call

    # binding a native recorder to the ledger

    def test_recorder_needs_a_ledger_call_that_reached_the_engine(self):
        self.assertIsNotNone(IT, NO_LEDGER)
        with self.assertRaisesRegex(ValueError, UNBOUND):
            self.native_recorder(marked=False)
        self.assertFalse(US._EVENTS_PATH.exists())

    def test_recorder_refuses_another_brain_engine_or_attempt(self):
        _, ledger, call = self.native_recorder()
        for changes in (
            {'brain_id': 'other-brain'},
            {'provider': 'openai'},
            {'model': 'other-model'},
            {'execution': execution(attempt=2)},
            {'execution': execution('other-trial')},
        ):
            arguments = dict(execution=execution(), brain_id=BRAIN, provider=PROVIDER, model=MODEL)
            arguments.update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, UNBOUND):
                IT.NativeUsageRecorder(ledger, call, **arguments)
        self.assertFalse(US._EVENTS_PATH.exists())

    # native telemetry from the SDK profile

    def test_sdk_profile_events_land_in_shared_usage_once(self):
        from claude_agent_sdk import AssistantMessage, SystemMessage, ResultMessage
        from improvement_claude import TrialProfile
        from improvement_sandbox import FixtureBroker

        recorder, ledger, call = self.native_recorder()
        pin = dict(
            provider=PROVIDER,
            model=MODEL,
            reasoning='medium',
            cli_path='unused-test-path',
            sdk_version='0.2.116',
        )
        profile = TrialProfile(pin, FixtureBroker([], 'e' * 64), 'Pinned instructions')

        def assistant(request, usage):
            return AssistantMessage(
                [], MODEL, message_id=request, usage=usage, session_id='sdk-session'
            )

        first_request = tokens(20, 5, 50, 10)
        messages = [
            SystemMessage(
                'init', {'session_id': 'sdk-session', 'tools': ['mcp__fixture__fixture_read']}
            ),
            assistant('request-a', first_request),
            # The same request reported twice must still count once.
            assistant('request-a', first_request),
            assistant('request-b', tokens(30, 5, 60, 30)),
            ResultMessage(
                'success',
                0,
                0,
                False,
                2,
                'sdk-session',
                result='Output',
                total_cost_usd=0.25,
                usage=tokens(50, 10, 110, 40),
            ),
        ]
        sequence = 0
        for message in messages:
            for event in profile.observe(message):
                sequence += 1
                recorder.observe(event, sequence=sequence)
        recorder.finish('completed')

        self.assertEqual(self.totals(), (200, 10, 2))
        self.assertEqual(self.summary()['money']['subscription_equivalent_usd'], 0.25)
        self.assertEqual(US.summary()['today']['total']['in'], 200)
        self.assertEqual(tpm(), 210)
        stored_call = ledger.get(call)
        self.assertEqual(stored_call['status'], 'running')
        self.assertIsNone(stored_call['tokens_in'])
        UI.refresh()
        self.assertEqual(claude_kpi()['input'], 50)
        self.assertEqual(claude_kpi()['cache_read'], 110)

    def test_missing_cache_fields_keep_input_unknown_and_identity_is_the_hosts(self):
        recorder, _, _ = self.native_recorder()
        feed(
            recorder,
            [
                {
                    'type': 'usage',
                    'session_id': 'native-session',
                    'cost_usd': None,
                    'usage': {'input_tokens': 100, 'output_tokens': 5},
                    'execution': execution('forged-trial'),
                },
                {'type': 'artifact', 'content': '{"type":"usage","usage":{"input_tokens":999}}'},
            ],
        )
        recorder.finish('interrupted')
        view = self.summary()
        self.assertIsNone(view['tokens_in'])
        self.assertEqual(view['tokens_out'], 5)
        self.assertFalse(view['coverage']['tokens_complete'])
        self.assertIsNone(self.summary('forged-trial')['tokens_in'])
        self.assertEqual(tpm(), 5)

    def test_session_drift_and_lost_telemetry_never_look_complete(self):
        recorder, _, _ = self.native_recorder()
        recorder.observe(
            {'type': 'native_system', 'subtype': 'init', 'data': {'session_id': 'first'}},
            sequence=1,
        )
        with self.assertRaisesRegex(ValueError, 'trial_native_session_mismatch'):
            recorder.observe({'type': 'usage', 'session_id': 'other', 'usage': {}}, sequence=2)
        observation = {
            'type': 'observation',
            'session_id': 'first',
            'message_id': 'request-a',
            'usage': tokens(100, 10),
        }
        with patch.object(US, '_append_event', side_effect=OSError('unavailable')):
            recorder.observe(observation, sequence=3)
        self.assertEqual(tpm(), 110)
        recorder.finish('interrupted')
        US._TELEMETRY_ERRORS.clear()
        coverage = self.summary()['coverage']
        self.assertFalse(coverage['tokens_complete'])
        self.assertGreater(coverage['telemetry_errors'], 0)

    def test_a_recovered_recorder_keeps_the_summary_and_request_scope(self):
        recorder, ledger, call = self.native_recorder()
        per_request = tokens(100, 10)
        session = 'recovered-session'
        feed(
            recorder,
            [
                {
                    'type': 'observation',
                    'session_id': session,
                    'message_id': 'first',
                    'usage': per_request,
                },
                {
                    'type': 'usage',
                    'session_id': session,
                    'cost_usd': 0.5,
                    'usage': dict(per_request, input_tokens=200, output_tokens=20),
                },
            ],
        )
        recorder.finish('completed')
        successor = self.recorder(ledger, call)
        late = {
            'type': 'observation',
            'session_id': session,
            'message_id': 'late',
            'usage': per_request,
        }
        successor.observe(late, sequence=3)
        successor.finish('completed')
        self.assertEqual(self.totals(), (200, 20, 2))
        self.assertTrue(self.summary()['coverage']['tokens_complete'])

    def test_unidentified_request_or_bad_counts_never_prove_complete_usage(self):
        recorder, _, _ = self.native_recorder()
        malformed = {
            'input_tokens': True,
            'output_tokens': '5',
            'cache_read_input_tokens': 0,
            'cache_creation_input_tokens': -1,
        }
        recorder.observe(
            {
                'type': 'observation',
                'session_id': 'native-session',
                'message_id': None,
                'usage': malformed,
            },
            sequence=1,
        )
        recorder.finish('completed')
        for unknown in self.totals():
            self.assertIsNone(unknown)
        self.assertFalse(self.summary()['coverage']['tokens_complete'])

    def test_request_without_an_id_stays_partial_even_when_the_summary_matches(self):
        recorder, _, _ = self.native_recorder()
        usage = tokens(100, 10)
        feed(
            recorder,
            [
                {'type': 'observation', 'message_id': None, 'usage': usage},
                {'type': 'usage', 'usage': usage, 'cost_usd': 0.25},
            ],
        )
        recorder.finish('completed')
        self.assertIsNone(self.summary()['requests'])
        self.assertFalse(self.summary()['coverage']['tokens_complete'])
        UI.refresh()
        self.assertEqual(improvement_coverage(), 'partial')

    def test_a_late_summary_completes_usage_without_wiping_it(self):
        recorder, ledger, call = self.native_recorder()
        usage = tokens(100, 10)
        recorder.observe(
            {'type': 'observation', 'message_id': 'request-a', 'usage': usage}, sequence=1
        )
        recorder.finish('interrupted')
        self.assertFalse(self.summary()['coverage']['tokens_complete'])
        successor = self.recorder(ledger, call)
        successor.observe({'type': 'usage', 'usage': usage, 'cost_usd': 0.25}, sequence=2)
        successor.finish('completed')
        self.assertEqual(self.summary()['requests'], 1)
        self.assertTrue(self.summary()['coverage']['tokens_complete'])
        self.assertEqual(tpm(), 110)

    # summaries, per-request details and raw CLI logs

    def test_summary_plus_late_requests_count_once_and_unknown_money_stays_unknown(self):
        self.record(300, 30, event_kind='cli_fallback', event_id='summary')
        self.assertIsNone(self.summary()['requests'])
        for request_id, tin in (('msg-1', 100), ('msg-2', 200), ('msg-1', 100)):
            self.record(
                tin, 15, event_kind='cli_detail', event_id=request_id, request_id=request_id
            )
        self.assertEqual(self.totals(), (300, 30, 2))
        view = self.summary()
        self.assertIsNone(view['money']['reported_usd'])
        self.assertIsNone(view['money']['subscription_equivalent_usd'])
        self.assertFalse(view['coverage']['money_complete'])
        self.assertEqual(US.summary()['today']['total']['in'], 300)

    def test_a_request_seen_by_the_sdk_and_in_raw_logs_counts_once(self):
        identity = execution(cli_session_id='native-session', cli_session_new=True)
        self.record(300, 30, execution=identity, event_kind='cli_fallback', event_id='summary')
        requests = (('msg-1', 100), ('msg-2', 200))
        for request_id, tin in requests:
            self.record(
                tin,
                15,
                execution=identity,
                event_kind='cli_detail',
                event_id=request_id,
                request_id=request_id,
            )
        insert_index_rows(
            'synthetic-native-raw',
            [
                index_row(request_id, tin, 15, 'native-session', 'synthetic-native')
                for request_id, tin in requests
            ],
        )
        view = self.summary()
        self.assertEqual((view['tokens_in'], view['requests']), (300, 2))
        self.assertTrue(view['coverage']['requests_complete'])

    def test_unknown_usage_differs_from_an_observed_zero(self):
        self.record(
            None, None, event_kind='execution', event_id='interrupted', status='interrupted'
        )
        self.assertIsNone(self.summary()['tokens_in'])
        self.assertEqual(self.summary()['coverage']['unobserved_attempts'], 1)
        self.record(
            0,
            0,
            cost=0.0,
            execution=execution('zero'),
            event_kind='cli_fallback',
            event_id='observed-zero',
        )
        self.assertEqual(self.summary('zero')['tokens_in'], 0)
        self.assertEqual(self.summary('zero')['money']['subscription_equivalent_usd'], 0.0)

    def test_without_a_summary_late_raw_requests_are_still_deduplicated(self):
        session = 'interrupted-session'
        identity = execution(cli_session_id=session, cli_session_new=True)
        self.record(
            100, 10, execution=identity, event_kind='cli_detail', event_id='sdk', request_id='msg-1'
        )
        insert_index_rows(
            'synthetic-interrupted-raw',
            [
                index_row('msg-1', 100, 10, session, 'synthetic'),
                index_row('msg-2', 200, 20, session, 'synthetic'),
            ],
        )
        self.assertEqual(self.totals(), (300, 30, 2))

    def test_an_unknown_request_is_not_hidden_by_known_ones_matching_the_summary(self):
        self.record(100, 10, event_kind='cli_fallback', event_id='summary')
        self.record(100, 10, event_kind='cli_detail', event_id='known', request_id='known')
        self.record(None, None, event_kind='cli_detail', event_id='unknown', request_id='unknown')
        self.assertIsNone(self.summary()['requests'])
        self.assertFalse(self.summary()['coverage']['tokens_complete'])

    def test_an_unknown_summary_keeps_the_known_request_usage(self):
        self.record(100, 10, event_kind='cli_detail', event_id='known', request_id='known')
        self.record(None, None, event_kind='cli_fallback', event_id='unknown-summary')
        tokens_in, tokens_out, _requests = self.totals()
        self.assertEqual((tokens_in, tokens_out), (100, 10))
        self.assertFalse(self.summary()['coverage']['tokens_complete'])
        UI.refresh()
        self.assertEqual(claude_kpi()['input'], 100)
        self.assertEqual(improvement_coverage(), 'partial')

    def test_late_raw_cache_details_only_replace_the_matching_trial_usage(self):
        UI.refresh()
        identity = execution(cli_session_id='cache-session', cli_session_new=True)
        self.record(
            300,
            30,
            execution=identity,
            cache_read=60,
            cache_create=20,
            event_kind='cli_fallback',
            event_id='summary',
        )
        self.raw_request('unrelated-session', 'chat', 50, 5)
        for arrival in (None, ('msg-1', 60, 15, 30, 10), ('msg-2', 160, 15, 30, 10)):
            if arrival:
                self.raw_request('cache-session', *arrival)
            for _refresh in range(2):
                UI.refresh()
                kpi = claude_kpi()
                observed = (kpi['input'], kpi['output'], kpi['cache_read'], kpi['cache_create'])
                self.assertEqual(observed, (270, 35, 60, 20))
                self.assertEqual(index_scalar('SELECT SUM(tokens) FROM file_hourly'), 385)

    def test_detail_only_usage_stays_in_the_index_before_and_after_raw_logs(self):
        UI.refresh()
        identity = execution(cli_session_id='detail-session', cli_session_new=True)
        for event_id in ('sdk-a', 'sdk-replay'):
            self.record(
                100,
                10,
                execution=identity,
                event_kind='cli_detail',
                event_id=event_id,
                request_id='request-a',
            )
        for raw_has_arrived in (False, True):
            if raw_has_arrived:
                self.raw_request('detail-session', 'request-a', 100, 10)
            UI.refresh()
            self.assertEqual(claude_kpi()['input'], 100)

    def test_a_cache_summary_that_conflicts_is_partial_never_negative(self):
        UI.refresh()
        identity = execution(cli_session_id='conflict-session', cli_session_new=True)
        self.record(100, 10, execution=identity, event_kind='cli_fallback', event_id='summary')
        self.raw_request('conflict-session', 'request-a', 20, 10, 80, 0)
        UI.refresh()
        claude = UI.summary('today', provider='claude')
        self.assertEqual(claude['kpi']['input'], 20)
        self.assertEqual(claude['coverage']['improvement']['status'], 'partial')

    def test_a_session_shared_by_two_experiments_is_credited_to_neither(self):
        shared = dict(cli_session_id='colliding-session', cli_session_new=True)
        for identity in (
            execution(**shared),
            execution('other-trial', experiment_id='other-experiment', **shared),
        ):
            self.record(300, 30, execution=identity, event_kind='cli_fallback', event_id='summary')
        self.raw_request('colliding-session', 'one-request', 300, 30)
        UI.refresh()
        view = self.summary()
        self.assertIsNone(view['requests'])
        self.assertFalse(view['coverage']['requests_complete'])
        self.assertEqual(improvement_coverage(), 'partial')

    # legacy daily totals and the shared tokens-per-minute window

    def test_replays_and_corrections_move_daily_totals_and_tpm_once(self):
        with at_time(1000):
            for event_id in ('sdk', 'sdk-replay'):
                self.record(
                    100, 10, event_kind='cli_detail', event_id=event_id, request_id='request-a'
                )
        self.assertEqual(US.summary()['today']['total']['in'], 100)
        self.assertEqual(tpm(now=1001), 110)
        with at_time(1010):
            for _replay in range(2):
                self.record(300, 30, event_kind='cli_fallback', event_id='summary')
        self.assertEqual(US.summary()['today']['total']['in'], 300)
        self.assertEqual(tpm(now=1011), 330)
        with at_time(1020):
            self.record(
                200, 20, event_kind='cli_detail', event_id='second-sdk', request_id='request-b'
            )
        self.assertEqual(US.summary()['today']['total']['in'], 300)
        self.assertEqual(tpm(now=1021), 330)

    def test_a_summary_correction_does_not_make_old_usage_recent(self):
        for moment, tin, tout in ((1000, 300, 30), (1050, 250, 25)):
            with at_time(moment):
                self.record(tin, tout, event_kind='cli_fallback', event_id='summary')
        self.assertEqual(US.summary()['today']['total']['in'], 250)
        self.assertEqual(tpm(now=1051), 275)
        self.assertEqual(tpm(now=1061), 0)

    def test_a_partial_summary_still_adds_its_known_side_to_tpm(self):
        for tin, tout, _expected in ((100, None, 100), (None, 20, 20)):
            with self.subTest(tin=tin, tout=tout):
                trial = 'partial-input' if tin else 'partial-output'
                with at_time(1000):
                    self.record(
                        tin,
                        tout,
                        execution=execution(trial),
                        event_kind='cli_fallback',
                        event_id='summary',
                    )
                self.assertFalse(self.summary(trial)['coverage']['tokens_complete'])
        self.assertEqual(tpm(now=1001), 120)

    def test_corrected_replays_stay_in_their_original_day_and_hour(self):
        UI.refresh()
        self.record(100, 10, event_kind='cli_fallback', event_id='summary')
        self.record(
            100,
            10,
            execution=execution('request-only'),
            event_kind='cli_detail',
            event_id='sdk-event-a',
            request_id='same-provider-request',
        )
        log = UI._EVENTS_PATH
        events = [json.loads(line) for line in log.read_text().splitlines()]
        original_ts = datetime(2026, 10, 20, 18, tzinfo=UTC).timestamp()
        for event in events:
            event.update(day='2026-10-21', ts=original_ts)
        log.write_text(''.join(json.dumps(event) + '\n' for event in events))
        UI.refresh()
        with log.open('a') as stream:
            for event in events:
                event.update(day='2026-10-22', ts=original_ts + 86400, **{'in': 120, 'out': 12})
                if event['event_kind'] == 'cli_detail':
                    event['event_id'] = 'sdk-event-b'
                stream.write(json.dumps(event) + '\n')
        UI.refresh()
        for day, expected_input in ((21, 240), (22, 0)):
            on_day = UI.summary('today', today=datetime(2026, 10, day).date())
            self.assertEqual(on_day['kpi']['input'], expected_input)
        connection = UI._connect()
        try:
            days = connection.execute(
                'SELECT DISTINCT substr(hour,1,10) FROM file_hourly'
            ).fetchall()
            self.assertEqual(days, [('2026-10-21',)])
        finally:
            connection.close()

    def test_an_old_attempt_replayed_later_survives_retention_without_refreshing_tpm(self):
        old = datetime(2026, 1, 1, tzinfo=UTC)
        recent = datetime(2026, 2, 3, tzinfo=UTC)

        def living_at(moment):
            return (
                patch.object(US.localefmt, 'now', return_value=moment),
                at_time(moment.timestamp()),
            )

        clock, wall = living_at(old)
        with clock, wall:
            self.record(100, 10, event_kind='cli_fallback', event_id='old-summary')
        clock, wall = living_at(recent)
        with clock, wall:
            self.record(
                100,
                10,
                execution=execution('recent-trial'),
                event_kind='cli_fallback',
                event_id='recent-summary',
            )
            US.record(
                'deepseek',
                'unknown',
                5,
                0,
                execution={'team_id': 'team', 'turn_id': 'turn', 'attempt': 1},
                event_id='other-team',
            )
            self.record(120, 12, event_kind='cli_fallback', event_id='old-summary')
            self.assertEqual(US.summary()['all_time']['total']['in'], 225)
            self.assertEqual(tpm(now=recent.timestamp()), 110)

    def test_an_old_index_cursor_backfills_trial_ids_without_other_scopes(self):
        self.record(100, 15, event_kind='cli_detail', event_id='first-request')
        legacy_db = sqlite3.connect(UI.DB_PATH)
        try:
            legacy_db.execute(
                'CREATE TABLE usage_observations(event_key TEXT PRIMARY KEY,team_id TEXT,task_id TEXT,payload TEXT)'
            )
            legacy_db.execute(
                'CREATE TABLE files_seen(path TEXT PRIMARY KEY,size INTEGER,mtime REAL,offset INTEGER DEFAULT 0)'
            )
            cursor_key = f'__execution_events_v1__:{UI._EVENTS_PATH}'
            legacy_db.execute(
                'INSERT INTO files_seen VALUES(?,?,?,?)',
                (cursor_key, 0, 0, UI._EVENTS_PATH.stat().st_size),
            )
            legacy_db.commit()
        finally:
            legacy_db.close()
        self.record(
            999,
            1,
            execution=execution('other', experiment_id='another-experiment'),
            event_kind='cli_detail',
            event_id='other-request',
        )
        rows, _details = UI.improvement_events('experiment-1', 'trial-1')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['execution']['trial_id'], 'trial-1')
        self.assertNotIn('team_id', rows[0]['execution'])
        self.assertEqual(UI.execution_events('invented-team'), ([], []))

    def test_telemetry_errors_are_scoped_and_a_stored_error_is_not_zero_usage(self):
        US.note_telemetry_error(execution())
        self.assertEqual(US.improvement_telemetry_errors('experiment-1', 'trial-1'), 1)
        self.assertEqual(US.telemetry_errors('experiment-1'), 0)
        self.record(
            None,
            None,
            event_kind='execution',
            event_id='lost-observation',
            telemetry_errors=1,
            status='interrupted',
        )
        US._TELEMETRY_ERRORS.clear()
        view = self.summary()
        self.assertIsNone(view['tokens_in'])
        self.assertEqual(view['coverage']['telemetry_errors'], 1)

    def test_trial_summary_sits_beside_other_chat_logs_in_daily_and_hourly_usage(self):
        UI.refresh()
        identity = execution(cli_session_id='trial-session', cli_session_new=True)
        self.record(
            300, 30, execution=identity, event_kind='cli_fallback', event_id='trial-summary'
        )
        chat_log = self.root / 'raw-claude' / 'project' / 'chat.jsonl'
        chat_log.parent.mkdir(parents=True)
        chat_log.write_text(
            claude_log_line('unrelated-chat', 'chat-request', tokens(50, 5), str(chat_log.parent))
        )
        UI.refresh()
        self.assertEqual(self.summary()['tokens_in'], 300)
        self.assertEqual(claude_kpi()['input'], 350)
        claude_hourly = index_scalar("SELECT SUM(tokens) FROM file_hourly WHERE provider='claude'")
        self.assertEqual(claude_hourly, 385)

    def test_the_call_mirror_survives_stale_reconciliation_and_no_usage_is_unknown(self):
        goals = RS.GoalStore(self.root / 'resonance.sqlite3')
        ledger = CallLedger(goals)
        call = ledger.reserve(
            purpose='improve_probe',
            reason_ref='improvement_trial:trial-1',
            brain_id=BRAIN,
            context_ref='improvement:experiment-1',
            mirror_ref='improvement_trial:trial-1',
            obligation=True,
            now=100,
        )
        self.assertIsNotNone(call)
        self.assertTrue(ledger.mark_engine(call, PROVIDER, MODEL, now=101))
        ledger.reconcile_stale(now=10000)
        self.assertEqual(ledger.get(call)['status'], 'running')
        self.assertFalse(ledger.refund(call))
        view = self.summary()
        self.assertIsNone(view['tokens_in'])
        self.assertEqual(view['coverage']['unobserved_attempts'], 1)
        self.assertFalse((self.root / 'team.sqlite3').exists())
        with goals._conn() as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM goals').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
