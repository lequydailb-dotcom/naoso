"""Dedicated bots: the record store and the supervisor's safety fences.

    python tests/run.py chatbot_store      (offline)

This feature differs from every other one in a single way: the person on the other end is a
STRANGER. A mistake here does not end at "the owner is annoyed", it ends at "a customer heard
something wrong from the shop". So the checks sit on exactly the spots one careless edit would
throw wide open:

1. A new bot starts OFF. If the store obeyed `enabled: true` at creation, the bot would talk to
   real customers before the owner had re-read the Agent's prompt.

2. The token never reaches the UI. `list_bots` and `get_bot` feed straight into JSON for the
   browser. One leaked Telegram token lets anybody send messages in the shop's name.

3. Edits use an ALLOW-list. A patch from the UI may only touch declared fields. "Accept all, then
   strip some" breaks the first time a new field is added.

4. Switching on without a token is REFUSED. Switching it on and letting it die quietly in the
   supervisor is the very silent failure this feature exists to prevent.

5. In groups the default is SILENCE. A bot dropped into an undeclared group that starts helping
   is butting into customers' conversations with each other.

6. Commands are an ALLOW-list. The owner's bot has /brain, /model, /status. A customer bot that
   inherited any of them would let a customer switch the shop's brain.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - importing _paths puts server/ on sys.path
import asyncio
import os
import sys
import tempfile

STATE_DIR = tempfile.mkdtemp(prefix='naota-chatbot-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_store  # noqa: E402
import chatbot_runtime  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


# Safety stop: if the store wrote to the real state folder this test would overwrite the user's
# actual list of bots.
if STATE_DIR not in str(chatbot_store.STORE_PATH):
    print(f'FAIL kho không nằm trong thư mục tạm: {chatbot_store.STORE_PATH}. DỪNG.')
    sys.exit(1)

store = chatbot_store
runtime = chatbot_runtime
TOKEN = '123456:AAA-token-that'


# ---------------------------------------------------------------- 1. creating
missing, reason = store.create_bot({'agent_slug': 'cskh', 'brain': 'shop'})
check('tạo thiếu tên -> từ chối', missing is None and 'tên' in reason.lower())
missing, reason = store.create_bot({'name': 'Bot', 'brain': 'shop'})
check('tạo thiếu Agent -> từ chối', missing is None and 'agent' in reason.lower())
missing, reason = store.create_bot({'name': 'Bot', 'agent_slug': 'cskh'})
check(
    'tạo thiếu brain -> từ chối',
    missing is None and ('bộ não' in reason.lower() or 'brain' in reason.lower()),
)

# The Agent slug is a FILE NAME in Naota/agents, chosen by the user. The fence here is about PATH
# SAFETY, not about shape: the old pattern accepted ASCII only, so it blocked exactly the Agents
# with Vietnamese names (`main._slugify` keeps the accents), and it did so with "Thiếu Agent"
# while the owner was looking at the Agent they had just picked.
for slug in ('../../etc/passwd', 'a/b', 'a\\b', '.hidden', 'x' * 65, '  '):
    missing, reason = store.create_bot({'name': 'Bot', 'agent_slug': slug, 'brain': 'shop'})
    check(f'slug Agent nguy hiểm {slug!r} -> từ chối', missing is None and bool(reason))

accented_bot, reason = store.create_bot(
    {'name': 'Bot tiếng Việt', 'agent_slug': 'tư-vấn-sản-phẩm', 'brain': 'shop'}
)
check('slug Agent tiếng Việt CÓ DẤU -> nhận', bool(accented_bot) and reason == '')
check(
    'slug tiếng Việt lưu nguyên vẹn',
    store.get_bot(accented_bot)['agent']['slug'] == 'tư-vấn-sản-phẩm',
)
store.delete_bot(accented_bot)

bot_id, reason = store.create_bot(
    {
        'name': 'Bot Chăm sóc khách',
        'agent_slug': 'cskh',
        'agent_brain': 'brain',
        'brain': 'shop-cskh',
        'token': TOKEN,
        'bot_username': '@ShopCSKHBot',
        'groups': '-1001234567890, khong-phai-so, 987654321',
        'rate_limit': 9999,
        'handoff_to': '555000111',
        'enabled': True,  # deliberately on; the store MUST ignore it
    }
)
check('tạo đủ trường -> ok', bool(bot_id) and reason == '')

record = store.get_bot(bot_id)
check('bot mới LUÔN tắt dù người gọi gửi enabled=true', record.get('enabled') is False)
check('slug tự sinh không dấu', record.get('slug') == 'bot-cham-soc-khach')
check('icon mặc định là tên icon Lucide', record.get('icon') == 'headset')
check('agent lưu theo cặp (brain, slug)', record['agent'] == {'brain': 'brain', 'slug': 'cskh'})
check('brain riêng của bot khác brain của Agent', record['brain'] == 'shop-cskh')
check('@ trong username bị cắt', record.get('bot_username') == 'ShopCSKHBot')
check('id nhóm ÂM được giữ (nhóm Telegram là số âm)', '-1001234567890' in record['groups'])
check('chuỗi không phải số bị loại khỏi danh sách nhóm', 'khong-phai-so' not in record['groups'])
# The per-person hourly reply cap was removed, so a new record no longer carries the key.
check('bot mới không còn lưu rate_limit (trần mỗi giờ đã gỡ)', 'rate_limit' not in record)
check('reply_when mặc định là mention', record['reply_when'] == 'mention')
# The default must be "agent": a user who just PICKED an Agent expects the bot to talk like it.
# Forcing documents-only, as before, made a carefully written coach Agent answer "em chưa có
# thông tin" to questions squarely inside its expertise.
check('nguồn trả lời mặc định là chuyên môn Agent', record['nguon_tra_loi'] == 'agent')


# ---------------------------------------------------------------- 2. the token stays out of the UI
check('get_bot KHÔNG kèm token', 'token' not in record and 'token_enc' not in record)
check('get_bot có cờ token_set', record.get('token_set') is True)
check(
    'list_bots cũng KHÔNG kèm token',
    all('token' not in row and 'token_enc' not in row for row in store.list_bots()),
)
check('mã nội bộ vẫn lấy được token thật', store.get_token(bot_id) == TOKEN)
check('get_token với id lạ -> chuỗi rỗng', store.get_token('bot_khong-co') == '')
check(
    'token trên đĩa đã mã hoá, không nằm dạng thô',
    TOKEN not in store.STORE_PATH.read_text(encoding='utf-8'),
)


# ---------------------------------------------------------------- 3. editing goes through an allow-list
def field(name, bot=None):
    return store.get_bot(bot or bot_id)[name]


saved, _ = store.update_bot(
    bot_id,
    {
        'name': 'Bot CSKH',
        'rate_limit': 30,
        'reply_when': 'always',
        'groups': ['-100999', 'rác'],
        'id': 'bot_gia-mao',  # not on the allow-list
        'created_at': 0,  # nor this
        'token_enc': 'gia-mao',  # certainly not: a direct write to the encrypted slot
        'channel': 'zalo',  # the channel is not editable from the UI
    },
)
record = store.get_bot(bot_id)
check('sửa được trường trong danh sách trắng', saved and record['name'] == 'Bot CSKH')
check('patch gửi rate_limit tới thì bị bỏ qua như khoá lạ', 'rate_limit' not in record)
check('reply_when mới có hiệu lực', record['reply_when'] == 'always')
check('danh sách nhóm được lọc lại khi sửa', record['groups'] == ['-100999'])
check('id KHÔNG sửa được qua bản vá', record['id'] == bot_id)
check('created_at KHÔNG sửa được qua bản vá', record['created_at'] != 0)
check('channel KHÔNG sửa được qua bản vá', record['channel'] == 'telegram')
check('token_enc KHÔNG ghi đè thẳng được', store.get_token(bot_id) == TOKEN)

store.update_bot(bot_id, {'reply_when': 'khi-nao-cung-duoc'})
check('reply_when giá trị lạ bị bỏ qua', field('reply_when') == 'always')

store.update_bot(bot_id, {'nguon_tra_loi': 'tai_lieu'})
check('đổi được sang chế độ chỉ tài liệu', field('nguon_tra_loi') == 'tai_lieu')
store.update_bot(bot_id, {'nguon_tra_loi': 'linh-tinh'})
check('nguồn trả lời giá trị lạ bị bỏ qua', field('nguon_tra_loi') == 'tai_lieu')
store.update_bot(bot_id, {'nguon_tra_loi': 'agent'})

store.update_bot(bot_id, {'name': '   '})
check('tên rỗng không xoá mất tên cũ', field('name') == 'Bot CSKH')

saved, reason = store.update_bot('bot_khong-co', {'name': 'x'})
check('sửa bot không tồn tại -> báo lỗi', saved is False and reason == store.LOI_KHONG_CO_BOT)

# A bad Agent slug must REFUSE the whole patch. The earlier version quietly skipped only that
# field, so the edit form said "saved" while the bot still pointed at the old Agent; the owner
# found out when a customer got answers from a role they thought they had replaced.
saved, reason = store.update_bot(bot_id, {'name': 'Tên mới', 'agent_slug': '../trom'})
check(
    'sửa với slug Agent nguy hiểm -> từ chối cả bản vá',
    saved is False and reason == store.LOI_SLUG_AGENT,
)
check('bản vá bị từ chối thì KHÔNG ghi trường nào', field('name') == 'Bot CSKH')

saved, _ = store.update_bot(bot_id, {'agent_slug': 'chăm-sóc-khách-hàng'})
check(
    'sửa sang Agent tên tiếng Việt -> nhận',
    saved and field('agent')['slug'] == 'chăm-sóc-khách-hàng',
)
store.update_bot(bot_id, {'agent_slug': 'cskh'})


# ---------------------------------------------------------------- 4. switching on and off
saved, _ = store.set_enabled(bot_id, True)
check('bật bot có token -> ok', saved and field('enabled') is True)
check('enabled_bots thấy bot đang bật', [row['id'] for row in store.enabled_bots()] == [bot_id])

tokenless_bot, _ = store.create_bot(
    {'name': 'Bot chưa token', 'agent_slug': 'cskh', 'brain': 'shop-2'}
)
saved, reason = store.set_enabled(tokenless_bot, True)
check('bật bot CHƯA có token -> từ chối kèm lý do', saved is False and 'token' in reason.lower())
check('bot đó vẫn tắt', field('enabled', tokenless_bot) is False)
store.update_bot(tokenless_bot, {'enabled': True})
check(
    'bản vá enabled=true cũng không bật nổi bot chưa có token',
    field('enabled', tokenless_bot) is False,
)


# ---------------------------------------------------------------- 5. one token, one bot
check(
    'token_owner tìm theo @username', (store.token_owner('@shopcskhbot') or {}).get('id') == bot_id
)
check(
    'token_owner bỏ qua chính nó khi sửa',
    store.token_owner('shopcskhbot', exclude_id=bot_id) is None,
)
check('token_owner với username rỗng -> None', store.token_owner('') is None)


# ---------------------------------------------------------------- 6. reverse lookup by Agent, deleting
check(
    'bots_using_agent tìm đúng bot',
    [row['id'] for row in store.bots_using_agent('brain', 'cskh')] == [bot_id, tokenless_bot],
)
check(
    'bots_using_agent không nhận nhầm brain khác',
    store.bots_using_agent('brain-khac', 'cskh') == [],
)

saved, _ = store.delete_bot(tokenless_bot)
check('xoá bot -> ok', saved)
check('xoá xong chỉ còn bot kia', [row['id'] for row in store.list_bots()] == [bot_id])
saved, reason = store.delete_bot(tokenless_bot)
check('xoá lần hai -> báo không có', saved is False and reason)


# ---------------------------------------------------------------- 7. the supervisor's fence: speak or not
CFG = {
    'id': bot_id,
    'name': 'Bot CSKH',
    'groups': ['-100999'],
    'reply_when': 'mention',
    'rate_limit': 20,
    'handoff_to': '555000111',
}
PRIVATE_77 = {'chat_type': 'private', 'chat_id': '77'}


def in_group(chat_id, **flags):
    return {'chat_type': 'group', 'chat_id': chat_id, **flags}


speaks = runtime._nen_tra_loi
check('tin nhắn riêng -> luôn trả lời', speaks(CFG, PRIVATE_77) is True)
check('nhóm LẠ (chưa khai) -> im', speaks(CFG, in_group('-100000')) is False)
check(
    'nhóm đã khai + mention nhưng không ai nhắc tên -> im',
    speaks(CFG, in_group('-100999')) is False,
)
check(
    'nhóm đã khai + có nhắc tên -> trả lời',
    speaks(CFG, in_group('-100999', mentioned=True)) is True,
)
check(
    'nhóm đã khai + reply vào bot -> trả lời',
    speaks(CFG, in_group('-100999', reply_to_bot=True)) is True,
)
check(
    'reply_when=always trong nhóm đã khai -> trả lời',
    speaks({**CFG, 'reply_when': 'always'}, in_group('-100999')) is True,
)
check(
    'chưa khai nhóm nào -> im trong MỌI nhóm',
    speaks({**CFG, 'groups': [], 'reply_when': 'always'}, in_group('-100999')) is False,
)

# The reason for silence has to be TELLABLE. The two kinds of silence look identical from outside
# but are fixed differently: "group not switched on" is the owner's job and must surface on the
# Chatbot page, "nobody called the bot" is correct behaviour and must stay totally quiet. Merging
# them either spams the owner or hides work that needs doing.
silence = runtime._ly_do_im
check('lý do im: nhóm chưa được bật', silence(CFG, in_group('-100000')) == 'nhom_chua_bat')
check(
    'lý do im: nhóm đã bật nhưng không ai gọi tên',
    silence(CFG, in_group('-100999')) == 'khong_goi_ten',
)
check('có lý do trả lời thì lý do im là rỗng', silence(CFG, PRIVATE_77) == '')

# CANARY: when a basic group becomes a SUPERGROUP Telegram changes its id (adds a -100 prefix)
# and tells nobody. The owner declared the old id, and next day the bot is silent in the group it
# answered yesterday, with no clue to follow. The two id forms must match.
same_group = runtime._khop_nhom
check(
    'id nhóm thường khớp với dạng siêu nhóm của chính nó',
    same_group(['-9876543210'], '-1009876543210') is True,
)
check('và ngược lại', same_group(['-1009876543210'], '-9876543210') is True)
check('hai nhóm KHÁC nhau vẫn không khớp', same_group(['-100999'], '-100000') is False)
check('chuẩn hoá không nuốt mất nhóm khác có đuôi trùng', same_group(['-999'], '-1999') is False)
check(
    'nhóm đã khai dạng cũ, tin đến từ dạng mới -> vẫn trả lời',
    speaks({**CFG, 'groups': ['-9876543210']}, in_group('-1009876543210', mentioned=True)) is True,
)


# ---------------------------------------------------------------- 7b. a group not yet allowed must SURFACE
# A reported hole: drop the bot in a group, call it by name, nothing happens. No answer, no log,
# no line on the Chatbot page; "correct behaviour" and "broken bot" look exactly alike. The fence
# stays; the way it refuses has to be visible.
runtime._NHOM_CHO.clear()
runtime._DA_BAO_NHOM.clear()
store.update_bot(bot_id, {'groups': [], 'reply_when': 'mention'})
precheck = runtime._make_precheck_fn(bot_id)


def waiting_groups():
    return runtime.nhom_cho(bot_id)


first = precheck(
    '@bot ơi còn hàng không', in_group('-4242', chat_title='Nhóm khách VIP', mentioned=True)
)
check('nhóm chưa bật -> bot nói ĐÚNG MỘT câu chỉ đường', bool((first or {}).get('reply')))
check(
    'lần sau ở cùng nhóm thì im, không lải nhải',
    precheck('alo', in_group('-4242', mentioned=True)) == {},
)

queue = waiting_groups()
check('nhóm đó vào hàng đợi để chủ duyệt', len(queue) == 1 and queue[0]['chat_id'] == '-4242')
check('hàng đợi giữ tên nhóm cho chủ nhận ra', queue[0]['ten'] == 'Nhóm khách VIP')
check('và đếm số lần có người gọi', queue[0]['lan'] == 2)
check(
    'không ai gọi tên thì KHÔNG vào hàng đợi (im tuyệt đối)',
    precheck('hai người nói chuyện', in_group('-777')) == {} and len(waiting_groups()) == 1,
)

# Telegram's privacy mode blocks name mentions ON TELEGRAM'S SIDE. Then the only sure route left
# is a `/...` command, so listening only for messages that call the bot is not enough: typing /id
# in the group and returning to the dashboard to find no group to allow is a complete dead end.
on_event = runtime._make_event_fn(bot_id)


def waiting_entry(chat_id):
    return [row for row in waiting_groups() if row['chat_id'] == chat_id]


asyncio.run(on_event('thay_nhom', {'chat_id': '-8888', 'chat_title': 'Nhóm nội bộ'}))
seen_only = waiting_entry('-8888')
check('tin BẤT KỲ từ nhóm chưa bật cũng đưa nhóm đó lên hàng đợi', len(seen_only) == 1)
# But it does NOT count as calling the bot: counting it would add every remark people make to each
# other, and "someone called the bot N times" would lose its meaning.
check('chỉ THẤY nhóm thì không tính là một lần gọi bot', seen_only[0]['lan'] == 0)
asyncio.run(on_event('thay_nhom', {'chat_id': '-4242', 'chat_title': 'Nhóm khách VIP'}))
check(
    'thấy lại nhóm đã có người gọi thì không thổi phồng bộ đếm',
    waiting_entry('-4242')[0]['lan'] == 2,
)
runtime.bo_nhom_cho(bot_id, '-8888')

store.update_bot(bot_id, {'groups': ['-4242']})
runtime.bo_nhom_cho(bot_id, '-4242')
check('cho phép rồi thì ra khỏi hàng đợi', waiting_groups() == [])
check(
    'và lượt sau đi thẳng vào engine',
    precheck('còn hàng không', in_group('-4242', mentioned=True)) is None,
)
store.update_bot(bot_id, {'groups': []})


# ---------------------------------------------------------------- 8. no more hourly reply cap per person
# Removed. Before, the 21st message in an hour got "Anh chị nhắn hơi nhanh" instead of an answer.
# The real test: one person sends 25 messages in a row and all 25 reach the brain. The cap on the
# bot speaking UNPROMPTED in groups (chatbot_tu_dong) is a different fence and stays.
reached_brain = []


async def counting_brain(text, meta=None, progress=None, channel=None, bot=None):
    reached_brain.append(text)
    return {'text': 'dạ', 'files': []}


runtime.wire(
    answer=counting_brain,
    brain_root=lambda _b: '/tmp/khong-dung',
    read_agent=lambda _b, _s: ({'name': 'Hoa'}, ''),
)
busy_bot, _ = store.create_bot(
    {'name': 'Bot nhanh', 'agent_slug': 'cskh', 'brain': 'b', 'token': '1:y'}
)
busy_answer = runtime._make_answer_fn(busy_bot)
replies = [
    asyncio.run(
        busy_answer(f'câu {n}', {'chat_id': 'kh1', 'chat_type': 'private', 'user_id': 'kh1'})
    )
    for n in range(25)
]
check('CANARY: 25 câu liền của một người đều tới bộ não', len(reached_brain) == 25)
check(
    "không câu nào nhận 'nhắn hơi nhanh'",
    not any('nhắn hơi nhanh' in str((reply or {}).get('text')) for reply in replies),
)
runtime_src = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
check(
    'mã chặn theo giờ đã gỡ hẳn',
    '_qua_han_muc' not in runtime_src and 'nhắn hơi nhanh' not in runtime_src,
)


# ---------------------------------------------------------------- 9. commands are an allow-list
command = runtime._make_command_fn(CFG)


def reply_to(name, arg='', chat='77', meta=None):
    return (asyncio.run(command(name, arg, chat, meta)) or {}).get('reply', '')


check('/start chào khách', 'Bot CSKH' in reply_to('/start'))
check('/help cũng chào', bool(reply_to('/help')))
check('/id trả về id cuộc trò chuyện', '77' in reply_to('/id'))
check(
    '/id trong tin nhắn RIÊNG chỉ trả id, không giảng giải về nhóm',
    reply_to('/id', meta=PRIVATE_77).count('\n') == 0,
)

# `/id` is the ONE thing guaranteed to get through when the bot is quiet in a group: commands
# always reach the bot whatever Telegram's privacy mode, mentions may not. Three causes give the
# same symptom ("private works, the group is silent"), so it has to say whether this group is on.
group_id_reply = reply_to('/id', chat='-4242', meta=in_group('-4242'))
check(
    '/id trong nhóm chưa bật thì nói thẳng là chưa bật',
    '-4242' in group_id_reply and 'chưa được bật' in group_id_reply,
)
check('/id chỉ đúng chỗ bấm cho phép', 'trang Chatbot' in group_id_reply)
# Groups are read from the STORE, not from the record captured when the command was built: once
# the owner presses "Cho phép" on the dashboard it applies from the next message, no restart.
store.update_bot(bot_id, {'groups': ['-100999']})
check(
    '/id trong nhóm ĐÃ bật thì nói đã bật',
    'đã được bật' in reply_to('/id', chat='-100999', meta=in_group('-100999')),
)
store.update_bot(bot_id, {'groups': []})
for admin_command in ('/brain', '/model', '/status', '/reset', '/mcp', '/task'):
    lowered = reply_to(admin_command).lower()
    check(
        f'lệnh quản trị {admin_command} KHÔNG lọt sang bot khách',
        'brain' not in lowered and 'model' not in lowered and 'id cuộc' not in lowered,
    )
check(
    'lệnh lạ trả lời chung chung, không khai còn tập lệnh khác',
    'không có lệnh' not in reply_to('/xyz').lower(),
)


# ---------------------------------------------------------------- 10. the bot's prompt
# What the prompt says is guarded by test_chatbot_cach_ly.py (NAOSO may not stack its own rules on
# top of what the user wrote in the Agent). Here only the store's part is checked: a bot POINTS AT
# an Agent through a (brain, slug) pair, and the prompt is built from exactly that pair.
runtime.wire(
    answer=None,
    brain_root=lambda _b: '/tmp/khong-dung',
    read_agent=lambda _brain, _slug: (
        {'name': 'Hoa CSKH', 'role': 'Trả lời khách về sản phẩm'},
        'Luôn hỏi khách đã mua chưa.',
    ),
)
prompt = runtime.build_bot_prompt(
    {'name': 'Bot CSKH', 'agent': {'brain': 'brain', 'slug': 'cskh'}, 'handoff_to': '555000111'}
)
check('prompt lấy TÊN từ Agent', 'Hoa CSKH' in prompt)
check('prompt lấy VAI TRÒ từ Agent', 'Trả lời khách về sản phẩm' in prompt)
check('prompt lấy THÂN file Agent', 'Luôn hỏi khách đã mua chưa.' in prompt)
check(
    'prompt KHÔNG mang system prompt điều phối của NAOSO',
    'naota_schedule' not in prompt and 'Kanban' not in prompt,
)


def agent_gone(_brain, slug):
    raise FileNotFoundError(slug)


runtime.wire(answer=None, brain_root=lambda _b: '/tmp/khong-dung', read_agent=agent_gone)
orphan_prompt = runtime.build_bot_prompt(
    {'name': 'Bot mồ côi', 'agent': {'brain': 'brain', 'slug': 'mat-roi'}}
)
check(
    'Agent biến mất thì prompt vẫn dựng được, không sập',
    bool(orphan_prompt) and 'Bot mồ côi' in orphan_prompt,
)
check(
    'Agent biến mất thì prompt nói rõ là chưa nạp được hướng dẫn',
    'chưa nạp được hướng dẫn' in orphan_prompt,
)


# ---------------------------------------------------------------- 11. status
state = runtime.status('bot_khong-chay')
check('bot chưa chạy -> state=off', state['state'] == 'off' and state['running'] is False)
started, reason = runtime.start_bot('bot_khong-co')
check('bật bot không tồn tại -> từ chối', started is False and reason)
started, reason = runtime.start_bot(tokenless_bot)
check('bật bot đã xoá -> từ chối', started is False and reason)


# ---------------------------------------------------------------- 12. bot turns take their own path, enforced in code
# The details of that path (no tools, shared by all eight brains) are in test_chatbot_cach_ly.py.
MAIN_SRC = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'lõi một lượt nhận tham số bot',
    'async def _tg_answer(text, meta=None, progress=None' in MAIN_SRC and 'bot=None' in MAIN_SRC,
)
check('có bot thì rẽ sang đường riêng', 'return await _bot_tra_loi(' in MAIN_SRC)

# A bot lives INSIDE one brain: the Agent it uses and the documents it reads are the same place.
# The UI no longer asks for a brain (the page belongs to the open brain), so the server has to keep
# the two fields equal itself; if they drift, the bot points at an Agent outside the brain it
# reads, and nothing says so.
MAIN_SNIPPETS = (
    ('trang Chatbot lọc bot theo brain', 'def chatbots_list(brain: str = "")'),
    (
        'bỏ trống brain thì trả tất cả (bộ giám sát cần thấy hết)',
        'if only_brain and not brain_ident.same_brain(record.get("brain"), only_brain):',
    ),
    ('tạo bot: hai trường brain tự bù cho nhau', 'home = (brain or agent_brain or "").strip()'),
    (
        'sửa bot: hai trường brain luôn bằng nhau',
        'form["brain"] = home\n        form["agent_brain"] = home',
    ),
    (
        'bot dùng prompt riêng chứ không phải build_system_prompt',
        'chatbot_runtime.build_bot_prompt(bot)',
    ),
)
for label, snippet in MAIN_SNIPPETS:
    check(label, snippet in MAIN_SRC)
check(
    'có đường cho phép MỘT nhóm bằng một cú bấm',
    'async def chatbots_groups(' in MAIN_SRC and '"/chatbots/{bot_id}/groups"' in MAIN_SRC,
)
for label, snippet in (
    (
        'danh sách bot kèm hàng đợi nhóm chờ duyệt',
        'card["nhom_cho"] = chatbot_runtime.nhom_cho(bot_id)',
    ),
    (
        'khai được nhóm ngay lúc TẠO bot, không chỉ lúc sửa',
        '"groups": groups,\n        "reply_when": reply_when,',
    ),
    ('xoá bot thì dọn luôn vết trong RAM', 'chatbot_runtime.quen_bot(bot_id)'),
):
    check(label, snippet in MAIN_SRC)


# ---------------------------------------------------------------- 11 (channel layer). silence must be REAL silence
# Before this, a bot refusing a message in an unknown group still went the whole way: it sent
# "🤔 đang xử lý…", deleted it, then posted "(không có nội dung)" in front of outsiders. That
# exposed the bot and also masked real broken turns (an empty answer from a broken engine gave the
# same text).
TELEGRAM_SRC = (SERVER / 'telegram_bot.py').read_text(encoding='utf-8')
# Turn orchestration (precheck, queue, /stop) lives in `bot_gateway`, shared by Telegram and Zalo.
# The Telegram-only parts are still read from telegram_bot.py.
GATEWAY_SRC = (SERVER / 'bot_gateway.py').read_text(encoding='utf-8')
check(
    'kênh có chốt chặn chạy TRƯỚC khi tốn một lượt',
    'self.precheck_fn = precheck_fn' in TELEGRAM_SRC,
)
check(
    'chốt chặn đứng trước cả tin trạng thái',
    'if self.precheck_fn and not text.startswith' in GATEWAY_SRC,
)
check('lệnh KHÔNG bị chốt chặn (còn /id để lấy id nhóm)', "not text.startswith('/')" in GATEWAY_SRC)
check(
    'im lặng có chủ ý khác câu trả lời rỗng',
    "bool(reply.get('im_lang'))" in TELEGRAM_SRC
    and 'if deliberate_silence and not has_text and not files:' in TELEGRAM_SRC,
)
check(
    'bộ giám sát nối chốt chặn vào poller của bot',
    "'precheck_fn': _gan_tai_khoan(_make_precheck_fn(bot_id)"
    in (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8'),
)
check(
    'kênh nghe tin dịch vụ của nhóm (vào nhóm / bị đá / đổi id)',
    'async def _bao_su_kien' in TELEGRAM_SRC and "'migrate_to_chat_id'" in TELEGRAM_SRC,
)
check(
    'đọc được chế độ riêng tư của Telegram từ getMe',
    "me.get('can_read_all_group_messages')" in TELEGRAM_SRC,
)

# CANARY: if getMe fails the bot does NOT know its own @username, `_co_nhac_ten` returns False for
# EVERY message, and the bot is deaf in every group while private chats work perfectly. The symptom
# matches Telegram's privacy mode exactly, so from outside the two cannot be told apart, and the
# old version swallowed it with one stderr line and a "polling" status: a green card nobody doubts.
check(
    'getMe có thử lại chứ không bỏ cuộc sau một cú mạng hỏng',
    'async def _hoi_danh_tinh' in TELEGRAM_SRC and 'attempts=3' in TELEGRAM_SRC,
)
check(
    'getMe hỏng thì GIỮ LẠI lý do cho trang Chatbot nói ra',
    'self.loi_danh_tinh' in TELEGRAM_SRC
    and 'trong nhóm nó không nhận ra được ai đang gọi tên' in TELEGRAM_SRC,
)
check(
    'lý do đó tách khỏi last_error (vòng lặp xoá last_error mỗi lượt poll)',
    "self.status = 'polling'\n                    self.last_error = ''\n" in TELEGRAM_SRC
    and TELEGRAM_SRC.count("self.loi_danh_tinh = ''")
    == 2,  # in __init__ and after a good getMe only
)
check(
    'mất danh tính thì hỏi lại định kỳ, không đợi người tắt bật tay',
    'if not self.bot_id and time.monotonic() - self._identity_checked_at > 60' in TELEGRAM_SRC,
)
RUNTIME_SRC = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
check('trạng thái phơi lý do mất danh tính ra giao diện', "'loi_danh_tinh'" in RUNTIME_SRC)
check(
    "'đã hỏi được Telegram' đo bằng danh tính, không bằng trạng thái poll",
    "'da_hoi_telegram': bool(getattr(tb, 'bot_id', 0))" in RUNTIME_SRC,
)
check(
    'lệnh nhận được meta để chẩn đoán đúng nhóm đang đứng',
    'result = await self.command_fn(cmd, arg, chat, meta)' in GATEWAY_SRC
    and 'async def _cmd(cmd: str, arg: str, chat: Any, meta: Optional[TurnMeta] = None)'
    in RUNTIME_SRC,
)

# ---------------------------------------------------------------- the bot's name when its partner changes
# The form names a bot after its partner. Zalo group tags and the reply judge's name calls match on
# that name, so moving a bot to another partner keeps the old name as a call name, read from the
# stored record (the form never sends reply_policy, which would overwrite call names set elsewhere
# since the form was opened).
renamed_bot, _ = store.create_bot(
    {
        'name': 'Shop An',
        'agent_slug': 'lan',
        'brain': 'brain',
        'muc_quyen': 'suggest',
        'reply_policy': {'aliases': ['An ơi'], 'trainer_ids': ['u1']},
    }
)


def call_policy():
    return store.get_bot(renamed_bot).get('reply_policy') or {}


AS_AN = {'name': 'Shop An', 'agent_slug': 'lan'}
AS_MINH = {'name': 'Minh', 'agent_slug': 'minh'}
store.update_bot(renamed_bot, AS_AN)
check('an edit with the same name changes no call name', call_policy().get('aliases') == ['An ơi'])
store.update_bot(renamed_bot, AS_MINH)
check(
    "a rename without the form's flag adds no call name",
    field('name', renamed_bot) == 'Minh' and call_policy().get('aliases') == ['An ơi'],
)
store.update_bot(renamed_bot, AS_AN)
store.update_bot(renamed_bot, {**AS_MINH, 'old_name_as_alias': '1'})
policy = call_policy()
check(
    'a new partner: the bot takes its name and keeps the old one as a call name, the rest untouched',
    field('name', renamed_bot) == 'Minh'
    and policy.get('aliases') == ['An ơi', 'Shop An']
    and policy.get('trainer_ids') == ['u1'],
)
store.update_bot(renamed_bot, {**AS_AN, 'old_name_as_alias': '1'})
store.update_bot(renamed_bot, {**AS_MINH, 'old_name_as_alias': '1'})
check(
    '...and a call name already there is not added twice',
    [alias.casefold() for alias in call_policy().get('aliases') or []].count('shop an') == 1,
)

# ---------------------------------------------------------------- Pancake chat ids
# A Pancake chat id is "<page id>_<customer id>". The chosen-people list used to drop them (TikTok
# carries base64 with "+ / =", Facebook joins two numbers), so "A.I. here" never stuck for a
# Pancake chat and the bot never answered.
TIKTOK_CHAT = 'ttm_7301234567890123456_MS4wLjABAAAAx+Yq/9kTz3hQ0w1pVbN8rL2eF4gH6jK0aB1cD2eF3g='
FACEBOOK_CHAT = '112233445566778_24987361234567890'
clean = store._clean_groups
check('a Pancake TikTok chat id is kept on the people list', clean([TIKTOK_CHAT]) == [TIKTOK_CHAT])
check(
    'a Pancake Facebook chat id is kept on the people list', clean(FACEBOOK_CHAT) == [FACEBOOK_CHAT]
)
check(
    'CANARY a pasted name still is not a chat id',
    clean(['shop_ha_noi_xinh', 'Shop Hà Nội', 'ttm_x', 'ttm_page_a b c d']) == [],
)
check(
    'a Pancake-shaped id with ".." is dropped (it could climb out of a folder)',
    clean(['ttm_a_../../etc/passwd', 'ttm_.._abcdef/x', 'web_shop..com_abcdef']) == [],
)
pancake_bot, _ = store.create_bot(
    {'name': 'Shop TikTok', 'agent_slug': 'lan', 'brain': 'brain', 'audience': 'chon'}
)
store.update_bot(
    pancake_bot, store.allow_patch(store.get_bot(pancake_bot), 'private', TIKTOK_CHAT, True)
)
check(
    'switching the A.I. on for a Pancake TikTok chat holds',
    store.chat_allowed(store.get_bot(pancake_bot), 'private', TIKTOK_CHAT),
)
exceptions, problem = store.parse_ngoai_le(
    [{'chat_id': TIKTOK_CHAT, 'account_id': 'acc-pancake-1', 'muc_quyen': 'suggest'}]
)
check(
    'a per-chat exception takes a Pancake TikTok chat id',
    bool(exceptions) and exceptions[0]['chat_id'] == TIKTOK_CHAT and not problem,
)

# ---- The bot's name when its partner changes ------------------------------------------------------------
# The form gives a bot its partner's name. Zalo group tags and the reply judge's name calls match the name, so moving a
# bot to another partner keeps the old name as a call name, read from the stored record (the form never sends
# reply_policy: it would overwrite call names set elsewhere since it opened).
nb, _ = chatbot_store.create_bot({"name": "Shop An", "agent_slug": "lan", "brain": "brain", "muc_quyen": "suggest",
                                  "reply_policy": {"aliases": ["An ơi"], "trainer_ids": ["u1"]}})
chatbot_store.update_bot(nb, {"name": "Shop An", "agent_slug": "lan"})
rp = chatbot_store.get_bot(nb).get("reply_policy") or {}
check("an edit with the same name changes no call name", rp.get("aliases") == ["An ơi"])
chatbot_store.update_bot(nb, {"name": "Minh", "agent_slug": "minh"})
rp = chatbot_store.get_bot(nb).get("reply_policy") or {}
check("a rename without the form's flag adds no call name", chatbot_store.get_bot(nb)["name"] == "Minh"
      and rp.get("aliases") == ["An ơi"])
chatbot_store.update_bot(nb, {"name": "Shop An", "agent_slug": "lan"})
chatbot_store.update_bot(nb, {"name": "Minh", "agent_slug": "minh", "old_name_as_alias": "1"})
b2 = chatbot_store.get_bot(nb)
rp = b2.get("reply_policy") or {}
check("a new partner: the bot takes its name and keeps the old one as a call name, the rest untouched",
      b2["name"] == "Minh" and rp.get("aliases") == ["An ơi", "Shop An"] and rp.get("trainer_ids") == ["u1"])
chatbot_store.update_bot(nb, {"name": "Shop An", "agent_slug": "lan", "old_name_as_alias": "1"})
chatbot_store.update_bot(nb, {"name": "Minh", "agent_slug": "minh", "old_name_as_alias": "1"})
rp = chatbot_store.get_bot(nb).get("reply_policy") or {}
check("...and a call name already there is not added twice",
      [a.casefold() for a in rp.get("aliases") or []].count("shop an") == 1)

# ---- Pancake chat ids ------------------------------------------------------------------------------------------
# A Pancake chat id is "<page id>_<customer id>". The chosen-people list dropped them (TikTok carries base64 with
# "+ / =", Facebook joins two numbers), so "A.I. here" never held for a Pancake chat and the bot never answered.
TT_CHAT = "ttm_7301234567890123456_MS4wLjABAAAAx+Yq/9kTz3hQ0w1pVbN8rL2eF4gH6jK0aB1cD2eF3g="
FB_CHAT = "112233445566778_24987361234567890"
check("a Pancake TikTok chat id is kept on the people list", chatbot_store._clean_groups([TT_CHAT]) == [TT_CHAT])
check("a Pancake Facebook chat id is kept on the people list", chatbot_store._clean_groups(FB_CHAT) == [FB_CHAT])
check("CANARY a pasted name still is not a chat id",
      chatbot_store._clean_groups(["shop_ha_noi_xinh", "Shop Hà Nội", "ttm_x", "ttm_page_a b c d"]) == [])
check("a Pancake-shaped id with \"..\" is dropped (it could climb out of a folder)",
      chatbot_store._clean_groups(["ttm_a_../../etc/passwd", "ttm_.._abcdef/x", "web_shop..com_abcdef"]) == [])
pb, _ = chatbot_store.create_bot({"name": "Shop TikTok", "agent_slug": "lan", "brain": "brain", "audience": "chon"})
chatbot_store.update_bot(pb, chatbot_store.allow_patch(chatbot_store.get_bot(pb), "private", TT_CHAT, True))
check("switching the A.I. on for a Pancake TikTok chat holds",
      chatbot_store.chat_allowed(chatbot_store.get_bot(pb), "private", TT_CHAT))
lst, loi = chatbot_store.parse_ngoai_le([{"chat_id": TT_CHAT, "account_id": "acc-pancake-1", "muc_quyen": "suggest"}])
check("a per-chat exception takes a Pancake TikTok chat id", bool(lst) and lst[0]["chat_id"] == TT_CHAT and not loi)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
