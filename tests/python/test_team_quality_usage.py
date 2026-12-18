"""How Team usage is projected: real files and index, fake providers, no model calls.

Each test records usage the way an engine would and then reads it back through
`team_usage.task_usage` / `team_usage.team_usage`, so the numbers a team card shows are checked
end to end: retries and replays, unknown versus zero, CLI totals replaced by late details,
context that must survive threads, and host turns that end badly but still cost tokens.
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

import usage_store as us
import usage_index as ui
import turn_context as tc
import team_usage

CLI_SPEC = {'provider': 'anthropic-cli', 'model': 'claude-sonnet-5', 'note': ''}


async def _engine_started(*args):
    return None


def host_request(task_id, turn_id, **extra):
    """The request dict the team runner hands a host engine for one text turn."""
    return dict(
        team_id='team-1',
        task_id=task_id,
        turn_id=turn_id,
        system='system',
        prompt='prompt',
        tool_turn=False,
        engine_started=_engine_started,
        **extra,
    )


@contextmanager
def host_engine(fake, *extra_patches):
    """Patch main so `_team_engine_for` builds `fake` for agent 'one' with the CLI spec."""
    import main
    import team_engine

    with (
        patch.object(main, '_team_agent_info', return_value={'slug': 'one'}),
        patch.object(team_engine, 'choose_spec', return_value=CLI_SPEC),
        patch.object(team_engine, 'build', return_value=fake),
    ):
        for extra in extra_patches:
            extra.start()
        try:
            yield main
        finally:
            for extra in reversed(extra_patches):
                extra.stop()


def scripted_cli_engine(events):
    """A host engine that is always available and yields `events` for any prompt."""

    class ScriptedCli:
        model = 'claude-sonnet-5'

        def is_available(self):
            return True

        async def query(self, prompt):
            for event in events:
                yield event

    return ScriptedCli()


def as_sse(result):
    """Turn a JSON chat completion into the streamed chunks a tool-loop round reads."""
    message = result['choices'][0]['message']
    if message.get('content'):
        delta = {'content': message['content']}
    else:
        delta = {
            'tool_calls': [
                dict(call, index=i) for i, call in enumerate(message.get('tool_calls') or [])
            ]
        }
    chunks = [
        {'id': result['id'], 'choices': [{'index': 0, 'delta': delta}]},
        {'id': result['id'], 'choices': [], 'usage': result['usage']},
    ]
    return ''.join(f'data: {json.dumps(c)}\n\n' for c in chunks) + 'data: [DONE]\n\n'


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=SCRATCH))
        events_file = self.tmp / 'events.jsonl'
        self.patches = [
            patch.object(us, '_PATH', self.tmp / 'usage.json'),
            patch.object(us, '_TELEMETRY_ERRORS', {}),
            patch.object(us, '_EVENTS_PATH', events_file),
            patch.object(ui, '_EVENTS_PATH', events_file),
            patch.object(ui, 'DB_PATH', self.tmp / 'index.db'),
        ]
        for active in self.patches:
            active.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(self.patches)])

    # ---- helpers ----
    def execution(self, turn='turn-1', **kw):
        return dict(
            team_id='team-1',
            task_id='task-1',
            step_id='step-1',
            turn_id=turn,
            execution_id=turn,
            attempt=1,
            role='work',
            job_revision=1,
            **kw,
        )

    def record(self, tin=100, tout=20, **kw):
        execution = kw.pop('execution', self.execution())
        us.record('deepseek', 'deepseek-flash', tin, tout, execution=execution, **kw)

    def summary(self):
        return team_usage.task_usage('team-1', 'task-1')

    def host_team(self):
        return {'team_id': 'team-1', 'brain_id': str(self.tmp), 'session_id': ''}

    @contextmanager
    def bound_turn(self):
        token = tc.bind(tc.make('team', execution=self.execution()))
        try:
            yield
        finally:
            tc.reset(token)

    def record_cli(self, tin, tout, execution, kind, **kw):
        us.record(
            'anthropic-cli',
            'claude-sonnet-5',
            tin,
            tout,
            execution=execution,
            event_kind=kind,
            **kw,
        )

    # ---- request counting ----
    def test_internal_requests_retry_and_replay(self):
        self.record(event_id='request-a')
        self.record(tin=50, event_id='request-b')
        self.record(event_id='request-a')
        self.record(event_id='request-a', execution=self.execution('turn-2'))
        totals = self.summary()
        self.assertEqual((totals['attempts'], totals['requests'], totals['tokens_in']), (2, 3, 250))
        self.assertEqual(totals['cost_behavior'], 'observe_only')
        self.assertEqual(totals['roles']['work']['requests'], 3)
        ui.refresh()
        self.assertEqual(self.summary()['tokens_in'], 250)
        self.assertEqual(us.summary()['today']['total']['in'], 250)
        self.assertEqual(ui.summary('today', provider='api')['kpi']['input'], 250)

    def test_provenance_unknown_zero_and_subscription(self):
        self.record(cost=0.0, event_id='reported-zero')
        us.record('openai', 'unknown-model', 10, 5, execution=self.execution(), event_id='unknown')
        self.record_cli(
            20, 10, self.execution('cli'), 'cli_fallback', cost=3.0, event_id='fallback'
        )
        money = self.summary()['money']
        self.assertEqual(money['reported_usd'], 0.0)
        self.assertIsNone(money['estimated_usd'])
        self.assertEqual(money['subscription_equivalent_usd'], 3.0)
        self.assertEqual(money['unknown_requests'], 1)
        self.assertFalse(self.summary()['coverage']['money_complete'])
        self.assertIsNone(self.summary()['requests'])

    # ---- CLI totals and late details ----
    def test_delayed_detail_replaces_fallback(self):
        cli_turn = self.execution('cli')
        self.record_cli(300, 30, cli_turn, 'cli_fallback', cost=2, event_id='total')
        self.assertIsNone(self.summary()['requests'])
        for index, tin in enumerate((100, 200)):
            self.record_cli(tin, 15, cli_turn, 'cli_detail', event_id=f'detail-{index}')
        totals = self.summary()
        self.assertEqual(
            (totals['tokens_in'], totals['tokens_out'], totals['requests']), (300, 30, 2)
        )
        self.assertEqual(totals['money']['subscription_equivalent_usd'], 2)
        self.assertEqual(totals['coverage']['unresolved_events'], 0)
        self.assertEqual(us.summary()['today']['total']['in'], 300)

    def test_unlinked_or_partial_detail_never_adds_to_fallback(self):
        cli_turn = self.execution('cli')
        us.record('codex', 'gpt-5', 300, 30, execution=cli_turn, event_kind='cli_fallback')
        us.record('codex', 'gpt-5', 100, 10, execution=cli_turn, event_kind='cli_detail')
        totals = self.summary()
        self.assertEqual(totals['tokens_in'], 300)
        self.assertGreater(totals['coverage']['unresolved_events'], 0)

    def test_interrupted_unknown_tokens_and_background(self):
        us.record(
            'openai',
            'unknown',
            None,
            None,
            execution=self.execution(),
            event_kind='execution',
            status='cancelled',
        )
        self.assertIsNone(self.summary()['tokens_in'])
        self.assertEqual(self.summary()['coverage']['unobserved_attempts'], 1)
        # Work with no task belongs to the team's shared bucket, never to this task.
        team_wide = self.execution('shared')
        team_wide['task_id'] = None
        us.record('openai', 'unknown', 20, 10, execution=team_wide)
        self.assertEqual(team_usage.team_usage('team-1')['shared']['tokens_in'], 20)
        self.assertIsNone(self.summary()['tokens_in'])

    # ---- turn context ----
    def test_context_survives_async_thread_and_key_without_aliasing(self):
        token = tc.bind(tc.make('team', execution=self.execution()))
        try:

            async def read_in_thread():
                return await asyncio.to_thread(tc.current)

            seen = asyncio.run(read_in_thread())
            self.assertEqual(seen['execution']['task_id'], 'task-1')
            key = tc.issue_key()
            seen['execution']['task_id'] = 'tampered'
            self.assertEqual(tc.resolve_key(key)['execution']['task_id'], 'task-1')
        finally:
            tc.reset(token)

    # ---- API engines ----
    def test_fake_api_multiple_requests_and_telemetry_failure_do_not_stop_work(self):
        import aux_engine
        import engine

        async def two_requests(*args, **kwargs):
            yield {'type': 'usage', 'input': 10, 'output': 2}
            yield {'type': 'usage', 'input': 20, 'output': 3}
            yield {'type': 'text', 'content': 'Finished'}

        api_engine = aux_engine._ApiAuxEngine('deepseek', 'deepseek-flash')
        api_engine.no_tools = True

        def last_content():
            async def collect():
                return [event async for event in api_engine.query('test')]

            return asyncio.run(collect())[-1]['content']

        with self.bound_turn():
            with (
                patch.object(aux_engine, 'api_key_for', return_value='fake'),
                patch.object(engine, 'deepseek_stream', two_requests),
            ):
                self.assertEqual(last_content(), 'Finished')
                self.assertEqual(self.summary()['requests'], 2)
                with patch.object(
                    us, '_append_event', side_effect=OSError('telemetry unavailable')
                ):
                    self.assertEqual(last_content(), 'Finished')
                self.assertEqual(api_engine.model, 'deepseek-flash')
                self.assertGreater(self.summary()['coverage']['telemetry_errors'], 0)

    def test_host_factory_binds_text_turn_and_keeps_cancelled_usage(self):
        import main

        contexts_seen = []

        class CancelledAfterUsage:
            model = 'claude-sonnet-5'
            session_id = 'new-session'

            def is_available(self):
                contexts_seen.append(tc.current())
                return True

            async def query(self, prompt):
                contexts_seen.append(tc.current())
                yield {'type': 'usage', 'input_tokens': 15, 'output_tokens': 4}
                raise asyncio.CancelledError()

        with host_engine(CancelledAfterUsage(), patch.object(main.claude_cli, 'cancel_all')):
            _, _, run = main._team_engine_for(self.host_team(), 'one', 'plan')
            request = host_request('task-1', 'turn-1', step_id='step-1', attempt=2, job_revision=3)
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(run(request))
        self.assertEqual(contexts_seen[0]['execution']['job_revision'], 3)
        self.assertEqual(contexts_seen[1]['execution']['role'], 'plan')
        totals = self.summary()
        self.assertEqual((totals['tokens_in'], totals['tokens_out']), (15, 4))
        self.assertEqual(totals['statuses'].get('cancelled'), 1)
        self.assertIsNone(tc.current())

    def test_real_api_tool_loop_counts_http_retry_and_each_internal_request(self):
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
        replies = [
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
        bodies_sent = []

        def next_reply(kwargs):
            bodies_sent.append(kwargs['json'])
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        class ScriptedClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **kwargs):
                return httpx.Response(200, json=next_reply(kwargs))

            # Tool-loop rounds stream by default, so the same replies also arrive as SSE chunks.
            # Every attempt must still count as one request, the dropped one included.
            @asynccontextmanager
            async def stream(self, method, url, **kwargs):
                body = as_sse(next_reply(kwargs))
                yield httpx.Response(
                    200, headers={'content-type': 'text/event-stream'}, content=body.encode()
                )

            async def aclose(self):
                return None

        api_engine = aux_engine._ApiAuxEngine('deepseek', 'deepseek-flash')
        fixture_tools = [
            {'fn': 'read_fixture', 'description': 'Read fixture', 'schema': {'type': 'object'}}
        ]

        async def collect():
            return [event async for event in api_engine.query('Check the fixture')]

        with self.bound_turn():
            with (
                patch.object(aux_engine, 'api_key_for', return_value='fake'),
                patch.object(mcp_hub, 'discover_all', AsyncMock(return_value=(fixture_tools, {}))),
                patch.object(mcp_client, 'call_route', AsyncMock(return_value='fixture')),
                patch.object(engine.httpx, 'AsyncClient', ScriptedClient),
                patch.object(engine, '_jittered_backoff', return_value=0),
            ):
                self.assertEqual(asyncio.run(collect())[-1]['content'], 'Verified')
        totals = self.summary()
        self.assertEqual(len(bodies_sent), 3)
        self.assertEqual(totals['requests'], 3)
        self.assertEqual((totals['tokens_in'], totals['tokens_out']), (250, 30))
        self.assertFalse(totals['coverage']['tokens_complete'])
        self.assertEqual(totals['money']['reported_usd'], 0.5)

    def test_partial_token_fields_are_not_invented_as_zero(self):
        self.record(tin=10, tout=None)
        totals = self.summary()
        self.assertEqual(totals['tokens_in'], 10)
        self.assertIsNone(totals['tokens_out'])
        self.assertFalse(totals['coverage']['tokens_complete'])
        self.assertEqual(totals['money']['unknown_requests'], 1)

    def test_delayed_raw_claude_detail_reconciles_only_new_sessions(self):
        projects_dir = self.tmp / 'claude'
        projects_dir.mkdir()
        with patch.dict(os.environ, {'NAOTA_CLAUDE_PROJECTS_DIR': str(projects_dir)}):
            fresh_turn = self.execution('cli', cli_session_id='fresh', cli_session_new=True)
            self.record_cli(300, 30, fresh_turn, 'cli_fallback', cost=2)
            self.assertIsNone(self.summary()['requests'])
            transcript = [
                {
                    'type': 'assistant',
                    'sessionId': 'fresh',
                    'entrypoint': 'sdk',
                    'timestamp': '2026-10-22T12:00:00Z',
                    'message': {
                        'id': f'msg-{n}',
                        'model': 'claude-sonnet-5',
                        'usage': {'input_tokens': tin, 'output_tokens': 15},
                    },
                }
                for n, tin in enumerate((100, 200))
            ]
            (projects_dir / 'session.jsonl').write_text(
                ''.join(json.dumps(row) + '\n' for row in transcript), encoding='utf-8'
            )
            ui.refresh()
            totals = self.summary()
            self.assertEqual((totals['tokens_in'], totals['requests']), (300, 2))
            # A second refresh must not count the same transcript twice.
            ui.refresh()
            self.assertEqual(self.summary()['tokens_in'], 300)

    def test_streaming_preserves_reported_cost_and_missing_output(self):
        import aux_engine
        import engine

        class StreamedReply:
            status_code = 200

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"Finished"}}]}'
                yield 'data: {"id":"stream-1","usage":{"prompt_tokens":10,"cost":0.125},"choices":[]}'
                yield 'data: [DONE]'

        class StreamingClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            @asynccontextmanager
            async def stream(self, *args, **kwargs):
                yield StreamedReply()

        api_engine = aux_engine._ApiAuxEngine('deepseek', 'deepseek-flash')
        api_engine.no_tools = True

        async def collect():
            return [event async for event in api_engine.query('test')]

        with self.bound_turn():
            with (
                patch.object(aux_engine, 'api_key_for', return_value='fake'),
                patch.object(engine.httpx, 'AsyncClient', StreamingClient),
            ):
                self.assertEqual(asyncio.run(collect())[-1]['content'], 'Finished')
                api_engine.provider = 'openrouter'
                self.assertEqual(asyncio.run(collect())[-1]['content'], 'Finished')
        totals = self.summary()
        self.assertEqual(totals['requests'], 2)
        self.assertEqual(totals['tokens_in'], 20)
        self.assertIsNone(totals['tokens_out'])
        self.assertEqual(totals['money']['reported_usd'], 0.25)

    # ---- other ledgers ----
    def test_execution_ledgers_are_coverage_references_never_added_bills(self):
        self.record(cost=0.5)
        with sqlite3.connect(self.tmp / 'team.sqlite3') as db:
            db.execute(
                'CREATE TABLE team_turns(turn_id,team_id,task_id,role,engine_at,tokens_in,cost_usd)'
            )
            db.execute("INSERT INTO team_turns VALUES('turn-1','team-1','task-1','work',1,999,9)")
            db.execute("INSERT INTO team_turns VALUES('missing','team-1','task-1','work',1,888,8)")
        with sqlite3.connect(self.tmp / 'resonance.sqlite3') as db:
            db.execute(
                'CREATE TABLE agent_calls(id,context_ref,purpose,reason_ref,mirror_ref,attempt,engine_at)'
            )
            db.execute(
                "INSERT INTO agent_calls VALUES(1,'team:team-1','reply','team_turn:turn-1','team_turn:turn-1',1,1)"
            )
            db.execute(
                "INSERT INTO agent_calls VALUES(2,'team:team-1','judge_batch','judge-ref','',1,1)"
            )
        task_totals = self.summary()
        self.assertEqual(task_totals['tokens_in'], 100)
        self.assertEqual(task_totals['money']['reported_usd'], 0.5)
        self.assertEqual(task_totals['coverage']['unobserved_attempts'], 1)
        self.assertEqual(task_totals['attempts'], 2)
        team_totals = team_usage.team_usage('team-1')
        self.assertEqual(team_totals['attempts'], 3)
        self.assertEqual(team_totals['coverage']['unobserved_attempts'], 2)
        self.assertEqual(team_totals['coverage']['unobserved_by_role']['judge_batch'], 1)

    def test_persisted_telemetry_gap_survives_process_error_memory_reset(self):
        self.record()
        us.record(
            'deepseek',
            'deepseek-flash',
            None,
            None,
            execution=self.execution(),
            event_kind='execution',
            status='completed',
            expected_requests=2,
            telemetry_errors=1,
        )
        # Forget the in-memory error count, as a process restart would.
        us._TELEMETRY_ERRORS.clear()
        totals = self.summary()
        self.assertIsNone(totals['requests'])
        self.assertEqual(totals['coverage']['missing_requests'], 1)
        self.assertEqual(totals['coverage']['telemetry_errors'], 1)

    # ---- host turn outcomes ----
    def test_host_cli_preserves_each_missing_token_direction(self):
        finished = {'type': 'final', 'content': 'Finished'}
        scenarios = [
            ([{**finished, 'tokens_in': 15}], (15, None)),
            ([{**finished, 'tokens_out': 4}], (None, 4)),
            ([{**finished, 'tokens_in': 15, 'tokens_out': 0}], (15, 0)),
            ([{'type': 'usage', 'input_tokens': 15}, dict(finished)], (15, None)),
            ([{'type': 'usage', 'output_tokens': 4}, dict(finished)], (None, 4)),
            (
                [{'type': 'usage', 'input_tokens': None, 'output_tokens': 0}, dict(finished)],
                (None, 0),
            ),
        ]
        for n, (events, expected) in enumerate(scenarios):
            with self.subTest(events=events):
                with host_engine(scripted_cli_engine(events)) as main:
                    _, _, run = main._team_engine_for(self.host_team(), 'one', 'plan')
                    result = asyncio.run(run(host_request(f'partial-{n}', f'partial-{n}')))
                recorded = team_usage.task_usage('team-1', f'partial-{n}')
                self.assertEqual((result['tokens_in'], result['tokens_out']), expected)
                self.assertEqual((recorded['tokens_in'], recorded['tokens_out']), expected)
                self.assertEqual(recorded['coverage']['tokens_complete'], None not in expected)
                self.assertEqual(recorded['statuses'], {'completed': 1})

    def test_outcome_api_adds_complete_directions_and_keeps_incomplete_totals_unknown(self):
        import team_runner

        cases = [
            ([{'input': 10, 'output': 2}, {'input': 5, 'output': 3}], (15, 5)),
            ([{'input': 10}, {'input': 5, 'output': 3}], (15, None)),
            ([{'output': 2}, {'input': 5, 'output': 3}], (None, 5)),
            ([{'input': 0, 'output': 0}, {'input': 5, 'output': 3}], (5, 3)),
        ]
        for events, expected in cases:
            with self.subTest(events=events):
                outcome = team_runner.TextOnlyOutcome()
                for event in events:
                    outcome.note({'type': 'usage', **event})
                outcome.note({'type': 'final', 'content': 'Finished'})
                result = outcome.result()
                self.assertEqual((result['tokens_in'], result['tokens_out']), expected)

    def test_host_records_invalid_final_outcomes_as_errors_and_keeps_usage(self):
        import team_runner

        usage = {'type': 'usage', 'input_tokens': 15, 'output_tokens': 4}
        scenarios = [
            (None, 'no_final'),
            ({'type': 'final', 'content': ''}, 'empty'),
            ({'type': 'final', 'content': 'Refresh', 'auth_refresh_race': True}, 'auth'),
        ]
        for n, (final, kind) in enumerate(scenarios):
            with self.subTest(kind=kind):
                events = [usage] if final is None else [usage, final]
                with host_engine(scripted_cli_engine(events)) as main:
                    _, _, run = main._team_engine_for(self.host_team(), 'one', 'plan')
                    with self.assertRaises(team_runner.EngineOutcomeError) as error:
                        asyncio.run(run(host_request(f'invalid-{n}', f'invalid-{n}')))
                    self.assertEqual(error.exception.kind, kind)
                recorded = team_usage.task_usage('team-1', f'invalid-{n}')
                self.assertEqual((recorded['tokens_in'], recorded['tokens_out']), (15, 4))
                self.assertEqual(recorded['statuses'], {'error': 1})


if __name__ == '__main__':
    unittest.main()
