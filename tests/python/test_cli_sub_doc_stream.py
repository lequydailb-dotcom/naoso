"""On the CLI fast path, Antigravity and Grok answers arrive in pieces instead of all at the end.

    python tests/python/test_cli_sub_doc_stream.py

`_cli_sub_doc` turns an Antigravity or Grok turn into `_api_stream` events for each chat route
without tools (Telegram, dedicated bots, the shortcut). It once dropped the engines' `delta`
chunks and built the reply from `final` alone, so a reply of a single line still only appeared
after the CLI process had ended.
"""

import _paths  # noqa: F401

import asyncio

import main
import pytest


class ReplayingCli:
    """Stands in for a CLI engine; query() hands back a prepared list of events in order."""

    def __init__(self, script):
        self.script = script

    async def query(self, prompt):
        for item in self.script:
            yield item


def run_sub_doc(*engine_events):
    async def gather():
        cli = ReplayingCli(list(engine_events))
        return [item async for item in main._cli_sub_doc(cli, 'hi', 'm')]

    return asyncio.run(gather())


def piece(text):
    return {'type': 'delta', 'content': text}


def last(text):
    return {'type': 'final', 'content': text}


def shown_text(produced):
    return [item['content'] for item in produced if item.get('type') == 'text']


def test_pieces_are_forwarded_live_without_a_repeat_from_final():
    produced = run_sub_doc(piece('Xin '), piece('chào!'), last('Xin chào!'))
    assert shown_text(produced) == ['Xin ', 'chào!']


def test_a_lone_final_is_still_the_answer():
    assert shown_text(run_sub_doc(last('Một câu.'))) == ['Một câu.']


def test_final_only_contributes_the_missing_tail():
    produced = run_sub_doc(piece('Trả lời.'), last('Trả lời.\n\n(cảnh báo)'))
    assert ''.join(shown_text(produced)) == 'Trả lời.\n\n(cảnh báo)'


def test_tool_calls_and_errors_are_passed_on_unchanged():
    tool = {'type': 'tool_call', 'name': 'run_command', 'input': {'CommandLine': 'ls'}}
    produced = run_sub_doc(tool, {'type': 'error', 'content': 'boom'})
    forwarded_tools = [item for item in produced if item.get('type') == 'tool_call']
    assert forwarded_tools and forwarded_tools[0]['detail'] == 'ls'
    assert any(item.get('type') == 'error' and item['content'] == 'boom' for item in produced)


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
