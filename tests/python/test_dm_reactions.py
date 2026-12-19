"""T2: reaction ở chat riêng qua đường host thật (main.app, TestClient). Hợp đồng team-chat-t2-contract
mục 4; thiết kế mục 4.1, 4.3.

Chạy: python tests/run.py dm_reactions -v

Test này không gọi model nào. Mọi đường dựng engine thật (engine nhóm, engine chat Claude/Codex,
engine Cộng hưởng) đều bị thay bằng hàm ném lỗi, nên lỡ đi tới là test dừng ngay.

Các ca được kiểm:
- đủ sáu giá trị cảm xúc, đổi rồi bỏ, gửi lại cùng nonce, nonce đã dùng cho tin khác (409),
  bấm vào tin không phải câu trả lời (409) và các thân request sai;
- content_sha / seen_sha (cờ stale), lịch sử trả về có reaction, gói WS chat_reaction và
  turn_saved, reaction còn nguyên sau khi mở lại kho;
- khối phản hồi đi vào lượt `agent:<slug>` kế tiếp của ĐÚNG trợ lý;
- mốc bật lại Cộng hưởng ở route của chủ và ở lệnh của trưởng nhóm.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import os
import re
from hashlib import sha256
from inspect import getsource
from pathlib import Path
from tempfile import mkdtemp

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-dm-react-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
BR = Path(mkdtemp(prefix='naota-dm-react-brain-'))
AGENTS = BR / 'agents'
AGENTS.mkdir()


def write_agent(slug, name):
    body = f'---\nname: {name}\nrole: Trợ lý\n---\nBạn là {name}.\n'
    (AGENTS / f'{slug}.md').write_text(body, encoding='utf-8', newline='\n')


write_agent('lan', 'Lan')
write_agent('minh', 'Minh')

import main  # noqa: E402
import agent_ledger  # noqa: E402
import sessions  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from resonance_store import Principal  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{detail}")
    if not cond:
        failures.append(name)


class RealEngineUsed(AssertionError):
    """Raised when some path tries to build an engine that would call a real model."""


def refuse_real_engine(*args, **kwargs):
    raise RealEngineUsed('test tried to build a REAL engine; reactions must never call a model')


# Chặn sẵn: không lối nào dẫn tới model thật.
for owner, attr in (
    (main.team_engine, 'build'),
    (main, 'claude_engine'),
    (main, 'CodexCLI'),
    (main, '_resonance_engine'),
):
    setattr(owner, attr, refuse_real_engine)

frames = []


async def capture_frame(frame):
    frames.append(frame)


main._CHAT_RUNTIME.publish = capture_frame
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
db = main.get_store()
Q = f'?brain={BR}'
resonance = main._resonance_store()
BK = main._brain_key(str(BR))
OWNER = Principal('owner', 'owner', BK)


def open_chat(channel=None):
    extra = {'channel': channel} if channel else {}
    return db.create_session(brain=str(BR), **extra)


S_LAN, S_MINH, S_MAIN = open_chat('agent:lan'), open_chat('agent:minh'), open_chat()
u1 = db.append_message(S_LAN, 'user', 'Viết giúp bài giới thiệu')
a1 = db.append_message(S_LAN, 'assistant', 'Đây là bài giới thiệu của Lan')
a2 = db.append_message(S_LAN, 'assistant', 'Bản thứ hai của Lan')
am = db.append_message(S_MINH, 'assistant', 'Câu trả lời của Minh')
ax = db.append_message(S_MAIN, 'assistant', 'Câu của Naota')


def react(sid, mid, **body):
    return client.post(f'/sessions/{sid}/messages/{mid}/reaction{Q}', json=body)


def by_id(rows, mid):
    return next(row for row in rows if row['id'] == mid)


def history(path):
    return client.get(path).json()['messages']


SIX = ('like', 'love', 'haha', 'wow', 'sad', 'angry')
for n, value in enumerate(SIX):
    resp = react(S_LAN, a1, value=value, nonce=f'six-{n}')
    check(
        f'chọn {value}: 200, lưu nguyên giá trị',
        resp.status_code == 200 and resp.json()['reaction']['value'] == value,
        resp.text,
    )
R = resp.json()['reaction']
R_FIELDS = set(
    'value reasons axis comment stale status status_reason source_kind revision updated_at'.split()
)
check(
    'khuôn R đúng hợp đồng (đủ trường, không thừa)',
    set(R) == R_FIELDS and R['source_kind'] == 'owner' and R['revision'] == 6,
    R,
)
why = R['status_reason']
check(
    "trợ lý tắt Cộng hưởng: 'Đã nhận, chỉ lưu' kèm lý do Cộng hưởng đang tắt",
    R['status'] == 'stored_only' and any(word in why for word in ('đang tắt', 'is off')),
    R,
)
R = react(
    S_LAN,
    a1,
    value='none',
    reasons=['too_long'],
    axis='should_silent',
    comment='Gọn hơn',
    nonce='change',
).json()['reaction']
check(
    'đổi: bỏ emoji, giữ lý do, trục nói/im, góp ý',
    R['value'] is None
    and (R['reasons'], R['axis'], R['comment']) == (['too_long'], 'should_silent', 'Gọn hơn'),
    R,
)
rows_before, frames_before = len(db.dm_reaction_log(S_LAN, a1)), len(frames)
resp = react(S_LAN, a1, value='love', nonce='change')
check(
    'gửi lại cùng nonce: 200, trả trạng thái hiện tại, không ghi thêm dòng, không đẩy WS',
    resp.status_code == 200
    and resp.json()['reaction']['comment'] == 'Gọn hơn'
    and len(db.dm_reaction_log(S_LAN, a1)) == rows_before
    and len(frames) == frames_before,
    resp.text,
)
resp = react(S_LAN, a2, value='love', nonce='change')
check(
    'nonce đã dùng cho tin khác: 409',
    resp.status_code == 409 and resp.json()['ok'] is False,
    resp.text,
)
resp = react(S_LAN, a1, value=None, reasons=[], axis='', comment='', nonce='clear')
check(
    'bỏ hết: reaction null', resp.status_code == 200 and resp.json()['reaction'] is None, resp.text
)
last_row = db.dm_reaction_log(S_LAN, a1)[-1]
check(
    'nhật ký trước/sau của lần bỏ',
    last_row['next'] is None and last_row['prev']['comment'] == 'Gọn hơn',
)
BAD_REQUESTS = (
    ('tin của người dùng', S_LAN, u1, {'value': 'like', 'nonce': 'u'}, 409),
    ('tin không có', S_LAN, 999999, {'value': 'like', 'nonce': 'x'}, 404),
    ('tin của phiên khác', S_LAN, am, {'value': 'like', 'nonce': 'y'}, 404),
    ('phiên không có', 'khong-co', a1, {'value': 'like', 'nonce': 'z'}, 404),
    ('giá trị lạ', S_LAN, a1, {'value': 'thumbs', 'nonce': 'b1'}, 400),
    ('lý do lạ', S_LAN, a1, {'value': 'like', 'reasons': ['hay'], 'nonce': 'b2'}, 400),
    ('trục lạ', S_LAN, a1, {'value': 'like', 'axis': 'loud', 'nonce': 'b3'}, 400),
    ('góp ý quá 500', S_LAN, a1, {'value': 'like', 'comment': 'x' * 501, 'nonce': 'b4'}, 400),
    ('nonce rỗng', S_LAN, a1, {'value': 'like', 'nonce': ''}, 400),
    ('nonce quá 100', S_LAN, a1, {'value': 'like', 'nonce': 'n' * 101}, 400),
)
for label, sid, mid, body, code in BAD_REQUESTS:
    resp = react(sid, mid, **body)
    check(
        f'{label}: {code}',
        resp.status_code == code and resp.json().get('ok') is False,
        (resp.status_code, resp.text),
    )

# Mã băm nội dung (content_sha), mã băm lúc xem (seen_sha) và lịch sử trả về.
page = history(f'/sessions/{S_LAN}/messages')
SHA_A2 = sha256('Bản thứ hai của Lan'.encode('utf-8')).hexdigest()
second = by_id(page, a2)
check(
    'GET messages: mỗi tin có content_sha của nội dung đã lưu',
    second['content_sha'] == SHA_A2 and all(row.get('content_sha') for row in page),
)
check(
    'GET messages: tin assistant có reaction (null khi chưa có), tin user không có khoá reaction',
    'reaction' in second and second['reaction'] is None and 'reaction' not in by_id(page, u1),
)
resp = react(S_LAN, a2, value='wow', nonce='seen-ok', seen_sha=SHA_A2)
check('seen_sha khớp: stale false', resp.json()['reaction']['stale'] is False)
resp = react(
    S_LAN,
    a2,
    value='sad',
    reasons=['wrong_facts'],
    comment='Sai số liệu',
    nonce='seen-old',
    seen_sha='hash-cu',
)
check(
    'seen_sha lệch: stale true, vẫn nhận',
    resp.status_code == 200 and resp.json()['reaction']['stale'] is True,
)
page = history(f'/sessions/{S_LAN}/messages')
check('lịch sử mang reaction (F5)', by_id(page, a2)['reaction']['value'] == 'sad')
limited = history(f'/sessions/{S_LAN}?limit=10')
row_a2 = by_id(limited, a2)
check(
    'GET /sessions/{id}?limit= (mở phiên từ lịch sử) cũng mang reaction và content_sha mọi tin',
    row_a2['reaction']['value'] == 'sad'
    and all(row.get('content_sha') for row in limited)
    and row_a2['content_sha'] == SHA_A2
    and 'reaction' not in by_id(limited, u1)
    and by_id(limited, a1)['reaction'] is None,
    limited[:2],
)
unlimited = history(f'/sessions/{S_LAN}')
check(
    'GET /sessions/{id} (không limit) cũng vậy',
    by_id(unlimited, a2)['reaction']['value'] == 'sad'
    and all(row.get('content_sha') for row in unlimited),
)
pushed = [f for f in frames if f.get('type') == 'chat_reaction' and f.get('message_id') == a2]
check(
    'gói WS chat_reaction sau mỗi lần ghi, mang R',
    len(pushed) == 2
    and pushed[-1]['session_id'] == S_LAN
    and pushed[-1]['reaction']['value'] == 'sad',
    pushed,
)
reopened = sessions.SessionStore(db_path=db.db_path)
check('giữ qua mở lại kho (restart)', reopened.dm_reaction_of(S_LAN, a2)['value'] == 'sad')

# Ai là tác giả câu trả lời, và trang Trò chuyện chính.
pin = resonance.session_pin(S_LAN)
lan = resonance.agent(BK, 'lan')
check(
    'tác giả do host tra: phiên agent:lan ghim vào mã của Lan (Cộng hưởng vẫn tắt)',
    pin
    and lan
    and pin['agent_key'] == lan['agent_key']
    and lan['enabled'] is False
    and db.dm_reaction_of(S_LAN, a2)['agent_key'] == lan['agent_key'],
)
resp = react(S_MAIN, ax, value='like', nonce='main-1')
check(
    "trang Trò chuyện chính: lưu, agent rỗng, trạng thái 'Đã nhận'",
    resp.json()['reaction']['status'] == 'received'
    and db.dm_reaction_of(S_MAIN, ax)['agent_key'] == '',
)

# Gói turn_saved được đẩy ra khi một lượt vừa lưu xong.
frames.clear()
saved_id = asyncio.run(
    main._persist_turn(db, S_LAN, str(BR), 'hỏi tiếp', 'Trả lời mới.\n<!-- NAOTA_ASK: {} -->')
)
saved_frames = [f for f in frames if f.get('type') == 'turn_saved']
saved_row = db.message_row(S_LAN, saved_id) if isinstance(saved_id, int) else None
check(
    '_persist_turn trả mã tin câu trả lời',
    isinstance(saved_id, int) and saved_row and saved_row['role'] == 'assistant',
)
first_saved = saved_frames[0] if len(saved_frames) == 1 else {}
check(
    'gói turn_saved {session_id, message_id, content_sha của nội dung đã lưu}',
    len(saved_frames) == 1
    and first_saved['session_id'] == S_LAN
    and first_saved['message_id'] == saved_id
    and first_saved['content_sha'] == sessions.content_sha(saved_row['content']),
    saved_frames,
)
persist_src = getsource(main._persist_turn)
check(
    'turn_saved được CHỜ gửi xong trong _persist_turn (không create_task), nên luôn đi trước turn_done',
    all(
        needle in persist_src
        for needle in ('await _CHAT_RUNTIME.publish(saved_frame)', '"type": "turn_saved"')
    ),
)
main_src = getsource(main)
after_run_turn = main_src.index('async def run_turn(') + 10
next_defs = [main_src.find(head, after_run_turn) for head in ('\nasync def ', '\ndef ')]
# Đoạn từ _do_turn tới hết run_turn: _do_turn lưu lượt, run_turn gửi turn_done khi nó xong.
turn_src = main_src[main_src.index('async def _do_turn(') : min(x for x in next_defs if x != -1)]
persist_at = [m.start() for m in re.finditer(re.escape('await _persist_turn('), turn_src)]


def done_follows(at):
    # The voice turn sends its turn_done through close_turn(), which wraps the frame.
    return any(turn_src.find(marker, at) != -1 for marker in ('"turn_done"', 'await close_turn('))


check(
    'mọi chỗ lưu lượt trong _do_turn có gói turn_done ĐI SAU (turn_saved trước turn_done)',
    bool(persist_at) and all(map(done_follows, persist_at)),
    len(persist_at),
)
check(
    '_persist_turn rỗng: không lưu, trả None',
    asyncio.run(main._persist_turn(db, S_LAN, str(BR), 'u', '')) is None,
)

# Lượt `agent:<slug>` kế tiếp nhận khối phản hồi, và chỉ của đúng trợ lý đó.
react(S_MINH, am, value='angry', comment='MINH_ONLY_FEEDBACK', nonce='minh-1')
prompt_lan = main._agent_turn_system_prompt(str(BR), 'lan', S_LAN)
prompt_minh = main._agent_turn_system_prompt(str(BR), 'minh', S_MINH)
LAN_FEEDBACK = (
    'Phản hồi gần đây của chủ',
    '😢 (sad)',
    'Sai dữ kiện',
    'Sai số liệu',
    'Bản thứ hai của Lan',
    'đừng coi là chấm điểm',
)
check(
    'lượt agent:lan kế tiếp có khối phản hồi của chủ (emoji, lý do, góp ý, đoạn trích, câu dặn)',
    all(piece in prompt_lan for piece in LAN_FEEDBACK),
    prompt_lan[-900:],
)
check(
    'khối phản hồi của trợ lý khác không lọt vào lượt của Lan',
    'MINH_ONLY_FEEDBACK' not in prompt_lan,
)
check(
    'lượt agent:minh chỉ thấy phản hồi của Minh',
    'MINH_ONLY_FEEDBACK' in prompt_minh and 'Sai số liệu' not in prompt_minh,
)
S_LAN2 = open_chat('agent:lan')
check(
    'phiên chat riêng khác của cùng trợ lý dùng chung ngữ cảnh dm:<agent_key>',
    'Sai số liệu' in main._agent_turn_system_prompt(str(BR), 'lan', S_LAN2),
)
PROMPT_JOINS = (
    '_agent_chat_prompt(self.brain, slug, conv_sid=self.sid, skill_served=skill_served)\n',
    '+ _session_block(self.sid)\n',
    '+ _dm_feedback_prompt(self.brain, slug, self.sid)\n',
    # T3 phần L: hai nơi ghép prompt đều thêm bài học của chat riêng và bài học chung.
    '+ _dm_lessons_prompt(self.brain, slug, self.sid))',
    # Both also carry the project of the chat (an assistant's chat can sit in a project).
    '+ _agent_project_block(slug, self.sid)\n',
    'parts = (\n        _agent_chat_prompt(brain, slug, channel, conv_sid),'
    '\n        _agent_project_block(slug, conv_sid),'
    '\n        _session_block(conv_sid),'
    '\n        _dm_feedback_prompt(brain, slug, conv_sid),'
    '\n        _dm_lessons_prompt(brain, slug, conv_sid),',
)
check(
    'lượt chat trợ lý ghép khối phản hồi giống hệt _agent_turn_system_prompt',
    all(join in main_src for join in PROMPT_JOINS),
)

# Bật Cộng hưởng: route của chủ ghi resumed_at, phản hồi mới sinh đúng một lý do đánh thức.
resp = client.post(f'/resonance/agents/toggle{Q}', json={'slug': 'lan', 'enabled': True})
check('route bật Cộng hưởng của chủ: 200', resp.status_code == 200, resp.text)
check('route của chủ ghi resumed_at', (resonance.resumed_at(lan['agent_key']) or 0) > 0)
wake = agent_ledger.WakeReasons(resonance)
resp = react(S_LAN, a1, value='love', nonce='on-1')
react(S_LAN, a2, value='like', nonce='on-2')
reasons = wake.reasons(agent_key=lan['agent_key'])
check(
    "Cộng hưởng bật: 'Chờ xem xét', hai lần bấm gom một lý do ở dm:<agent_key>",
    resp.json()['reaction']['status'] == 'pending_review'
    and len(reasons) == 1
    and reasons[0]['context_ref'] == f"dm:{lan['agent_key']}"
    and len(wake.sources(reasons[0]['id'])) == 2,
    reasons,
)
fresh_refs = {f"rx:dm:{db.dm_reaction_of(S_LAN, mid)['log_id']}" for mid in (a1, a2)}
check(
    'phản hồi cũ (trước khi bật) không được phát lại: nguồn chỉ là hai lần bấm mới',
    {src['source_ref'] for src in wake.sources(reasons[0]['id'])} == fresh_refs,
)
minh = resonance.agent(BK, 'minh')
toggled = main._TeamAdmin().set_resonance(str(BR), 'minh', True, 'leader:test')
check(
    'lệnh set_resonance của trưởng nhóm ghi resumed_at',
    toggled.get('enabled') is True and (resonance.resumed_at(minh['agent_key']) or 0) > 0,
    toggled,
)

# Review T2 P3: chỉ tra tác giả SAU khi thân request và nonce đã qua kiểm; kho resonance hỏng
# lúc đó cũng không được làm mất reaction.
write_agent('hoa', 'Hoa')
S_HOA = open_chat('agent:hoa')
ah = db.append_message(S_HOA, 'assistant', 'Câu trả lời của Hoa')
resp = react(S_HOA, ah, value='thumbs', nonce='hoa-bad')
check(
    'review T2 P3: request 400 không cấp mã trợ lý, không ghim phiên',
    resp.status_code == 400
    and resonance.agent(BK, 'hoa') is None
    and not resonance.session_pin(S_HOA),
    (resp.status_code, resonance.agent(BK, 'hoa')),
)
check(
    'review T2 P3: lỗi 400 theo ngôn ngữ giao diện, không lẫn câu tiếng Việt khi đang tiếng Anh',
    'reaction' in resp.json()['error'].lower(),
)
REAL_AUTHOR = main._dm_reaction_author


@contextlib.contextmanager
def author_lookup(replacement):
    main._dm_reaction_author = replacement
    try:
        yield
    finally:
        main._dm_reaction_author = REAL_AUTHOR


def author_store_locked(sess):
    raise RuntimeError('resonance store is locked')


with author_lookup(author_store_locked):
    resp = react(S_HOA, ah, value='love', nonce='hoa-down')
R = resp.json().get('reaction') or {}
pending_row = db.dm_reaction_log(S_HOA, ah)[-1]
check(
    'review T2 P3: kho resonance lỗi lúc tra tác giả: reaction VẪN lưu (200), trạng thái Đã nhận kèm lý do',
    resp.status_code == 200
    and (R.get('value'), R.get('status')) == ('love', 'received')
    and R.get('status_reason'),
    resp.text,
)
check(
    'review T2 P3: dòng nhật ký chờ tra tác giả, chưa chiếu',
    pending_row.get('effect_state') == 'pending_author',
    pending_row,
)
resolved = main._dm_resolve_pending_authors()
main._feedback_projector().project_pending()
hoa_now = db.dm_reaction_of(S_HOA, ah)
check(
    'review T2 P3: nhịp sau tra lại được tác giả, chiếu xong (Hoa tắt Cộng hưởng: chỉ lưu)',
    resolved == 1
    and hoa_now['agent_key']
    and hoa_now['status'] == 'stored_only'
    and db.dm_reaction_log(S_HOA, ah)[-1]['effect_state'] == 'done',
    (resolved, hoa_now),
)
resp = react(S_HOA, ah, value='love', nonce='hoa-down')
check(
    'review T2 P3: gửi lại cùng nonce sau đó vẫn 200, không ghi thêm dòng',
    resp.status_code == 200 and len(db.dm_reaction_log(S_HOA, ah)) == 1,
    resp.text,
)

# Review T2 vòng 2: một dòng mà tra tác giả lần nào cũng lỗi không được chặn các dòng sau nó.
write_agent('tu', 'Tu')
S_TU = open_chat('agent:tu')
at_ = db.append_message(S_TU, 'assistant', 'Câu trả lời của Tu')
S_BAD = open_chat('agent:hoa')
ab_ = db.append_message(S_BAD, 'assistant', 'Câu của phiên lỗi mãi')
with author_lookup(author_store_locked):
    react(S_BAD, ab_, value='like', nonce='bad-1')
    react(S_TU, at_, value='like', nonce='tu-1')


def author_fails_for_bad(sess):
    if sess.get('id') == S_BAD:
        raise RuntimeError('phiên này lỗi mãi')
    return REAL_AUTHOR(sess)


with author_lookup(author_fails_for_bad):
    resolved_again = main._dm_resolve_pending_authors()
check(
    'review T2 vòng 2: dòng lỗi mãi bị bỏ qua, dòng sau vẫn được tra tác giả',
    resolved_again == 1
    and db.dm_reaction_log(S_TU, at_)[-1]['effect_state'] == 'pending'
    and db.dm_reaction_log(S_BAD, ab_)[-1]['effect_state'] == 'pending_author',
    resolved_again,
)

# Chủ đã chốt: tin đẩy về (báo goal, kết quả việc nền) phải mang mã tin để hiện ngay sáu cảm xúc.
mark = len(frames)
push_ok = asyncio.run(main.push_to_chat(S_LAN, 'Báo cáo mục tiêu: đã xong bản nháp'))
push_frames = [f for f in frames[mark:] if f.get('type') == 'push']
newest = db.get_messages(S_LAN)[-1]
last_push = push_frames[-1] if push_frames else {}
check(
    'tin đẩy về mang message_id và content_sha khớp tin đã lưu (có nút cảm xúc không cần F5)',
    push_ok
    and push_frames
    and last_push.get('message_id') == newest['id']
    and last_push.get('content_sha') == sessions.content_sha(newest['content']),
    (push_frames[-1:], newest.get('id')),
)
resp = react(S_LAN, newest['id'], value='love', nonce='push-1')
check(
    'thả cảm xúc lên tin đẩy về: 200',
    resp.status_code == 200 and resp.json()['reaction']['value'] == 'love',
    resp.text,
)

print(f"\n{'FAIL' if failures else 'PASS'} - test_dm_reactions: {len(failures)} lỗi")
raise SystemExit(1 if failures else 0)
