"""Unread counts, newest-first ordering and muting for private chats with partner assistants.

What is covered:
- mute lengths: 1 hour, 4 hours, the next 08:00 in the owner's time zone, until switched back on,
  and off;
- a partner seen for the first time counts as already read; mark_read moves the mark;
- the session store activity query (partner replies after the read mark, the newest message from
  either side) and the per-channel unread counts behind the history dots;
- the routes exist and require login, and a muted partner's report lands in the inbox quietly.

Run:
    python tests/run.py agent_unread
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix='naota-agent-unread-')
os.environ['NAOTA_STATE_DIR'] = _TMP

import agent_notify as an  # noqa: E402
import sessions  # noqa: E402

fails = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        fails.append(name)


# --- Mute lengths ---
VIETNAM = timezone(timedelta(hours=7))


def vn_time(day, hour, minute=0):
    return datetime(2026, 10, day, hour, minute, tzinfo=VIETNAM)


early = vn_time(17, 6, 30)
late = vn_time(17, 21)
for label, choice, hours in (('1 hour', '1h', 1), ('4 hours', '4h', 4)):
    check(label, an.mute_until(choice, early) == (early + timedelta(hours=hours)).timestamp())
check('until 8:00 the same morning', an.mute_until('8am', early) == vn_time(17, 8).timestamp())
check(
    'until 8:00 the next morning after 8',
    an.mute_until('8am', late) == vn_time(18, 8).timestamp(),
)
check(
    'until turned back on',
    an.mute_until('forever', early) == an.MUTE_FOREVER and an.is_muted(an.MUTE_FOREVER),
)
check('off', an.mute_until('off', early) == 0 and not an.is_muted(0))
try:
    an.mute_until('1y', early)
except ValueError:
    check('unknown choice refused', True)
else:
    check('unknown choice refused', False)
check(
    'a past time is not muted',
    not an.is_muted(100.0, now_ts=200.0) and an.is_muted(300.0, now_ts=200.0),
)

# --- Read marks and mutes kept by AgentNotify, on a fake clock ---
fake_now = {'t': 1000.0}
notify = an.AgentNotify(lambda: Path(_TMP), clock=lambda: fake_now['t'])


def read_mark(partner):
    return notify.records('/b', [partner])[partner]['read_at']


first_seen = notify.records('/b', ['viet', 'doc'])
check(
    'first sight starts as read now',
    first_seen['viet']['read_at'] == 1000.0 and first_seen['doc']['muted_until'] == 0,
)
fake_now['t'] = 2000.0
check('a known partner keeps its read mark', read_mark('viet') == 1000.0)
notify.mark_read('/b', 'viet')
check('mark_read moves the mark', read_mark('viet') == 2000.0)
notify.set_mute('/b', 'doc', 2500.0)
check('muted until a time', notify.muted('/b', 'doc'))
fake_now['t'] = 3000.0
check('mute ends by itself', not notify.muted('/b', 'doc'))
check(
    'brains are kept apart',
    not notify.muted('/other', 'doc') and '|' in an.AgentNotify.key('/b', 'x'),
)

# --- Activity and unread counts in the session store ---
conv = sessions.SessionStore(Path(_TMP) / 'conv.db')


def new_chat(channel, brain='/b'):
    return conv.create_session(brain=brain, engine='cli', channel=channel)


asked_chat = new_chat('agent:viet')
draft_chat = new_chat('agent:viet')
elsewhere_chat = new_chat('agent:viet', brain='/c')
conv.append_message(asked_chat, 'user', 'viết giúp anh')
conv.append_message(asked_chat, 'assistant', 'đây ạ')
conv.append_message(draft_chat, 'assistant', 'bản 2')
conv.append_message(elsewhere_chat, 'assistant', 'brain khác')

activity = conv.agent_activity(['/b'], {'viet': 0, 'none': 0})
newest = activity['viet']['last_at']
check('partner messages across its chats are counted, this brain only', activity['viet']['n'] == 2)
check('newest message time', newest > 0 and activity['none'] == {'n': 0, 'last_at': 0.0})
check(
    'read mark hides older messages',
    conv.agent_activity(['/b'], {'viet': newest})['viet']['n'] == 0,
)
check(
    'count=False reads only the newest time',
    conv.agent_activity(['/b'], {'viet': 0}, count=False)['viet'] == {'n': 0, 'last_at': newest},
)


def unread(**options):
    return conv.channel_unread(['/b'], **options)


# A row's count adds up each chat's own read mark, the same marks that drive the history dots.
check(
    "unread per channel from each chat's read mark",
    unread() == {'agent:viet': {'chats': 2, 'n': 2}},
)
conv.mark_read(asked_chat)
check(
    "reading ONE chat leaves the other chat's dot and count",
    unread() == {'agent:viet': {'chats': 1, 'n': 1}},
)
check('the chat open on screen is skipped', unread(skip=[draft_chat]) == {})

workflow_chat = new_chat('workflow:bao-cao')
for step in ('xong bước 1', 'xong bước 2'):
    conv.append_message(workflow_chat, 'assistant', step)
check('workflow chats are counted too', unread().get('workflow:bao-cao') == {'chats': 1, 'n': 2})
conv.archive(workflow_chat)
check('archived chats are left out', 'workflow:bao-cao' not in unread())

coding_chat = new_chat('coding:repo')
conv.append_message(coding_chat, 'assistant', 'x')
check('only the asked prefixes', 'coding:repo' not in unread())

chatty_chat = new_chat('agent:dai')
for index in range(5):
    conv.append_message(chatty_chat, 'assistant', f'tin {index}')
check('replies capped', unread(cap=3)['agent:dai'] == {'chats': 1, 'n': 3})
conv.mark_unread(asked_chat)
check(
    'mark as unread brings the chat back into the count',
    unread()['agent:viet']['chats'] == 2,
)

# --- Routes and the quiet inbox in main ---
import main as app_main  # noqa: E402
from _paths import moi_duong_dan  # noqa: E402

NOTIFY_ROUTES = ('/agents/unread', '/agents/opened', '/agents/mute')
registered = moi_duong_dan(app_main.app)
check('routes registered', set(NOTIFY_ROUTES) <= registered)
public_prefixes = app_main._AUTH_PUBLIC_PREFIX
check(
    'routes behind login',
    not any(route.startswith(prefix) for route in NOTIFY_ROUTES for prefix in public_prefixes),
)

brain_root = app_main._brain_key('brain')
app_main._AGENT_NOTIFY.set_mute(brain_root, 'viet', an.MUTE_FOREVER)


def is_partner_muted(channel):
    return app_main._partner_muted({'channel': channel, 'brain': 'brain'})


check("a muted partner's report is filed quietly", is_partner_muted('agent:viet'))
check(
    'other chats are never muted here',
    not is_partner_muted('web') and not is_partner_muted('agent:doc'),
)
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'the inbox step turns quiet for a muted partner',
    '_partner_muted(session):\n                    quiet = True' in main_source,
)
LONG_DASHES = '\u2013\u2014'
for module_file in ('agent_notify.py',):
    module_text = (SERVER / module_file).read_text(encoding='utf-8')
    check(
        f'no long dashes in {module_file}',
        not any(dash in module_text for dash in LONG_DASHES),
    )

print()
print('FAIL' if fails else 'PASS', f'({len(fails)} failed)')
raise SystemExit(1 if fails else 0)
