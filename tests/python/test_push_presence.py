"""A chat the owner is reading on one device does not ring any other device.

"Every answer buzzes the phone while I am reading it on the computer." sw.js can
only see the tabs on its own device, so every tab now tells the server which chat
it is showing (push.js -> POST /push/presence), and a push for that chat is
skipped on every device for as long as a recent report says the owner has it open.

    python tests/run.py push_presence"""

import asyncio
import os
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-presence-')

import push_presence as P  # noqa: E402
import webpush  # noqa: E402

failures = []


def expect(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + (f'  [{note}]' if note and not passed else ''))
    if not passed:
        failures.append(label)


# ---- The presence table ----
P.reset()
expect('nobody reads anything at start', not P.watching('s1'))
expect('an empty tab id is refused', not P.report('', 's1', True))
P.report('pc', 's1', True, now=1000)
expect('the computer reads s1', P.watching('s1', now=1010))
expect('another chat is not being read', not P.watching('s2', now=1010))
expect('an empty chat id is never read', not P.watching('', now=1010))
expect('a stale report no longer counts', not P.watching('s1', now=1000 + P.FRESH_S + 1))
P.report('pc', 's1', False, now=1020)
expect('hiding the tab ends it at once', not P.watching('s1', now=1021))
P.report('pc', 's1', True, now=1030)
P.report('phone', 's1', False, now=1031)
expect('one active tab is enough', P.watching('s1', now=1032))
P.report('pc', 's2', True, now=1040)
expect(
    'switching chats moves the reading',
    P.watching('s2', now=1041) and not P.watching('s1', now=1041),
)
P.reset()
for tab_number in range(P.MAX_TABS + 50):
    P.report(f't{tab_number}', 's', True, now=2000 + tab_number * 0.001)
expect('the table stays bounded', len(P._TABS) <= P.MAX_TABS, len(P._TABS))

# ---- webpush stays silent on every device while the chat is open ----
pushed_payloads = []
webpush.danh_sach_sub = lambda: [
    {'endpoint': 'https://fcm.googleapis.com/x', 'p256dh': 'k', 'auth': 'a'}
]


def capture_then_stop(payload, *_rest):
    """Stand-in for encryption: remember the payload, then stop before any network call."""
    pushed_payloads.append(payload.decode('utf-8'))
    raise RuntimeError('stop before the network')


webpush.ma_hoa = capture_then_stop


def push_chat_answer(session_id):
    return asyncio.run(
        webpush.gui_het(
            'Naota',
            'hi',
            f'/?mo_phien={session_id}',
            tag='t',
            quiet_if_visible=True,
            session_id=session_id,
        )
    )


P.reset()
P.report('pc', 's1', True)
result = push_chat_answer('s1')
expect(
    'an answer in the chat being read pushes nowhere',
    not pushed_payloads and result == (0, 0, []),
    (pushed_payloads, result),
)
push_chat_answer('s2')
expect('an answer in another chat still pushes', len(pushed_payloads) == 1, pushed_payloads)
pushed_payloads.clear()
asyncio.run(webpush.gui_het('Naota', 'job done', '/?mo_thu=1', tag='t'))
expect(
    'an ordinary notice (job, reminder) still pushes', len(pushed_payloads) == 1, pushed_payloads
)
pushed_payloads.clear()
P.report('pc', 's1', False)
push_chat_answer('s1')
expect('once the owner leaves, the answer rings again', len(pushed_payloads) == 1, pushed_payloads)

# ---- Wiring in the dashboard and the server ----
push_js = (ROOT / 'dashboard' / 'push.js').read_text(encoding='utf-8')
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
expect('the tab reports presence', '/push/presence' in push_js and 'TAB_ID' in push_js)
expect(
    'the tab says inactive when hidden',
    'visibilitychange' in push_js and 'sendBeacon' in push_js,
)
expect('server has the endpoint', '@app.post("/push/presence")' in main_src)
expect(
    'a long turn files no bell copy while read',
    'if push_presence.watching(conv_sid):' in main_src,
)

if failures:
    print(f'\nFAIL - test_push_presence: {len(failures)}: {", ".join(failures)}')
    raise SystemExit(1)
print('\nOK - test_push_presence: all pass')
