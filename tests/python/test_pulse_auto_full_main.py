"""Chế độ Auto toàn quyền (14/11/2026): các chỗ nối nằm trong main.py.

    python tests/run.py pulse_auto_full_main -v

- `_pulse_tool_scan`: chỉ chat riêng của trợ lý mới chạy lượt có công cụ, nhóm thì không, và
  NAOTA_PULSE_TOOLS=0 tắt hẳn.
- `_pulse_scan_context`: ghép giờ của chủ (thứ, ngày, múi giờ), bộ nhớ về chủ, nhật ký hội thoại
  trong ngày, đoạn chat riêng gần nhất (có đánh dấu tin chủ động và phản hồi của chủ) và các mốc
  còn chờ.
- `_pulse_post`: nhắc nhở đi vào nhóm Nhắc lịch (khẩn), gợi ý vào nhóm Gợi ý của trợ lý (đáng chú
  ý), tin không ghi loại thì đi đường cũ; loại tin được lưu kèm tin.
- `_pulse_engine_for`: lượt có công cụ mang danh tính lượt `pulse` (việc nền chủ đã cho phép) và
  báo kết quả về chat riêng.

Test không gọi model nào: hễ có đường nào dựng engine thật là test dừng ngay.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-auto-main-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
os.environ.pop('NAOTA_PULSE_TOOLS', None)
brain_dir = Path(tempfile.mkdtemp(prefix='naota-auto-main-brain-'))
(brain_dir / 'agents').mkdir()
(brain_dir / 'agents' / 'lan.md').write_text(
    '---\nname: Lan\nrole: Trợ lý\n---\nBạn là Lan.\n', encoding='utf-8', newline='\n'
)

import main  # noqa: E402
import agent_pulse  # noqa: E402
import resonance_store  # noqa: E402
import turn_context  # noqa: E402

failed_labels = []


def check(name, condition, detail=''):
    marker = 'ok   ' if condition else 'FAIL '
    suffix = f'  {str(detail)[:500]}' if detail and not condition else ''
    print(marker + name + suffix)
    if not condition:
        failed_labels.append(name)


class RealEngineUsed(AssertionError):
    pass


def refuse_real_engine(*_args, **_kwargs):
    raise RealEngineUsed('test tried to build a REAL engine')


main.team_engine.build = refuse_real_engine
main.claude_engine = refuse_real_engine
main.CodexCLI = refuse_real_engine

pulse_store = main._resonance_store()
brain_key = main._brain_key(str(brain_dir))
owner = resonance_store.Principal('owner', 'owner', brain_key)
agent_key = pulse_store.agent_set_enabled(owner, 'lan', True)['agent_key']
dm_thread = f'dm:{agent_key}'
chats = main.get_store()

# --- Khi nào lượt quét được dùng công cụ ------------------------------------------------------
check(
    'chat riêng của chính trợ lý: được dùng công cụ',
    main._pulse_tool_scan(agent_key, dm_thread) is True,
)
check('trong nhóm: chỉ trả lời bằng chữ', main._pulse_tool_scan(agent_key, 'team:t1') is False)
check(
    'chat riêng của trợ lý khác: không được', main._pulse_tool_scan(agent_key, 'dm:khac') is False
)
os.environ['NAOTA_PULSE_TOOLS'] = '0'
check(
    'NAOTA_PULSE_TOOLS=0 tắt hẳn lượt có công cụ',
    main._pulse_tool_scan(agent_key, dm_thread) is False,
)
os.environ.pop('NAOTA_PULSE_TOOLS', None)

# --- Khối ngữ cảnh đưa cho lượt quét ----------------------------------------------------------
memory_dir = main._brain_memory_dir(brain_key)
memory_index = memory_dir / 'MEMORY.md'
memory_index.write_text(
    '# Bộ nhớ\n- [Chạy bộ](facts/chay-bo.md) - chủ đăng ký 21 km ở Tràng An\n', encoding='utf-8'
)
main.log_conversation(brain_key, 'Mai anh chạy 21 km ở Tràng An, xuất phát 5h45', 'Dạ, em nhớ rồi')
dm_session, _slug = main._pulse_dm_session(agent_key)
chats.append_message(dm_session, 'user', 'Nhắc anh lấy BIB nhé')
proactive_id = chats.append_message(dm_session, 'assistant', 'Anh ơi, quầy BIB mở 9h-20h hôm nay.')
agent_pulse.record_proactive(pulse_store, agent_key, dm_thread, dm_session, proactive_id)
chats.set_dm_reaction(
    dm_session, proactive_id, value='love', nonce='auto-love-1', agent_key=agent_key
)
now = time.time()
pending = [{'at': now + 5 * 3600, 'note': 'Kiểm bãi gửi xe'}]
agent_pulse.add_followups(pulse_store, agent_key, dm_thread, pending, at=now)

context = main._pulse_scan_context(agent_key, dm_thread, time.time())
before_recent_chat = context.split('## Chủ vừa')[0]
check(
    'ngữ cảnh ghi giờ của chủ kèm thứ, ngày và múi giờ',
    '## Giờ hiện tại của chủ' in context
    and main.localefmt.ten_tz() in context
    and any(day in context for day in main._PULSE_WEEKDAYS),
    context[:300],
)
check('ngữ cảnh có phần bộ nhớ về chủ', '21 km ở Tràng An' in before_recent_chat, context[:800])
check(
    'ngữ cảnh có nhật ký trong ngày, được bọc như dữ liệu',
    'xuất phát 5h45' in context and '<chat_data>' in context,
    context,
)
check(
    'ngữ cảnh có chat riêng gần đây, tin chủ động có nhãn riêng',
    'Nhắc anh lấy BIB' in context and 'Bạn (tin chủ động): Anh ơi, quầy BIB' in context,
    context[-900:],
)
check(
    'ngữ cảnh ghi lại phản hồi của chủ trên tin chủ động',
    '[chủ phản hồi: love]' in context,
    context[-900:],
)
check(
    'ngữ cảnh liệt kê mốc còn chờ cùng mã để huỷ',
    'Kiểm bãi gửi xe' in context and '#1' in context,
    context[-300:],
)
own_text = context.replace(memory_index.read_text(encoding='utf-8'), '')
check('phần chữ Naota tự thêm không có gạch ngang dài', '\u2014' not in own_text)

# --- Gửi tin: nhắc nhở và gợi ý rơi vào đúng nhóm hòm thư --------------------------------------
inbox_calls = []
saved_inbox, saved_loop = main._bo_vao_hom_thu, main._pulse_on_loop
main._bo_vao_hom_thu = lambda *args, **kwargs: {'args': args, **kwargs}
main._pulse_on_loop = inbox_calls.append
outgoing = [
    (
        'Anh ơi, mai 5h45 xuất phát.',
        {'source_ref': 'followup:1', 'kind': 'reminder', 'did': ['Thêm lịch'], 'decision_id': None},
    ),
    (
        'Anh xem điều khoản referral.',
        {'source_ref': 'pulse:x', 'kind': 'suggestion', 'decision_id': 3},
    ),
    ('Tin kiểu cũ', {'source_ref': 'goal:g1', 'decision_id': 4}),
]
try:
    sent = [main._pulse_send(agent_key, dm_thread, text, info) for text, info in outgoing]
finally:
    main._bo_vao_hom_thu, main._pulse_on_loop = saved_inbox, saved_loop
check(
    'cả ba tin được lưu vào chat riêng', all(r and r.get('message_id') for r in sent), tuple(sent)
)
reminder_entry = inbox_calls[0]
check(
    'nhắc nhở vào nhóm Nhắc lịch với mức khẩn',
    reminder_entry.get('group') == 'reminder' and reminder_entry.get('level') == 'urgent',
    reminder_entry,
)
suggestion_entry = inbox_calls[1]
check(
    'gợi ý vào nhóm Gợi ý của trợ lý với mức đáng chú ý',
    suggestion_entry.get('group') == 'suggest' and suggestion_entry.get('level') == 'important',
    suggestion_entry,
)
untyped_entry = inbox_calls[2]
check(
    'tin không ghi loại vẫn đi đường cũ (nhóm theo nguồn pulse)',
    untyped_entry.get('group') == '' and untyped_entry.get('source') == 'pulse',
    untyped_entry,
)
stored = chats.team_message(dm_session, int(sent[0]['message_id'])) or {}
stored_meta = stored.get('meta') or {}
check(
    'tin lưu kèm loại tin và việc đã làm',
    stored_meta.get('kind') == 'reminder'
    and stored_meta.get('did') == ['Thêm lịch']
    and stored_meta.get('proactive') is True,
    stored_meta,
)

# --- Danh tính lượt khi lượt quét dùng công cụ ------------------------------------------------
observed = {}


def fake_team_engine_for(team, key, role):
    async def execute(request):
        observed['turn'] = dict(turn_context.current() or {})
        observed['req'] = request
        return {'text': '{"action": "none"}', 'tokens_in': 1, 'tokens_out': 1}

    return 'fake', 'fake-model', execute


saved_engine_for = main._team_engine_for
main._team_engine_for = fake_team_engine_for
try:
    _provider, _model, run_turn = main._pulse_engine_for(agent_key, dm_thread, 'scan')
    tool_request = {
        'system': 's',
        'prompt': 'p',
        'turn_id': 'pulse:k:dm:1',
        'tool_turn': True,
        'engine_started': None,
    }
    asyncio.run(run_turn(tool_request))
    identity = observed.get('turn') or {}
    check(
        'lượt có công cụ mang danh tính `pulse` và báo về chat riêng của trợ lý',
        identity.get('kenh') == 'pulse'
        and identity.get('chat_id') == f'{main.WEB_CHAT_PREFIX}{dm_session}'
        and identity.get('session_id') == dm_session,
        identity,
    )
    check(
        'lượt có công cụ có khoá chạy đúng một lần theo mã lượt',
        identity.get('job') == 'pulse:pulse:k:dm:1',
        identity,
    )
    check(
        'engine nhận yêu cầu còn nguyên tool_turn',
        observed['req'].get('tool_turn') is True,
        observed['req'],
    )
    check('xong lượt thì danh tính lượt được gỡ', turn_context.current() is None)
    observed.clear()
    text_request = {'system': 's', 'prompt': 'p', 'turn_id': 'pulse:k:dm:2', 'engine_started': None}
    asyncio.run(run_turn(text_request))
    check(
        'lượt chỉ chữ thì không mang danh tính `pulse`',
        (observed.get('turn') or {}).get('kenh') != 'pulse',
        observed,
    )
finally:
    main._team_engine_for = saved_engine_for

import team_dispatch  # noqa: E402

check(
    'lượt Auto tính là việc nền chủ cho phép (được giao việc cho nhóm như nhắc hẹn)',
    'pulse' in team_dispatch.SCHEDULED,
)

if failed_labels:
    print(f'\n{len(failed_labels)} FAIL')
    raise SystemExit(1)
print('\nTẤT CẢ OK')
