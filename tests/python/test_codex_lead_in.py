"""The short "let me check" line Codex writes before a step stays out of the customer reply.

    python tests/python/test_codex_lead_in.py      (offline, stand-in Codex)

Seen on a Messenger bot running Codex: the customer first got "Em tra danh sách lớp hiện có
để xác nhận ạ." and only then the real answer. Codex 0.160 `exec --json` sends such a lead-in
as a separate agent message (message, command, answer), and both readers glued every message of
the turn into `final`, which is what channels send. The app-server reader has its own test in
test_codex_steer_0213.py.
"""

import _paths  # noqa: F401
import asyncio
import sys
import tempfile

from claude_cli import CODEX_LEAD_IN_MAX, CodexCLI, codex_answer_text

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

failures = []


def check(label, passed, shown=''):
    tail = '' if passed else f'  [{shown!r}]'
    print(f'{"ok   " if passed else "FAIL "}{label}{tail}')
    if not passed:
        failures.append(label)


LEAD = 'Em tra danh sách lớp hiện có để xác nhận ạ.'
ANSWER = 'Dạ, Trung tâm có lớp Báo bài 2A ạ. Mình cần hỗ trợ con môn nào ạ?'
ASK_NAME = 'Mình cho em xin tên của con được không ạ?'
CANNOT_CHECK = 'Em chưa kiểm tra được vì nguồn dữ liệu đang lỗi ạ.'


def message(text, phase=None, before_step=False):
    item = {'text': text}
    if phase:
        item['phase'] = phase
    if before_step:
        item['before_step'] = True
    return item


def reply(*messages):
    return codex_answer_text(list(messages))


# How the reply is picked from the messages of one turn.
check(
    'commentary phase is dropped and final_answer kept',
    reply(message(LEAD, phase='commentary'), message(ANSWER, phase='final_answer')) == ANSWER,
)
check(
    'without phases a short message ahead of a step is a lead-in',
    reply(message(LEAD, before_step=True), message(ANSWER)) == ANSWER,
)
check(
    'two steps with two lead-ins still leave just the answer',
    reply(
        message(LEAD, before_step=True),
        message('Em xem lịch học tiếp ạ.', before_step=True),
        message(ANSWER),
    )
    == ANSWER,
)
check(
    'a question back to the customer with no step after it stays',
    reply(message(ASK_NAME)) == ASK_NAME,
)
check(
    'saying a step failed after a lead-in stays',
    reply(message(LEAD, before_step=True), message(CANNOT_CHECK)) == CANNOT_CHECK,
)
price_list = 'Bảng giá các lớp: ' + 'lớp 2A 500 nghìn, ' * 30
check(
    'a long message ahead of a step is real content, not a lead-in',
    len(price_list) > CODEX_LEAD_IN_MAX
    and reply(message(price_list, before_step=True), message('Đã lưu.'))
    == price_list + '\nĐã lưu.',
)
check(
    'final_answer ahead of a step stays, the phase beats the position',
    reply(message('Có ạ.', phase='final_answer', before_step=True)) == 'Có ạ.',
)
check(
    'a turn with nothing but lead-ins keeps them instead of going blank',
    reply(message(LEAD, phase='commentary')) == LEAD,
)
check('a turn with no messages gives an empty reply', reply() == '')


# The `codex exec --json` reader, fed the event order measured on Codex 0.160.
def command_item(status):
    return {'id': 'item_1', 'type': 'command_execution', 'command': 'ls', 'status': status}


def agent_message(item_id, text):
    return {'id': item_id, 'type': 'agent_message', 'text': text}


measured_turn = [
    {'type': 'thread.started', 'thread_id': 't1'},
    {'type': 'item.completed', 'item': agent_message('item_0', LEAD)},
    {'type': 'item.started', 'item': command_item('in_progress')},
    {'type': 'item.completed', 'item': command_item('completed')},
    {'type': 'item.completed', 'item': agent_message('item_2', ANSWER)},
    {'type': 'turn.completed', 'usage': {}},
]


def play(events):
    lines = ['import json'] + [f'print(json.dumps({event!r}), flush=True)' for event in events]
    cli = CodexCLI(cwd=tempfile.gettempdir())
    cli.cli_path = sys.executable
    cli._build_args = lambda: [sys.executable, '-c', '\n'.join(lines) + '\n']

    async def collect():
        return [frame async for frame in cli.query('x')]

    return asyncio.run(collect())


frames = play(measured_turn)
final = next((frame for frame in frames if frame['type'] == 'final'), {})
live_text = [frame['content'] for frame in frames if frame['type'] == 'text']
check(
    'exec: what the customer gets has no lead-in',
    final.get('content') == ANSWER,
    final.get('content'),
)
check(
    'exec: the lead-in still streams live for the owner chat and progress',
    live_text == [LEAD, '\n\n' + ANSWER],
    live_text,
)

print()
if failures:
    print(f'FAIL - {len(failures)} check(s) failed')
    sys.exit(1)
print('ALL PASS')
