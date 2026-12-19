"""Automatic draft order (radar weapon 2, part C): off unless the owner ticks it, cheap, never takes the owner's draft.

    python tests/run.py order_draft_auto      (no network: fake background model)

Guarded here:
  1. `settling_cue`: a phone number (spaces and dots inside count) or a settling word wakes it; a plain question does not.
  2. `replaceable`: only nothing, its own unapproved draft, or a draft already pushed to the POS may be replaced.
  3. `auto_due` / `auto_sweep`: nothing runs for a bot without the switch; a chat still being typed in waits; a chat
     with no settling cue costs no model call and is never looked at again; a settling chat gets one draft marked
     `auto`, one bell note, and is not drafted twice for the same messages; the owner's own draft is kept; a model
     failure stops the pass and nothing is kept; the operator kill switch stops it all.
  4. The switch: off on a new bot, kept by the store on create and edit, sent by the Chatbot form, worded in both
     languages; the panel tells an automatic draft apart.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-order-auto-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import order_draft  # noqa: E402

fails = []


def check(name, cond, more=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(more)[:400] + ']') if more and not cond else '')
    )
    if not cond:
        fails.append(name)


NOW = time.time()
_seq = [0]


def say(chat, who, text, ago=600.0, bot_id='bot_on', chat_type='private'):
    _seq[0] += 1
    conversations.ghi_su_kien(
        {
            'channel': 'zalo',
            'account_id': 'acc1',
            'account_name': 'Shop',
            'bot_id': bot_id,
            'external_chat_id': chat,
            'chat_type': chat_type,
            'sender_type': who,
            'sender_id': 'u-' + chat if who == 'customer' else '',
            'sender_name': 'Lan',
            'message_type': 'text',
            'text': text,
            'external_message_id': f'{chat}-{_seq[0]}',
            'created_at': NOW - ago + _seq[0] * 0.001,
        }
    )
    return conversations.conversation_id_of('zalo', 'acc1', chat)


ANSWER = json.dumps(
    {
        'has_order': True,
        'phone': {'value': '0912345678', 'quote': 'số 0912.345.678'},
        'items': [{'name': 'Áo len be size M', 'qty': 2, 'quote': 'lấy 2 áo len be size M'}],
    },
    ensure_ascii=False,
)
asked, notes = [], []


async def ask(prompt):
    asked.append(prompt)
    return ANSWER


BOTS = [{'id': 'bot_on', 'auto_order_draft': True}, {'id': 'bot_off'}]
order_draft.auto_wire(
    ask=ask, list_bots=lambda: BOTS, notify=lambda text, cid: notes.append((cid, text))
)

# ============================================================
# 1. Settling cue
# ============================================================
check('a phone number with dots is a cue', order_draft.settling_cue('ok shop, số 0912.345.678 nha'))
check('a phone number with spaces is a cue', order_draft.settling_cue('0912 345 678'))
check('+84 is a cue', order_draft.settling_cue('+84 912 345 678'))
check("'chốt' is a cue", order_draft.settling_cue('Chốt cho chị 2 cái nhé'))
check("'giao về' is a cue", order_draft.settling_cue('giao về Q.10 giúp em'))
check(
    'a price question is not',
    not order_draft.settling_cue('Áo này giá bao nhiêu vậy shop, còn size M không?'),
)
check(
    'a short number (a size, a price) is not', not order_draft.settling_cue('350000 hay 250k vậy')
)
check('an empty message is not', not order_draft.settling_cue(''))

# ============================================================
# 2. What may be replaced
# ============================================================
check('nothing may be replaced', order_draft.replaceable(None))
check('its own unapproved draft may', order_draft.replaceable({'status': 'draft', 'auto': True}))
check(
    'a pushed draft may', order_draft.replaceable({'status': 'pushed', 'pos': {'order_id': 'A1'}})
)
check("the owner's own draft may not", not order_draft.replaceable({'status': 'draft'}))
check(
    'an approved draft may not', not order_draft.replaceable({'status': 'approved', 'auto': True})
)

# ============================================================
# 3. Sweep
# ============================================================
c_ok = say('c-ok', 'customer', 'Chị lấy 2 áo len be size M')
say('c-ok', 'ai', 'Dạ chị cho em số điện thoại ạ')
say('c-ok', 'customer', 'số 0912.345.678 nha em', ago=500)
c_q = say('c-q', 'customer', 'Áo len còn màu be không shop?')
say('c-q', 'ai', 'Dạ còn ạ')
c_off = say('c-off', 'customer', 'Chốt, số 0912345678', bot_id='bot_off')
say('c-off', 'ai', 'Dạ', bot_id='bot_off')
c_typing = say('c-typing', 'customer', 'Chốt 2 cái, số 0912345678', ago=30)
say('c-typing', 'ai', 'Dạ', ago=20)
c_own = say('c-own', 'customer', 'Chốt 2 cái, số 0912345678')
say('c-own', 'ai', 'Dạ')
conversations.set_order_draft(
    c_own, {'status': 'draft', 'items': [{'name': 'x', 'qty': 1}], 'upto': 0}
)
c_grp = say('c-grp', 'customer', 'Chốt 2 cái, số 0912345678', chat_type='group')
say('c-grp', 'ai', 'Dạ', chat_type='group')
c_nobot = say('c-nobot', 'customer', 'Chốt 2 cái, số 0912345678')

due = [d['conversation_id'] for d in order_draft.auto_due(NOW)]
check('the settling chat of a switched-on bot is due', due == [c_ok], due)
check(
    'a chat with no settling cue is marked read, so it never costs a call',
    (conversations.chi_tiet(c_q)['metadata'].get('order_draft_auto') or {}).get('upto', 0) > 0,
)

counts = asyncio.run(order_draft.auto_sweep(NOW))
check(
    'one draft made, one model call',
    counts == {'made': 1} and len(asked) == 1,
    (counts, len(asked)),
)
d = order_draft.draft_of(conversations.chi_tiet(c_ok)) or {}
check(
    'the draft is kept, marked automatic, grounded',
    d.get('auto')
    and d.get('status') == 'draft'
    and d['fields']['phone']['value'] == '0912345678'
    and d['items'][0]['qty'] == 2,
    d,
)
check(
    'one bell note for that chat',
    len(notes) == 1 and notes[0][0] == c_ok and '2' in notes[0][1],
    notes,
)
check(
    "the owner's own draft is kept",
    (order_draft.draft_of(conversations.chi_tiet(c_own)) or {}).get('items')[0]['name'] == 'x',
)
check(
    'a bot without the switch, a chat being typed, a group, a chat with no bot answer: nothing',
    not any(
        order_draft.draft_of(conversations.chi_tiet(c)) for c in (c_off, c_typing, c_grp, c_nobot)
    ),
)

counts = asyncio.run(order_draft.auto_sweep(NOW + 10))
check(
    'the same messages are never drafted twice',
    counts == {} and len(asked) == 1,
    (counts, len(asked)),
)

say('c-ok', 'customer', 'à đổi địa chỉ, giao về 45 Nguyễn Trãi nhé', ago=400)
counts = asyncio.run(order_draft.auto_sweep(NOW))
check(
    'a new settling message refreshes its own draft',
    counts == {'made': 1} and len(asked) == 2,
    counts,
)

order_draft.approve(c_ok, {})
say('c-ok', 'customer', 'Chốt thêm 1 cái nữa nha', ago=300)
check(
    'an approved draft is never replaced',
    c_ok not in [x['conversation_id'] for x in order_draft.auto_due(NOW)],
)


async def ask_fail(prompt):
    asked.append(prompt)
    raise RuntimeError('engine down')


c_f1 = say('c-f1', 'customer', 'Chốt, số 0912345678')
say('c-f1', 'ai', 'Dạ')
c_f2 = say('c-f2', 'customer', 'Chị lấy 2 áo len be size M')
say('c-f2', 'ai', 'Dạ')
say('c-f2', 'customer', 'số 0912.345.678 nha em')
order_draft.auto_wire(
    ask=ask_fail, list_bots=lambda: BOTS, notify=lambda text, cid: notes.append((cid, text))
)
n = len(asked)
counts = asyncio.run(order_draft.auto_sweep(NOW))
check(
    'a model failure stops the pass after one call, nothing kept',
    counts == {'failed': 1}
    and len(asked) == n + 1
    and not order_draft.draft_of(conversations.chi_tiet(c_f1))
    and not order_draft.draft_of(conversations.chi_tiet(c_f2)),
    counts,
)
order_draft.auto_wire(ask=ask, list_bots=lambda: BOTS, notify=None)
counts = asyncio.run(order_draft.auto_sweep(NOW))
check(
    'the failed chat waits, the next one still runs',
    counts == {'made': 1}
    and order_draft.draft_of(conversations.chi_tiet(c_f2))
    and not order_draft.draft_of(conversations.chi_tiet(c_f1)),
    counts,
)

os.environ['NAOTA_AUTO_ORDER_DRAFT'] = '0'
c_k = say('c-k', 'customer', 'Chốt, số 0912345670')
say('c-k', 'ai', 'Dạ')
check('the operator kill switch stops it', order_draft.auto_due(NOW) == [])
os.environ.pop('NAOTA_AUTO_ORDER_DRAFT')
order_draft.auto_wire(ask=ask, list_bots=lambda: [{'id': 'bot_on'}, {'id': 'bot_off'}], notify=None)
check('no bot with the switch: nothing is due', order_draft.auto_due(NOW) == [])

# ============================================================
# 4. The switch and the words
# ============================================================
import chatbot_store  # noqa: E402

check('a bot without the switch has it off', order_draft.auto_on({}) is False)
check('the store accepts the switch from the form', 'auto_order_draft' in chatbot_store._PATCHABLE)
src = (ROOT / 'server' / 'chatbot_store.py').read_text(encoding='utf-8')
check(
    "a new bot keeps the form's value",
    "'auto_order_draft': clean_bat(field('auto_order_draft'))" in src,
)
check('an edit keeps it', "'auto_order_draft': _switch('auto_order_draft')" in src)
mainsrc = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'creating a bot accepts it',
    'auto_order_draft: str = Form("")' in mainsrc
    and '"auto_order_draft": auto_order_draft' in mainsrc,
)
check(
    'the server starts the sweep',
    'order_draft.auto_wire(' in mainsrc and 'order_draft.auto_start()' in mainsrc,
)
js = (ROOT / 'dashboard' / 'chatbots.js').read_text(encoding='utf-8')
check(
    'the Chatbot form sends it',
    "auto_order_draft: flag(tickOf('#cbAutoOrderDraft'))" in js
    and 'const tickOf = (selector) => (box.querySelector(selector) || {}).checked;' in js
    and "const flag = (on) => (on ? '1' : '0');" in js,
)
cjs = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
check('the panel tells an automatic draft apart', "'ib.od_made_auto'" in cjs)
for lang in ('vi', 'en'):
    w = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    check(
        f'its words exist in {lang}',
        all(
            w.get(k) for k in ('cb.auto_order_draft', 'cb.hint_auto_order_draft', 'ib.od_made_auto')
        ),
    )

print()
if fails:
    print(f'FAIL - test_order_draft_auto: {len(fails)}')
    sys.exit(1)
print('OK - test_order_draft_auto: all pass')
