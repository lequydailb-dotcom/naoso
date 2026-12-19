"""The bot's model itself decides when a human has to take over a conversation.

    python tests/run.py bot_need_human      (offline: a scripted engine and a recorded bell)

Before, a turn counted as stuck (the "Bot bí" tab and the "needs a human" bell) only if the reply
contained one of the fixed phrases in `_DAU_BI`. An Agent that said "Mình sẽ gửi cho quản lý" hit none
of them, so the tab stayed empty and the bell never rang. The model now appends
`<!-- NAOTA_NEED_HUMAN: <note for the owner> -->`. This file checks:

- `bot_need_human.pick` with the marker at the end, on its own, mid-reply, broken (never closed, no
  opener, an `->` inside) and absent;
- that the instruction is in the bot prompt for every channel;
- that a marked turn hides the marker from the customer, the inbox and the log, lands in "Bot bí" and
  rings the bell straight away with the model's note;
- that a reply made only of the marker sends nothing but still rings;
- that the phrase list still works as a fallback, while other wording without the marker is not flagged;
- that "Thử bot" and the owner's draft never show the marker;
- the same again through the engine's real packaging (`main._bot_ket`, `main._tg_buttons`), which
  removes every NAOTA_* block from the text before the runtime sees it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-need-human-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_need_human  # noqa: E402
import chatbot_log  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402

failures = []


def report(label, passed, detail=''):
    """Print an ok/FAIL line; a failing line with a detail shows it in brackets."""
    extra = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + extra)
    if not passed:
        failures.append(label)


def shows_marker(value):
    """True when any piece of the hidden marker made it into text someone can read."""
    text = str(value)
    upper = text.upper()
    return 'NAOTA' in upper or 'NEED_HUMAN' in upper or '<!--' in text or '-->' in text


def marked(note):
    return f'<!-- NAOTA_NEED_HUMAN: {note} -->'


# ----- 1. bot_need_human.pick --------------------------------------------------------------------

ACKNOWLEDGED = 'Dạ em ghi nhận ạ.'
BROKEN_MARKERS = [
    f'{ACKNOWLEDGED}\n<!-- NAOTA_NEED_HUMAN: khách cần đổi hàng',
    f'{ACKNOWLEDGED} NAOTA_NEED_HUMAN: khách cần đổi hàng',
    f'{ACKNOWLEDGED}\n<!-- naota need human khách cần đổi hàng ->',
    f'{ACKNOWLEDGED}\n`<!-- NAOTA-NEED-HUMAN: khách cần đổi hàng -->`',
    f'{ACKNOWLEDGED}\n<!--NAOTA_NEED_HUMAN:khách cần đổi hàng\n-->',
]


def check_pick():
    pick = bot_need_human.pick
    refund_note = 'Chị Hoa cần hoàn tiền đơn 123, đã báo chuyển quản lý'
    text, note = pick('Dạ mình sẽ gửi cho quản lý ạ.\n' + marked(refund_note))
    report('end: the reply stays, the marker goes', text == 'Dạ mình sẽ gửi cho quản lý ạ.', text)
    report("end: the owner's message is kept", note == refund_note, note)

    text, note = pick(marked('Khách đòi gặp người thật'))
    report(
        'only the marker: nothing left for the customer',
        text == '' and note == 'Khách đòi gặp người thật',
        (text, note),
    )

    arrow_note = 'khách muốn đổi M -> L, cần kho xác nhận'
    text, note = pick(f'Dạ size M ạ.\n{marked(arrow_note)}\nAnh chị chờ em xíu nhé.')
    report(
        'middle: both sides stay, the marker goes',
        text.startswith('Dạ size M ạ.')
        and text.endswith('chờ em xíu nhé.')
        and not shows_marker(text),
        text,
    )
    report('middle: an arrow inside the message does not end it', note == arrow_note, note)

    for reply in BROKEN_MARKERS:
        text, note = pick(reply)
        sample = reply[19:50]
        report(
            f'malformed never leaks: {sample!r}',
            text == ACKNOWLEDGED and not shows_marker(text),
            text,
        )
        report(
            f'malformed still flags the turn: {sample!r}',
            note is not None and 'đổi hàng' in note,
            note,
        )

    text, note = pick(f'{ACKNOWLEDGED}\n<!-- NAOTA_NEED_HUMAN -->')
    report(
        'a marker without a message: flagged with an empty message',
        text == ACKNOWLEDGED and note == '',
        (text, note),
    )
    report('no marker: untouched, not flagged', pick('Dạ giá 500k ạ.') == ('Dạ giá 500k ạ.', None))
    long_note = pick(marked('x' * 5000))[1]
    report("the owner's message is capped", len(long_note) == bot_need_human.NOTE_MAX)


# ----- the bot under test ------------------------------------------------------------------------

bell = []
scripted = {'reply': ''}
BRAIN = Path(tempfile.mkdtemp(prefix='brain-need-human-'))


async def scripted_engine(text, meta, progress, *, channel='', bot=None, **kwargs):
    return {'text': scripted['reply'], 'files': []}


def wire_runtime(engine):
    chatbot_runtime.wire(
        answer=engine,
        brain_root=lambda brain: str(BRAIN),
        read_agent=lambda brain, slug: ({'name': 'Lan', 'role': 'Bán hàng'}, 'Trả lời ngắn.'),
        session_probe=lambda key: ('sid', 0),
        session_undo=lambda key, keep: None,
        notify=lambda text, channel='': bell.append(text),
    )


def customer(chat='u1', name='Chị Hoa'):
    return {
        'chat_id': chat,
        'chat_type': 'private',
        'user_id': chat,
        'user_name': name,
        'message_id': '',
        'platform': 'telegram',
        '_kenh': 'telegram',
    }


class Bot:
    """The bot created for this run, plus shortcuts to talk to it and read what it stored."""

    def __init__(self, bot_id):
        self.id = bot_id
        self.config = chatbot_store.get_bot(bot_id)
        self.answer = chatbot_runtime._make_answer_fn(bot_id)

    def say(self, reply, message, meta=None):
        scripted['reply'] = reply
        return asyncio.run(self.answer(message, meta or customer()))

    def test_chat(self, reply, message):
        scripted['reply'] = reply
        return asyncio.run(chatbot_runtime.try_message(self.id, message))

    def last_log(self):
        return chatbot_log.doc(self.id, 1)[-1]

    def inbox(self, chat):
        account, channel = chatbot_runtime._tai_khoan_cua(self.config, customer(chat))
        if not conversations.conversation_id_of(channel, account, chat):
            return []
        recent = conversations.tin_gan_day(channel, account, chat, 30)
        return [item.get('text') or '' for item in recent]


# ----- 2. the prompt -----------------------------------------------------------------------------


def create_bot():
    bot_id, error = chatbot_store.create_bot(
        {'name': 'Lan', 'agent_slug': 'lan', 'brain': 'b', 'muc_quyen': 'suggest'}
    )
    report('(setup) bot created', bool(bot_id) and not error, error)
    return bot_id


def check_prompt(bot):
    for channel in ('telegram', 'zalo_personal', 'messenger', 'zalo_bot', 'api'):
        prompt = chatbot_runtime.build_bot_prompt(dict(bot.config, _kenh_luot=channel))
        report(
            f'prompt ({channel}): the model is told how to ask for a person',
            '<!-- NAOTA_NEED_HUMAN:' in prompt,
        )
    report(
        'prompt: the instruction is English',
        'When a person must step in' in bot_need_human.PROMPT_HINT,
    )


# ----- 3 and 4. live turns -----------------------------------------------------------------------


def check_marked_turn(bot):
    note = 'Chị Hoa muốn hoàn tiền đơn 123, mình đã báo sẽ gửi quản lý'
    out = bot.say(
        'Dạ mình sẽ gửi cho người quản lý ạ.\n' + marked(note),
        'Shop hoàn tiền đơn 123 cho chị nhé',
    )
    report(
        'the customer gets the reply without the marker',
        out.get('text') == 'Dạ mình sẽ gửi cho người quản lý ạ.' and not out.get('im_lang'),
        out,
    )
    report('the bell rang ONCE, at the first turn', len(bell) == 1, bell)
    report(
        "the bell carries the model's own message",
        bell and note in bell[-1] and not shows_marker(bell[-1]),
        bell,
    )
    logged = bot.last_log()
    report(
        'log: the turn is flagged stuck and handed to a person',
        logged.get('bi') is True and logged.get('chuyen_nguoi') is True,
        logged,
    )
    report('log: no marker in the reply', not shows_marker(logged.get('dap')), logged.get('dap'))
    gaps = chatbot_log.lo_hong(bot.id)
    report(
        '"Bot bí" lists the question',
        any('hoàn tiền đơn 123' in gap['hoi'] for gap in gaps),
        gaps,
    )
    stored = bot.inbox('u1')
    report(
        'inbox: no marker in what the bot said',
        stored and not any(shows_marker(line) for line in stored),
        stored,
    )


def check_marker_only_turn(bot):
    rings_before = len(bell)
    out = bot.say(
        marked('Anh Nam đòi gặp người thật'), 'Cho anh gặp người thật', customer('u2', 'Anh Nam')
    )
    report(
        'only the marker: nothing is sent',
        out.get('im_lang') is True and not out.get('text'),
        out,
    )
    report(
        "only the marker: the bell rang with the model's message",
        len(bell) == rings_before + 1 and 'Anh Nam đòi gặp người thật' in bell[-1],
        bell[rings_before:],
    )
    report('only the marker: listed under "Bot bí"', bot.last_log().get('bi') is True)
    stored = bot.inbox('u2')
    report(
        'only the marker: nothing in the inbox from the bot',
        not any(shows_marker(line) for line in stored),
        stored,
    )

    # A marker that was never closed, inside a real turn.
    out = bot.say(BROKEN_MARKERS[0], 'Đổi hàng giúp chị', customer('u3', 'Chị Mai'))
    report('malformed in a turn: no leak', out.get('text') == ACKNOWLEDGED, out)
    report('malformed in a turn: the bell rang', 'khách cần đổi hàng' in bell[-1], bell[-1:])


# ----- 5. fallback phrases and false alarms ------------------------------------------------------


def check_fallback(bot):
    rings_before = len(bell)
    bot.say('Dạ mình sẽ gửi cho quản lý ạ.', 'Câu gì đó', customer('u4', 'Khách 4'))
    report(
        'custom wording without the marker: not flagged, no bell',
        bot.last_log().get('bi') is False and len(bell) == rings_before,
    )
    bot.say('Dạ em chưa có thông tin về việc này ạ.', 'Câu khó', customer('u5', 'Khách 5'))
    report('fallback phrase still flags the turn', bot.last_log().get('bi') is True)


# ----- 6. "Thử bot" and the owner's draft --------------------------------------------------------

WHOLESALE = marked('khách cần giá sỉ')
WHOLESALE_QUESTION = 'Giá sỉ bao nhiêu em?'


def check_test_chat(bot):
    shown = bot.test_chat('Dạ mình sẽ gửi cho quản lý ạ.\n' + WHOLESALE, WHOLESALE_QUESTION)
    report(
        'Thử bot: the reply shown has no marker',
        shown.get('text') == 'Dạ mình sẽ gửi cho quản lý ạ.',
        shown,
    )
    shown = bot.test_chat(WHOLESALE, WHOLESALE_QUESTION)
    report(
        'Thử bot: only the marker shows as left to the owner',
        shown.get('escalate') is True
        and 'giá sỉ' in str(shown.get('reason'))
        and not shown.get('would_reply'),
        shown,
    )


# ----- 7. through the engine's real packaging ----------------------------------------------------
# In production `channel_context.strip_control_blocks` removes every NAOTA_* block before this runtime
# reads the reply, so the marker has to travel next to the text. The narrow bot paths pack an answer
# with `_bot_ket`; the fast path and the Grok, Antigravity, Codex, API and Claude Code branches use
# `_tg_buttons`. Both are exercised here unchanged.


def check_real_packaging(bot):
    import main
    import channel_context

    packing = {'mode': 'narrow'}

    async def packaged_engine(text, meta, progress, *, channel='', bot=None, **kwargs):
        raw = scripted['reply']
        if packing['mode'] == 'narrow':
            return main._bot_ket(raw, [])
        stripped = {'text': channel_context.strip_control_blocks(raw), 'files': []}
        return main._tg_buttons(stripped, raw, bot)

    wire_runtime(packaged_engine)
    for mode in ('narrow', 'engine'):
        packing['mode'] = mode
        rings_before = len(bell)
        chat = f'r-{mode}'
        out = bot.say(
            'Dạ mình chuyển quản lý ạ.\n' + marked('Chị Lan cần xuất hóa đơn công ty'),
            'Xuất hóa đơn công ty giúp chị',
            customer(chat, 'Chị Lan'),
        )
        report(
            f'real strip ({mode}): the customer gets the reply, no marker',
            out.get('text') == 'Dạ mình chuyển quản lý ạ.' and not shows_marker(out),
            out,
        )
        report(
            f"real strip ({mode}): the bell rang with the model's message",
            len(bell) == rings_before + 1 and 'xuất hóa đơn công ty' in bell[-1],
            bell[rings_before:],
        )
        logged = bot.last_log()
        report(
            f'real strip ({mode}): the turn is listed under "Bot bí"',
            logged.get('bi') is True
            and logged.get('chuyen_nguoi') is True
            and not shows_marker(logged.get('dap')),
            logged,
        )
        stored = bot.inbox(chat)
        report(
            f'real strip ({mode}): no marker in the inbox',
            not any(shows_marker(line) for line in stored),
            stored,
        )

        rings_before = len(bell)
        out = bot.say(
            marked('Anh Tú đòi gặp chủ shop'), 'Cho anh gặp chủ', customer(f's-{mode}', 'Anh Tú')
        )
        report(
            f'real strip ({mode}), only the marker: nothing sent, the bell rang',
            out.get('im_lang') is True
            and not out.get('text')
            and len(bell) == rings_before + 1
            and 'gặp chủ shop' in bell[-1],
            (out, bell[rings_before:]),
        )
        shown = bot.test_chat(WHOLESALE, WHOLESALE_QUESTION)
        report(
            f'real strip ({mode}), Thử bot: only the marker shows as left to the owner',
            shown.get('escalate') is True and 'giá sỉ' in str(shown.get('reason')),
            shown,
        )

    owner_turn = main._tg_buttons({'text': 'x', 'files': []}, 'x ' + marked('y'), None)
    report('an owner turn carries no need-human key', 'need_human' not in owner_turn)


def check_no_em_dash():
    with open(__file__, encoding='utf-8') as handle:
        own_source = handle.read()
    report('no em dash in this file', chr(0x2014) not in own_source)
    module_source = (SERVER / 'bot_need_human.py').read_text(encoding='utf-8')
    report('no em dash in the module', chr(0x2014) not in module_source)


def run():
    check_pick()
    wire_runtime(scripted_engine)
    bot = Bot(create_bot())
    check_prompt(bot)
    check_marked_turn(bot)
    check_marker_only_turn(bot)
    check_fallback(bot)
    check_test_chat(bot)
    check_real_packaging(bot)
    check_no_em_dash()
    if failures:
        print(f'\n{len(failures)} FAIL')
        sys.exit(1)
    print('\nPASS')


if __name__ == '__main__':
    run()
