"""Antigravity and Grok text streams through the CLI fast path piece by piece.

    python tests/python/test_cli_sub_doc_stream.py

`_cli_sub_doc` converts an Antigravity or Grok turn into `_api_stream` events for every chat
route that has no tools (Telegram, dedicated bots, the shortcut). It used to throw away the
engines' `delta` chunks and answer only from `final`, so even a one-line reply showed up only
after the CLI process had exited.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio

import main as srv
import pytest


class ScriptedCli:
    """A CLI whose query() replays a fixed list of events."""

    def __init__(self, events):
        self.events = events

    async def query(self, prompt):
        for event in self.events:
            yield event


def stream(*events):
    async def collect():
        return [event async for event in srv._cli_sub_doc(ScriptedCli(list(events)), 'hi', 'm')]

    return asyncio.run(collect())


def delta(text):
    return {'type': 'delta', 'content': text}


def final(text):
    return {'type': 'final', 'content': text}


def text_pieces(events):
    return [event['content'] for event in events if event.get('type') == 'text']


def test_deltas_go_out_as_they_come_and_final_is_not_repeated():
    events = stream(delta('Xin '), delta('chào!'), final('Xin chào!'))
    assert text_pieces(events) == ['Xin ', 'chào!']


def test_final_alone_still_answers():
    assert text_pieces(stream(final('Một câu.'))) == ['Một câu.']


def test_final_adds_only_what_the_pieces_did_not_carry():
    events = stream(delta('Trả lời.'), final('Trả lời.\n\n(cảnh báo)'))
    assert ''.join(text_pieces(events)) == 'Trả lời.\n\n(cảnh báo)'


def test_tool_calls_and_errors_still_pass_through():
    events = stream(
        {'type': 'tool_call', 'name': 'run_command', 'input': {'CommandLine': 'ls'}},
        {'type': 'error', 'content': 'boom'},
    )
    tool_calls = [event for event in events if event.get('type') == 'tool_call']
    assert tool_calls and tool_calls[0]['detail'] == 'ls'
    assert any(event.get('type') == 'error' and event['content'] == 'boom' for event in events)


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
