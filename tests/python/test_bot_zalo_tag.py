"""A bot in a personal Zalo group TAGS the person it is replying to.

    python tests/run.py bot_zalo_tag      (offline, no real npx: both the MCP and the CLI are fakes)

The request: when a customer asks something in a group, the bot's reply starts with "@Minh Anh ...".
The MCP send tool only takes plain text, so tagging goes through `zalo-agent-cli` itself
(`msg send --mention`), see `server/zalo_cli.py`. These messages land in a real group under THE
OWNER'S NAME, so every way this can go wrong is watched closely:

  1. DOUBLE MESSAGES. A timeout has an UNKNOWN outcome (the CLI may have sent before it was
     killed). Resending through the MCP would show the group two lines under the owner's name, so
     only a CLEAR CLI failure falls back to a normal send.
  2. THE BOT SILENCING ITSELF. The echo of a tagged message includes "@Name", so it does not match
     the line the bot remembered; the poller then thinks the owner typed and mutes the bot for ten
     minutes. The tagged version has to be remembered too.
  3. TEXT POSITIONS. Zalo counts in UTF-16 (an emoji is 2), and "@Lan" must not bite into "@Lanh".
  4. A TAG THAT KEEPS FAILING. Every reply would pay a few extra seconds for something broken, so
     repeated failures pause tagging while messages keep flowing.
  5. WRONG TAGS. The uid becomes a command argument, so it must be numeric; with no known name for
     the asker there is nothing to tag and the message goes out normally.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zptag-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

fails = []


def check(label, passed, detail=''):
    note = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        fails.append(label)


ACCOUNT_ID = 'zalo-1'
GROUP = '5550001'
SESSION_ENV = {'HOME': '/state/zalo-1'}
ACCOUNT = {'id': ACCOUNT_ID, 'label': 'Naota An', 'connector_id': 'zalo', 'env': dict(SESSION_ENV)}
CLI_OK = (True, {'message': {'msgId': '1'}}, '')
CLI_OK_BARE = (True, {'message': {}}, '')
CLI_ODD_ERROR = (False, None, 'lỗi lạ')
mcp_sends = []  # each zalo_send_message call
cli_runs = []  # each CLI run: {"conn", "command", "pos", "opts", "timeout"}
cli_outcome = {'result': CLI_OK}


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        mcp_sends.append(dict(args))
        return {'success': True}
    return {}


async def fake_cli(conn, command, positionals=None, options=None, timeout=120):
    cli_runs.append(
        {
            'conn': dict(conn),
            'command': list(command),
            'pos': list(positionals or []),
            'opts': list(options or []),
            'timeout': timeout,
        }
    )
    return cli_outcome['result']


zc.ket_noi_theo_id = lambda cid: dict(ACCOUNT) if cid == ACCOUNT_ID else None
zc._goi = fake_mcp
zalo_cli.run_cli = fake_cli


def fresh(outcome=CLI_OK):
    """Forget every send, tag failure and remembered echo, and set the next CLI outcome."""
    mcp_sends.clear()
    cli_runs.clear()
    cli_outcome['result'] = outcome
    zp._TAG_STATE.clear()
    zc._DA_GUI.clear()


def send(text, chat_type='group', mention=None, chat=GROUP):
    return asyncio.run(zp.gui({'id': ACCOUNT_ID}, chat, text, chat_type, mention))


def tag_specs(run):
    """The pos:uid:len entries of one CLI run."""
    return [opt for opt in run.get('opts', []) if opt.count(':') == 2]


def first_run_specs():
    return tag_specs(cli_runs[0]) if cli_runs else []


def went_plain(count=1):
    """The message went out through the MCP and the CLI never ran."""
    return cli_runs == [] and len(mcp_sends) == count


MINH_ANH = {'uid': '7770001', 'name': 'Minh Anh'}

# 1. Building the tagged text.
text, start, length = zp.tagged_text('Dạ để em hướng dẫn nhé', 'Minh Anh')
check(
    "no @Name yet, so '@Name ' goes at the START of the message",
    text == '@Minh Anh Dạ để em hướng dẫn nhé' and start == 0 and length == 9,
    (text, start, length),
)
text, start, length = zp.tagged_text('Dạ anh @minh anh xem giúp nhé', 'Minh Anh')
check(
    'the model already wrote @Name (any case): tag it in place, never twice',
    text == 'Dạ anh @minh anh xem giúp nhé' and start == 7 and length == 9,
    (text, start, length),
)
text, start, length = zp.tagged_text('Chào @Lanh nhé', 'Lan')
check(
    "CANARY: '@Lan' does not bite into the start of '@Lanh' (someone else's longer name)",
    text == '@Lan Chào @Lanh nhé' and start == 0 and length == 4,
    (text, start, length),
)
EMOJI_PREFIX = '🎉 chúc mừng '
text, start, length = zp.tagged_text(EMOJI_PREFIX + '@Minh Anh nhé', 'Minh Anh')
check(
    'CANARY: with an emoji in front the offset counts UTF-16 units (emoji = 2), not Python chars',
    start == len(EMOJI_PREFIX) + 1 and text[len(EMOJI_PREFIX) :].startswith('@Minh Anh'),
    (text, start, length),
)

clean = zp._clean_mention
NOTHING = ('', '')
check(
    'the uid must be numeric and the name present',
    clean({'uid': '7770001', 'name': 'Lan'}) == ('7770001', 'Lan')
    and clean({'uid': '12; rm -rf', 'name': 'Lan'}) == NOTHING
    and clean({'uid': '-1', 'name': 'Lan'}) == NOTHING
    and clean({'uid': '7770001', 'name': '   '}) == NOTHING
    and clean({'uid': '', 'name': 'Lan'}) == NOTHING
    and clean(None) == NOTHING
    and clean('7770001') == NOTHING,
)
check(
    'extra spaces or a line break in the name collapse to one line',
    clean({'uid': '7770001', 'name': 'Minh   Anh\n'}) == ('7770001', 'Minh Anh'),
)

# 2. Tagged sends go through the CLI.
fresh()
sent_ok, send_error = send('Dạ để em hướng dẫn nhé', mention=MINH_ANH)
check(
    'group with a known asker: sent with the CLI, NOT the MCP',
    sent_ok and not send_error and len(cli_runs) == 1 and mcp_sends == [],
    (sent_ok, send_error, cli_runs, mcp_sends),
)
run = cli_runs[0]
check(
    'the command is: msg send <group> <tagged text> -t 1 --mention pos:uid:len',
    run['command'] == ['msg', 'send']
    and run['pos'] == [GROUP, '@Minh Anh Dạ để em hướng dẫn nhé']
    and run['opts'] == ['-t', '1', '--mention', '0:7770001:9'],
    run,
)
check(
    'it runs in the session folder of the RIGHT Zalo account',
    run['conn'] == {'home': '/state/zalo-1'},
    run['conn'],
)
check(
    'it has its own time limit for one line of text (not the 120 s default)',
    run['timeout'] == zp.TAG_TIMEOUT and zp.TAG_TIMEOUT <= 60,
)
check(
    'CANARY: the echo of the TAGGED message is remembered (or the poller mutes the bot 10 minutes)',
    zc._la_tieng_vong(ACCOUNT_ID, GROUP, '@Minh Anh Dạ để em hướng dẫn nhé'),
)

fresh()
sent_ok, _ = send('Dạ anh @Minh Anh xem giúp em', mention=MINH_ANH)
check(
    'when the model wrote @Name the text is kept and the tag sits at that spot',
    sent_ok
    and cli_runs[0]['pos'][1] == 'Dạ anh @Minh Anh xem giúp em'
    and cli_runs[0]['opts'][-1] == '7:7770001:9',
    cli_runs,
)

fresh()
sent_ok, _ = send('- Bước 1: mở trang Models', mention=MINH_ANH)
# A Markdown bullet "- " is turned into "• " (zalo_markup.to_zalo); a "-" attached to a word stays.
check(
    "a message starting with '-' is fine: '@Name ' comes first so it is never read as a flag",
    sent_ok and cli_runs[0]['pos'][1].startswith('@Minh Anh • Bước 1'),
    cli_runs,
)
fresh()
sent_ok, _ = send('-5% cho đơn hôm nay', mention=MINH_ANH)
check(
    "a '-' glued to the first word stays, and '@Name ' in front keeps it from being a flag",
    sent_ok and cli_runs[0]['pos'][1] == '@Minh Anh -5% cho đơn hôm nay',
    cli_runs,
)

# 3. When NOT to tag.
fresh()
sent_ok, _ = send('Dạ em chào anh', chat_type='private', mention=MINH_ANH)
check(
    'private chat: no tag, a normal MCP send',
    sent_ok and went_plain() and mcp_sends[0]['threadType'] == 0,
    (cli_runs, mcp_sends),
)

fresh()
sent_ok, _ = send('Dạ em chào', mention=None)
check(
    'asker unknown: a normal MCP send (as a group)',
    sent_ok and went_plain() and mcp_sends[0]['threadType'] == 1,
    (cli_runs, mcp_sends),
)
UNUSABLE_MENTIONS = (
    {'uid': '7770001', 'name': ''},
    {'uid': 'abc', 'name': 'Lan'},
    {'uid': '', 'name': 'Lan'},
)
for bad_mention in UNUSABLE_MENTIONS:
    fresh()
    sent_ok, _ = send('Dạ em chào', mention=bad_mention)
    check(
        f'asker without a name or with an odd uid {bad_mention}: normal send, no CLI run',
        sent_ok and went_plain(),
        (cli_runs, mcp_sends),
    )

fresh()
ACCOUNT['env'] = {}
sent_ok, _ = send('Dạ em chào', mention=MINH_ANH)
ACCOUNT['env'] = dict(SESSION_ENV)
check(
    'a connection without a session folder: normal MCP send',
    sent_ok and went_plain(),
    (cli_runs, mcp_sends),
)

# 4. The CLI fails.
fresh((False, None, 'Send failed: bạn không còn trong nhóm'))
sent_ok, send_error = send('Dạ để em hướng dẫn nhé', mention=MINH_ANH)
check(
    'a CLEAR CLI failure falls back to the MCP with the ORIGINAL text (no tag), so the user still gets the answer',
    sent_ok
    and len(cli_runs) == 1
    and len(mcp_sends) == 1
    and mcp_sends[0]['text'] == 'Dạ để em hướng dẫn nhé'
    and mcp_sends[0]['threadType'] == 1,
    (cli_runs, mcp_sends),
)

fresh((False, None, 'máy chưa có Node.js 20+ (lệnh npx)'))
sent_ok, _ = send('Dạ em chào', mention=MINH_ANH)
check('no Node on the machine: the MCP still sends it', sent_ok and len(mcp_sends) == 1)

fresh((False, None, 'Zalo quá 40 ' + zalo_cli.TIMEOUT_MARK))
sent_ok, send_error = send('Dạ để em hướng dẫn nhé', mention=MINH_ANH)
check(
    'CANARY: a timeout has an UNKNOWN outcome, so NO MCP resend (no two lines under the owner name)',
    sent_ok is False and mcp_sends == [] and 'không rõ' in send_error,
    (sent_ok, send_error, mcp_sends),
)

# 5. Repeated failures pause tagging.
fresh(CLI_ODD_ERROR)
for _ in range(zp.TAG_FAIL_LIMIT):
    send('Dạ em chào', mention=MINH_ANH)
runs_so_far = len(cli_runs)
check(
    f'{zp.TAG_FAIL_LIMIT} failures in a row start a tagging pause',
    runs_so_far == zp.TAG_FAIL_LIMIT and zp._tag_paused(ACCOUNT_ID),
    (runs_so_far, zp._TAG_STATE),
)
mcp_sends.clear()
sent_ok, _ = send('Dạ em chào', mention=MINH_ANH)
check(
    'while paused the CLI is NOT run (no extra seconds per reply), messages still go via MCP',
    sent_ok and len(cli_runs) == runs_so_far and len(mcp_sends) == 1,
)
zp._TAG_STATE[ACCOUNT_ID]['until'] = time.time() - 1
cli_outcome['result'] = CLI_OK_BARE
sent_ok, _ = send('Dạ em chào', mention=MINH_ANH)
check(
    'after the pause it tries again, and a success clears the failure count',
    sent_ok
    and len(cli_runs) == runs_so_far + 1
    and not zp._tag_paused(ACCOUNT_ID)
    and zp._TAG_STATE[ACCOUNT_ID]['fails'] == 0,
    zp._TAG_STATE,
)

fresh(CLI_ODD_ERROR)
for text_sent, outcome_after in (
    ('a', None),
    ('b', CLI_OK_BARE),
    ('c', CLI_ODD_ERROR),
    ('d', None),
    ('e', None),
):
    send(text_sent, mention=MINH_ANH)
    if outcome_after is not None:
        cli_outcome['result'] = outcome_after
check(
    'only CONSECUTIVE failures count: one success in between restarts the count',
    not zp._tag_paused(ACCOUNT_ID),
    zp._TAG_STATE,
)

# 6. Wiring into the Transport and channels.gui.
lower_sends = []


async def capture_gui(account, chat_id, text, chat_type='private', mention=None):
    lower_sends.append(
        {'tk': dict(account), 'chat': chat_id, 'text': text, 'type': chat_type, 'mention': mention}
    )
    return True, ''


original_gui = zp.gui
zp.gui = capture_gui
try:
    fresh()
    transport = zp.Transport(ACCOUNT_ID, None, answer_fn=None)
    asker_meta = {'user_id': '7770001', 'user_name': 'Minh Anh', 'chat_id': GROUP}
    asyncio.run(transport._gui(GROUP, 'Dạ em chào', 'group', asker_meta))
    check(
        'a Transport reply in a group passes the asker (uid + name) down to the sender',
        lower_sends[-1]['mention'] == {'uid': '7770001', 'name': 'Minh Anh'}
        and lower_sends[-1]['type'] == 'group',
        lower_sends,
    )
    check(
        'and still remembers the echo of the original line BEFORE sending',
        zc._la_tieng_vong(ACCOUNT_ID, GROUP, 'Dạ em chào'),
    )
    asyncio.run(transport._gui('5550002', 'Dạ em chào', 'private', asker_meta))
    check(
        'a Transport reply in a private chat tags nobody',
        lower_sends[-1]['mention'] is None,
        lower_sends[-1],
    )
    asyncio.run(transport._gui(GROUP, 'Dạ em chào', 'group'))
    check(
        'no meta: nobody to tag, and no error',
        clean(lower_sends[-1]['mention']) == NOTHING,
        lower_sends[-1],
    )
finally:
    zp.gui = original_gui

forwarded_extras = []


async def spy_module_gui(account, chat_id, text, chat_type='private', **extra):
    forwarded_extras.append(dict(extra))
    return True, ''


personal_module = channels.module('zalo_personal')
original_module_gui = personal_module.gui
personal_module.gui = spy_module_gui
try:
    asyncio.run(
        channels.gui('zalo_personal', {'id': ACCOUNT_ID}, GROUP, 'x', 'group', mention=MINH_ANH)
    )
    asyncio.run(channels.gui('zalo_personal', {'id': ACCOUNT_ID}, GROUP, 'x', 'group'))
finally:
    personal_module.gui = original_module_gui
check(
    'channels.gui forwards `mention` to the channel and adds nothing when the caller passes none',
    forwarded_extras == [{'mention': MINH_ANH}, {}],
    forwarded_extras,
)

# 7. Tag EVERYONE named as "@Name" in the reply.
# Reported: the bot was asked to tag "@Minh Anh" and "@Trần Hải" and wrote both names, but only the
# person being answered got a real tag; the other name was plain text, so Zalo notified nobody.
GROUP_CONTACTS = [
    {'uid': '7770001', 'name': 'Minh Anh'},
    {'uid': '7770002', 'name': 'Trần Hải'},
    {'uid': '7770003', 'name': 'Minh Anh Trần'},
    {'uid': '7770009', 'name': 'Naota An'},
]
zp._danh_ba_nhom = lambda cid, chat: list(GROUP_CONTACTS)
zc._ID_MINH[ACCOUNT_ID] = {'uid': '7770009', 'ten': 'Naota An'}
LAN = {'uid': '7770005', 'name': 'Lan'}

fresh()
sent_ok, _ = send('Dạ em đã báo @Minh Anh và @Trần Hải xem giúp chị ạ', mention=LAN)
run = cli_runs[0] if cli_runs else {}
expected_text = '@Lan Dạ em đã báo @Minh Anh và @Trần Hải xem giúp chị ạ'
check(
    'CANARY: the person answered AND both people named get real tags, in one send',
    run.get('pos') == [GROUP, expected_text]
    and tag_specs(run)
    == [
        '0:7770005:4',
        f"{expected_text.index('@Minh Anh')}:7770001:9",
        f"{expected_text.index('@Trần Hải')}:7770002:9",
    ],
    run,
)
check(
    'all tags follow ONE --mention flag (the CLI takes a list)',
    run.get('opts', [])[:3] == ['-t', '1', '--mention'],
    run,
)

fresh()
sent_ok, _ = send('Anh @minh anh ơi, chị Lan hỏi giá', mention=None)
check(
    'no one being answered (owner typing in the inbox) but an @Name in the text: still tagged, case and accents ignored',
    sent_ok and len(cli_runs) == 1 and mcp_sends == [] and first_run_specs() == ['4:7770001:9'],
    (cli_runs, mcp_sends),
)

fresh()
send('Nhờ @Minh Anh Trần kiểm tra', mention=None)
check(
    "the longer name wins over a shorter one with the same start ('@Minh Anh Trần' is not '@Minh Anh')",
    cli_runs and first_run_specs() == ['4:7770003:14'],
    cli_runs,
)

fresh()
send('Chào @Minh Anhnh và @Naota An', mention=None)
check(
    "no biting into a longer word ('@Minh Anhnh') and never tagging our own account: normal send",
    went_plain(),
    (cli_runs, mcp_sends),
)

fresh()
send('Gửi @Ai Đó lạ nhé', mention=None)
check(
    '@Name not in the group contacts: normal MCP send, no CLI run',
    went_plain(),
    (cli_runs, mcp_sends),
)

fresh()
send('Dạ @Lan ơi, @Lan nhé', mention=LAN)
check(
    'the person answered is named twice: still one tag',
    cli_runs and len(first_run_specs()) == 1,
    cli_runs,
)

# Zalo's own mention markup.
# Seen in a group: `<a_mention href="zm://Profile/..._mention">@Minh</a_mention> Anh Dạ anh` showed
# up as raw code. The markup is removed and the person still gets a proper tag.
RAW_MARKUP = '<a_mention href="zm://Profile/7770001_mention">@Minh</a_mention> Anh Dạ anh 😊'
CLEANED = '@Minh Anh Dạ anh 😊'
strip = zc.strip_mention_markup
check(
    'markup stripped, the @Name between the tags stays',
    strip(RAW_MARKUP) == CLEANED
    and strip('<A_MENTION href="x">@Lan</A_MENTION>') == '@Lan'
    and strip('Dạ anh <3 nhé') == 'Dạ anh <3 nhé'
    and strip(None) == '',
)

fresh()
sent_ok, _ = send(RAW_MARKUP, mention=MINH_ANH)
check(
    'CANARY: group reply carrying the markup goes out clean, tagged at the right spot',
    sent_ok
    and cli_runs
    and cli_runs[0]['pos'][1] == CLEANED
    and cli_runs[0]['opts'][-1] == '0:7770001:9',
    cli_runs,
)

fresh()
sent_ok, _ = send(RAW_MARKUP, chat_type='private')
check(
    'private chat: markup stripped too, and the cleaned text is remembered as our echo',
    sent_ok
    and mcp_sends
    and mcp_sends[0]['text'] == CLEANED
    and zc._la_tieng_vong(ACCOUNT_ID, GROUP, CLEANED),
    mcp_sends,
)

incoming_event = zc.chuan_hoa_tin(
    ACCOUNT,
    {
        'threadId': GROUP,
        'type': 1,
        'senderId': '7770002',
        'senderName': 'Lan',
        'text': '<a_mention href="zm://Profile/7770001_mention">@Minh Anh</a_mention> xem giúp em',
    },
    {},
)
check(
    'incoming message: the bot reads @Name, never the markup (so it does not copy it)',
    incoming_event and incoming_event['text'] == '@Minh Anh xem giúp em',
    incoming_event,
)

# From Zalo on a phone: a BROKEN tag came through, `@Hotline Shopmauhref="zm://Profile/
# 100000001_mention">@Thanh Tran</a_mention>`, and two complete tags in a row glued the names ("@A@B").
import zalo_markup  # noqa: E402

check(
    'broken tag: the leftover href fragment goes, the names stay apart',
    strip('@Hotline Shopmauhref="zm://Profile/100000001_mention">@Thanh Tran</a_mention> Dạ em')
    == '@Hotline Shopmau @Thanh Tran Dạ em',
)
check(
    'two tags back to back keep a space between the names',
    strip(
        '<a_mention href="zm://Profile/1_mention">@An</a_mention><a_mention href="zm://Profile/2_mention">'
        '@Binh</a_mention> chào'
    )
    == '@An @Binh chào',
)
check(
    "a tag cut off before its '>' leaves only the name",
    strip('Chào <a_mention href="zm://Profile/5_mention"@An nhé') == 'Chào @An nhé',
)
check(
    'ordinary text with @ or links is untouched',
    strip('mail a@b.com, xem https://zm.vn/x') == 'mail a@b.com, xem https://zm.vn/x',
)
clean_args = zalo_markup.clean_send_args
check(
    'a Zalo send tool called directly (owner chat, reminder) is cleaned too, other tools are not',
    clean_args('zalo_send_message', {'threadId': '1', 'text': RAW_MARKUP})['text'] == CLEANED
    and clean_args('zalo_send_mention', {'message': RAW_MARKUP})['message'] == CLEANED
    and clean_args('zalo_get_messages', {'text': RAW_MARKUP})['text'] == RAW_MARKUP,
)
pool_code = (SERVER / 'mcp_client.py').read_text(encoding='utf-8')
check(
    'the MCP pool cleans every zalo_send* call, the one path all tool calls share',
    "startswith('zalo_send')" in pool_code
    and 'zalo_markup.clean_send_args(tool, args)' in pool_code,
)

check(
    'no em dash in this file or the new code',
    chr(0x2014) not in open(__file__, encoding='utf-8').read()
    and chr(0x2014) not in (SERVER / 'channels' / 'zalo_personal.py').read_text(encoding='utf-8'),
)

# Two tags overlapping.
# Seen on Zalo for phones in a group: the bot answered Tuan Nguyen and the phone displayed
# `@Tuannntion href="zm://Profile/100000002_mention">@Tuan Nguyen</a_mention> Dạ bác`, while Zalo on
# a computer looked right. The reply tag covered "@Tuan Nguyen" (0..12) and the name finder ALSO
# tagged "@Tuan" (0..5) for a different member named Tuan. The phone draws the second tag on top of
# the first one's markup, which then shows as text. The earlier report
# (`@Hotline Shopmauhref="zm://...">@Thanh Tran</a_mention>`) has the same shape.
GROUP_CONTACTS.append({'uid': '8880001', 'name': 'Tuan'})
TUAN_NGUYEN = {'uid': '100000002', 'name': 'Tuan Nguyen'}
fresh()
sent_ok, _ = send('@Tuan Nguyen Dạ bác, cách nông dân của bác là cách chuẩn ạ', mention=TUAN_NGUYEN)
check(
    "CANARY: one stretch of text carries one tag (no '@Tuan' inside '@Tuan Nguyen')",
    sent_ok and first_run_specs() == ['0:100000002:12'],
    cli_runs,
)
fresh()
sent_ok, _ = send('Dạ @Tuan Nguyen và @Tuan ơi', mention=TUAN_NGUYEN)
both_specs = first_run_specs()
check(
    'the other Tuan, written separately, is still tagged',
    sent_ok and both_specs == ['3:100000002:12', '19:8880001:5'],
    both_specs,
)
check(
    'overlap filter keeps the first claim and sorts by position',
    zp._khong_chong([(0, '1', 12), (0, '2', 5), (14, '3', 4), (10, '4', 6)])
    == [(0, '1', 12), (14, '3', 4)],
)
GROUP_CONTACTS.pop()

if fails:
    print('\nFAIL - test_bot_zalo_tag: ' + str(len(fails)) + ' lỗi: ' + ', '.join(fails))
    sys.exit(1)
print('\nOK - test_bot_zalo_tag: tất cả pass')
