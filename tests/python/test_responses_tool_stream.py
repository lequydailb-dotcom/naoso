"""Codex Responses streams: tool calls, a `response.completed` with empty output, cut and failed streams."""

from _paths import ROOT, SERVER
import asyncio
import copy
import json
import unittest
from unittest.mock import patch
import engine
import mcp_client

SEARCH_CALL = {
    'type': 'function_call',
    'id': 'fc1',
    'call_id': 'call1',
    'name': 'search',
    'arguments': '{"query":"BC CHI PHÍ ECOCHIC"}',
}
SUMMARY_MESSAGE = {'type': 'message', 'content': [{'type': 'output_text', 'text': 'summary'}]}
GENERIC_FAILURE = {'type': 'response.failed', 'error': {'message': 'failed'}}


def item_done(item):
    return {'type': 'response.output_item.done', 'output_index': 0, 'item': item}


def completed_with(output):
    return {'type': 'response.completed', 'response': {'output': output}}


class FakeStream:
    """One streamed HTTP reply: replays its events as SSE `data:` lines."""

    status_code = 200

    def __init__(self, events):
        self.events = events

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def aiter_lines(self):
        for event in self.events:
            yield 'data: ' + json.dumps(event)


class FakeHttpClient:
    """Hands out one FakeStream per request and keeps a copy of each request's `input`."""

    def __init__(self, replies):
        self.replies = iter(replies)
        self.sent_inputs = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def stream(self, *args, **kwargs):
        self.sent_inputs.append(copy.deepcopy(kwargs['json']['input']))
        return FakeStream(next(self.replies))


class ResponsesToolStream(unittest.IsolatedAsyncioTestCase):
    async def run_stream(self, replies):
        """Drive responses_with_mcp over `replies` (one list of events per HTTP round)."""
        http = FakeHttpClient(replies)
        tool_calls = []

        async def fake_call_route(route, name, args):
            tool_calls.append((name, args))
            return 'source data'

        with (
            patch.object(engine.httpx, 'AsyncClient', return_value=http),
            patch.object(mcp_client, 'call_route', side_effect=fake_call_route),
        ):
            stream = engine.responses_with_mcp(
                'test',
                '',
                'test',
                [{'role': 'user', 'content': 'summarize'}],
                'off',
                [{'fn': 'search'}],
                {},
            )
            events = [event async for event in stream]
        return events, tool_calls, http

    def assertNoToolRan(self, tool_calls):
        self.assertFalse(tool_calls)

    async def test_empty_completed_keeps_streamed_tool_and_reply(self):
        events, tool_calls, http = await self.run_stream(
            [
                [item_done(SEARCH_CALL), item_done(SEARCH_CALL), completed_with([])],
                [item_done(SUMMARY_MESSAGE), completed_with([])],
            ]
        )
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(events[-1], {'type': 'text', 'content': 'summary'})
        second_round = http.sent_inputs[1]
        self.assertTrue(any(item.get('type') == 'function_call_output' for item in second_round))

    async def test_nonempty_completed_output_wins_and_is_deduplicated(self):
        history_call = dict(SEARCH_CALL, name='history')
        events, tool_calls, _ = await self.run_stream(
            [
                [item_done(SEARCH_CALL), completed_with([history_call, history_call])],
                [completed_with([SUMMARY_MESSAGE])],
            ]
        )
        self.assertEqual([name for name, _ in tool_calls], ['history'])
        self.assertEqual(events[-1]['content'], 'summary')

    async def test_cut_stream_runs_no_tool(self):
        events, tool_calls, _ = await self.run_stream([[item_done(SEARCH_CALL)]])
        self.assertNoToolRan(tool_calls)
        self.assertEqual(events[-1]['type'], 'error')

    async def test_cut_stream_may_be_retried(self):
        # Cut off before anything reached the user, so it is temporary and the retry wrapper may rerun it.
        events, tool_calls, _ = await self.run_stream([[item_done(SEARCH_CALL)]])
        self.assertTrue(events[-1].get('tam_thoi'))

    async def test_reasoning_without_encrypted_content_is_not_sent_back(self):
        reasoning = {'type': 'reasoning', 'id': 'rs1', 'summary': []}
        events, tool_calls, http = await self.run_stream(
            [
                [item_done(reasoning), item_done(SEARCH_CALL), completed_with([])],
                [completed_with([SUMMARY_MESSAGE])],
            ]
        )
        self.assertEqual(len(tool_calls), 1)
        self.assertFalse(any(item.get('type') == 'reasoning' for item in http.sent_inputs[1]))

    async def test_failed_stream_runs_no_tool(self):
        events, tool_calls, _ = await self.run_stream([[item_done(SEARCH_CALL), GENERIC_FAILURE]])
        self.assertNoToolRan(tool_calls)
        self.assertEqual(events[-1]['type'], 'error')

    async def test_overload_failure_may_be_retried(self):
        # ChatGPT reports "servers are currently overloaded" inside a 200 stream; that is temporary.
        overloaded = {
            'type': 'response.failed',
            'response': {
                'error': {
                    'code': 'server_error',
                    'message': 'Our servers are currently overloaded. Please try again later.',
                }
            },
        }
        events, tool_calls, _ = await self.run_stream([[overloaded]])
        self.assertNoToolRan(tool_calls)
        last = events[-1]
        self.assertEqual(last['type'], 'error')
        self.assertTrue(last.get('tam_thoi'))
        self.assertIn('overloaded', last['content'])

    async def test_ordinary_failure_is_final(self):
        events, _, _ = await self.run_stream([[GENERIC_FAILURE]])
        self.assertFalse(events[-1].get('tam_thoi'))

    async def test_several_tool_rounds_in_a_row(self):
        history_call = dict(SEARCH_CALL, id='fc2', call_id='call2', name='history')
        events, tool_calls, _ = await self.run_stream(
            [
                [item_done(SEARCH_CALL), completed_with([])],
                [item_done(history_call), completed_with([])],
                [completed_with([SUMMARY_MESSAGE])],
            ]
        )
        self.assertEqual([name for name, _ in tool_calls], ['search', 'history'])
        self.assertEqual(events[-1]['content'], 'summary')


if __name__ == '__main__':
    unittest.main()
