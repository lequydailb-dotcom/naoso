"""Morning report, part C (radar weapon 3): a copy to the owner's own Zalo, off unless ticked, never guessed.

    python tests/run.py morning_report_zalo      (no network, no model)

Guarded here:
  1. Settings: the Zalo box is off by default, saved on its own, kept when the other fields change.
  2. Target: only the one chat main.py names; "off", "none", "several" or nothing wired sends nothing and says why.
  3. Sending: box off sends no Zalo copy; box on sends the same text to the owner's chat; a Zalo failure never stops
     the bell and Telegram notice, and a failed notice never stops the Zalo copy.
  4. main.py's `_owner_zalo_target`: bot off, empty list, one id, several ids.
  5. Wiring: the route reads and saves the box, startup wires both helpers, the Stats tab draws the box, both
     languages, no em dash.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import asyncio
import json
import os
import re
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-morning-zalo-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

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


def src(rel):
    return open(os.path.join(ROOT, rel), encoding='utf-8').read()


# ---- 1. settings
check('Zalo box off by default', mr.settings()['zalo'] is False)
st = mr.save(zalo=True)
check('Zalo box saved', st['zalo'] is True)
st = mr.save(pos=True, at='08:30')
check(
    'Zalo box kept when other fields change',
    st['zalo'] is True and st['pos'] is True and st['at'] == '08:30',
)
st = mr.save(zalo=False)
check('Zalo box turned off', st['zalo'] is False and st['pos'] is True)
mr.save(pos=False)

# ---- 2. target
mr._deps['zalo_target'] = None
check(
    'nothing wired: not ready',
    mr.zalo_target() == ('', 'not_wired') and mr.zalo_status() == 'not_wired',
)
for why in ('off', 'none', 'several'):
    mr.wire(zalo_target=lambda why=why: ('', why))
    check(f'reason {why} passed through', mr.zalo_target() == ('', why) and mr.zalo_why(why))
mr.wire(zalo_target=lambda: ('', 'weird'))
check('an unknown reason counts as none', mr.zalo_status() == 'none')


def boom():
    raise RuntimeError('settings broken')


mr.wire(zalo_target=boom)
check('a broken target read is not ready, never a guess', mr.zalo_target() == ('', 'not_wired'))
mr.wire(zalo_target=lambda: (' abc123 ', ''))
check(
    'one id: ready',
    mr.zalo_target() == ('abc123', '') and mr.zalo_status() == '' and mr.zalo_why('') == '',
)

# ---- 3. sending
sent_zalo, sent_bell = [], []


async def fake_zalo(cid, text):
    sent_zalo.append((cid, text))
    return True, ''


async def fake_notify(text, day):
    sent_bell.append(text)


mr.wire(notify=fake_notify, zalo_send=fake_zalo)
r = asyncio.run(mr.send_now())
check(
    'box off: no Zalo copy',
    r['ok'] and r['zalo'] is None and not sent_zalo and len(sent_bell) == 1,
    r,
)

mr.save(zalo=True)
r = asyncio.run(mr.send_now())
check(
    "box on: same text to the owner's Zalo",
    r['ok']
    and r['zalo'] == {'sent': True, 'error': ''}
    and sent_zalo == [('abc123', sent_bell[-1])],
    (r, sent_zalo),
)

mr.wire(zalo_target=lambda: ('', 'several'))
sent_zalo.clear()
r = asyncio.run(mr.send_now())
check(
    'several ids: nothing sent to Zalo, reason given, bell still sent',
    r['ok']
    and not sent_zalo
    and r['zalo']['sent'] is False
    and r['zalo']['error'] == mr.zalo_why('several')
    and len(sent_bell) == 3,
    r,
)

mr.wire(zalo_target=lambda: ('abc123', ''))


async def zalo_fails(cid, text):
    return False, 'HTTP 401'


mr.wire(zalo_send=zalo_fails)
r = asyncio.run(mr.send_now())
check(
    'Zalo failure: bell still sent, the error kept',
    r['ok'] and r['zalo'] == {'sent': False, 'error': 'HTTP 401'} and len(sent_bell) == 4,
    r,
)


async def zalo_raises(cid, text):
    raise OSError('network down')


mr.wire(zalo_send=zalo_raises)
r = asyncio.run(mr.send_now())
check(
    'Zalo raising: caught, bell still sent',
    r['ok'] and r['zalo']['sent'] is False and 'network down' in r['zalo']['error'],
    r,
)


async def notify_fails(text, day):
    raise RuntimeError('bell broken')


sent_zalo.clear()
mr.wire(zalo_send=fake_zalo, notify=notify_fails)
r = asyncio.run(mr.send_now())
check(
    'bell failure: the Zalo copy still went',
    not r['ok'] and r['zalo']['sent'] is True and len(sent_zalo) == 1,
    r,
)
mr.save(zalo=False)

# ---- 4. main.py's _owner_zalo_target, run on its own source with a fake settings reader
main_src = src('server/main.py')
tree = ast.parse(main_src)
fn = next(
    (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_owner_zalo_target'),
    None,
)
check('main.py defines _owner_zalo_target', fn is not None)
if fn is not None:
    from telegram_bot import parse_chat_ids

    cfg = {}

    class _Cfg:
        @staticmethod
        def read_settings():
            return cfg

    ns = {'cfgmod': _Cfg, 'tg_parse_ids': parse_chat_ids}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'main_zalo', 'exec'), ns)
    target = ns['_owner_zalo_target']
    cfg['zalo_bot'] = {'enabled': False, 'token': 't', 'chat_id': 'a1'}
    check('bot off: off', target() == ('', 'off'))
    cfg['zalo_bot'] = {'enabled': True, 'token': '', 'chat_id': 'a1'}
    check('no token: off', target() == ('', 'off'))
    cfg['zalo_bot'] = {'enabled': True, 'token': 't', 'chat_id': ''}
    check('empty list: none', target() == ('', 'none'))
    cfg['zalo_bot'] = {'enabled': True, 'token': 't', 'chat_id': '6ede9afa66b88fe6d6a9'}
    check('one id: that id', target() == ('6ede9afa66b88fe6d6a9', ''))
    cfg['zalo_bot'] = {'enabled': True, 'token': 't', 'chat_id': 'a1, b2'}
    check('several ids: several, never the first', target() == ('', 'several'))

# ---- 5. wiring
check(
    'startup wires the Zalo helpers',
    re.search(r'zalo_target=_owner_zalo_target,\s*zalo_send=_zalo_send_to,?\s*\)', main_src) is not None,
)
routes = src('server/routes/conversations.py')
check(
    'route reads and saves the box',
    "zalo: str = Form('')" in routes
    and "'zalo_ready': not zalo_problem" in routes
    and 'zalo=_optional_switch(zalo)' in routes,
)
js = src('dashboard/inbox-stats.js')
check(
    'Stats tab draws the box, its explanation behind (i)',
    'st-mr-zalo-cb' in js and "esc(t('ib.mr_zalo_info'))" in js and 'zCb.onchange' in js,
)
VI = json.loads(src('dashboard/i18n/vi.json'))
EN = json.loads(src('dashboard/i18n/en.json'))
keys = [
    'ib.st_mr_zalo',
    'ib.st_mr_zalo_on',
    'ib.st_mr_zalo_off',
    'ib.st_mr_sent_zalo',
    'ib.st_mr_sent_nozalo',
    'ib.mr_zalo_info',
]
check(
    'both languages',
    all(k in VI and k in EN for k in keys),
    [k for k in keys if k not in VI or k not in EN],
)
check(
    'short labels stay under 100 characters',
    all(len(VI[k]) < 100 and len(EN[k]) < 100 for k in keys[:5]),
)
check(
    'no em dash',
    all('\u2014' not in VI.get(k, '') + EN.get(k, '') for k in keys)
    and '\u2014' not in src('server/morning_report.py'),
)

print()
if fails:
    print(f'{len(fails)} FAIL: ' + ', '.join(fails))
    sys.exit(1)
print('all ok')
