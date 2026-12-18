"""Test prompt caching engine API. Chạy tay / CI:

    python tests/run.py engine_cache

Không cần API key, không chạm mạng - chỉ test logic đánh dấu cache_control:
- _anthropic_mark_last: copy-khi-đánh-dấu, KHÔNG mutate conv gốc, marker
  không tích luỹ qua các vòng tool (trần Anthropic 4 breakpoint/request).
- _or_mark_system: đánh dấu system OpenRouter (model Claude), không mutate
  or_messages.
- _is_claude_model: nhận diện model họ Claude.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - nạp server/ vào sys.path (xem tests/python/_paths.py)
import json
import sys
import os


from engine import (
    _anthropic_mark_last,
    _apply_anthropic_cache,  # noqa: E402
    _is_claude_model,
    _or_mark_system,
)

_failures = []


def expect(name, cond):
    print(('ok  ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


def count_markers(obj):
    """Đếm số cache_control trong 1 payload (đệ quy)."""
    if isinstance(obj, dict):
        return sum(count_markers(value) for value in obj.values()) + (
            1 if 'cache_control' in obj else 0
        )
    if isinstance(obj, list):
        return sum(count_markers(value) for value in obj)
    return 0


# == 1. _anthropic_mark_last: content dạng chuỗi ==
conv = [{'role': 'user', 'content': 'câu hỏi'}]
marked = _anthropic_mark_last(conv)
expect('str: message cuối được đánh dấu', count_markers(marked) == 1)
expect('str: conv gốc KHÔNG bị mutate', count_markers(conv) == 0)
expect('str: giữ nguyên text', marked[-1]['content'][0]['text'] == 'câu hỏi')

# == 2. _anthropic_mark_last: content dạng list (tool_result) ==
conv = [
    {'role': 'user', 'content': 'hỏi'},
    {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 't1', 'name': 'f', 'input': {}}]},
    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'content': 'kq'}]},
]
marked = _anthropic_mark_last(conv)
expect('list: chỉ 1 marker', count_markers(marked) == 1)
expect('list: marker nằm ở block cuối message cuối', 'cache_control' in marked[-1]['content'][-1])
expect('list: conv gốc sạch', count_markers(conv) == 0)

# == 3. Mô phỏng vòng tool: marker KHÔNG tích luỹ, mỗi request <= 4 breakpoint ==
sys_text = 'system prompt dài' * 100
tools = [{'name': 'tool_a', 'input_schema': {}}, {'name': 'tool_b', 'input_schema': {}}]
tools[-1]['cache_control'] = {'type': 'ephemeral'}  # như anthropic_chat_with_mcp làm 1 lần
conv = [{'role': 'user', 'content': 'hỏi'}]
for rnd in range(5):  # 5 vòng tool liên tiếp
    payload = {
        'messages': _anthropic_mark_last(conv),
        'tools': tools,
        'system': [{'type': 'text', 'text': sys_text, 'cache_control': {'type': 'ephemeral'}}],
    }
    count = count_markers(payload)
    if count > 4:
        expect(f'vòng {rnd}: {count} breakpoint vượt trần 4', False)
        break
    # giả lập model gọi tool + tool_result nối vào conv (như vòng thật)
    conv.append(
        {
            'role': 'assistant',
            'content': [{'type': 'tool_use', 'id': f't{rnd}', 'name': 'tool_a', 'input': {}}],
        }
    )
    conv.append(
        {
            'role': 'user',
            'content': [{'type': 'tool_result', 'tool_use_id': f't{rnd}', 'content': 'kq'}],
        }
    )
else:
    expect('5 vòng tool: breakpoint mỗi request luôn <= 4 (3)', True)
expect('5 vòng tool: conv gốc vẫn 0 marker', count_markers(conv) == 0)
expect('payload serialize được JSON', bool(json.dumps(payload)))

# == 4. _or_mark_system ==
msgs = [
    {'role': 'system', 'content': 'sys dài'},
    {'role': 'user', 'content': 'hỏi'},
    {'role': 'assistant', 'content': 'đáp'},
]
output = _or_mark_system(msgs)
expect(
    'or: system được đánh dấu',
    isinstance(output[0]['content'], list) and 'cache_control' in output[0]['content'][0],
)
expect('or: chỉ đánh dấu 1 chỗ', count_markers(output) == 1)
expect(
    'or: messages gốc KHÔNG mutate (or_messages sống qua nhiều lượt)',
    isinstance(msgs[0]['content'], str) and count_markers(msgs) == 0,
)
expect('or: user/assistant giữ nguyên object', output[1] is msgs[1] and output[2] is msgs[2])
expect(
    'or: không system → giữ nguyên',
    count_markers(_or_mark_system([{'role': 'user', 'content': 'x'}])) == 0,
)

# == 5. _is_claude_model ==
expect('claude qua openrouter', _is_claude_model('anthropic/claude-sonnet-4-6'))
expect('tên có claude', _is_claude_model('claude-opus-4-8'))
expect('gpt không phải claude', not _is_claude_model('openai/gpt-4o-mini'))
expect('None an toàn', not _is_claude_model(None))

# == 6. _apply_anthropic_cache (nhánh chat thuần - hành vi cũ giữ nguyên) ==
payload = {
    'system': 'sys',
    'messages': [
        {'role': 'user', 'content': 'a'},
        {'role': 'assistant', 'content': 'b'},
        {'role': 'user', 'content': 'c'},
    ],
}
_apply_anthropic_cache(payload)
expect('chat thuần: system thành block có marker', 'cache_control' in payload['system'][0])
expect('chat thuần: tổng breakpoint <= 4', count_markers(payload) <= 4)

if _failures:
    print(f'\nFAIL - {len(_failures)} test: {_failures}')
    sys.exit(1)
print('\nOK - test_engine_cache: tất cả pass')
