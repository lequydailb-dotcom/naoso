"""agy must still see the user's question when it trims the tail of a long first message.

Run with: python -m pytest tests/python/test_agy_first_message_guard.py

Reported by an owner: on Antigravity, an assistant with a 52.8 KB memory file was asked "can you
make images?". agy dropped the end of the first message (a "<truncated 21720 bytes>" marker
landed inside the memory), the question was the last thing in it, and the model answered that
the request had been cut off and asked for it again. Now, once the first message is long, the
latest user message is also copied to its top, on all three agy paths (ACP, stream-json,
one-shot)."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import sys
from pathlib import Path

import pytest

import agy_acp
import antigravity_cli
import compaction
import warm_pool

HERE = Path(__file__)
FAKE_ACP = str(HERE.with_name('_fake_agy_acp.py'))
FAKE_STREAM = str(HERE.with_name('_fake_agy_stream.py'))
LONG_RULES = (
    '- Khi khách hỏi giá nước mắm thì báo theo bảng giá mới nhất, không tự giảm giá.\n' * 600
)
INSTRUCTIONS = 'RULES\n' + LONG_RULES
QUESTION = 'em có tạo được ảnh không'
HISTORY_BUNDLE = f'[LỊCH SỬ]\nold turns\n{compaction.CURRENT_REQUEST_MARKER}\n{QUESTION}'
COPY_HEAD = '[LATEST USER MESSAGE'


def build_first(instructions, message):
    return antigravity_cli.first_message(instructions, message)


def test_a_short_message_is_left_alone():
    assert build_first('RULES', 'hi') == 'RULES\n\nhi'
    assert build_first('', 'hi') == 'hi'
    assert build_first(None, HISTORY_BUNDLE) == HISTORY_BUNDLE


def test_a_long_message_opens_with_the_latest_question():
    whole = build_first(INSTRUCTIONS, HISTORY_BUNDLE)
    top = whole[:1500]
    assert QUESTION in top, 'the question survives whatever agy cuts from the end'
    assert 'old turns' not in top, 'only the latest message is copied, not the older history'
    assert 'never ask the user to send it again' in top
    assert whole.endswith(HISTORY_BUNDLE), 'the full context is still there, in the same order'
    added = whole[: len(whole) - len(HISTORY_BUNDLE)]
    assert '\u2014' not in added and '\u2013' not in top


def test_a_huge_question_is_copied_as_head_plus_tail():
    huge = 'Viết lại đoạn sau:\n' + ('chữ ' * 5000) + '\nrồi tóm tắt trong 3 dòng'
    copied = build_first(INSTRUCTIONS, huge).split('[END OF COPY]')[0]
    assert 'Viết lại đoạn sau' in copied and 'rồi tóm tắt trong 3 dòng' in copied
    assert len(copied) < 7000


def test_the_length_threshold_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv('NAOTA_AGY_FIRST_MESSAGE_GUARD', '0')
    assert build_first('RULES', 'hi').startswith(COPY_HEAD)
    monkeypatch.setenv('NAOTA_AGY_FIRST_MESSAGE_GUARD', '10000000')
    untouched = INSTRUCTIONS.strip() + '\n\n' + HISTORY_BUNDLE
    assert build_first(INSTRUCTIONS, HISTORY_BUNDLE) == untouched


# Below, the real ACP and stream-json transports talk to the fake agy scripts.
def _pretend_flags_exist(*names):
    return any(flag in (agy_acp.HELP_MARK, '--input-format') for flag in names)


@pytest.fixture(autouse=True)
def isolated_agy(tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_AGY_DIR', str(tmp_path / 'agy'))
    monkeypatch.setenv('NAOTA_WARM_BUDGET_MB', '4000')
    monkeypatch.setenv('NAOTA_AGY_MCP_HOME', '0')
    for name in ('NAOTA_AGY_RESUME', 'NAOTA_AGY_ACP', 'NAOTA_AGY_FIRST_MESSAGE_GUARD'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(antigravity_cli, 'co_co', _pretend_flags_exist)
    fresh_pool = warm_pool.Pool()
    monkeypatch.setattr(warm_pool, 'POOL', fresh_pool)
    yield fresh_pool
    asyncio.run(fresh_pool.close_all())


def fake_cli(workdir):
    client = antigravity_cli.AntigravityCLI(
        cwd=str(workdir),
        tag='chat:guard:1',
        instructions=INSTRUCTIONS,
        model='gemini-3.8-flash-high',
    )

    def stream_command(cid=''):
        resume = ['--conversation', cid] if cid else []
        return [sys.executable, '-u', FAKE_STREAM, *resume]

    overrides = {
        'cli_path': sys.executable,
        'mode': 'full',
        'effort': None,
        'stream_turns': True,
        'warm_key': 'chat-guard',
        'session_id': None,
        'resume_prompt': 'HDR\nnext',
        'acp_args': lambda: [sys.executable, '-u', FAKE_ACP],
        'stream_args': stream_command,
    }
    for attribute, value in overrides.items():
        setattr(client, attribute, value)
    return client


def received_texts(workdir):
    log = workdir / 'agy' / 'received.jsonl'
    if not log.exists():
        return []
    return [json.loads(row)['text'] for row in log.read_text(encoding='utf-8').splitlines()]


def first_text_sent(workdir):
    async def collect():
        return [event async for event in fake_cli(workdir).query(HISTORY_BUNDLE)]

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(collect())
    return received_texts(workdir)[0]


def test_acp_puts_the_question_on_top(tmp_path):
    sent = first_text_sent(tmp_path)
    assert sent.startswith(COPY_HEAD) and QUESTION in sent[:1500]
    assert sent.endswith(HISTORY_BUNDLE)


def test_stream_json_puts_the_question_on_top(tmp_path, monkeypatch):
    monkeypatch.setenv('NAOTA_AGY_ACP', '0')
    sent = first_text_sent(tmp_path)
    assert sent.startswith(COPY_HEAD) and QUESTION in sent[:1500]
