"""Antigravity reports tool calls inside `step_update`, not as a top-level `tool_call` event.

Run with: python tests/run.py agy_buoc_tool

Background: the chat gained a step-by-step progress block, yet an Antigravity brain showed no
steps at all; the answer still arrived in one piece.

Capturing raw NDJSON from `agy` 1.2.8 (`agy --output-format stream-json -p "..."`) shows that
every step arrives under one event name, with the kind of step nested one level down:

    {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": ".."}}
    {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command",
                                             "state": "ACTIVE", "step_index": 2, ...}}
    {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command",
                                             "state": "DONE", "duration_seconds": ..., ...}}

The event reader took the kind from `type`/`event`, so it always saw "step_update" and never
looked at `step_type`. Its tool branch only fired for a top-level kind, which the real CLI never
sends. Every tool call was dropped: nothing to draw in the chat, and the `co_tool` flag stayed
off, so Naota believed the turn had touched nothing outside and could safely be retried.

The fixtures below follow the captured stream key for key.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

from antigravity_cli import AntigravityCLI  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  [{detail}]'
    print(line)
    if not passed:
        failures.append(label)


def step_event(index, state, kind, **fields):
    body = {'step_index': index, 'state': state, 'step_type': kind, **fields}
    return {'event': 'step_update', 'step_update': body}


def tool_step(index, state, tool='run_command'):
    """Keys as captured: an ACTIVE step has no duration_seconds, a DONE step does."""
    info = {'name': tool, 'parameters': {'CommandLine': 'ls'}}
    event = step_event(index, state, 'tool', tool_name=tool, tool_info=info)
    event['step_update'] = {'conversation_id': 'c1', **event['step_update']}
    if state == 'DONE':
        event['step_update']['duration_seconds'] = 0.42
    return event


def text_step(index, delta):
    event = step_event(index, 'DONE', 'agent_response', text_delta=delta)
    event['step_update'] = {'conversation_id': 'c1', **event['step_update']}
    return event


def mcp_step(index, params):
    info = {'name': 'call_mcp_tool', 'parameters': params}
    return step_event(index, 'ACTIVE', 'tool', tool_name='call_mcp_tool', tool_info=info)


def feed(events):
    """Push events through the engine's own reader; return (emitted events, text pieces)."""
    cli = AntigravityCLI(tag='test')
    text_parts = []
    reader_state = {}
    emitted = []
    for event in events:
        emitted.extend(cli._doi_su_kien(dict(event), text_parts, reader_state))
    return emitted, text_parts


def of_type(emitted, kind):
    return [event for event in emitted if event.get('type') == kind]


def kinds(emitted):
    return [event.get('type') for event in emitted]


def joined(text_parts):
    return ''.join(part for part in text_parts if part)


# An ACTIVE tool step becomes exactly one tool_call.
emitted, _ = feed([tool_step(2, 'ACTIVE')])
calls = of_type(emitted, 'tool_call')
check('step_update/tool ACTIVE -> sinh tool_call', len(calls) == 1, emitted)
check(
    'tool_call mang đúng tên công cụ',
    bool(calls) and calls[0].get('name') == 'run_command',
    calls[0].get('name') if calls else '',
)

# ACTIVE then DONE for the same step: one call plus one result.
emitted, _ = feed([tool_step(2, 'ACTIVE'), tool_step(2, 'DONE')])
check(
    'một bước ACTIVE rồi DONE chỉ đếm là MỘT lần gọi',
    len(of_type(emitted, 'tool_call')) == 1,
    kinds(emitted),
)
check('bước xong thì báo tool_result', len(of_type(emitted, 'tool_result')) == 1, kinds(emitted))

# A step seen only as DONE (the turn was cut short) must still show up.
emitted, _ = feed([tool_step(7, 'DONE')])
check(
    'bước chỉ thấy DONE vẫn sinh tool_call (không nuốt mất bước)',
    len(of_type(emitted, 'tool_call')) == 1,
    kinds(emitted),
)

# Two different step_index values are two calls.
two_steps = [
    tool_step(2, 'ACTIVE'),
    tool_step(2, 'DONE'),
    tool_step(4, 'ACTIVE'),
    tool_step(4, 'DONE'),
]
emitted, _ = feed(two_steps)
check(
    'hai bước khác nhau đếm thành hai lần gọi',
    len(of_type(emitted, 'tool_call')) == 2,
    kinds(emitted),
)

# Text steps are untouched: agent_response still builds the answer.
emitted, text_parts = feed([text_step(1, 'Xin '), text_step(3, 'chào!')])
check('agent_response vẫn chỉ là chữ, không thành bước', not emitted, emitted)
check('chữ vẫn gom đủ vào câu trả lời', ''.join(text_parts) == 'Xin chào!', text_parts)

# The older top-level shape is still understood, so other CLI builds keep working.
emitted, _ = feed([{'event': 'tool_call', 'tool_name': 'read_file'}])
check(
    'hình dạng tool_call tầng ngoài vẫn nhận như trước',
    [event.get('name') for event in of_type(emitted, 'tool_call')] == ['read_file'],
    emitted,
)

# The whole captured turn: three tool calls, and no tool names leaking into the answer.
captured_turn = [
    text_step(1, None),
    tool_step(2, 'ACTIVE'),
    tool_step(2, 'DONE'),
    text_step(3, None),
    tool_step(4, 'ACTIVE'),
    tool_step(4, 'DONE'),
    text_step(5, 'Tôi đang tìm kiếm file `a.txt`...'),
    text_step(7, None),
    tool_step(8, 'ACTIVE'),
    text_step(9, 'Đang kiểm tra các thư mục phổ biến...\n'),
]
emitted, text_parts = feed(captured_turn)
check(
    'luồng thật: đếm đúng 3 lần gọi công cụ',
    len(of_type(emitted, 'tool_call')) == 3,
    kinds(emitted),
)
check(
    'luồng thật: câu trả lời không lẫn tên công cụ',
    'run_command' not in joined(text_parts),
    text_parts,
)
check('luồng thật: câu trả lời vẫn đủ chữ', 'Tôi đang tìm kiếm' in joined(text_parts), text_parts)

# agy 1.5.15: the chat gets the raw parameters, and a DONE step's output is the result.
emitted, _ = feed([tool_step(2, 'ACTIVE'), tool_step(2, 'DONE')])
calls = of_type(emitted, 'tool_call')
check(
    "tool_call carries agy's own parameters",
    bool(calls) and calls[0].get('input') == {'CommandLine': 'ls'},
    calls[0].get('input') if calls else '',
)
finished = tool_step(2, 'DONE')
finished['step_update']['tool_info']['output'] = 'Command exited with code 0.\nOutput: a.txt'
emitted, _ = feed([finished])
results = of_type(emitted, 'tool_result')
check(
    "tool_result carries the tool's output",
    bool(results) and 'a.txt' in results[0].get('content', ''),
    results,
)

# As captured, hub tools go through call_mcp_tool -> naota_run_tool {name, args}.
hub_workflow = {
    'ServerName': 'naota',
    'ToolName': 'naota_run_tool',
    'Arguments': {'name': 'naota_workflow', 'args': {'op': 'runs'}},
    'toolAction': 'Calling naota_workflow',
    'toolSummary': 'List workflow runs',
}
calls = of_type(feed([mcp_step(3, hub_workflow)])[0], 'tool_call')
check(
    'call_mcp_tool through the hub shows the real tool',
    bool(calls) and calls[0]['name'] == 'naota_workflow',
    calls,
)
check(
    "its own arguments, with the model's summary for the label",
    bool(calls) and calls[0]['input'] == {'op': 'runs', 'toolSummary': 'List workflow runs'},
    calls,
)

direct_pos = {'ServerName': 'pos', 'ToolName': 'pos_order', 'Arguments': '{"query": "today"}'}
calls = of_type(feed([mcp_step(4, direct_pos)])[0], 'tool_call')
check(
    'a direct MCP tool: its name and its (JSON string) arguments',
    bool(calls) and calls[0]['name'] == 'pos_order' and calls[0]['input'] == {'query': 'today'},
    calls,
)

calls = of_type(feed([mcp_step(5, {'ServerName': 'naota'})])[0], 'tool_call')
check(
    'no ToolName: left as call_mcp_tool, nothing invented',
    bool(calls) and calls[0]['name'] == 'call_mcp_tool',
    calls,
)

import tool_label  # noqa: E402

hub_task = {
    'ServerName': 'naota',
    'ToolName': 'naota_run_tool',
    'Arguments': {'name': 'naota_task', 'args': {'title': 'Viết bài'}},
}
calls = of_type(feed([mcp_step(6, hub_task)])[0], 'tool_call')
label_detail = tool_label.chi_tiet(calls[0]) if calls else ''
check(
    'hub call label reads the inner arguments',
    bool(calls) and label_detail == 'Viết bài',
    label_detail,
)

# agy 1.5.15 names cached input cache_read_tokens; reading `cached` always gave 0.
final_result = {
    'event': 'result',
    'result': {
        'status': 'SUCCESS',
        'response': 'x',
        'usage': {'input_tokens': 100, 'output_tokens': 5, 'cache_read_tokens': 900},
    },
}
usage = of_type(feed([final_result])[0], 'usage')
check('usage counts cache_read_tokens', bool(usage) and usage[0]['cached'] == 900, usage)


def test_agy_bao_buoc_tool():
    assert not failures, failures


if __name__ == '__main__':
    print(('\nFAILED: ' + ', '.join(failures)) if failures else '\nAll passed')
    sys.exit(1 if failures else 0)
