"""A long first message to agy keeps the user's question even when agy cuts off its end.

    python -m pytest tests/python/test_agy_first_message_guard.py

Owner report: an assistant whose memory file had grown to 52.8 KB, on Antigravity, was asked "can
you make images?". agy cut the end of the first message ("<truncated 21720 bytes>" in the middle of
the memory) and the question sat at the very end, so the model replied "your request was cut off,
please send it again". The first message now copies the latest user message to the top once it is
long, on every agy path (ACP, stream-json, one-shot)."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import sys
from pathlib import Path

import pytest

import agy_acp
import antigravity_cli as agy_mod
import compaction
import warm_pool

FAKE_ACP = str(Path(__file__).with_name('_fake_agy_acp.py'))
FAKE_STREAM = str(Path(__file__).with_name('_fake_agy_stream.py'))
MEMORY_RULE = (
    '- Khi khách hỏi giá nước mắm thì báo theo bảng giá mới nhất, không tự giảm giá.\n' * 600
)
USER_QUESTION = 'em có tạo được ảnh không'
BUNDLE_TEXT = f'[LỊCH SỬ]\nold turns\n{compaction.CURRENT_REQUEST_MARKER}\n{USER_QUESTION}'


def test_short_first_message_is_unchanged():
    assert agy_mod.first_message('RULES', 'hi') == 'RULES\n\nhi'
    assert agy_mod.first_message('', 'hi') == 'hi'
    assert agy_mod.first_message(None, BUNDLE_TEXT) == BUNDLE_TEXT


def test_long_first_message_starts_with_the_latest_question():
    first_text = agy_mod.first_message('RULES\n' + MEMORY_RULE, BUNDLE_TEXT)
    head_part = first_text[:1500]
    assert USER_QUESTION in head_part, 'the question survives whatever agy cuts from the end'
    assert 'old turns' not in head_part, 'only the latest message is copied, not the older history'
    assert 'never ask the user to send it again' in head_part
    assert first_text.endswith(BUNDLE_TEXT), 'the full context is still there, in the same order'
    assert '—' not in first_text[: len(first_text) - len(BUNDLE_TEXT)] and '–' not in head_part


def test_a_very_long_question_keeps_its_head_and_tail_on_top():
    long_question = 'Viết lại đoạn sau:\n' + ('chữ ' * 5000) + '\nrồi tóm tắt trong 3 dòng'
    head_part = agy_mod.first_message('RULES\n' + MEMORY_RULE, long_question).split(
        '[END OF COPY]'
    )[0]
    assert 'Viết lại đoạn sau' in head_part and 'rồi tóm tắt trong 3 dòng' in head_part
    assert len(head_part) < 7000


def test_the_line_can_be_moved(monkeypatch):
    monkeypatch.setenv('NAOTA_AGY_FIRST_MESSAGE_GUARD', '0')
    assert agy_mod.first_message('RULES', 'hi').startswith('[LATEST USER MESSAGE')
    monkeypatch.setenv('NAOTA_AGY_FIRST_MESSAGE_GUARD', '10000000')
    assert (
        agy_mod.first_message('RULES\n' + MEMORY_RULE, BUNDLE_TEXT)
        == ('RULES\n' + MEMORY_RULE).strip() + '\n\n' + BUNDLE_TEXT
    )


# The real transports (acp and stream-json), driven against the fake agy.
@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_AGY_DIR', str(tmp_path / 'agy'))
    monkeypatch.setenv('NAOTA_WARM_BUDGET_MB', '4000')
    monkeypatch.setenv('NAOTA_AGY_MCP_HOME', '0')
    monkeypatch.delenv('NAOTA_AGY_RESUME', raising=False)
    monkeypatch.delenv('NAOTA_AGY_ACP', raising=False)
    monkeypatch.delenv('NAOTA_AGY_FIRST_MESSAGE_GUARD', raising=False)
    monkeypatch.setattr(
        agy_mod,
        'co_co',
        lambda *names: any(flag in (agy_acp.HELP_MARK, '--input-format') for flag in names),
    )
    warm = warm_pool.Pool()
    monkeypatch.setattr(warm_pool, 'POOL', warm)
    yield warm
    asyncio.run(warm.close_all())


def make_cli(tmp_path):
    agy_cli = agy_mod.AntigravityCLI(
        cwd=str(tmp_path),
        tag='chat:guard:1',
        instructions='RULES\n' + MEMORY_RULE,
        model='gemini-3.8-flash-high',
    )
    agy_cli.cli_path = sys.executable
    agy_cli.mode = 'full'
    agy_cli.effort = None
    agy_cli.stream_turns = True
    agy_cli.warm_key = 'chat-guard'
    agy_cli.session_id = None
    agy_cli.resume_prompt = 'HDR\nnext'
    agy_cli.acp_args = lambda: [sys.executable, '-u', FAKE_ACP]
    agy_cli.stream_args = lambda cid='': [
        sys.executable,
        '-u',
        FAKE_STREAM,
        *(['--conversation', cid] if cid else []),
    ]
    return agy_cli


def sent_texts(tmp_path):
    log_file = tmp_path / 'agy' / 'received.jsonl'
    return (
        [json.loads(line)['text'] for line in log_file.read_text(encoding='utf-8').splitlines()]
        if log_file.exists()
        else []
    )


def test_acp_first_message_carries_the_question_on_top(tmp_path):
    async def drive():
        return [event async for event in make_cli(tmp_path).query(BUNDLE_TEXT)]

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(drive())
    first = sent_texts(tmp_path)[0]
    assert first.startswith('[LATEST USER MESSAGE') and USER_QUESTION in first[:1500]
    assert first.endswith(BUNDLE_TEXT)


def test_stream_json_first_message_carries_the_question_on_top(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_AGY_ACP', '0')

    async def drive():
        return [event async for event in make_cli(tmp_path).query(BUNDLE_TEXT)]

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(drive())
    first = sent_texts(tmp_path)[0]
    assert first.startswith('[LATEST USER MESSAGE') and USER_QUESTION in first[:1500]
