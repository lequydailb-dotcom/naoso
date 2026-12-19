"""A dedicated bot inside a personal Zalo GROUP, plus the "Tự đánh giá" (self-judging) mode.

    python tests/run.py bot_zalo_nhom      (offline, the MCP is a fake)

How this started: the Naota An account was added to a group, someone tagged @Naota An, and
nothing happened. The old code threw away every group message on purpose (`chat_type !=
"private"`), so tagged or not, the bot never saw it. The follow-up request: even without a tag,
the bot should judge for itself which messages deserve an answer (questions its documents can
answer) and only speak up for those.

What is guarded here, one way of breaking per item:

  1. THE GROUP DOOR. A group nobody allowed gets total silence, because this is a real person's
     account and a line like "I am not enabled yet" in front of the whole group gives the robot
     away. The group still shows up in the waiting list so the owner can press Allow. Replies to
     a group go out with type=1, never type=0.
  2. KNOWING IT WAS CALLED. A tag by name in the text, through `mentions`, or a reply to one of
     the bot's own messages. Tagging somebody else is NOT a call to the bot.
  3. SELF-JUDGING, cheapest check first: not shaped like a question means drop it, no matching
     document means drop it (with the reason in the log), and only what survives costs a model
     turn. A tag skips the judge and gets an answer straight away.
  4. NOT A LOUDSPEAKER. Wait so a human typing by hand goes first, and skipped messages must not
     skew the bot's statistics.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpnhom-')
# The self-judging mode is normally decided by the reply-policy judge. This file pins the OLD rules
# (keyword gate, quotas, skip codes) that operators still rely on in the dry-run mode, so force
# that mode: the old rules decide and the judge only records.
os.environ['NAOTA_REPLY_POLICY_SHADOW'] = '1'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402
import chatbot_log  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


ACCOUNT = {'id': 'zalo-1', 'label': 'Naota An', 'connector_id': 'zalo'}
GROUP = '5550001'  # the owner will allow this one
STRANGER_GROUP = '5550009'  # nobody ever allows this one
STUDENT = '5550002'  # a private chat with one student
BOT_UID = '5559999'  # the Zalo id of the bot account itself

thread_table = [
    {'threadId': GROUP, 'name': 'Lớp NAOTA', 'type': 'group'},
    {'threadId': STRANGER_GROUP, 'name': 'Nhóm lạ', 'type': 'group'},
    {'threadId': STUDENT, 'name': 'Học viên A', 'type': 'user'},
]
list_calls = []  # one entry per zalo_list_threads request
sent = []  # every zalo_send_message call
inbox = []  # what the fake MCP hands back on the next read
reply = {'text': 'Dạ để em hướng dẫn nhé'}
# None = a normal answer; a str = the engine core returns that error text; an Exception = it raises
engine_error = {'value': None}
turns = []


def ms_ago(seconds=0):
    return int((time.time() - seconds) * 1000)


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_get_messages':
        batch = inbox[:]
        del inbox[:]
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    if tool == 'zalo_list_threads':
        list_calls.append(1)
        return {'threads': [dict(row) for row in thread_table]}
    if tool == 'zalo_send_message':
        sent.append(dict(args))
        return {'success': True}
    return {}


zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
# Hand each message over at once: the customer quiet window has its own file
# (test_zalo_cho_khach_nhan_xong.py), this one watches the other gates.
zc.CHO_KHACH_IM = 0
zc.NHUONG_GIAY = 0.05  # no real 20 second wait for a human
zc.THU_LAI_TEN_GIAY = 0  # and the chat table may refresh right away instead of after 15 seconds


async def fake_engine(text, meta, progress, *, channel='', bot=None):
    turns.append(
        {
            'text': text,
            'channel': channel,
            'meta': dict(meta or {}),
            'prompt': chatbot_runtime.build_bot_prompt(bot),
        }
    )
    failure = engine_error['value']
    if isinstance(failure, Exception):
        raise failure
    if failure:
        return failure
    return {'text': reply['text'], 'files': []}


BRAIN = Path(tempfile.mkdtemp(prefix='brain-zpnhom-'))
INSTALL_DOC = '\n\n'.join(
    [
        '# Hướng dẫn cài đặt Naota',
        '## Lỗi cổng 7777 đang được dùng',
        'Nếu Naota báo lỗi cổng 7777 đang được dùng, hãy tắt tiến trình Naota cũ rồi khởi động lại '
        'bằng file start-naota.bat.',
        '## Đổi bộ não của Naota',
        'Vào trang Models, chọn bộ não mới ở mục Model chính rồi bấm Lưu. Đổi bộ não không làm mất '
        'bộ nhớ của Naota.\n',
    ]
)
(BRAIN / 'cai-dat.md').write_text(INSTALL_DOC, encoding='utf-8')


def documents_section():
    """The Agent's Documents list, since a bot only reads what its Agent pins: every .md here.

    Grounding still drops operating folders and scoped files, so the coverage is unchanged."""
    paths = sorted(md.relative_to(BRAIN).as_posix() for md in BRAIN.rglob('*.md'))
    return {'assets': {'files': [{'id': str(n), 'path': rel} for n, rel in enumerate(paths)]}}


def read_agent(brain, slug):
    card = dict(documents_section(), name='Lan', role='Trợ lý lớp NAOTA')
    return card, 'Trả lời ngắn gọn, thân thiện.'


chatbot_runtime.wire(answer=fake_engine, brain_root=lambda b: str(BRAIN), read_agent=read_agent)

# ---- 0. the first-tier judge is a pure function, so call it directly ----
import chatbot_tu_dong as td  # noqa: E402

LOOKS_LIKE_QUESTIONS = (
    'Naota báo lỗi cổng 7777 đang bị dùng thì làm sao ạ?',
    'cho mình hỏi cách đổi bộ não với',
    'khong vao duoc trang models, huong dan giup em',
    'Bước cài đặt Node như nào mọi người',
    'có ai biết vì sao bị lỗi không',
)
NOT_QUESTIONS = (
    'ok',
    'haha đúng rồi cả nhà ơi',
    'cảm ơn anh nhiều nha',
    'https://youtu.be/abc123xyz',
    '@Nam ơi mai họp lúc mấy giờ?',
    '?',
    '',
    '   ',
)
for line in LOOKS_LIKE_QUESTIONS:
    verdict = td.nhin_nhu_cau_hoi(line)
    check(f'tầng 1 nhận ra câu hỏi: {line[:40]}', verdict[0], verdict)
for line in NOT_QUESTIONS:
    verdict = td.nhin_nhu_cau_hoi(line)
    check(f'tầng 1 bỏ tin không phải câu hỏi: {line[:40]!r}', not verdict[0], verdict)

# ---- 1. a bot on personal Zalo: the bot form now has a group section ----
zalo_card = [card for card in channels.cho_giao_dien() if card['id'] == 'zalo_personal'][0]
check(
    'form bot hiện phần nhóm cho Zalo cá nhân (bot đứng được trong nhóm)',
    zalo_card['co_nhom'],
    zalo_card,
)

bot_id, create_error = chatbot_store.create_bot(
    dict(
        name='Lan',
        agent_slug='lan',
        brain='b',
        account_ids=['zalo-1'],
        muc_quyen='suggest',
        reply_when='auto',
    )
)
check('tạo được bot với reply_when=auto', bool(bot_id) and not create_error, create_error)


def reply_mode():
    return chatbot_store.get_bot(bot_id)['reply_when']


check('reply_when=auto được lưu', reply_mode() == 'auto')
chatbot_store.update_bot(bot_id, {'reply_when': 'khong-ro'})
check('giá trị lạ bị bỏ qua, giữ nguyên auto', reply_mode() == 'auto')
chatbot_store.update_bot(bot_id, {'reply_when': 'mention'})


def stored_messages():
    """Every stored inbox row as (text, sender_type), oldest first."""
    with conversations._conn() as db:
        rows = db.execute('SELECT text, sender_type FROM messages ORDER BY id').fetchall()
    return [(row[0], row[1]) for row in rows]


def group_msg(text, mid, nguoi='Học viên A', uid='7770001', thread=GROUP, giay_truoc=2, **extra):
    msg = dict(
        threadId=thread,
        senderName=nguoi,
        text=text,
        type='text',
        id=mid,
        threadType=1,
        ts=ms_ago(giay_truoc),
    )
    msg['from'] = uid
    msg.update(extra)
    return msg


def own_msg(text, mid, seconds_ago=1):
    """A message from the bot account itself, flagged isSelf (an echo or a hand-typed line)."""
    msg = group_msg(text, mid, nguoi='Naota An', uid=BOT_UID, giay_truoc=seconds_ago)
    msg['isSelf'] = True
    return msg


def untyped_msg(text, mid, thread, uid='7770901'):
    """The shape `zalo_get_messages` really documents: no threadType at all."""
    msg = {'threadId': thread, 'id': mid, 'text': text, 'type': 'text', 'ts': ms_ago(2)}
    msg.update({'from': uid, 'senderName': 'Ai đó'})
    return msg


def feed(*msgs):
    inbox.extend(msgs)


async def poll(settle=0.3):
    await zc.doc_mot_lan(dict(ACCOUNT))
    # A slow CI machine may not finish the background reply within one fixed sleep (it went red
    # once with the same SHA green on the other run). So wait for the running turns (`_VIEC`)
    # first, at most 6 seconds, and only then sleep the extra `settle`.
    deadline = time.time() + 6
    while zc._VIEC and time.time() < deadline:
        await asyncio.sleep(0.02)
    await asyncio.sleep(settle)


def last_turn():
    return turns[-1]


def log_rows():
    return chatbot_log.doc(bot_id, 500)


def sent_to_group():
    return bool(sent) and sent[0]['threadId'] == GROUP and sent[0]['type'] == 1


async def stranger_group_stays_silent():
    feed(
        group_msg('@Naota An cho hỏi lỗi cổng 7777', 'a1', thread=STRANGER_GROUP),
        group_msg('haha', 'a2', thread=STRANGER_GROUP),
    )
    before = len(turns)
    await poll()
    check(
        'nhóm chưa cho phép: KHÔNG gửi gì vào nhóm (nick thật, không khai mình là máy)',
        not sent,
        sent,
    )
    check('và không tốn một lượt model', len(turns) == before)
    waiting = chatbot_runtime.nhom_cho(bot_id)
    check(
        'nhưng nhóm hiện lên hàng chờ để chủ bấm Cho phép',
        STRANGER_GROUP in [row['chat_id'] for row in waiting],
        waiting,
    )
    check('kèm tên nhóm thật', 'Nhóm lạ' in [row.get('ten') for row in waiting], waiting)


async def mention_mode():
    chatbot_store.update_bot(bot_id, {'groups': [GROUP]})
    feed(group_msg('Naota báo lỗi cổng 7777 đang bị dùng thì làm sao ạ?', 'b1'))
    before = len(turns)
    await poll()
    check(
        'không tag thì bot im (mặc định chỉ khi được gọi tên)',
        len(turns) == before and not sent,
        sent,
    )

    feed(group_msg('@Naota An đổi bộ não ở đâu vậy', 'b2'))
    await poll()
    check('tag tên bot trong chữ thì bot trả lời đúng một lần', len(sent) == 1, sent)
    check(
        'gửi vào ĐÚNG nhóm và là tin nhóm (type=1), không phải chat riêng',
        sent_to_group(),
        sent,
    )
    check(
        'model biết ai đang hỏi trong nhóm (tên đứng đầu tin)',
        bool(turns) and last_turn()['text'].startswith('[Học viên A]'),
        turns[-1:] and last_turn()['text'],
    )
    check(
        "lượt tag thật KHÔNG bị dạy đoạn 'không ai gọi tên bạn'",
        'không ai gọi tên bạn' not in last_turn()['prompt'],
    )

    # The echo of what the bot just posted is not a human typing by hand.
    feed(own_msg(sent[0]['text'], 'e1'))
    await poll(0.1)
    check(
        "CANARY: tiếng vọng câu bot ở nhóm không thành 'chủ tự nhắn' (không thì bot tự khoá miệng)",
        not zc.chu_vua_nhan_tay('zalo-1', GROUP),
    )
    senders = {kind for _, kind in stored_messages()}
    check("và không ghi thành tin 'người thật'", 'human' not in senders)

    # The account's own id and name are learned from its messages; then `mentions` tags work.
    feed(own_msg('Mọi người nhớ nộp bài nhé', 'e2'))
    await poll(0.1)
    zc._TAY.clear()  # that line was typed by hand, it must not block the cases below
    learned = zc._ID_MINH.get('zalo-1') or {}
    check(
        'học được id Zalo của chính nick từ tin của nó', learned.get('uid') == BOT_UID, zc._ID_MINH
    )

    cases = (
        (
            'tag bằng `mentions` (không có tên trong chữ) vẫn nhận ra',
            group_msg('giá bao nhiêu vậy', 'b3', mentions=[BOT_UID]),
        ),
        (
            '`mentions` dạng object cũng nhận ra',
            group_msg('cho hỏi thêm', 'b4', mentions=[{'uid': BOT_UID, 'pos': 0, 'len': 5}]),
        ),
        (
            'reply vào tin của bot thì bot trả lời',
            group_msg(
                'vậy còn bước sau thì sao',
                'b5',
                replyTo={'senderName': 'Naota An', 'text': 'Dạ để em hướng dẫn nhé', 'msgId': 'x'},
            ),
        ),
    )
    for label, msg in cases:
        sent.clear()
        feed(msg)
        await poll()
        check(label, len(sent) == 1, sent)

    sent.clear()
    before = len(turns)
    feed(
        group_msg('@Nam ơi mai họp lúc mấy giờ', 'b6'),
        group_msg('cảm ơn bạn nhé', 'b7', replyTo={'senderName': 'Nam', 'text': 'ok'}),
    )
    await poll()
    check(
        'tag người KHÁC, hoặc reply vào người khác, không phải gọi bot',
        len(turns) == before and not sent,
        sent,
    )


async def bot_tags_the_asker():
    # A tagged message goes out through the CLI (`msg send --mention`), not the MCP. The CLI is a
    # fake here; test_bot_zalo_tag.py watches the exact command line.
    import zalo_cli

    cli_runs = []
    original_cli = zalo_cli.run_cli

    async def fake_cli(conn, command, positionals=None, options=None, timeout=120):
        cli_runs.append(
            dict(
                conn=dict(conn),
                command=list(command),
                pos=list(positionals or []),
                opts=list(options or []),
            )
        )
        return True, {'message': {'msgId': 't1'}}, ''

    def tagged_line():
        return cli_runs[0]['pos'][1] if cli_runs else ''

    zalo_cli.run_cli = fake_cli
    ACCOUNT['env'] = {'HOME': '/state/zalo-1'}
    sent.clear()
    zc._TAY.clear()
    feed(group_msg('@Naota An đổi bộ não ở đâu vậy', 't1', nguoi='Minh Anh', uid='7770777'))
    await poll()
    check(
        'bot trả lời trong nhóm bằng tin CÓ TAG người hỏi (qua CLI), không gửi thêm bản thường qua MCP',
        sent == [] and len(cli_runs) == 1,
        (cli_runs, sent),
    )
    expected_pos = [GROUP, '@Minh Anh ' + reply['text']]
    expected_opts = ['-t', '1', '--mention', '0:7770777:9']
    check(
        "tin mở đầu bằng '@Tên' của đúng người hỏi, tag đúng uid và đúng vị trí",
        bool(cli_runs)
        and cli_runs[0]['pos'] == expected_pos
        and cli_runs[0]['opts'] == expected_opts,
        cli_runs,
    )
    echoed = tagged_line()
    before = len(turns)
    feed(group_msg(echoed, 't2', uid='5551234', nguoi=''))
    await poll()
    check(
        'CANARY: tiếng vọng của tin CÓ TAG (không cờ isSelf) không làm bot tự trả lời chính nó, cũng không ghi thành tin khách',
        len(turns) == before and (echoed, 'customer') not in stored_messages(),
        (len(turns) - before,),
    )
    # Each outgoing message echoes only ONCE, so the isSelf variant needs a fresh reply turn.
    cli_runs.clear()
    zc._TAY.clear()
    feed(
        group_msg(
            '@Naota An hướng dẫn giúp em cách đổi bộ não', 't3', nguoi='Minh Anh', uid='7770777'
        )
    )
    await poll()
    feed(own_msg(tagged_line(), 't4'))
    await poll(0.1)
    check(
        "CANARY: tiếng vọng có cờ isSelf của tin CÓ TAG không thành 'chủ tự nhắn' (không thì bot im 10 phút)",
        not zc.chu_vua_nhan_tay('zalo-1', GROUP),
    )
    zalo_cli.run_cli = original_cli
    ACCOUNT.pop('env', None)
    zc._TAY.clear()


async def photo_with_caption():
    # The REAL photo shape from the MCP (zalo-agent-cli normalizeMessage): type "chat.photo" and
    # text is the caption, or the image path, or "[chat.photo]" for a bare photo. Every non-text
    # message used to be dropped, so a tag inside a photo caption never reached the bot (a report).
    def photo(text, mid):
        return group_msg(text, mid, type='chat.photo', nguoi='Ngô Văn Nam', uid='7770555')

    caption = '@Naota An hướng dẫn thao tác tạo Agent giúp em'
    sent.clear()
    zc._TAY.clear()
    before = len(turns)
    feed(photo(caption, 'ph1'))
    await poll()
    check(
        'CANARY: ảnh có chú thích TAG bot thì bot trả lời (trước đây mọi tin ảnh bị bỏ)',
        len(turns) == before + 1 and len(sent) == 1,
        (sent, len(turns) - before),
    )
    check('gửi vào đúng nhóm, kiểu nhóm', sent_to_group(), sent)
    seen = last_turn()['text']
    check(
        'model nhận CHÚ THÍCH làm nội dung tin, kèm tên người gửi',
        seen.startswith('[Ngô Văn Nam]') or 'tạo Agent giúp em' in seen,
        seen,
    )
    meta = last_turn()['meta']
    check(
        'meta đánh dấu tin có ảnh, và vẫn là lượt được gọi tên',
        meta.get('co_anh') is True and meta.get('mentioned') is True,
        meta,
    )
    check(
        'model được báo tin có kèm ảnh mà nó không xem được',
        'kèm một ảnh' in seen and 'tạo Agent giúp em' in seen,
        seen,
    )
    check(
        "Hộp thư ghi tin đó là ảnh (loại 'image') kèm chú thích",
        (caption, 'customer') in stored_messages(),
    )

    sent.clear()
    before = len(turns)
    feed(photo('https://f55-zpc.zdn.vn/abc/def.jpg', 'ph2'), photo('[chat.photo]', 'ph3'))
    await poll()
    check(
        "CANARY: ảnh TRƠN (đường dẫn hoặc '[chat.photo]') vẫn bị bỏ, bot không trả lời một đường dẫn",
        len(turns) == before and not sent,
        (sent, len(turns) - before),
    )

    sent.clear()
    before = len(turns)
    feed(photo('ảnh chụp màn hình lỗi, ai biết cách sửa không', 'ph4'))
    await poll()
    check(
        'ảnh có chú thích nhưng KHÔNG gọi bot thì im như tin chữ (chế độ chỉ khi được gọi tên)',
        len(turns) == before and not sent,
        (sent, len(turns) - before),
    )


async def echo_without_self_flag():
    # The MCP documentation example carries no isSelf flag. If the bot's own line came back looking
    # like a customer's, the bot would answer itself in the group and the inbox would file the
    # bot's words as a customer message.
    sent.clear()
    zc._TAY.clear()
    reply['text'] = 'Dạ bạn vào trang Models, chọn bộ não mới ở mục Model chính rồi bấm Lưu nhé'
    feed(group_msg('@Naota An đổi bộ não thế nào vậy', 'v1'))
    await poll()
    check('(chuẩn bị) bot trả lời câu tag', len(sent) == 1, sent)
    bot_line = sent[0]['text'] if sent else ''
    before = len(turns)
    feed(group_msg(bot_line, 'v2', uid='5551234', nguoi=''))
    await poll()
    check(
        'CANARY: tiếng vọng không có cờ isSelf thì bot KHÔNG tự trả lời chính nó',
        len(turns) == before and len(sent) == 1,
        (sent, len(turns) - before),
    )
    check(
        'và không bị ghi thành tin khách trong Hộp thư',
        (bot_line, 'customer') not in stored_messages(),
    )
    feed(group_msg('@Naota An hỏi nhanh giá bao nhiêu vậy', 'v3', uid=BOT_UID))
    await poll()
    check(
        'tin từ chính id của nick (đã học) không bao giờ là khách, dù không có cờ',
        len(turns) == before and len(sent) == 1,
        (sent, len(turns) - before),
    )
    feed(group_msg('Dạ', 'v4', uid='5551235'))
    await poll(0.2)
    check(
        "nhưng tin NGẮN của khách trùng chữ bot vừa nói ('Dạ') vẫn là tin khách",
        ('Dạ', 'customer') in stored_messages(),
    )
    reply['text'] = 'Dạ để em hướng dẫn nhé'


async def chat_kind_unknown():
    # `zalo_get_messages` has no threadType (the MCP example only has id, threadId, text, from,
    # ts); the kind of chat is only known from the `zalo_list_threads` table, refreshed every few
    # minutes. A group joined after the last refresh is not in it yet; mistaking it for a private
    # chat would make the bot answer EVERY group message, with the wrong send type.
    sent.clear()
    new_group, unknown_chat = '5550055', '5550066'
    thread_table.append({'threadId': new_group, 'name': 'Nhóm mới vào', 'type': 'group'})
    lists_before = len(list_calls)
    feed(untyped_msg('@Naota An cho hỏi lỗi cổng 7777', 'u1', new_group))
    before = len(turns)
    await poll()
    check(
        'cuộc chat lạ chưa có trong bảng thì HỎI LẠI bảng ngay, không chờ hết hạn',
        len(list_calls) > lists_before,
        (len(list_calls), lists_before),
    )
    waiting = chatbot_runtime.nhom_cho(bot_id)
    check(
        'và nhận ra đó là NHÓM (hiện lên hàng chờ với tên thật), không lọt thành chat riêng',
        (new_group, 'Nhóm mới vào') in [(row['chat_id'], row.get('ten')) for row in waiting],
        chatbot_runtime.nhom_cho(bot_id),
    )
    check('nhóm chưa cho phép nên bot không nói gì', len(turns) == before and not sent, sent)

    feed(untyped_msg('Chào em, cho anh hỏi giá', 'u2', unknown_chat))
    await poll()
    check(
        'CANARY fail-closed: hỏi lại bảng rồi mà vẫn không biết loại thì bot KHÔNG trả lời '
        '(đoán là chat riêng nghĩa là trả lời mọi tin của một nhóm)',
        len(turns) == before and not sent,
        (sent, len(turns) - before),
    )
    check(
        'nhưng tin vẫn vào Hộp thư',
        ('Chào em, cho anh hỏi giá', 'customer') in stored_messages(),
    )


async def self_judging_mode():
    chatbot_store.update_bot(bot_id, {'reply_when': 'auto'})
    sent.clear()
    log_rows()

    feed(
        group_msg(
            'Naota báo lỗi cổng 7777 đang bị dùng thì làm sao ạ?',
            'c1',
            uid='7770101',
            nguoi='Học viên B',
        )
    )
    before = len(turns)
    await poll(0.4)
    check(
        'Tự đánh giá: câu hỏi tài liệu trả lời được thì bot trả lời dù không tag',
        len(turns) == before + 1 and len(sent) == 1,
        (sent, len(turns) - before),
    )
    check('gửi vào nhóm (type=1)', sent_to_group(), sent)
    prompt = last_turn()['prompt']
    check(
        'model được dạy đây là tin nhóm không ai gọi tên và quyền im lặng',
        '[IM_LANG]' in prompt and 'không ai gọi tên bạn' in prompt,
    )
    check('và có TÀI LIỆU tra sẵn trong prompt (căn cứ để trả lời)', '7777' in prompt)

    # A self-judged turn that FAILS must stay out of the group. Seen in a 69-member Zalo group:
    # the engine failed on a message nobody had addressed to the bot, and the bot still posted
    # "Em đang gặp trục trặc kỹ thuật..." tagged to that person.
    broken_turns = (
        ('lt-x', RuntimeError('engine sập'), 'Naota báo lỗi cổng 7777 đang bị dùng thì làm sao ạ?'),
        (
            'lt-s',
            '⚠ Codex không trả về nội dung nào.',
            'Naota báo lỗi cổng 7777 khi khởi động thì xử lý sao ạ?',
        ),
    )
    for mid, failure, question in broken_turns:
        sent.clear()
        engine_error['value'] = failure
        before = len(turns)
        feed(group_msg(question, mid, uid='77702' + mid[-1], nguoi='Johnny'))
        await poll(0.4)
        as_text = isinstance(failure, str)
        kind = 'lõi trả chuỗi lỗi' if as_text else 'engine văng lỗi'
        check(
            f'Tự đánh giá hỏng ({kind}): bot KHÔNG gửi câu xin lỗi vào nhóm',
            not sent and len(turns) == before + 1,
            (len(turns) - before, sent),
        )
        logged = [row for row in log_rows() if row.get('bo_qua') == 'loi_tu_dong']
        needle = 'Codex' if as_text else 'engine sập'
        check(
            f'Tự đánh giá hỏng ({kind}): lỗi gốc vẫn vào nhật ký bot cho chủ',
            bool(logged) and needle in logged[0]['loi'],
            logged[:1],
        )
    sent.clear()
    engine_error['value'] = '⚠ Codex không trả về nội dung nào.'
    feed(
        group_msg('Naota An ơi lỗi cổng 7777 làm sao em', 'lt-g', uid='7770299', nguoi='Học viên C')
    )
    await poll(0.4)
    # The rule: a technical failure sends the customer nothing, even someone who called the bot.
    # The owner hears about it from Naota's notification bell; the raw error is in the bot log.
    check('người GỌI bot mà lượt hỏng thì KHÔNG nhận câu xin lỗi nào', not sent, sent)
    engine_error['value'] = None
    sent.clear()

    # A question the documents cannot answer: stay quiet and record why.
    before = len(turns)
    feed(group_msg('Ai biết quán cà phê nào ngon gần Landmark không?', 'c2', uid='7770102'))
    await poll(0.4)
    check(
        'câu hỏi ngoài tài liệu: bot im và không tốn lượt model',
        len(turns) == before and not sent,
        (sent, len(turns) - before),
    )
    skipped = [row for row in log_rows() if row.get('bo_qua')]
    first = skipped[0] if skipped else {}
    check(
        'nhật ký ghi lý do bỏ qua để chủ chỉnh tài liệu',
        bool(skipped) and first['bo_qua'] == 'khong_co_tai_lieu' and 'Landmark' in first['hoi'],
        skipped[:1],
    )
    check(
        'lý do viết bằng tiếng Việt có dấu, người đọc hiểu',
        bool(skipped) and 'tài liệu' in first['dap'],
        skipped[:1],
    )

    # Small talk is dropped at tier one without a log row (a busy group would flood the log).
    rows_before = len(log_rows())
    feed(group_msg('haha đúng rồi cả nhà ơi', 'c3', uid='7770103'))
    await poll(0.3)
    check(
        'tin trò chuyện: im, và KHÔNG ghi nhật ký cho từng câu',
        not sent and len(log_rows()) == rows_before,
    )

    # A tag is answered straight away, even off topic, without the judge.
    sent.clear()
    before = len(turns)
    feed(group_msg('@Naota An hôm nay trời đẹp nhỉ', 'c4', uid='7770104'))
    await poll(0.3)
    check(
        'được tag thì trả lời luôn, không qua bộ đánh giá',
        len(turns) == before + 1 and len(sent) == 1,
        (sent, len(turns) - before),
    )
    check(
        "lượt tag không bị dạy đoạn 'không ai gọi tên bạn'",
        'không ai gọi tên bạn' not in last_turn()['prompt'],
    )

    # A private chat behaves the same while the self-judging mode is on.
    sent.clear()
    feed(group_msg('Chào em', 'p1', uid=STUDENT, thread=STUDENT, threadType=0))
    await poll()
    check(
        'chat riêng vẫn luôn trả lời, đúng type=0',
        len(sent) == 1 and sent[0]['threadId'] == STUDENT and sent[0]['type'] == 0,
        sent,
    )

    # The model itself may choose silence (IM_LANG) on a self-judged turn.
    sent.clear()
    reply['text'] = '[IM_LANG]'
    feed(group_msg('Đổi bộ não của Naota ở đâu vậy mọi người?', 'c5', uid='7770105'))
    await poll(0.4)
    check('bot viết [IM_LANG] thì không gửi gì', not sent, sent)
    reply['text'] = 'Dạ để em hướng dẫn nhé'


async def yield_and_stop_while_waiting():
    # Someone types by hand while the bot is waiting: the bot steps aside.
    sent.clear()
    zc.NHUONG_GIAY = 0.4
    feed(group_msg('Naota báo lỗi cổng 7777 đang bị dùng thì làm sao ạ?', 'd1', uid='7770106'))
    await zc.doc_mot_lan(dict(ACCOUNT))
    await asyncio.sleep(0.1)
    feed(own_msg('Để mình trả lời bạn ngay đây', 'd2', seconds_ago=0))
    await zc.doc_mot_lan(dict(ACCOUNT))
    await asyncio.sleep(0.7)
    check('người đang nhắn tay trong lúc bot chờ thì bot NHƯỜNG, không nói chồng', not sent, sent)
    zc.NHUONG_GIAY = 0.05
    zc._TAY.clear()

    # Switching the bot off mid-wait: the Off button must bite at once, sleeping turns included.
    sent.clear()
    zc.NHUONG_GIAY = 0.4
    feed(group_msg('Đổi bộ não của Naota ở đâu vậy mọi người?', 's1', uid='7770902'))
    await zc.doc_mot_lan(dict(ACCOUNT))
    await asyncio.sleep(0.1)
    chatbot_runtime.stop_bot(bot_id)
    await asyncio.sleep(0.7)
    check('CANARY: tắt bot trong lúc lượt đang chờ thì lượt đó KHÔNG được nói nữa', not sent, sent)
    restarted, start_error = chatbot_runtime.start_bot(bot_id)
    check('bật lại được', restarted and zc.co_bot('zalo-1'), start_error)
    zc.NHUONG_GIAY = 0.05
    zc._TAY.clear()


async def echo_in_self_judging_mode():
    # The bot's line has a question mark and sits right on the documents' topic, so if it came back
    # as a customer message the judge would let it through and the bot would answer itself.
    # (There is no cool-down left to lean on.)
    sent.clear()
    zc._TAY.clear()
    reply['text'] = (
        'Bạn thử đổi bộ não ở trang Models của Naota nhé, còn lỗi cổng 7777 thì bạn '
        'đã tắt tiến trình cũ chưa?'
    )
    feed(group_msg('Đổi bộ não của Naota ở đâu vậy mọi người?', 'w1', uid='7770401'))
    await poll(0.4)
    check('(chuẩn bị) bot tự trả lời câu hỏi', len(sent) == 1, sent)
    before = len(turns)
    feed(group_msg(sent[0]['text'] if sent else 'x', 'w2', uid='5551299'))
    await poll(0.4)
    check(
        'CANARY: tiếng vọng câu bot (có dấu hỏi, đúng chủ đề tài liệu) không kéo bot tự trả lời '
        'chính nó',
        len(turns) == before and len(sent) == 1,
        (sent, len(turns) - before),
    )
    reply['text'] = 'Dạ để em hướng dẫn nhé'


async def no_reply_quota():
    # The quotas were removed so the model decides. They used to be at most 8 per group, 3 per
    # person per hour and 20 seconds between two replies. Now every question the judge passes
    # gets an answer.
    question = 'Đổi bộ não của Naota ở đâu vậy mọi người?'
    sent.clear()
    for n, uid in enumerate(['7770201', '7770202', '7770203']):
        feed(group_msg(question, 'cap' + str(n), uid=uid))
        await poll(0.4)
    check('CANARY: ba người hỏi liên tiếp đều được bot tự trả lời', len(sent) == 3, sent)
    sent.clear()
    for n in range(3):
        feed(group_msg(question, 'f' + str(n), uid='7770301'))
        await poll(0.4)
    check('một người hỏi ba lần liền cũng được trả lời cả ba', len(sent) == 3, sent)
    quota_codes = {'het_han_muc', 'het_han_nguoi', 'vua_tra_loi'}
    check(
        'không lượt nào bị bỏ qua vì hạn mức',
        all(row.get('bo_qua') not in quota_codes for row in log_rows()),
    )


def stats_ignore_skips():
    summary = chatbot_log.tom_tat(bot_id)
    rows = log_rows()
    n_skipped = len([row for row in rows if row.get('bo_qua')])
    check(
        'tóm tắt tách riêng số tin bỏ qua',
        n_skipped >= 2 and summary.get('bo_qua') == n_skipped,
        summary,
    )
    check(
        'và không tính chúng vào số lượt',
        summary['luot'] == len(rows) - n_skipped,
        (summary, len(rows), n_skipped),
    )
    # Only a turn that truly failed while somebody CALLED the bot counts as stuck; exactly one was
    # planted above.
    n_broken = len([row for row in rows if row.get('loi') and not row.get('bo_qua')])
    check(
        'cũng không làm loãng tỉ lệ bí',
        n_broken == 1 and summary['bi'] == n_broken,
        (summary, n_broken),
    )


async def run_bot():
    started, start_error = chatbot_runtime.start_bot(bot_id)
    check('bật bot chạy được', started, start_error)
    await stranger_group_stays_silent()
    await mention_mode()
    await bot_tags_the_asker()
    await photo_with_caption()
    await echo_without_self_flag()
    await chat_kind_unknown()
    await self_judging_mode()
    await yield_and_stop_while_waiting()
    await echo_in_self_judging_mode()
    await no_reply_quota()
    stats_ignore_skips()
    chatbot_runtime.stop_bot(bot_id)


asyncio.run(run_bot())

# ---- 7. the shared silence rule: `_ly_do_im` must not block auto, a stranger group stays shut ----
AUTO = {'id': 'b', 'groups': [GROUP], 'reply_when': 'auto'}
IN_GROUP = {'chat_type': 'group', 'chat_id': GROUP}


def silence_reason(**changes):
    return chatbot_runtime._ly_do_im(dict(AUTO, **changes), IN_GROUP)


check(
    'auto + nhóm đã cho phép + không tag: cho đi tiếp (bộ đánh giá quyết sau)',
    silence_reason() == '',
)
check('auto nhưng nhóm chưa cho phép vẫn im', silence_reason(groups=[]) == 'nhom_chua_bat')
check(
    'mention + không tag vẫn im như cũ',
    silence_reason(reply_when='mention') == 'khong_goi_ten',
)
check(
    'CANARY fail-closed: giá trị reply_when lạ thì im, không mở',
    silence_reason(reply_when='tu-dong-di') == 'khong_goi_ten',
)
judged = [
    td.can_danh_gia(AUTO, IN_GROUP),
    td.can_danh_gia(dict(AUTO, reply_when='always'), IN_GROUP),
    td.can_danh_gia(AUTO, dict(IN_GROUP, mentioned=True)),
    td.can_danh_gia(AUTO, dict(IN_GROUP, reply_to_bot=True)),
    td.can_danh_gia(AUTO, {'chat_type': 'private', 'chat_id': STUDENT}),
]
check("chỉ 'auto' đúng chữ mới bật bộ đánh giá", judged[0] and not any(judged[1:]))

# ---- 8. learning the account's own id: a wrong id is worse than none ----
zc._ID_MINH.clear()
zc._hoc_danh_tinh(
    'c1', {'threadId': '5550777', 'from': '5550777', 'senderName': 'Khách', 'isSelf': True}
)
check(
    'CANARY: id trùng id cuộc chat thì KHÔNG học (không thì cả khách đó bị bỏ rơi)',
    not (zc._ID_MINH.get('c1') or {}).get('uid'),
    zc._ID_MINH,
)
zc._hoc_danh_tinh('c2', {'threadId': '5550001', 'from': '5559999'})
check('một id nhất quán thì tin', zc._ID_MINH['c2']['uid'] == '5559999')
zc._hoc_danh_tinh('c2', {'threadId': '5550002', 'from': '5558888'})
check(
    "hai id khác nhau cho cùng một nick nghĩa là cờ 'của mình' không đáng tin: bỏ id",
    zc._ID_MINH['c2']['uid'] == '',
    zc._ID_MINH['c2'],
)
tag_probe = {'text': 'hi', 'metadata': {'mentions': ['5559999']}}
check(
    'nhận diện tag không dựa vào id đã bị bỏ', zc.nhan_dien_goi('c2', tag_probe) == (False, False)
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
