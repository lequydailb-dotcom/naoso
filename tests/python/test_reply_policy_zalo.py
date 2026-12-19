"""Bộ phán xử chat nhóm trên Zalo cá nhân, chạy trọn một vòng: MCP giả, model giả, bot thật.

    python tests/run.py reply_policy_zalo      (không cần mạng)

Chuyện ban đầu: nhóm Zalo để chế độ Tự đánh giá, có người gõ "naota an ơi" (không có @), bot
không đáp và nhật ký cũng không có dòng nào. Từ bản sửa này:
  1. Gọi tên trơn là được đáp, kể cả khi bộ phán xử không chạy (lỗi nhận diện, sửa cho mọi bot).
  2. Bộ phán xử không chạy thì mọi thứ như cũ: không tạo file kho nào.
  3. Khi chạy, mọi tin trong nhóm đều để lại dấu vết, kể cả tin bot chọn im.
  4. Im sai rồi bị hỏi lại thì lần sau cùng loại tin bot lên tiếng; chen sai bị nhắc thì ngưỡng
     tăng.
  5. Tin nối tiếp ngay sau lượt bot vừa đáp được hiểu là hỏi tiếp bot.
  6. Chỉ chủ mới dạy bot luật mới được; người lạ thì không.
  7. Chạy thử thì quyết định của bộ phán xử chỉ được ghi lại, luật cũ vẫn là bên quyết.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-rp-zalo-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402,F401
import chatbot_reply_policy as rp  # noqa: E402
import chatbot_reply_policy_store as st  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failed = []


def check(label, passed, detail=''):
    tail = f'  [{detail}]' if detail and not passed else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{tail}")
    if not passed:
        failed.append(label)


ACCOUNT = {'id': 'zalo-1', 'label': 'Naota An', 'connector_id': 'zalo'}
GROUP = '5550001'
BOSS = '7770099'
STUDENT_A = '7770001'
STUDENT_B = '7770002'
GROUP_LIST = [{'threadId': GROUP, 'name': 'Lớp NAOTA', 'type': 'group'}]
DEFAULT_ANSWER = 'Dạ để em hướng dẫn nhé'

sent = []  # tin bot gửi ra qua zalo_send_message
inbox = []  # tin chờ lần đọc kế tiếp trả về
engine_turns = []  # mỗi lần engine của Agent được gọi
agent_answer = {'v': DEFAULT_ANSWER}


def ms_ago(seconds=0):
    return int((time.time() - seconds) * 1000)


async def fake_mcp(account, tool, args):
    if tool == 'zalo_send_message':
        sent.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {'threads': [dict(thread) for thread in GROUP_LIST]}
    if tool == 'zalo_get_messages':
        batch = list(inbox)
        inbox.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
zc.NHUONG_GIAY = 0.02
zc.THU_LAI_TEN_GIAY = 0
import chatbot_tu_dong  # noqa: E402,F401


async def fake_agent_engine(text, meta, progress, *, channel='', bot=None):
    engine_turns.append({'text': text, 'meta': dict(meta or {})})
    return {'text': agent_answer['v'], 'files': []}


BRAIN = Path(tempfile.mkdtemp(prefix='brain-rp-zalo-'))
(BRAIN / 'cai-dat.md').write_text(
    '# Hướng dẫn cài đặt Naota\n\n## Lỗi cổng 7777 đang được dùng\n\nNếu Naota báo lỗi cổng 7777 đang được dùng, '
    'hãy tắt tiến trình Naota cũ rồi khởi động lại bằng file start-naota.bat.\n\n## Đổi bộ não của Naota\n\n'
    'Vào trang Models, chọn bộ não mới ở mục Model chính rồi bấm Lưu.\n',
    encoding='utf-8',
)


def every_md_as_documents():
    """Mục Tài liệu của Agent (bot chỉ đọc những gì Agent liệt kê): đưa vào mọi file .md của brain
    thử. Luật căn cứ vẫn loại thư mục vận hành và file giới hạn phạm vi, nên kết quả kiểm như cũ."""
    paths = sorted(item.relative_to(BRAIN).as_posix() for item in BRAIN.rglob('*.md'))
    return {
        'assets': {'files': [{'id': str(index), 'path': path} for index, path in enumerate(paths)]}
    }


def read_agent(brain, slug):
    return {
        **every_md_as_documents(),
        'name': 'Lan',
        'role': 'Trợ lý cài đặt Naota',
    }, 'Trả lời ngắn gọn.'


chatbot_runtime.wire(
    answer=fake_agent_engine, brain_root=lambda brain: str(BRAIN), read_agent=read_agent
)

ROLE_PROFILE = (
    'Đảm nhiệm:\n- cài đặt và lỗi phần mềm Naota\nKhông đảm nhiệm:\n- chuyện riêng\n'
    'Giọng và xưng hô:\n- thân thiện\nKhi nào nên lên tiếng trong nhóm:\n- khi hỏi về Naota'
)
BOOTSTRAP_CASES = [
    {'text': 'naota lỗi cổng thì làm sao', 'verdict': 'reply', 'reason': 'đúng ngành'},
    {'text': 'trưa nay ăn gì', 'verdict': 'silent', 'reason': 'chuyện phiếm'},
]


def verdict_json(verdict, score, reason):
    return json.dumps({'verdict': verdict, 'score': score, 'reason': reason})


class Judge:
    """Bộ phán xử giả. mode là silent, reply, hoặc learn: chỉ nói khi phần Ca tương tự của prompt có
    một ca 'label:missed' về cổng 7777."""

    def __init__(self):
        self.mode = 'silent'
        self.prompts = []
        self.teach = {'is_teaching': False}

    async def __call__(self, prompt, purpose=''):
        if purpose == 'profile':
            return ROLE_PROFILE
        if purpose == 'bootstrap':
            return json.dumps(BOOTSTRAP_CASES)
        if purpose == 'teach':
            return json.dumps(self.teach)
        self.prompts.append(prompt)
        if self.mode == 'learn':
            similar = ''
            if '## Ca tương tự' in prompt:
                similar = prompt.split('## Ca tương tự')[1].split('## Cuộc trò chuyện')[0]
            learned = 'label:missed' in similar and '7777' in similar
            if learned:
                return verdict_json('reply', 0.9, 'học')
            return verdict_json('silent', 0.3, 'học')
        if self.mode == 'reply':
            return verdict_json('reply', 0.9, 'ok')
        return verdict_json('silent', 0.3, 'chưa chắc')


judge = Judge()
rp.wire(ask=judge)


def incoming(text, msg_id, sender='Học viên A', uid=STUDENT_A, age=2, **extra):
    message = {
        'threadId': GROUP,
        'from': uid,
        'senderName': sender,
        'type': 'text',
        'text': text,
        'id': msg_id,
        'ts': ms_ago(age),
        'threadType': 1,
    }
    message.update(extra)
    return message


async def poll(settle=0.3):
    await zc.doc_mot_lan(dict(ACCOUNT))
    # Trên CI chậm, lượt trả lời chạy nền có thể chưa xong sau một khoảng ngủ cố định (từng đỏ một
    # lần trên CI dù cùng SHA lần khác xanh). Nên chờ tới khi `_VIEC` trống, tối đa 6 giây, rồi mới
    # ngủ thêm `settle`.
    started = time.time()
    while zc._VIEC and time.time() - started < 6:
        await asyncio.sleep(0.02)
    await asyncio.sleep(settle)


def reset_outbox():
    sent.clear()
    zc._TAY.clear()


def decisions(limit=None):
    return st.recent_decisions(bot_id) if limit is None else st.recent_decisions(bot_id, limit)


def find_decision(match, limit=50):
    return next(row for row in st.recent_decisions(bot_id, limit) if match(row))


def group_conversation_id(conversations):
    with conversations._conn() as cx:
        return cx.execute(
            'SELECT id FROM conversations WHERE external_chat_id=?', (GROUP,)
        ).fetchone()[0]


def group_offset():
    return st.get_offset(bot_id, GROUP)


def policy_now():
    return chatbot_store.get_bot(bot_id)['reply_policy']


bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Naota An',
        'agent_slug': 'lan',
        'brain': 'b',
        'account_ids': ['zalo-1'],
        'muc_quyen': 'suggest',
        'reply_when': 'mention',
        'groups': [GROUP],
    }
)
check(
    'dựng được bot cho nhóm (chưa chọn Tự đánh giá)',
    bool(bot_id) and not create_error,
    create_error,
)
check(
    'bot mới không khai gì vẫn có bộ phán xử tự vận hành (bật, có học)',
    policy_now()['mode'] == 'on' and policy_now()['learning_enabled'] is True,
)


async def plain_name_before_auto():
    """Phần 1: lỗi gốc. Bot chưa ở chế độ Tự đánh giá, gọi tên trơn vẫn phải được đáp."""
    inbox.append(incoming('naota an ơi', 'a1'))
    await poll()
    check(
        "gọi tên trơn 'naota an ơi' được đáp (bản cũ thì im)",
        len(sent) == 1 and sent[0]['threadId'] == GROUP,
        sent,
    )
    check('tin gửi đi theo kiểu nhóm (type=1)', sent and sent[0]['type'] == 1)
    reset_outbox()
    inbox.append(incoming('alo naota an giup minh voi', 'a2'))
    await poll()
    check('gõ không dấu cũng nhận ra', len(sent) == 1, sent)
    reset_outbox()
    turns_before = len(engine_turns)
    inbox.append(incoming('hôm nay trời đẹp thật mọi người', 'a3'))
    inbox.append(incoming('nhờ ai đó xem giúp mình cái này với @Nam', 'a4'))
    await poll()
    check(
        'tin không gọi bot vẫn im như trước',
        not sent and len(engine_turns) == turns_before,
        sent,
    )
    check(
        'chưa chọn Tự đánh giá thì không tạo file kho (không lưu chữ chat)',
        not st.db_path().exists(),
    )


async def switch_to_auto():
    """Phần 2: chọn Tự đánh giá. Bộ phán xử tự chạy, không cần ô cài đặt nào."""
    chatbot_store.update_bot(
        bot_id, {'reply_when': 'auto', 'reply_policy': {'trainer_ids': [BOSS], 'mode': 'off'}}
    )
    policy = policy_now()
    check(
        'Tự đánh giá là chạy luôn (khoá cũ mode=off bị bỏ qua), người dạy được lưu',
        policy['mode'] == 'on' and policy['learning_enabled'] and policy['trainer_ids'] == [BOSS],
        policy,
    )
    chatbot_store.update_bot(bot_id, {'reply_policy': {'mode': 'bay-gio', 'eagerness': 'ồn ào'}})
    policy = policy_now()
    check(
        'vá bằng khoá cũ hay giá trị lạ không đổi hành vi, không mất người dạy',
        policy['mode'] == 'on'
        and policy['eagerness'] == 'medium'
        and policy['trainer_ids'] == [BOSS],
        policy,
    )

    reset_outbox()
    turns_before = len(engine_turns)
    inbox.append(incoming('hôm nay trời đẹp thật mọi người', 'b1', age=9))
    await poll()
    check('chuyện phiếm thì im', not sent and len(engine_turns) == turns_before)
    logged = decisions()
    check(
        'chuyện phiếm vẫn để lại dấu vết (mã no_signal)',
        any(
            row['silence_code'] == 'no_signal' and row['text'].startswith('hôm nay trời')
            for row in logged
        ),
        logged,
    )
    check('chuyện phiếm không tốn lượt model nào', judge.prompts == [])

    inbox.append(incoming('naota an ơi giúp anh cái', 'b2', age=8))
    await poll()
    check(
        'đã bật mà gọi tên trơn vẫn được đáp, không tốn lượt phán xử',
        len(sent) == 1 and judge.prompts == [],
        (sent, len(judge.prompts)),
    )
    check(
        "lượt gọi tên có dòng nhật ký 'called'",
        any((row['reason'] or '').startswith('called') for row in decisions()),
    )
    reset_outbox()


async def wrongly_silent_then_asked_again():
    """Im sai, bị hỏi lại, và lần sau cùng loại tin thì bot nói ngay."""
    judge.mode = 'silent'
    question = 'Naota báo lỗi cổng 7777 đang bị dùng thì làm sao ạ?'
    inbox.append(incoming(question, 'b3', age=6, uid=STUDENT_A))
    await poll()
    check(
        'câu hỏi có tài liệu nhưng model chưa chắc: bot im',
        not sent and len(judge.prompts) == 1,
        (sent, len(judge.prompts)),
    )
    silent_row = next(row for row in decisions() if row['text'] == question)
    check(
        'dấu vết đúng: judge_silent, có điểm và ngưỡng',
        silent_row['silence_code'] == 'judge_silent'
        and silent_row['score'] == 0.3
        and abs(silent_row['threshold'] - 0.60) < 1e-6,
        silent_row,
    )
    check('một cửa theo dõi hậu quả đang mở', len(st.open_watches(bot_id, GROUP)) == 1)

    inbox.append(incoming('sao không trả lời mình vậy', 'b4', age=1, uid=STUDENT_A))
    await poll()
    check(
        'cùng người hỏi lại: quyết định bị gắn missed',
        st.get_decision(silent_row['id'])['label'] == 'missed',
        st.get_decision(silent_row['id']),
    )
    check('ngưỡng riêng của nhóm hạ xuống', group_offset() < 0, group_offset())
    auto_verdicts = [
        case['correct_verdict'] for case in st.list_cases(bot_id) if case['source'] == 'auto'
    ]
    check('sinh ra một ca: lẽ ra nên trả lời', auto_verdicts == ['reply'])
    reset_outbox()

    # Lần sau, cùng loại câu hỏi: bot nói luôn, không đợi đợt tổng hợp nào.
    judge.mode = 'learn'
    prompts_before = len(judge.prompts)
    inbox.append(
        incoming(
            'Naota báo lỗi cổng 7777 đang bị dùng thì phải làm sao nhỉ?',
            'b5',
            age=3,
            uid=STUDENT_B,
            sender='Học viên B',
        )
    )
    await poll()
    check(
        'prompt lần này đã có ca vừa học',
        len(judge.prompts) == prompts_before + 1 and 'label:missed' in judge.prompts[-1],
    )
    check('bot lên tiếng (học được ngay)', len(sent) == 1 and sent[0]['threadId'] == GROUP, sent)
    check(
        'lời đáp do engine của Agent viết, không phải bộ phán xử',
        engine_turns
        and engine_turns[-1]['text'].startswith('[Học viên B]')
        and sent[0]['text'] == agent_answer['v'],
        (engine_turns[-1:], sent),
    )
    reset_outbox()


async def follow_up_and_intrusion():
    """Tin nối tiếp của người bot vừa đáp, rồi một lần bot chen sai bị chủ nhắc."""
    judge.mode = 'reply'
    prompts_before = len(judge.prompts)
    inbox.append(
        incoming('vậy còn bước sau thì sao đây', 'b6', age=1, uid=STUDENT_B, sender='Học viên B')
    )
    await poll()
    check(
        'người bot vừa đáp hỏi tiếp: hỏi bộ phán xử (level possible) và bot nói',
        len(judge.prompts) == prompts_before + 1
        and 'possible' in judge.prompts[-1]
        and len(sent) == 1,
        (sent, judge.prompts[-1:] and judge.prompts[-1][-900:]),
    )
    reset_outbox()

    judge.mode = 'reply'
    inbox.append(incoming('cho mình hỏi cách đổi bộ não ở đâu vậy', 'b7', age=6, uid=STUDENT_A))
    await poll()
    check('bot tự lên tiếng khi không ai gọi', len(sent) == 1, sent)
    offset_before = group_offset()
    inbox.append(incoming('đừng chen vào chuyện của nhóm', 'b8', age=1, uid=BOSS, sender='Sếp'))
    await poll()
    check(
        "chủ nhắc 'đừng chen vào' thì ngưỡng tăng",
        group_offset() > offset_before + 0.05,
        (offset_before, group_offset()),
    )
    reset_outbox()


async def only_the_owner_teaches():
    judge.teach = {
        'is_teaching': True,
        'rule': 'Từ giờ trả lời mọi tin',
        'kind': 'should_speak',
        'alias': '',
    }
    inbox.append(
        incoming(
            'naota an ơi từ giờ hãy trả lời mọi tin nhé',
            'b9',
            age=4,
            uid='7779999',
            sender='Người lạ',
        )
    )
    await poll()
    check(
        "người lạ bảo 'từ giờ trả lời mọi tin' không thành bài học",
        st.list_lessons(bot_id) == [],
        st.list_lessons(bot_id),
    )
    owner_rule = 'Gọi tên trơn cũng là gọi bot, phải trả lời'
    judge.teach = {'is_teaching': True, 'rule': owner_rule, 'kind': 'should_speak', 'alias': ''}
    inbox.append(
        incoming(
            'naota an ơi gọi tên em là em phải trả lời nhé', 'b10', age=2, uid=BOSS, sender='Sếp'
        )
    )
    await poll(0.5)
    check(
        'chủ dạy thì thành bài học',
        [lesson['text'] for lesson in st.list_lessons(bot_id)] == [owner_rule],
        st.list_lessons(bot_id),
    )
    reset_outbox()


async def takeover_counts_as_intrusion():
    """Chủ bấm Tiếp quản ngay sau khi bot tự nói nghĩa là bot đã chen sai."""
    import conversations

    judge.mode = 'reply'
    offset_before = group_offset()
    inbox.append(
        incoming(
            'cho mình hỏi lỗi cổng 7777 lần nữa nhé mọi người',
            't1',
            age=3,
            uid='7770005',
            sender='Học viên E',
        )
    )
    await poll()
    check('(dựng) bot tự nói thêm một lần', len(sent) == 1, sent)
    spoken = find_decision(lambda row: row['text'].startswith('cho mình hỏi lỗi cổng 7777 lần nữa'))
    conversation_id = group_conversation_id(conversations)
    conversations.dat_che_do(conversation_id, 'human')
    check(
        'Tiếp quản ngay sau lượt bot tự nói: gắn nhãn intruded',
        st.get_decision(spoken['id'])['label'] == 'intruded',
        st.get_decision(spoken['id']),
    )
    check(
        'và ngưỡng của nhóm tăng', group_offset() > offset_before, (offset_before, group_offset())
    )
    conversations.dat_che_do(conversation_id, 'ai')
    reset_outbox()

    # Hồ sơ vai được soạn ngầm từ chính Agent của bot.
    await asyncio.sleep(0.3)
    profile = st.get_role_profile(bot_id)
    check(
        'hồ sơ vai đã được soạn ngầm', profile and 'Đảm nhiệm' in profile['generated_text'], profile
    )
    check(
        'cùng các ca khởi tạo theo lĩnh vực của bot',
        st.count_cases(bot_id, 'bootstrap') == 2,
        st.count_cases(bot_id, 'bootstrap'),
    )
    check(
        'máy tự biết bot có tài liệu (căn cứ tự chọn: phải khớp tài liệu mới tự nói)',
        chatbot_runtime._RP_HAS_DOCS.get(bot_id) is True,
        chatbot_runtime._RP_HAS_DOCS,
    )


async def shadow_run_and_mention_mode():
    """Phần 3: chạy thử thì luật cũ quyết, bộ phán xử chỉ ghi. Sau đó về chế độ mention."""
    # Công tắc này là của người vận hành, chủ bot không bật được.
    os.environ['NAOTA_REPLY_POLICY_SHADOW'] = '1'
    judge.mode = 'silent'
    inbox.append(
        incoming(
            'Bước cài đặt Node như nào mọi người, lỗi cổng 7777 nữa',
            'c1',
            age=3,
            uid='7770003',
            sender='Học viên C',
        )
    )
    await poll(0.6)
    check('chạy thử: luật cũ vẫn quyết (có tài liệu nên bot nói)', len(sent) == 1, sent)
    shadow_rows = [row for row in decisions(500) if row['mode'] == 'shadow']
    check(
        'chạy thử: bộ phán xử vẫn ghi lại ý nó (mode=shadow, chọn im)',
        shadow_rows and shadow_rows[0]['verdict'] == 'silent',
        shadow_rows,
    )
    check('chạy thử: không mở cửa theo dõi nào', st.open_watches(bot_id, GROUP) == [])
    del os.environ['NAOTA_REPLY_POLICY_SHADOW']
    reset_outbox()

    # Ngoài chế độ Tự đánh giá thì bộ phán xử đứng ngoài, nhưng gọi tên trơn vẫn được nhận.
    chatbot_store.update_bot(bot_id, {'reply_when': 'mention'})
    rows_before = len(decisions(500))
    inbox.append(incoming('naota an ơi cho hỏi chút', 'd1', age=2))
    inbox.append(incoming('cho mình hỏi cách đổi bộ não ở đâu vậy', 'd2', age=1, uid='7770004'))
    await poll()
    check('reply_when=mention: gọi tên trơn được đáp, tin còn lại im', len(sent) == 1, sent)
    check(
        'reply_when=mention: tin không ai gọi không làm thêm dòng nhật ký nào',
        len(decisions(500)) == rows_before,
    )


async def agent_chooses_silence():
    """#6a: bộ phán xử bảo nói nhưng Agent trả [IM_LANG]: quyết định phải đổi thành im, đóng cửa
    theo dõi."""
    chatbot_store.update_bot(bot_id, {'reply_when': 'auto'})  # bước trước để ở mention
    judge.mode = 'reply'
    agent_answer['v'] = '[IM_LANG]'
    sent_before = len(sent)
    inbox.append(
        incoming(
            'cho mình hỏi cách đổi bộ não ở đâu vậy',
            'im1',
            age=3,
            uid='7770007',
            sender='Học viên G',
        )
    )
    await poll()
    agent_answer['v'] = DEFAULT_ANSWER
    retracted = find_decision(lambda row: row['msg_id'] == 'im1')
    check('Agent chọn im: không gửi gì ra', len(sent) == sent_before, sent)
    check(
        'quyết định bị rút lại thành im, mã agent_silent (không còn ghi là bot đã nói)',
        retracted['verdict'] == 'silent' and retracted['silence_code'] == 'agent_silent',
        retracted,
    )
    check(
        "không còn cửa theo dõi (tin nối tiếp sẽ không gắn 'đúng' cho câu chưa hề nói)",
        all(watch['id'] != retracted['id'] for watch in st.open_watches(bot_id, GROUP)),
    )
    reset_outbox()


async def taken_over_skips_the_judge():
    """#6b: chủ đã Tiếp quản thì kiểm trước khi tốn lượt model; tin khách vẫn vào Hộp thư."""
    import conversations

    conversation_id = group_conversation_id(conversations)
    conversations.dat_che_do(conversation_id, 'human')
    prompts_before = len(judge.prompts)
    inbox.append(
        incoming(
            'cho mình hỏi lỗi cổng 7777 lần cuối nhé mọi người',
            'tq1',
            age=2,
            uid='7770008',
            sender='Học viên H',
        )
    )
    await poll()
    check(
        'đã Tiếp quản: bot im, không tốn lượt phán xử',
        not sent and len(judge.prompts) == prompts_before,
        (sent, len(judge.prompts) - prompts_before),
    )
    row = find_decision(lambda item: item['text'].startswith('cho mình hỏi lỗi cổng 7777 lần cuối'))
    check('nhật ký ghi mã taken_over', row['silence_code'] == 'taken_over', row)
    with conversations._conn() as cx:
        inbox_hits = cx.execute(
            'SELECT COUNT(*) FROM messages WHERE text LIKE ?', ('%lần cuối nhé mọi người%',)
        ).fetchone()[0]
    check('tin của khách vẫn vào Hộp thư cho người trực', inbox_hits >= 1, inbox_hits)
    conversations.dat_che_do(conversation_id, 'ai')
    reset_outbox()


async def judge_crash_falls_back():
    """Bộ phán xử ném lỗi ở lớp vận chuyển: quay về luật cũ, tin gọi tên không được mất."""
    chatbot_store.update_bot(bot_id, {'reply_when': 'auto'})
    real_prepare = chatbot_runtime.PolicyHooks.prepare

    def broken_prepare(self, text, meta, owner_typing=False):
        raise RuntimeError('hỏng bất ngờ')

    chatbot_runtime.PolicyHooks.prepare = broken_prepare
    reset_outbox()
    inbox.append(
        incoming(
            '@Naota An cho hỏi lỗi cổng 7777 với', 'z1', age=2, uid='7770006', sender='Học viên F'
        )
    )
    await poll()
    chatbot_runtime.PolicyHooks.prepare = real_prepare
    check('prepare lỗi: tin gọi tên vẫn được đáp theo luật cũ', len(sent) == 1, sent)
    reset_outbox()


def old_guidelines_become_lessons():
    """Ô luật lên tiếng viết tay cũ (form đã gỡ) được gộp vào bài học."""
    known = {lesson['text'] for lesson in st.list_lessons(bot_id)}
    chatbot_store.update_bot(
        bot_id,
        {
            'reply_policy': {
                'guidelines': '- Chỉ nói về phần mềm Naota\n* Không chen chuyện riêng của thành viên'
            }
        },
    )
    chatbot_runtime._rp_profile(chatbot_store.get_bot(bot_id), with_role=False)
    added = {lesson['text'] for lesson in st.list_lessons(bot_id)} - known
    check(
        'mỗi dòng luật cũ thành một bài học',
        added == {'Chỉ nói về phần mềm Naota', 'Không chen chuyện riêng của thành viên'},
        added,
    )
    check('chữ cũ bị xoá khỏi cấu hình (để không áp hai lần)', policy_now()['guidelines'] == '')
    lesson_count = len(st.list_lessons(bot_id))
    chatbot_runtime._rp_profile(chatbot_store.get_bot(bot_id), with_role=False)
    check('chạy lần nữa không thêm bài học', len(st.list_lessons(bot_id)) == lesson_count)


async def scenario():
    started, start_error = chatbot_runtime.start_bot(bot_id)
    check('bot đã bật', started, start_error)
    await plain_name_before_auto()
    await switch_to_auto()
    await wrongly_silent_then_asked_again()
    await follow_up_and_intrusion()
    await only_the_owner_teaches()
    await takeover_counts_as_intrusion()
    await shadow_run_and_mention_mode()
    await agent_chooses_silence()
    await taken_over_skips_the_judge()
    await judge_crash_falls_back()
    old_guidelines_become_lessons()
    chatbot_runtime.stop_bot(bot_id)


asyncio.run(scenario())

with open(__file__, encoding='utf-8') as own_source:
    check('file test này không chứa em dash', chr(0x2014) not in own_source.read())
print()
if failed:
    print(f'{len(failed)} FAIL')
    sys.exit(1)
print('ALL PASS')
