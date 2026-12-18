"""A finished dashboard answer may buzz the phone, except while the owner is reading that very chat (owner 2026-11-17).

The owner's wish: be told when an answer is done, but only after switching to another app, and
still be told when another chat in the dashboard is open. Setting the bell option
`push.turn_done` to "all" pushes on every turn; the service worker then asks the visible tab
which chat it is showing and keeps quiet only for that one.

    python tests/run.py turn_done_every
"""

import asyncio
import os
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tde-')

import turn_done_notice as N  # noqa: E402
import webpush  # noqa: E402

failures = []


def check(label, passed, detail=''):
    shown = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


def read_source(path):
    return path.read_text(encoding='utf-8')


# The setting itself.
check('off by default', not N.every_turn({}))
check("'long' keeps the old rule", not N.every_turn({'push': {'turn_done': 'long'}}))
check("'all' turns it on", N.every_turn({'push': {'turn_done': 'all'}}))

# The notification body is a single plain line.
markdown_answer = (
    '### Kết luận\n**Kiwi** là [trái cây](x.md) có [[Wiki|vitamin C]] cao.\n'
    '- ý 1\n```py\nprint(1)\n```'
)
flattened = N.push_text(markdown_answer)
check(
    'markdown stripped to one line',
    flattened == 'Kết luận Kiwi là trái cây có vitamin C cao. ý 1',
    flattened,
)
shortened = N.push_text('a ' * 500)
check(
    'a long answer is cut',
    len(shortened) <= N.PUSH_BODY and shortened.endswith('...'),
    len(shortened),
)
check('an empty answer gives nothing', N.push_text('  \n ') == '')

# The push names its chat so the service worker can tell chats apart. Encryption is the
# last step before the network, so the fake records the payload there and bails out.
payloads = []
webpush.danh_sach_sub = lambda: [
    {'endpoint': 'https://fcm.googleapis.com/x', 'p256dh': 'k', 'auth': 'a'}
]


def capture_then_stop(payload, *_rest):
    payloads.append(payload.decode('utf-8'))
    raise RuntimeError('stop before the network')


webpush.ma_hoa = capture_then_stop
asyncio.run(
    webpush.gui_het('Naota', 'hi', '/?mo_phien=s1', tag='t', quiet_if_visible=True, session_id='s1')
)
check(
    'payload carries the chat id',
    payloads and '"session_id": "s1"' in payloads[0] and '"quiet_if_visible": true' in payloads[0],
    payloads[:1],
)
payloads.clear()
asyncio.run(webpush.gui_het('Naota', 'hi', '/', tag='t'))
check(
    'an ordinary push carries no chat id',
    payloads and 'session_id' not in payloads[0],
    payloads[:1],
)

# The browser-side files and the server have to be wired up to match.
service_worker = read_source(ROOT / 'dashboard' / 'sw.js')
push_js = read_source(ROOT / 'dashboard' / 'push.js')
notifications_js = read_source(ROOT / 'dashboard' / 'notifications.js')
main_py = read_source(SERVER / 'main.py')
check(
    'sw asks the tab which chat it shows',
    'naota-which-session' in service_worker and 'd.session_id' in service_worker,
)
check('sw keeps the old rule for a tab that does not answer', 'sid === null' in service_worker)
check(
    'the tab answers with its chat',
    'naota-which-session' in push_js and 'NaotaSessions.current()' in push_js,
)
check(
    'a tap opens the chat',
    'mo_phien' in notifications_js and 'NaotaSessions.open(sid)' in notifications_js,
)
check(
    'the bell has the switch',
    'notificationPushEvery' in notifications_js and 'turn_done' in notifications_js,
)
check('server saves the switch', '["turn_done"] = "all" if' in main_py)
check(
    'a short turn pushes when the switch is on',
    'return _bao_luot_xong_ngan(conv_sid, answer)' in main_py,
)

if failures:
    print(f'\nFAIL - test_turn_done_every: {len(failures)}: {", ".join(failures)}')
    raise SystemExit(1)
print('\nOK - test_turn_done_every: all pass')
