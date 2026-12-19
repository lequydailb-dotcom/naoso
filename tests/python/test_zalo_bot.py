"""The official Zalo Bot channel (bot.zaloplatforms.com). Run by hand or in CI:

    python tests/python/test_zalo_bot.py

No pytest, no network (the HTTP client is a recording stand-in) and no database.

Zalo differs from Telegram in four places, and each one changes BEHAVIOUR, not just a method
name. A transport copied over from Telegram goes wrong exactly there, so this file pins them:

  1. A sent message can be neither edited nor deleted, so there is no status message at all.
     The tool trail travels INSIDE the answer: one message for the whole turn.
  2. The length cap is 2000 characters, not 4096.
  3. `getUpdates` has neither an offset nor an update_id, so duplicates are filtered here,
     by message_id.
  4. The `getUpdates` response shape is not settled in the docs, so several shapes are read,
     and an unknown one is reported instead of silently dropping every message (a bot that
     stays green while answering nobody).

See zalo-bot-spec.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import sys
import tempfile
from pathlib import Path

import chatbot_store
import zalo_bot
from zalo_bot import MAX_TIN, ZaloBot
import bot_gateway  # noqa: E402
import channels  # noqa: E402

# The tool trail and the status message only show while the owner's switch is on
# (settings.chat.tool_trace, off by default), and several checks below look at them.
bot_gateway.set_trace_source(lambda: True)

failed = []


def check(label, passed, detail=''):
    note = '  [' + repr(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed.append(label)


def make_bot(token='123:abc', chat_id='', answer_fn=None, **options):
    return ZaloBot(token, chat_id, answer_fn, **options)


def source_of(*parts):
    return Path(SERVER).joinpath(*parts).read_text(encoding='utf-8')


# ---- 1. One spelling: Zalo shouts the chat type, the rest of Naota uses lower case ----


def chat_type_checks():
    for raw, expected, label in (
        ('PRIVATE', 'private', 'PRIVATE -> private'),
        ('GROUP', 'group', 'GROUP -> group'),
        (None, 'private', 'a missing chat_type counts as a private chat'),
        (
            'linh tinh',
            'private',
            'an unknown value also lands on private (fail-safe: stay quiet in a group)',
        ),
    ):
        check(label, zalo_bot._chat_type(raw) == expected)


# ---- 2. Duplicates: with no update_id the transport keeps its own memory ----


def dedupe_checks():
    seen = make_bot()
    check('a first sighting of an id passes', seen._da_thay('m1') is False)
    check('the second sighting is stopped', seen._da_thay('m1') is True)
    check('another id still passes', seen._da_thay('m2') is False)
    check(
        'a message WITHOUT an id is never stopped (answer twice rather than swallow a question)',
        seen._da_thay('') is False and seen._da_thay(None) is False,
    )

    flooded = make_bot()
    for number in range(zalo_bot.MAX_DEDUPE + 50):
        flooded._da_thay('x%d' % number)
    check(
        'the dedupe memory has a CEILING and does not grow forever',
        len(flooded._da_xu_ly) <= zalo_bot.MAX_DEDUPE,
        len(flooded._da_xu_ly),
    )


# ---- 3. Unwrapping events: the getUpdates shape is not settled, so several are read ----

TEXT_EVENT = 'message.text.received'
SAMPLE_MESSAGE = {
    'message_id': 'a1',
    'text': 'chào',
    'chat': {'id': 'c1', 'chat_type': 'PRIVATE'},
    'from': {'id': 'c1', 'display_name': 'Ted', 'is_bot': False},
}


def as_event(message):
    return {'event_name': TEXT_EVENT, 'message': message}


def unwrap_checks():
    reader = make_bot()

    def unwrap(result):
        return reader._boc_su_kien({'ok': True, 'result': result})

    check(
        'webhook shape: result is ONE event',
        unwrap(as_event(SAMPLE_MESSAGE)) == [(TEXT_EVENT, SAMPLE_MESSAGE)],
    )
    pair = [as_event(SAMPLE_MESSAGE), as_event(dict(SAMPLE_MESSAGE, message_id='a2'))]
    check('list shape: result is a list of events', len(unwrap(pair)) == 2)
    check(
        'wrapped shape: result.updates is the list',
        len(unwrap({'updates': [as_event(SAMPLE_MESSAGE)]})) == 1,
    )
    check(
        'flat shape: the item itself is the message',
        unwrap([SAMPLE_MESSAGE]) == [(TEXT_EVENT, SAMPLE_MESSAGE)],
    )
    check('an empty result gives an empty list without raising', unwrap([]) == [])

    puzzled = make_bot()
    puzzled._boc_su_kien({'ok': True, 'result': [{'khong_biet': 1}]})
    check(
        'an unknown shape RAISES the reported flag (once) instead of eating messages quietly',
        puzzled._da_bao_khuon_la,
    )


# ---- 4. Being called in a group: Zalo sends no entities, so only text matching is left ----


def mention_checks():
    def mentioned(bot, text):
        return bot._co_nhac_ten({'text': text})

    spaced = make_bot()
    spaced.bot_username = 'Bot Shop'
    check('the exact name is a call', mentioned(spaced, 'Bot Shop ơi còn hàng không'))
    glued = make_bot()
    glued.bot_username = 'BotShop'
    check(
        'a name glued to more letters is NOT claimed (BotShopVN does not call BotShop)',
        not mentioned(glued, 'BotShopVN cho hỏi giá'),
    )
    check('a bot that does not know its name claims nothing', not mentioned(make_bot(), 'Bot Shop'))
    # A KNOWN limit, pinned so the next editor sees a choice and not an oversight: Zalo display
    # names contain spaces, so "Bot Shop VN" still triggers "Bot Shop". Matching a little wide is
    # the cheaper mistake: a false call costs one extra sentence, a missed call leaves the bot
    # SILENT when addressed by its real name, and nobody ever tracks that silence down.
    check(
        'matching slightly wide is ON PURPOSE (a name followed by a space still counts)',
        mentioned(spaced, 'Bot Shop VN cho hỏi giá'),
    )

    # getMe returns only the handle, while a group tag carries the display name, so the tag is
    # compared with the names the bot has inside Naota.
    profile = {'name': 'Lila ABC Piano', 'reply_policy': {'aliases': ['cô Lila']}}
    named = make_bot(cfg_fn=lambda: profile)
    named.bot_username = 'bot.aBcDeFgH'
    check(
        "a tag by display name (Zalo's 'Bot ' prefix + Naota name) is a call",
        mentioned(named, '@Bot Lila ABC Piano cho hỏi lịch học'),
    )
    check('double spaces inside the tag still match', mentioned(named, '@Bot  Lila   ABC Piano ơi'))
    check(
        'a tag by the exact Naota name or an owner alias is a call',
        mentioned(named, '@Lila ABC Piano') and mentioned(named, 'hỏi @cô Lila nhé'),
    )
    check(
        "the Naota name without '@' is not a tag (a person may share it)",
        not mentioned(named, 'Lila ABC Piano học hôm nay vui lắm'),
    )
    check('a longer name glued on is not this bot', not mentioned(named, '@Bot Lila ABC PianoX'))
    check('the handle still works', mentioned(named, 'bot.aBcDeFgH ơi'))
    profile['name'] = 'Bot Mai'
    check(
        "a rename on the Chatbot page applies at once, no double 'Bot'",
        mentioned(named, '@Bot Mai ơi') and not mentioned(named, '@Bot Lila ABC Piano'),
    )
    check(
        'a broken config read keeps the handle path',
        mentioned(make_bot(cfg_fn=lambda: 1 / 0), 'x') is False,
    )


# ---- 5. A whole turn against the recording HTTP client ----


class CannedResponse:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class RecordingClient:
    """Keeps every API call. `reject_markdown` plays a Zalo that refuses parse_mode markdown."""

    def __init__(self, reject_markdown=False):
        self.calls = []
        self.reject_markdown = reject_markdown

    async def post(self, url, json=None, data=None, files=None):
        method = url.rsplit('/', 1)[-1]
        payload = json or data or {}
        self.calls.append((method, payload))
        if method == 'sendMessage' and self.reject_markdown and payload.get('parse_mode'):
            return CannedResponse({'ok': False, 'description': 'parse error', 'error_code': 400})
        return CannedResponse({'ok': True, 'result': {'message_id': 'x', 'date': 1}})

    def sent(self, method):
        return [payload for name, payload in self.calls if name == method]

    def texts(self):
        return [payload.get('text') or '' for payload in self.sent('sendMessage')]


def run_turn(answer_fn, question='doanh thu tuần này?', reject_markdown=False, **options):
    client = RecordingClient(reject_markdown=reject_markdown)
    asyncio.run(make_bot(answer_fn=answer_fn, **options)._handle_turn(client, 'c1', question))
    return client


async def answer_with_tools(text, meta, progress):
    await progress('⚙ Đang gọi: pos_statistics')
    await progress('⚙ Đang gọi: Read')
    return {'text': 'Doanh thu 12,4 triệu.'}


async def answer_very_long(text, meta, progress):
    return {'text': 'x' * 4200}


def turn_checks():
    owner_turn = run_turn(answer_with_tools)
    check(
        'NO edit or delete API is called (Zalo has no editMessageText)',
        not owner_turn.sent('editMessageText') and not owner_turn.sent('deleteMessage'),
        [name for name, _ in owner_turn.calls],
    )
    bubbles = owner_turn.texts()
    check('the whole turn is ONE message', len(bubbles) == 1, len(bubbles))
    answer = bubbles[0] if bubbles else ''
    check('that message holds the answer', '12,4 triệu' in answer, answer)
    check(
        'and it holds the tool trail too', 'pos_statistics' in answer and 'Read' in answer, answer
    )
    check(
        "the 'typing' dots are kept (the ONLY sign that work is going on)",
        len(owner_turn.sent('sendChatAction')) >= 1,
    )

    customer_answer = run_turn(answer_with_tools, giau_trang_thai=True).texts()[0]
    check(
        'a bot facing CUSTOMERS leaks no tool name',
        'pos_statistics' not in customer_answer and '⚙' not in customer_answer,
        customer_answer,
    )
    check('a bot facing CUSTOMERS still answers normally', '12,4 triệu' in customer_answer)


# ---- 6. The 2000 character cap, and the way back when markdown is refused ----


def length_and_markdown_checks():
    pieces = run_turn(answer_very_long).texts()
    check('a long answer is split up', len(pieces) >= 3, len(pieces))
    check(
        "no piece goes over Zalo's 2000 cap",
        all(len(piece) <= 2000 for piece in pieces),
        max(len(piece) for piece in pieces),
    )
    check('pieces are cut by the MAX_TIN constant', MAX_TIN <= 2000)

    retried = run_turn(answer_with_tools, question='hỏi', reject_markdown=True).sent('sendMessage')
    plain = [payload for payload in retried if not payload.get('parse_mode')]
    check(
        'refused markdown is sent again as PLAIN TEXT, the answer is not lost',
        any(not payload.get('parse_mode') for payload in retried)
        and any('12,4 triệu' in (payload.get('text') or '') for payload in plain),
        retried,
    )


# ---- 7. Sending a file: say what went wrong instead of swallowing it ----


def send_file_checks():
    with tempfile.TemporaryDirectory() as folder:
        document = Path(folder) / '_zalo_tam.pdf'
        document.write_bytes(b'%PDF-1.4 gia')
        ok, err = asyncio.run(make_bot(chat_id='c1').send_file(str(document)))
    check(
        'PDF: refused, and the reason is SPELLED OUT (Zalo has no document API yet)',
        not ok and 'gửi tài liệu' in err and 'sendPhoto' in err,
        err,
    )

    ok, err = asyncio.run(make_bot(chat_id='c1').send_file('khong-co-that.png'))
    check(
        'a missing file is reported with the right reason', not ok and 'không tồn tại' in err, err
    )


# ---- 8. The bot store: channel is a real field, but it CANNOT change after creation ----

# The channels a bot can attach to come from the registry (server/channels), in registry order.
# Personal Zalo takes a bot as well (without a token).
BOT_CHANNELS = (
    'telegram',
    'zalo',
    'zalo_personal',
    'zalo_oa',
    'messenger',
    'threads',
    'slack',
    'whatsapp',
    'wechat',
    'lark',
    'api',
)


def store_checks():
    clean_groups = chatbot_store._clean_groups
    check(
        'the store knows exactly the channels a bot can attach to',
        set(chatbot_store.KENH) == set(BOT_CHANNELS),
    )
    check(
        'an unknown channel falls back to Telegram instead of being stored as is',
        chatbot_store._clean_kenh('viber') == 'telegram',
    )
    check('the zalo channel is accepted', chatbot_store._clean_kenh('Zalo') == 'zalo')
    check('channel is NOT on the patchable whitelist', 'channel' not in chatbot_store._PATCHABLE)
    check(
        'each channel has its own hint on where to get the token',
        'Zalo Bot Manager' in chatbot_store.KENH_NGUON_TOKEN['zalo']
        and 'BotFather' in chatbot_store.KENH_NGUON_TOKEN['telegram'],
    )
    check(
        'a Zalo chat id (a hex string) is a valid group id',
        clean_groups('6ede9afa66b88fe6d6a9') == ['6ede9afa66b88fe6d6a9'],
    )
    check(
        'Zalo Bot group id with zgr- prefix is accepted',
        clean_groups('zgr-72749471121efb40a20f') == ['zgr-72749471121efb40a20f'],
    )
    check(
        'zgr- prefix alone or with non-hex is still rejected',
        clean_groups(['zgr-', 'zgr-nothex!!', 'zgr-12']) == [],
    )
    check(
        'a Telegram group id (negative number) is accepted as before',
        clean_groups('-1001234567890') == ['-1001234567890'],
    )
    check(
        'the group list is not cut at 50 (a spa has hundreds of customer groups)',
        len(clean_groups([str(1000 + number) for number in range(120)])) == 120,
    )


# ---- 9. The supervisor picks the transport class by channel ----


def supervisor_checks():
    runtime_source = source_of('chatbot_runtime.py')
    # The channel -> transport table lives in the channel registry; the supervisor only looks up.
    check(
        'the registry provides a transport class for each bot channel',
        channels.module('telegram').Transport is not None
        and channels.module('zalo').Transport is not None,
    )
    check(
        'starting a bot looks the class up instead of hard-wiring TelegramBot',
        'transport = _lop_kenh(channel)' in runtime_source
        and 'channels.module(kenh)' in runtime_source,
    )
    check(
        'a channel without a class is REFUSED with a reason',
        'chưa có lớp vận chuyển nào' in runtime_source,
    )

    main_source = source_of('main.py')
    channel_source = source_of('channels', 'zalo_bot.py')
    check(
        "the token check asks the RIGHT platform (the Zalo Bot module calls Zalo's own getMe)",
        'bot-api.zaloplatforms.com/bot{token}/{method}' in channel_source
        and 'async def verify_token' in channel_source,
    )
    check(
        'a duplicate token is looked for PER channel',
        'channel=session_channel' in main_source
        and "def token_owner(username: str, exclude_id: str = '', channel"
        in source_of('chatbot_store.py'),
    )

    check('no em dash in the source (CLAUDE.md rule)', chr(0x2014) not in source_of('zalo_bot.py'))


chat_type_checks()
dedupe_checks()
unwrap_checks()
mention_checks()
turn_checks()
length_and_markdown_checks()
send_file_checks()
store_checks()
supervisor_checks()

print()
if failed:
    print(f'{len(failed)} test ĐỎ: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả test xanh.')
