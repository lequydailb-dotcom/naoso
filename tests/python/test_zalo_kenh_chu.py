"""The OWNER's Zalo channel: pairing, routing notices home, and the scheduling readiness check.

    python tests/python/test_zalo_kenh_chu.py

Runs without pytest and never touches the network.

The two spots most worth guarding are both places where copying Telegram's habits would be WRONG:

  1. **An empty allow list means NOBODY is allowed yet**, not "everyone". On Telegram an empty
     box means open to all, with a warning not to leave it empty, because a Telegram user can
     look up their own id with @userinfobot and fill it in BEFORE switching on. Zalo has no such
     tool, so the intended flow is to switch the bot on with the box EMPTY and then message it.
     If empty meant open, the very flow the UI teaches would produce a bot that any stranger
     could use to reach the owner's brain.
  2. **Work handed out FROM Zalo must report back TO Zalo.** Without the `zalo:` prefix the
     result lands in the owner's Telegram: the person who asked never sees it, and on a machine
     with no Telegram it simply vanishes.

See zalo-bot-spec.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import contextlib
import sys
import time
from pathlib import Path

import config as cfgmod
import main

failures = []


def check(name, condition, detail=''):
    suffix = f'  [{detail!r}]' if detail and not condition else ''
    print(('ok   ' if condition else 'FAIL ') + name + suffix)
    if not condition:
        failures.append(name)


real_read_settings = cfgmod.read_settings


def fake_zalo_settings(**zalo_fields):
    """Point read_settings at a stub so the machine's real settings.json is never touched."""
    zalo_block = {'enabled': False, 'token': '', 'chat_id': ''}
    zalo_block.update(zalo_fields)
    main.cfgmod.read_settings = lambda: {'zalo_bot': zalo_block, 'telegram': {}}
    return zalo_block


@contextlib.contextmanager
def replaced(name, stand_in):
    """Temporarily swap one attribute of `main`."""
    original = getattr(main, name)
    setattr(main, name, stand_in)
    try:
        yield
    finally:
        setattr(main, name, original)


pending = main._ZALO_CHO
pending.clear()
OWNER_ID = '6ede9afa66b88fe6d6a9'
owner = {'chat_id': OWNER_ID, 'user_name': 'Ted'}

# ---- 1. The pairing gate fails closed ----

fake_zalo_settings(enabled=True, token='t', chat_id='')
first = main._zalo_precheck('chào', owner)
check('an EMPTY list still blocks a stranger (fail-closed, unlike Telegram)', first is not None)
check(
    'and hands out a pairing code the owner can match',
    'Mã ghép nối' in (first or {}).get('reply', ''),
    first,
)
check(
    'the person is queued with their REAL name',
    any(entry.get('ten') == 'Ted' for entry in pending.values()),
    pending,
)

second = main._zalo_precheck('alo', owner)
check('messaging again is still BLOCKED', second is not None)
check(
    'but SILENTLY, without repeating the refusal (no flooding by strangers)',
    (second or {}).get('reply', '') == '',
    second,
)
check(
    'the message count goes up so the owner can see it',
    any(entry.get('lan', 0) >= 2 for entry in pending.values()),
)

fake_zalo_settings(enabled=True, token='t', chat_id=OWNER_ID)
check('an allowed id goes straight through, no queue', main._zalo_precheck('chào', owner) is None)
check(
    'SOMEONE ELSE is still blocked',
    main._zalo_precheck('hi', {'chat_id': 'khac', 'user_name': 'Lạ'}) is not None,
)

# ---- 2. The queue is capped and entries expire: the inbox is open to strangers ----

pending.clear()
fake_zalo_settings(enabled=True, token='t', chat_id='')
for i in range(main._ZALO_CHO_MAX + 15):
    main._zalo_precheck('x', {'chat_id': f'id{i}', 'user_name': f'N{i}'})
check('the queue never grows past its cap', len(pending) <= main._ZALO_CHO_MAX, len(pending))

pending.clear()
main._zalo_precheck('x', {'chat_id': 'cu', 'user_name': 'Cũ'})
pending['cu']['ts'] = time.time() - main._ZALO_CHO_TTL - 10
main._zalo_don_cho()
check('an expired entry drops out by itself', 'cu' not in pending)

# ---- 3. The turn wrapper adds the prefix WITHOUT altering the transport's meta ----

answer_call = {}


async def recording_answer(text, meta=None, progress=None, channel='telegram', bot=None):
    answer_call.update({'meta': meta, 'channel': channel})
    return {'text': 'ok'}


with replaced('_tg_answer', recording_answer):
    transport_meta = {'chat_id': 'abc123', 'user_name': 'Ted'}
    asyncio.run(main._zalo_answer('hỏi', transport_meta))
    check(
        'the core receives the PREFIXED chat_id (session key + owner_chat)',
        answer_call['meta']['chat_id'] == 'zalo:abc123',
        answer_call['meta'],
    )
    check('the channel label is zalo', answer_call['channel'] == 'zalo', answer_call['channel'])
    # The transport uses this very dict to know where to reply. Editing it in place would make
    # the bot post to a chat_id that does not exist, and only the other end would notice.
    check(
        "the transport's meta dict is NOT modified",
        transport_meta['chat_id'] == 'abc123',
        transport_meta,
    )

# ---- 4. Notices are routed by prefix ----

zalo_outbox = []


async def recording_zalo_send(chat_id, text):
    zalo_outbox.append((chat_id, text))
    return True, ''


def last_recipient_is(chat_id):
    return zalo_outbox and zalo_outbox[-1][0] == chat_id


with replaced('_zalo_send_to', recording_zalo_send):
    ok, err = asyncio.run(main._notify_owner('zalo:abc123', 'kết quả'))
    check(
        '_notify_owner: a zalo prefix goes out through the Zalo bot', ok and zalo_outbox, (ok, err)
    )
    check(
        "and the prefix is STRIPPED first (the real id, no 'zalo:')",
        last_recipient_is('abc123'),
        zalo_outbox[-1:],
    )
    zalo_outbox.clear()
    asyncio.run(main._tg_send_to('zalo:abc123', 'nhắc hẹn'))
    check(
        '_tg_send_to: a reminder set from Zalo also comes back to Zalo',
        last_recipient_is('abc123'),
        zalo_outbox[-1:],
    )

# ---- 5. The outside-channel check counts Zalo the same as Telegram ----
#
# Up to 0.48.x this was a GATE: with no channel wired, `_notify_ready` refused to create a
# reminder because its result would have nowhere to go. The inbox now always receives, so the
# gate is fully open and the Telegram/Zalo inspection moved to `_kenh_con_thieu`, which only
# DISPLAYS "no route to the phone yet" and blocks nothing.
#
# The original intent still holds: someone who wired only Zalo must not count as "no channel".

main.cfgmod.read_settings = lambda: {'telegram': {}, 'zalo_bot': {}}
has_outside, reason = main._kenh_con_thieu()
check('no channel wired -> reported as missing', not has_outside and reason, (has_outside, reason))
check(
    'the reason names BOTH channels, not just Telegram',
    'Telegram' in reason and 'Zalo' in reason,
    reason,
)
ready, _ = main._notify_ready()
check(
    'yet creating a reminder is NO longer blocked (the inbox always receives)', ready is True, ready
)

main.cfgmod.read_settings = lambda: {
    'telegram': {},
    'zalo_bot': {'enabled': True, 'token': 't', 'chat_id': 'abc'},
}
has_outside, reason = main._kenh_con_thieu()
check(
    'Zalo alone (no Telegram) is ENOUGH, nothing reported missing',
    has_outside,
    (has_outside, reason),
)

main.cfgmod.read_settings = real_read_settings

# ---- 6. Settings: a block of its own, with the token encrypted ----

defaults = cfgmod._DEFAULT
check('settings have a zalo_bot block', 'zalo_bot' in defaults, list(defaults)[:6])
check('OFF by default', defaults['zalo_bot']['enabled'] is False)
check(
    'the zalo token is in the encrypted-at-rest field list',
    'zalo_bot.token' in cfgmod._SECRET_PATHS,
    cfgmod._SECRET_PATHS,
)

# ---- 7. The channel context block is HONEST about Zalo's limits ----

import channel_context

context_block = channel_context.build_channel_block(
    'zalo',
    {'chat_id': 'zalo:abc', 'user_name': 'Ted', 'chat_type': 'private'},
    port=7777,
    brain_root='/b',
)
CONTEXT_EXPECTATIONS = [
    ('identifies the source correctly', 'Source of this message: Zalo'),
    (
        'states documents CANNOT be sent yet, so Naota makes no empty promise',
        'NO API for sending documents yet',
    ),
    ("forbids saying 'I've sent the file'", 'NEVER say "I\'ve sent the file"'),
    ('mentions the 2000-character limit', '2000 CHARACTERS'),
    ('says to keep the zalo: prefix when queuing background work', 'zalo:'),
    ('does not teach markdown tables', 'do not use tables'),
]
for label, phrase in CONTEXT_EXPECTATIONS:
    check(label, phrase in context_block)

# Scan ONLY the Zalo section of main.py, not the whole file: main.py rightly carries a regex
# that RECOGNISES dashes others typed into the memory index. CLAUDE.md bans WRITING an em dash,
# not detecting one.
main_source = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
zalo_section = main_source[
    main_source.index('# Kênh Zalo Bot của CHỦ') : main_source.index('def restart_telegram():')
]
check('the Zalo section has no em dash (CLAUDE.md rule)', '\u2014' not in zalo_section)
check('the Zalo section really is new code, not empty', len(zalo_section) > 3000, len(zalo_section))


print()
if failures:
    print(f'{len(failures)} test ĐỎ: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test xanh.')
