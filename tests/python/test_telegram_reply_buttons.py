"""Buttons the owner can tap on Telegram.

    python tests/run.py telegram_reply_buttons

A scheduled draft that lands on the owner's Telegram should be approvable with a single tap. Any
answer, reminder or background report ending in a NAOTA_ASK block or a NAOTA_CARD buttons block is
now sent with an inline keyboard instead of the numbered list. Tapping (`rp:<id>:<n>`) counts as
the owner typing that button's reply (for an ASK option, its question plus label, so a late tap
still makes sense on its own). The message is then edited to show the choice (and the reply it
sent, when that adds to the label), its keyboard goes away, and the same set cannot fire twice.
A tap from a chat that is not allow-listed does nothing. No network: the HTTP clients are fakes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-reply-buttons-')

import channel_context  # noqa: E402
import telegram_reply_buttons as trb  # noqa: E402

failed = []


def check(label, passed, info=''):
    tail = f'  [{str(info)[:300]}]' if info and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


ARROW = '\u2192'
POST_REPLY = 'Post draft winter-sale.md to the Fanpage'
CARD = (
    'Draft for the Fanpage:\n\n**Winter sale** starts Friday.\n\n<!-- NAOTA_CARD: '
    '{"type":"buttons","title":"Post it?","buttons":[{"label":"Post","reply":"Post draft '
    'winter-sale.md to the Fanpage"},{"label":"Edit","reply":"Edit draft winter-sale.md"},'
    '{"label":"Drop"}]} -->'
)
ASK = (
    'Revenue today 250k.\n\n<!-- NAOTA_ASK: {"question":"Which period?","options":'
    '[{"label":"This week"},{"label":"This month"}]} -->'
)
card_text = channel_context.strip_control_blocks(CARD)


def first_key(keyboard):
    return keyboard['inline_keyboard'][0][0]['callback_data']


# === 1. the block turns into buttons, and the numbered list they replace can be removed
buttons = channel_context.reply_buttons(CARD)
ask_buttons = channel_context.reply_buttons(ASK)
check(
    'card: three buttons, a missing reply falls back to the label',
    buttons
    == [
        {'label': 'Post', 'reply': POST_REPLY},
        {'label': 'Edit', 'reply': 'Edit draft winter-sale.md'},
        {'label': 'Drop', 'reply': 'Drop'},
    ],
    buttons,
)
check(
    'ask: each option sends question plus label, so a late tap still reads on its own',
    ask_buttons
    == [
        {'label': label, 'reply': f'Which period?: {label}', 'ask': True}
        for label in ('This week', 'This month')
    ],
    ask_buttons,
)
shown = trb.chosen_text(buttons[0])
check(
    'chosen line: a card button adds the reply when it is not just the label',
    shown == f'Post {ARROW} {POST_REPLY}',
    shown,
)
check(
    'chosen line: label only when the reply equals the label', trb.chosen_text(buttons[2]) == 'Drop'
)
check(
    'chosen line: an ask option shows just its label (the question sits in the message above)',
    trb.chosen_text(ask_buttons[0]) == 'This week',
)
lengthy = {'label': 'Go', 'reply': 'Run ' + 'x' * 500}
shown = trb.chosen_text(lengthy)
check(
    'chosen line: a long reply gets shortened',
    shown.startswith(f'Go {ARROW} Run x')
    and len(shown) <= len(f'Go {ARROW} ') + trb.CHOSEN_REPLY_MAX,
    shown,
)
check('plain text: no buttons', channel_context.reply_buttons('Just text.') == [])
chart = '<!-- NAOTA_CARD: {"type":"chart","labels":["a"],"series":[{"data":[1]}]} -->'
check('a chart card brings no buttons', channel_context.reply_buttons(chart) == [])
check(
    'other channels still get the numbered list',
    '1. Post\n2. Edit\n3. Drop' in card_text,
    card_text,
)
for_telegram = channel_context.drop_button_list(
    card_text + '\n\nSee details on the Tasks page.', buttons
)
check(
    'Telegram text loses the list and keeps everything else',
    '1. Post' not in for_telegram
    and all(part in for_telegram for part in ('Post it?', 'Winter sale'))
    and for_telegram.endswith('Tasks page.'),
    for_telegram,
)
ask_for_telegram = channel_context.drop_button_list(
    channel_context.strip_control_blocks(ASK), ask_buttons
)
check(
    'ask: the question remains, the list is gone',
    ask_for_telegram == 'Revenue today 250k.\n\nWhich period?',
    ask_for_telegram,
)

# === 2. the store: short callback data, single use, own chat only, expiry
keyboard = trb.keyboard('42', buttons)
keys = [key for row in keyboard['inline_keyboard'] for key in row]
datas = [key['callback_data'] for key in keys]
check(
    'keyboard: one key for each button', [key['text'] for key in keys] == ['Post', 'Edit', 'Drop']
)
check(
    "callback data stays inside Telegram's 64 bytes",
    all(d.startswith('rp:') and len(d.encode()) <= 64 for d in datas),
    datas,
)
check('a tap from a different chat returns nothing', trb.take(datas[0], '99') is None)
taken = trb.take(datas[0], '42')
check("a tap returns that button's reply", taken == buttons[0], taken)
check(
    'the set is spent: neither the same key nor another one works again',
    trb.take(datas[0], '42') is None and trb.take(datas[1], '42') is None,
)
stale = trb.keyboard('42', buttons, now=1000.0)
check(
    'a set past its lifetime returns nothing',
    trb.take(first_key(stale), '42', now=1000.0 + trb.TTL_S + 1) is None,
)
check(
    'without a chat or without buttons there is no keyboard',
    trb.keyboard('', buttons) is None and trb.keyboard('42', []) is None,
)

# === 3. the bot: answers carry their keyboard, a tap is the owner speaking, strangers get nothing
import main  # noqa: E402
from telegram_bot import TelegramBot  # noqa: E402


SENT_OK = {'ok': True, 'result': {'message_id': 1}}


class ApiReply:
    status_code = 200
    content = b'{}'
    text = json.dumps(SENT_OK)

    def json(self):
        return SENT_OK


class BotApi:
    """Stands in for the HTTP client: notes (method, body) of every post and answers ok. It also
    works as `async with`, so it can replace httpx.AsyncClient."""

    def __init__(self, *args, **kwargs):
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None, **kwargs):
        self.calls.append((url.rsplit('/', 1)[-1], json or {}))
        return ApiReply()

    def bodies(self, method):
        return [body for name, body in self.calls if name == method]


async def answer(text, meta, progress):
    markup = {'inline_keyboard': [[{'text': 'A', 'callback_data': 'rp:x:0'}]]}
    return {'text': 'Pick one', 'files': [], 'reply_markup': markup}


bot = TelegramBot('123:abc', '42', answer, callback_fn=main._tg_callback)
bot.giau_trang_thai = True  # hides the status message, leaving the answer as the only send
client = BotApi()
asyncio.run(bot._handle_turn(client, '42', 'hi', {'chat_id': '42'}))
sends = client.bodies('sendMessage')
check(
    'the answer is sent together with its keyboard',
    sends and sends[-1].get('reply_markup', {}).get('inline_keyboard'),
    client.calls,
)

tap = {
    'id': 'cq1',
    'data': first_key(trb.keyboard('42', buttons)),
    'from': {'id': 42, 'first_name': 'Owner'},
    'message': {
        'message_id': 7,
        'chat': {'id': 42, 'type': 'private'},
        'from': {'id': 1, 'is_bot': True},
        'text': 'Draft for the Fanpage:\nWinter sale',
        'entities': [{'type': 'bold', 'offset': 22, 'length': 11}],
    },
}
said = []


async def owner_says(client, chat, text, meta=None):
    said.append((chat, text, meta))


def press(payload):
    # each tap starts with an empty record of what the owner said
    said.clear()
    api = BotApi()
    asyncio.run(bot._handle_callback(api, payload))
    return api


bot._dispatch = owner_says
client = press(tap)
edits = client.bodies('editMessageText')
check(
    'tap: the message now shows the choice and what it sent',
    edits
    and edits[0]['text'].endswith(f'Post {ARROW} {POST_REPLY}')
    and edits[0]['text'].startswith('Draft for the Fanpage:\nWinter sale\n\n'),
    client.calls,
)
check(
    'tap: the edit keeps the formatting and removes the keyboard',
    edits
    and edits[0].get('entities') == tap['message']['entities']
    and 'reply_markup' not in edits[0],
    edits,
)
check(
    'tap: treated as the owner sending the reply',
    said == [('42', POST_REPLY, said[0][2] if said else None)],
    said,
)
check('tap: the turn belongs to whoever tapped', said and said[0][2].get('user_id') == '42', said)

client = press(tap)
check(
    'tapping again: nothing is sent and the keyboard is taken off',
    not said and any(name == 'editMessageReplyMarkup' for name, _ in client.calls),
    client.calls,
)

stranger_message = dict(tap['message'], chat={'id': 77, 'type': 'private'})
stranger = dict(tap, data=first_key(trb.keyboard('77', buttons)), message=stranger_message)
client = press(stranger)
check(
    'a chat not on the allow-list: nothing runs and nothing is edited',
    not said and not [name for name, _ in client.calls if name.startswith('edit')],
    client.calls,
)
check('... and its buttons remain unused', trb.take(stranger['data'], '77') is not None)

client = press(dict(tap, data=first_key(trb.keyboard('42', ask_buttons))))
edits = client.bodies('editMessageText')
check(
    "ask tap: the owner's message holds the question, the chosen line only the label",
    said
    and said[0][1] == 'Which period?: This week'
    and edits
    and edits[0]['text'].endswith('This week')
    and ARROW not in edits[0]['text'],
    (said, edits),
)


# === 4. the owner's answer: buttons replace the list, on Telegram only
async def fake_answer(text, meta, progress, channel='telegram', agent=None):
    return {'text': card_text, 'files': [], 'buttons': list(buttons)}


real_answer = main._tg_answer
main._tg_answer = fake_answer
try:
    out = asyncio.run(main._tg_owner_answer('draft?', {'chat_id': '42'}))
    check(
        'Telegram answer: has a keyboard and no numbered list',
        out.get('reply_markup') and '1. Post' not in out['text'] and 'buttons' not in out,
        out,
    )
    out = asyncio.run(main._tg_owner_answer('draft?', {'chat_id': 'zalo:5'}, channel='zalo'))
    check(
        'Zalo answer: list kept, no keyboard',
        'reply_markup' not in out and '1. Post' in out['text'],
        out,
    )
finally:
    main._tg_answer = real_answer

# === 5. reports (reminders, background jobs) arrive on Telegram with the keyboard
settings = main.cfgmod.read_settings()
settings.setdefault('telegram', {}).update({'enabled': True, 'token': '123:abc', 'chat_id': '42'})
main.cfgmod.write_settings(settings)
import httpx  # noqa: E402

shared_api = BotApi()
real_client = httpx.AsyncClient
httpx.AsyncClient = lambda *a, **kw: shared_api
try:
    ok, err = asyncio.run(main._gui_qua_kenh('42', card_text, buttons=buttons))
    posted = [body for _name, body in shared_api.calls]
    check(
        'report to Telegram: keyboard attached, list removed',
        ok and posted and posted[-1].get('reply_markup') and '1. Post' not in posted[-1]['text'],
        (ok, err, posted),
    )
    asyncio.run(main._gui_qua_kenh('42', card_text))
    posted = [body for _name, body in shared_api.calls]
    check('report with no buttons: plain, as before', 'reply_markup' not in posted[-1], posted[-1])
finally:
    httpx.AsyncClient = real_client

import reminders  # noqa: E402

brain = Path(tempfile.mkdtemp(prefix='naota-reply-buttons-brain-'))
handed_over = []


async def send(chat_id, text, viec=None, web=None, **kw):
    handed_over.append(dict(kw, text=text))
    return True, ''


def write_file(p, t):
    target = Path(p)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(t, encoding='utf-8')


deps = reminders.RemindersDeps(
    brain_root=lambda _b: str(brain),
    atomic_write_text=write_file,
    send_telegram=send,
    build_system_prompt=lambda _b: '',
    aux_model=lambda: None,
    safe_tools=[],
    readonly_tools=[],
    scheduler_brains=lambda: [str(brain)],
)
feature = reminders.RemindersFeature(deps)
reminder = feature._create(str(brain), CARD, delay_min=1, mode='notify', allow_no_channel=True)
asyncio.run(feature._fire(str(brain), dict(reminder, chat_id='42')))
check(
    'a reminder passes its buttons to the sender',
    handed_over and handed_over[-1].get('buttons') == buttons,
    handed_over[-1:],
)

import tasks  # noqa: E402

check(
    "a background job passes its result's buttons to the report",
    tasks._report_buttons(main._notify_owner, 'Done.\n\n' + CARD) == {'buttons': buttons},
)
check(
    '... but not to a report hook that cannot take them',
    tasks._report_buttons(lambda cid, text, quiet=False: None, CARD) == {},
)

if failed:
    print(f'\nFAIL - test_telegram_reply_buttons: {len(failed)}: {failed}')
    raise SystemExit(1)
print('\nOK - test_telegram_reply_buttons: all pass')
