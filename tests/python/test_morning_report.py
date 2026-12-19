"""One-tap morning report (radar weapon 3, part A): off unless the owner ticks it, once a morning, real inbox numbers.

    python tests/run.py morning_report      (no network, no model)

Guarded here:
  1. Settings: off by default, the send time is cleaned (04:00 to 11:59, else 07:00), turning it on after today's
     time does not send a late report today.
  2. `due` / `tick`: nothing while off; once on, one report a day from the time picked until noon, never twice; the
     operator kill switch stops it; a send with no channel wired says so.
  3. `collect` / `compose`: yesterday's customers, new customers, customer messages, AI and owner answers against the
     day before; customers waiting now and draft orders waiting for approval; no em dash.
  4. Wiring: the route pair, the Stats tab switch, the startup wiring, both languages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import sys
import tempfile
from datetime import timedelta

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-morning-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import localefmt  # noqa: E402
import morning_report as mr  # noqa: E402

fails = []


def check(name, cond, more=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(more)[:400] + ']') if more and not cond else '')
    )
    if not cond:
        fails.append(name)


def at(day_offset, hh, mm=0):
    base = localefmt.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return base + timedelta(days=day_offset, hours=hh, minutes=mm)


TODAY_0705 = at(0, 7, 5)
_seq = [0]


def say(chat, who, text, when):
    _seq[0] += 1
    conversations.ghi_su_kien(
        {
            'channel': 'zalo',
            'account_id': 'acc1',
            'account_name': 'Shop',
            'bot_id': 'bot1',
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': who,
            'sender_id': 'u-' + chat if who == 'customer' else '',
            'sender_name': 'Lan',
            'message_type': 'text',
            'text': text,
            'external_message_id': f'{chat}-{_seq[0]}',
            'created_at': when.timestamp(),
        }
    )
    return conversations.conversation_id_of('zalo', 'acc1', chat)


# ---- 1. settings
st = mr.settings()
check('off by default, 07:00', st['on'] is False and st['at'] == '07:00', st)
check(
    'time cleaned',
    mr.clean_at('6:30') == '06:30'
    and mr.clean_at('13:00') == '07:00'
    and mr.clean_at('x') == '07:00'
    and mr.clean_at('03:59') == '07:00'
    and mr.clean_at('11:59') == '11:59',
)
st = mr.save(on=True, at='08:00', now=at(0, 6, 0))
check(
    "on before the time: today's report still comes",
    st['on'] and st['at'] == '08:00' and st['sent'] == '',
    st,
)
check('not due before the time', not mr.due(st, at(0, 7, 59)))
check('due at the time', mr.due(st, at(0, 8, 0)))
check('not due after noon', not mr.due(st, at(0, 12, 0)))
mr.save(on=False)
st = mr.save(on=True, at='07:00', now=at(0, 9, 0))
check(
    'on after the time: first report tomorrow',
    st['sent'] == at(0, 9, 0).date().isoformat()
    and not mr.due(st, at(0, 9, 1))
    and mr.due(st, at(1, 7, 0)),
    st,
)
mr.save(on=False)
check('off: never due', not mr.due(mr.settings(), TODAY_0705))

# ---- 3. numbers
# The day before yesterday: one customer, answered by the AI.
say('c1', 'customer', 'Shop ơi còn áo không', at(-2, 10))
say('c1', 'ai', 'Dạ còn ạ', at(-2, 10, 1))
# Yesterday: c1 again (old customer), c2 and c3 new; the AI answers twice, the owner once; c3 waits for the owner.
say('c1', 'customer', 'Chị lấy 2 cái', at(-1, 9))
say('c1', 'ai', 'Dạ em lên đơn ạ', at(-1, 9, 1))
say('c2', 'customer', 'Giá bao nhiêu vậy', at(-1, 11))
say('c2', 'human', 'Dạ 250k ạ', at(-1, 11, 5))
cid3 = say('c3', 'customer', 'Có size L không shop', at(-1, 22))
say('c3', 'ai', 'Dạ có ạ', at(-1, 22, 1))
say('c3', 'customer', 'Gửi chị số tài khoản nhé', at(-1, 23))
conversations.set_order_draft(cid3, {'status': 'draft', 'fields': {}})
cid1 = conversations.conversation_id_of('zalo', 'acc1', 'c1')
conversations.set_order_draft(cid1, {'status': 'approved', 'fields': {}})
cid2 = conversations.conversation_id_of('zalo', 'acc1', 'c2')
conversations.set_order_draft(cid2, {'status': 'approved', 'pos': {'order_id': 'A1'}, 'fields': {}})

check(
    'draft counts: waiting, approved not pushed',
    conversations.order_draft_counts() == {'draft': 1, 'approved': 1},
    conversations.order_draft_counts(),
)
mr.wire(needs_you=lambda: 1)
data = mr.collect(TODAY_0705)
n, b = data['now'], data['before']
check('yesterday: 3 customers wrote, 2 new', n['chats'] == 3 and n['new_chats'] == 2, n)
check(
    'yesterday: 4 customer messages, 2 AI, 1 owner',
    n['customer'] == 4 and n['ai'] == 2 and n['human'] == 1,
    n,
)
check('day before: 1 customer, 1 new', b['chats'] == 1 and b['new_chats'] == 1, b)
check(
    'waiting now and drafts',
    data['needs_you'] == 1 and data['drafts'] == {'draft': 1, 'approved': 1},
    data,
)
text = mr.compose(data)
print(text)
check(
    'report names yesterday and compares with the day before',
    'Hôm qua' in text and 'hôm kia 1, +200%' in text,
    text,
)
check(
    'report lists waiting customers and drafts',
    '1 khách đang chờ' in text
    and '1 đơn nháp chờ bạn duyệt' in text
    and '1 đơn đã duyệt chưa đẩy sang POS' in text,
    text,
)
check('no em dash', '\u2014' not in text)
mr.wire(needs_you=lambda: 0)
quiet = mr.compose(dict(data, needs_you=0, drafts={'draft': 0, 'approved': 0}))
check('nobody waiting is said plainly', 'không khách nào đang chờ' in quiet, quiet)
check('same numbers say so', mr._vs(3, 3) == '(bằng hôm kia)' and mr._vs(2, 0) == '(hôm kia 0)')

# ---- 2. sending
sent = []


async def fake_notify(text, day):
    sent.append((text, day))


async def run_ticks():
    mr.wire(notify=None)
    r = await mr.send_now(TODAY_0705)
    check('no channel wired: says so', not r['ok'] and r['error'] == 'no_channel' and r['text'], r)
    mr.wire(notify=fake_notify)
    mr.save(on=False)
    D = 2  # a day the steps above never marked as sent
    check('off: tick sends nothing', await mr.tick(at(D, 7, 5)) is False and not sent)
    mr.save(on=True, at='07:00', now=at(D, 6, 0))
    check('not before the time', await mr.tick(at(D, 6, 59)) is False and not sent)
    check('sends at the time', await mr.tick(at(D, 7, 5)) is True and len(sent) == 1, sent)
    check('never twice the same day', await mr.tick(at(D, 7, 6)) is False and len(sent) == 1)
    check('the day is marked', mr.settings()['sent'] == at(D, 7, 5).date().isoformat())
    os.environ['NAOTA_MORNING_REPORT'] = '0'
    check('kill switch stops it', await mr.tick(at(D + 1, 7, 5)) is False and len(sent) == 1)
    os.environ.pop('NAOTA_MORNING_REPORT')
    check('next morning sends again', await mr.tick(at(D + 1, 7, 5)) is True and len(sent) == 2)
    r = await mr.send_now(TODAY_0705)
    check('Send now goes whatever the switch', r['ok'] and len(sent) == 3)


asyncio.run(run_ticks())


# ---- 4. wiring
def src(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


routes = src('server/routes/conversations.py')
check(
    'route pair declared before /conversations/{conv_id}',
    routes.index("'/conversations/morning-report'")
    < routes.index("@router.get('/conversations/{conv_id}')"),
)
check(
    'startup wires notify and starts',
    re.search(r'morning_report\.wire\(\s*notify=', src('server/main.py'))
    and 'morning_report.start()' in src('server/main.py'),
)
js = src('dashboard/inbox-stats.js')
check(
    'Stats tab draws the switch and loads it, the explanation behind (i)',
    "esc(t('ib.mr_info'))" in js
    and 'tip.body(explanation)' in js
    and 'morningHtml' in js
    and 'loadMorning()' in js
    and 'st-mr-box' in js,
)
VI = json.loads(src('dashboard/i18n/vi.json'))
EN = json.loads(src('dashboard/i18n/en.json'))
keys = [k for k in VI if k.startswith('ib.st_mr_')] + ['ib.mr_info']
check('both languages', len(keys) >= 8 and all(k in EN for k in keys), keys)
check('English writes AI without dots', all('A.I.' not in EN[k] for k in keys))
check('no em dash in the strings', all('\u2014' not in VI[k] + EN[k] for k in keys))

print()
if fails:
    print(f'{len(fails)} FAIL: ' + ', '.join(fails))
    sys.exit(1)
print('all ok')
