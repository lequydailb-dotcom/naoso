"""Team usage figures, computed from real files and a real index, with fake providers.

Every case writes usage exactly as an engine would and reads it back through
`team_usage.task_usage` or `team_usage.team_usage`, so the numbers on a team card are verified
from end to end: retries and replays, unknown kept apart from zero, CLI totals superseded by
details that arrive later, turn context carried across threads, and host turns that fail yet
still spent tokens. No model is ever called.
"""

from _paths import SERVER  # noqa: F401
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='team-quality-usage-'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH)
os.environ['NAOTA_CLAUDE_PROJECTS_DIR'] = str(SCRATCH / 'claude')
os.environ['NAOTA_CODEX_SESSIONS_DIR'] = str(SCRATCH / 'codex')
os.environ['NAOTA_NO_REAL_TEAM_ENGINE'] = '1'

import usage_store
import usage_index
import turn_context
import team_usage

CLI_SPEC = {'provider': 'anthropic-cli', 'model': 'claude-sonnet-5', 'note': ''}
CLI_MODEL = 'claude-sonnet-5'
TEAM_ID = 'team-1'
TASK_ID = 'task-1'


async def _engine_started(*args):
    return None


def host_request(task_id, turn_id, **extra):
    """What the team runner passes a host engine for a single text turn."""
    return dict(
        team_id=TEAM_ID,
        task_id=task_id,
        turn_id=turn_id,
        system='system',
        prompt='prompt',
        tool_turn=False,
        engine_started=_engine_started,
        **extra,
    )


@contextmanager
def host_engine(fake, *more_patches):
    """Make main._team_engine_for hand back `fake` for agent 'one', on the CLI spec."""
    import main
    import team_engine

    with (
        patch.object(main, '_team_agent_info', return_value={'slug': 'one'}),
        patch.object(team_engine, 'choose_spec', return_value=CLI_SPEC),
        patch.object(team_engine, 'build', return_value=fake),
    ):
        for started in more_patches:
            started.start()
        try:
            yield main
        finally:
            for started in reversed(more_patches):
                started.stop()


class ScriptedCli:
    """A host CLI engine that is always available and plays back a fixed list of events."""

    model = CLI_MODEL

    def __init__(self, events):
        self.events = events

    def is_available(self):
        return True

    async def query(self, prompt):
        for item in self.events:
            yield item


class FakeAsyncClient:
    """The async-context part of httpx.AsyncClient; subclasses add post/stream."""

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def drain_query(api_engine, prompt):
    """Run api_engine.query(prompt) to the end and return every event it produced."""

    async def gather():
        return [item async for item in api_engine.query(prompt)]

    return asyncio.run(gather())


def as_sse(result):
    """Re-express a JSON chat completion as the streamed chunks a tool-loop round consumes."""
    message = result['choices'][0]['message']
    if message.get('content'):
        delta = {'content': message['content']}
    else:
        calls = message.get('tool_calls') or []
        delta = {'tool_calls': [dict(call, index=position) for position, call in enumerate(calls)]}
    chunks = [
        {'id': result['id'], 'choices': [{'index': 0, 'delta': delta}]},
        {'id': result['id'], 'choices': [], 'usage': result['usage']},
    ]
    return ''.join(f'data: {json.dumps(chunk)}\n\n' for chunk in chunks) + 'data: [DONE]\n\n'


class TeamUsageProjection(unittest.TestCase):
    def setUp(self):
        self.case_dir = Path(tempfile.mkdtemp(dir=SCRATCH))
        events_path = self.case_dir / 'events.jsonl'
        self.patches = [
            patch.object(usage_store, '_PATH', self.case_dir / 'usage.json'),
            patch.object(usage_store, '_TELEMETRY_ERRORS', {}),
            patch.object(usage_store, '_EVENTS_PATH', events_path),
            patch.object(usage_index, '_EVENTS_PATH', events_path),
            patch.object(usage_index, 'DB_PATH', self.case_dir / 'index.db'),
        ]
        for started in self.patches:
            started.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(self.patches)])

    # Building blocks

    def execution_for(self, turn='turn-1', **fields):
        return dict(
            team_id=TEAM_ID,
            task_id=TASK_ID,
            step_id='step-1',
            turn_id=turn,
            execution_id=turn,
            attempt=1,
            role='work',
            job_revision=1,
            **fields,
        )

    def record_api(self, tokens_in=100, tokens_out=20, **fields):
        execution = fields.pop('execution', self.execution_for())
        usage_store.record(
            'deepseek', 'deepseek-flash', tokens_in, tokens_out, execution=execution, **fields
        )

    def record_cli_usage(self, tokens_in, tokens_out, execution, kind, **fields):
        usage_store.record(
            'anthropic-cli',
            CLI_MODEL,
            tokens_in,
            tokens_out,
            execution=execution,
            event_kind=kind,
            **fields,
        )

    def task_totals(self):
        return team_usage.task_usage(TEAM_ID, TASK_ID)

    def team_row(self):
        return {'team_id': TEAM_ID, 'brain_id': str(self.case_dir), 'session_id': ''}

    @contextmanager
    def inside_team_turn(self):
        bound = turn_context.bind(turn_context.make('team', execution=self.execution_for()))
        try:
            yield
        finally:
            turn_context.reset(bound)

    # How requests are counted

    def test_retries_count_once_and_replays_never(self):
        self.record_api(event_id='request-a')
        self.record_api(tokens_in=50, event_id='request-b')
        self.record_api(event_id='request-a')
        self.record_api(event_id='request-a', execution=self.execution_for('turn-2'))
        totals = self.task_totals()
        self.assertEqual((totals['attempts'], totals['requests'], totals['tokens_in']), (2, 3, 250))
        self.assertEqual(totals['cost_behavior'], 'observe_only')
        self.assertEqual(totals['roles']['work']['requests'], 3)
        usage_index.refresh()
        self.assertEqual(self.task_totals()['tokens_in'], 250)
        self.assertEqual(usage_store.summary()['today']['total']['in'], 250)
        self.assertEqual(usage_index.summary('today', provider='api')['kpi']['input'], 250)

    def test_money_keeps_unknown_zero_and_plan_value_apart(self):
        self.record_api(cost=0.0, event_id='reported-zero')
        usage_store.record(
            'openai', 'unknown-model', 10, 5, execution=self.execution_for(), event_id='unknown'
        )
        self.record_cli_usage(
            20, 10, self.execution_for('cli'), 'cli_fallback', cost=3.0, event_id='fallback'
        )
        money = self.task_totals()['money']
        self.assertEqual(money['reported_usd'], 0.0)
        self.assertIsNone(money['estimated_usd'])
        self.assertEqual(money['subscription_equivalent_usd'], 3.0)
        self.assertEqual(money['unknown_requests'], 1)
        self.assertFalse(self.task_totals()['coverage']['money_complete'])
        self.assertIsNone(self.task_totals()['requests'])

    # CLI totals and the details that follow them

    def test_late_details_take_over_from_the_cli_total(self):
        cli_execution = self.execution_for('cli')
        self.record_cli_usage(300, 30, cli_execution, 'cli_fallback', cost=2, event_id='total')
        self.assertIsNone(self.task_totals()['requests'])
        for number, tokens_in in enumerate((100, 200)):
            self.record_cli_usage(
                tokens_in, 15, cli_execution, 'cli_detail', event_id=f'detail-{number}'
            )
        totals = self.task_totals()
        self.assertEqual(
            (totals['tokens_in'], totals['tokens_out'], totals['requests']), (300, 30, 2)
        )
        self.assertEqual(totals['money']['subscription_equivalent_usd'], 2)
        self.assertEqual(totals['coverage']['unresolved_events'], 0)
        self.assertEqual(usage_store.summary()['today']['total']['in'], 300)

    def test_detail_without_a_link_is_never_added_on_top(self):
        cli_execution = self.execution_for('cli')
        usage_store.record(
            'codex', 'gpt-5', 300, 30, execution=cli_execution, event_kind='cli_fallback'
        )
        usage_store.record(
            'codex', 'gpt-5', 100, 10, execution=cli_execution, event_kind='cli_detail'
        )
        totals = self.task_totals()
        self.assertEqual(totals['tokens_in'], 300)
        self.assertGreater(totals['coverage']['unresolved_events'], 0)

    def test_cancelled_turn_with_unknown_tokens_and_team_wide_work(self):
        usage_store.record(
            'openai',
            'unknown',
            None,
            None,
            execution=self.execution_for(),
            event_kind='execution',
            status='cancelled',
        )
        self.assertIsNone(self.task_totals()['tokens_in'])
        self.assertEqual(self.task_totals()['coverage']['unobserved_attempts'], 1)
        # Usage that has no task goes to the team's shared bucket, never onto this task.
        shared_execution = self.execution_for('shared')
        shared_execution['task_id'] = None
        usage_store.record('openai', 'unknown', 20, 10, execution=shared_execution)
        self.assertEqual(team_usage.team_usage(TEAM_ID)['shared']['tokens_in'], 20)
        self.assertIsNone(self.task_totals()['tokens_in'])

    # The turn context

    def test_turn_context_crosses_threads_and_keys_hold_a_copy(self):
        bound = turn_context.bind(turn_context.make('team', execution=self.execution_for()))
        try:

            async def from_worker_thread():
                return await asyncio.to_thread(turn_context.current)

            context = asyncio.run(from_worker_thread())
            self.assertEqual(context['execution']['task_id'], TASK_ID)
            handle = turn_context.issue_key()
            context['execution']['task_id'] = 'tampered'
            self.assertEqual(turn_context.resolve_key(handle)['execution']['task_id'], TASK_ID)
        finally:
            turn_context.reset(bound)

    # API engines

    def test_api_engine_counts_each_request_and_survives_a_telemetry_outage(self):
        import aux_engine
        import engine

        async def two_usage_events(*args, **kwargs):
            yield {'type': 'usage', 'input': 10, 'output': 2}
            yield {'type': 'usage', 'input': 20, 'output': 3}
            yield {'type': 'text', 'content': 'Finished'}

        api_engine = aux_engine._ApiAuxEngine('deepseek', 'deepseek-flash')
        api_engine.no_tools = True

        def final_text():
            return drain_query(api_engine, 'test')[-1]['content']

        with self.inside_team_turn():
            with (
                patch.object(aux_engine, 'api_key_for', return_value='fake'),
                patch.object(engine, 'deepseek_stream', two_usage_events),
            ):
                self.assertEqual(final_text(), 'Finished')
                self.assertEqual(self.task_totals()['requests'], 2)
                with patch.object(
                    usage_store, '_append_event', side_effect=OSError('telemetry unavailable')
                ):
                    self.assertEqual(final_text(), 'Finished')
                self.assertEqual(api_engine.model, 'deepseek-flash')
                self.assertGreater(self.task_totals()['coverage']['telemetry_errors'], 0)

    def test_host_turn_is_bound_and_cancelled_usage_is_kept(self):
        import main

        observed = []

        class StopsAfterUsage:
            model = CLI_MODEL
            session_id = 'new-session'

            def is_available(self):
                observed.append(turn_context.current())
                return True

            async def query(self, prompt):
                observed.append(turn_context.current())
                yield {'type': 'usage', 'input_tokens': 15, 'output_tokens': 4}
                raise asyncio.CancelledError()

        with host_engine(StopsAfterUsage(), patch.object(main.claude_cli, 'cancel_all')):
            _, _, run_turn = main._team_engine_for(self.team_row(), 'one', 'plan')
            request = host_request(TASK_ID, 'turn-1', step_id='step-1', attempt=2, job_revision=3)
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(run_turn(request))
        self.assertEqual(observed[0]['execution']['job_revision'], 3)
        self.assertEqual(observed[1]['execution']['role'], 'plan')
        totals = self.task_totals()
        self.assertEqual((totals['tokens_in'], totals['tokens_out']), (15, 4))
        self.assertEqual(totals['statuses'].get('cancelled'), 1)
        self.assertIsNone(turn_context.current())

    def test_tool_loop_counts_the_dropped_attempt_and_every_round(self):
        import aux_engine
        import engine
        import mcp_hub
        import mcp_client
        import httpx

        tool_call = {
            'id': 'call-1',
            'type': 'function',
            'function': {'name': 'read_fixture', 'arguments': '{}'},
        }
        scripted = [
            httpx.ReadError('connection cut'),
            {
                'id': 'req-1',
                'usage': {'prompt_tokens': 100, 'completion_tokens': 10, 'cost': 0.5},
                'choices': [{'message': {'tool_calls': [tool_call]}}],
            },
            {
                'id': 'req-2',
                'usage': {'prompt_tokens': 150, 'completion_tokens': 20},
                'choices': [{'message': {'content': 'Verified'}}],
            },
        ]
        request_bodies = []

        def take_next(kwargs):
            request_bodies.append(kwargs['json'])
            upcoming = scripted.pop(0)
            if isinstance(upcoming, Exception):
                raise upcoming
            return upcoming

        class ScriptedHttp(FakeAsyncClient):
            async def post(self, url, **kwargs):
                return httpx.Response(200, json=take_next(kwargs))

            # Tool-loop rounds stream unless told otherwise, so the replies are also served as
            # SSE. Each attempt, the one that dropped included, has to count as a request.
            @asynccontextmanager
            async def stream(self, method, url, **kwargs):
                body = as_sse(take_next(kwargs))
                yield httpx.Response(
                    200, headers={'content-type': 'text/event-stream'}, content=body.encode()
                )

            async def aclose(self):
                return None

        api_engine = aux_engine._ApiAuxEngine('deepseek', 'deepseek-flash')
        tools = [
            {'fn': 'read_fixture', 'description': 'Read fixture', 'schema': {'type': 'object'}}
        ]

        with self.inside_team_turn():
            with (
                patch.object(aux_engine, 'api_key_for', return_value='fake'),
                patch.object(mcp_hub, 'discover_all', AsyncMock(return_value=(tools, {}))),
                patch.object(mcp_client, 'call_route', AsyncMock(return_value='fixture')),
                patch.object(engine.httpx, 'AsyncClient', ScriptedHttp),
                patch.object(engine, '_jittered_backoff', return_value=0),
            ):
                self.assertEqual(
                    drain_query(api_engine, 'Check the fixture')[-1]['content'], 'Verified'
                )
        totals = self.task_totals()
        self.assertEqual(len(request_bodies), 3)
        self.assertEqual(totals['requests'], 3)
        self.assertEqual((totals['tokens_in'], totals['tokens_out']), (250, 30))
        self.assertFalse(totals['coverage']['tokens_complete'])
        self.assertEqual(totals['money']['reported_usd'], 0.5)

    def test_missing_output_tokens_stay_unknown(self):
        self.record_api(tokens_in=10, tokens_out=None)
        totals = self.task_totals()
        self.assertEqual(totals['tokens_in'], 10)
        self.assertIsNone(totals['tokens_out'])
        self.assertFalse(totals['coverage']['tokens_complete'])
        self.assertEqual(totals['money']['unknown_requests'], 1)

    def test_claude_transcript_reconciles_a_new_session_once(self):
        projects = self.case_dir / 'claude'
        projects.mkdir()
        with patch.dict(os.environ, {'NAOTA_CLAUDE_PROJECTS_DIR': str(projects)}):
            new_session = self.execution_for('cli', cli_session_id='fresh', cli_session_new=True)
            self.record_cli_usage(300, 30, new_session, 'cli_fallback', cost=2)
            self.assertIsNone(self.task_totals()['requests'])
            lines = [
                {
                    'type': 'assistant',
                    'sessionId': 'fresh',
                    'entrypoint': 'sdk',
                    'timestamp': '2026-10-22T12:00:00Z',
                    'message': {
                        'id': f'msg-{number}',
                        'model': CLI_MODEL,
                        'usage': {'input_tokens': tokens_in, 'output_tokens': 15},
                    },
                }
                for number, tokens_in in enumerate((100, 200))
            ]
            (projects / 'session.jsonl').write_text(
                ''.join(json.dumps(line) + '\n' for line in lines), encoding='utf-8'
            )
            usage_index.refresh()
            totals = self.task_totals()
            self.assertEqual((totals['tokens_in'], totals['requests']), (300, 2))
            # Refreshing again must not count that transcript a second time.
            usage_index.refresh()
            self.assertEqual(self.task_totals()['tokens_in'], 300)

    def test_streamed_reply_keeps_reported_cost_and_unknown_output(self):
        import aux_engine
        import engine

        class StreamedLines:
            status_code = 200

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"Finished"}}]}'
                yield 'data: {"id":"stream-1","usage":{"prompt_tokens":10,"cost":0.125},"choices":[]}'
                yield 'data: [DONE]'

        class StreamingHttp(FakeAsyncClient):
            @asynccontextmanager
            async def stream(self, *args, **kwargs):
                yield StreamedLines()

        api_engine = aux_engine._ApiAuxEngine('deepseek', 'deepseek-flash')
        api_engine.no_tools = True

        with self.inside_team_turn():
            with (
                patch.object(aux_engine, 'api_key_for', return_value='fake'),
                patch.object(engine.httpx, 'AsyncClient', StreamingHttp),
            ):
                self.assertEqual(drain_query(api_engine, 'test')[-1]['content'], 'Finished')
                api_engine.provider = 'openrouter'
                self.assertEqual(drain_query(api_engine, 'test')[-1]['content'], 'Finished')
        totals = self.task_totals()
        self.assertEqual(totals['requests'], 2)
        self.assertEqual(totals['tokens_in'], 20)
        self.assertIsNone(totals['tokens_out'])
        self.assertEqual(totals['money']['reported_usd'], 0.25)

    # Other ledgers

    def test_turn_and_call_ledgers_only_measure_coverage(self):
        self.record_api(cost=0.5)
        with sqlite3.connect(self.case_dir / 'team.sqlite3') as db:
            db.execute(
                'CREATE TABLE team_turns(turn_id,team_id,task_id,role,engine_at,tokens_in,cost_usd)'
            )
            db.execute("INSERT INTO team_turns VALUES('turn-1','team-1','task-1','work',1,999,9)")
            db.execute("INSERT INTO team_turns VALUES('missing','team-1','task-1','work',1,888,8)")
        with sqlite3.connect(self.case_dir / 'resonance.sqlite3') as db:
            db.execute(
                'CREATE TABLE agent_calls(id,context_ref,purpose,reason_ref,mirror_ref,attempt,engine_at)'
            )
            db.execute(
                "INSERT INTO agent_calls VALUES(1,'team:team-1','reply','team_turn:turn-1','team_turn:turn-1',1,1)"
            )
            db.execute(
                "INSERT INTO agent_calls VALUES(2,'team:team-1','judge_batch','judge-ref','',1,1)"
            )
        for_task = self.task_totals()
        self.assertEqual(for_task['tokens_in'], 100)
        self.assertEqual(for_task['money']['reported_usd'], 0.5)
        self.assertEqual(for_task['coverage']['unobserved_attempts'], 1)
        self.assertEqual(for_task['attempts'], 2)
        for_team = team_usage.team_usage(TEAM_ID)
        self.assertEqual(for_team['attempts'], 3)
        self.assertEqual(for_team['coverage']['unobserved_attempts'], 2)
        self.assertEqual(for_team['coverage']['unobserved_by_role']['judge_batch'], 1)

    def test_saved_telemetry_gap_outlives_the_in_memory_counter(self):
        self.record_api()
        usage_store.record(
            'deepseek',
            'deepseek-flash',
            None,
            None,
            execution=self.execution_for(),
            event_kind='execution',
            status='completed',
            expected_requests=2,
            telemetry_errors=1,
        )
        # Drop the in-memory error count the way a process restart would.
        usage_store._TELEMETRY_ERRORS.clear()
        totals = self.task_totals()
        self.assertIsNone(totals['requests'])
        self.assertEqual(totals['coverage']['missing_requests'], 1)
        self.assertEqual(totals['coverage']['telemetry_errors'], 1)

    # How host turns end

    def test_host_cli_keeps_each_missing_direction_unknown(self):
        final = {'type': 'final', 'content': 'Finished'}
        cases = [
            ([{**final, 'tokens_in': 15}], (15, None)),
            ([{**final, 'tokens_out': 4}], (None, 4)),
            ([{**final, 'tokens_in': 15, 'tokens_out': 0}], (15, 0)),
            ([{'type': 'usage', 'input_tokens': 15}, dict(final)], (15, None)),
            ([{'type': 'usage', 'output_tokens': 4}, dict(final)], (None, 4)),
            ([{'type': 'usage', 'input_tokens': None, 'output_tokens': 0}, dict(final)], (None, 0)),
        ]
        for number, (events, expected) in enumerate(cases):
            task_id = f'partial-{number}'
            with self.subTest(events=events):
                with host_engine(ScriptedCli(events)) as main:
                    _, _, run_turn = main._team_engine_for(self.team_row(), 'one', 'plan')
                    answer = asyncio.run(run_turn(host_request(task_id, task_id)))
                stored = team_usage.task_usage(TEAM_ID, task_id)
                self.assertEqual((answer['tokens_in'], answer['tokens_out']), expected)
                self.assertEqual((stored['tokens_in'], stored['tokens_out']), expected)
                self.assertEqual(stored['coverage']['tokens_complete'], None not in expected)
                self.assertEqual(stored['statuses'], {'completed': 1})

    def test_text_outcome_sums_only_directions_every_event_reported(self):
        import team_runner

        cases = [
            ([{'input': 10, 'output': 2}, {'input': 5, 'output': 3}], (15, 5)),
            ([{'input': 10}, {'input': 5, 'output': 3}], (15, None)),
            ([{'output': 2}, {'input': 5, 'output': 3}], (None, 5)),
            ([{'input': 0, 'output': 0}, {'input': 5, 'output': 3}], (5, 3)),
        ]
        for events, expected in cases:
            with self.subTest(events=events):
                tally = team_runner.TextOnlyOutcome()
                for counts in events:
                    tally.note({'type': 'usage', **counts})
                tally.note({'type': 'final', 'content': 'Finished'})
                summed = tally.result()
                self.assertEqual((summed['tokens_in'], summed['tokens_out']), expected)

    def test_bad_host_endings_are_errors_that_keep_their_usage(self):
        import team_runner

        usage_event = {'type': 'usage', 'input_tokens': 15, 'output_tokens': 4}
        endings = [
            (None, 'no_final'),
            ({'type': 'final', 'content': ''}, 'empty'),
            ({'type': 'final', 'content': 'Refresh', 'auth_refresh_race': True}, 'auth'),
        ]
        for number, (last_event, kind) in enumerate(endings):
            task_id = f'invalid-{number}'
            with self.subTest(kind=kind):
                events = [usage_event] if last_event is None else [usage_event, last_event]
                with host_engine(ScriptedCli(events)) as main:
                    _, _, run_turn = main._team_engine_for(self.team_row(), 'one', 'plan')
                    with self.assertRaises(team_runner.EngineOutcomeError) as raised:
                        asyncio.run(run_turn(host_request(task_id, task_id)))
                    self.assertEqual(raised.exception.kind, kind)
                stored = team_usage.task_usage(TEAM_ID, task_id)
                self.assertEqual((stored['tokens_in'], stored['tokens_out']), (15, 4))
                self.assertEqual(stored['statuses'], {'error': 1})


if __name__ == '__main__':
    unittest.main()
