"""A Zalo bot reply is not shown as delivered just because the model produced text.

Run: python tests/python/test_zalo_delivery_receipt.py
Offline: nothing is sent to Zalo.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-receipt-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import chatbot_runtime  # noqa: E402
import channels.zalo_personal as zp  # noqa: E402

failed_labels = []


def check(label, ok):
    print(('ok   ' if ok else 'FAIL ') + label)
    if not ok:
        failed_labels.append(label)


BOT = {
    'id': 'bot_mika',
    'name': 'Mika',
    'channel': 'zalo_personal',
    'accounts': [{'id': 'zalo-test'}],
}
GROUP_TURN = {
    'account_id': 'zalo-test',
    '_kenh': 'zalo_personal',
    'chat_id': 'group-123',
    'chat_type': 'group',
    'user_id': 'alice',
    'user_name': 'Alice',
}
INBOX_SCRIPT = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')


def stored_message(message_id):
    conv = conversations.conversation_id_of('zalo_personal', 'zalo-test', 'group-123')
    rows = conversations.tin_nhan(conv, limit=50)
    return next((row for row in rows if row['id'] == message_id), None)


def record_reply(text='Dạ em kiểm tra rồi'):
    message_id = chatbot_runtime.record_bot_message(BOT, GROUP_TURN, text, zalo_sending=True)
    return message_id, stored_message(message_id)


def receipt(message_id):
    return (stored_message(message_id) or {}).get('metadata', {}).get('zalo_delivery', {})


def state_of(message_id):
    return receipt(message_id).get('state')


# The real Transport._gui runs; only the outside gateway (`zp.gui`) is swapped out.
transport = object.__new__(zp.Transport)
transport.conn_id = 'zalo-test'
transport.last_error = ''
transport.cfg_fn = lambda: BOT
original_gui = zp.gui


async def gateway_accepts(*_args, **_kwargs):
    return True, ''


async def gateway_refuses(*_args, **_kwargs):
    return False, 'Zalo refused: not a member'


async def gateway_times_out(*_args, **_kwargs):
    return False, 'không rõ tin có tag đã đi chưa (timeout)'


def send_through(message_id, gateway):
    zp.gui = gateway
    return asyncio.run(
        transport._gui(
            'group-123',
            'Dạ em kiểm tra rồi',
            'group',
            {'user_id': 'alice', 'user_name': 'Alice'},
            receipt_row=message_id,
        )
    )


def settled_outcomes(first_id):
    check('the fake gateway takes the message', send_through(first_id, gateway_accepts) is True)
    check(
        'accepted only means the gateway took it, NOT that anyone read it',
        state_of(first_id) == 'accepted',
    )
    check(
        'a settled send is not overwritten by a later failure',
        not conversations.set_zalo_delivery(first_id, 'failed', 'late error')
        and state_of(first_id) == 'accepted',
    )

    refused_id, _row = record_reply('Other answer')
    check(
        'the fake gateway turns the message down',
        send_through(refused_id, gateway_refuses) is False,
    )
    check(
        'the inbox shows the channel refusal',
        state_of(refused_id) == 'failed' and 'not a member' in receipt(refused_id).get('error', ''),
    )

    unsure_id, _row = record_reply('Uncertain answer')
    check(
        'an uncertain timeout is not retried on its own',
        send_through(unsure_id, gateway_times_out) is False,
    )
    check(
        'a timeout reads UNKNOWN, neither delivered nor safe to resend',
        state_of(unsure_id) == 'unknown',
    )


def cancel_reasons():
    cancelled_id, _row = record_reply('Superseded answer')
    check(
        'an outdated turn is cancelled without touching the gateway',
        conversations.set_zalo_delivery(cancelled_id, 'cancelled', reason='superseded'),
    )
    check('the inbox keeps the cancelled state', state_of(cancelled_id) == 'cancelled')
    check(
        'the reason is stored as a code the inbox translates, not as a sentence',
        receipt(cancelled_id).get('reason') == 'superseded'
        and receipt(cancelled_id).get('error') == '',
    )

    odd_id, _row = record_reply('Odd reason')
    conversations.set_zalo_delivery(
        odd_id, 'cancelled', reason='A sentence written in one language.'
    )
    check('an unknown reason is thrown away', receipt(odd_id).get('reason') == '')


def reason_codes_are_translated():
    # The transport hands over codes only, each one kept by the store and translated by the inbox.
    transport_source = (SERVER / 'channels' / 'zalo_personal.py').read_text(encoding='utf-8')
    codes = set(re.findall(r'_set_delivery\([^)]*reason=[\'"]([a-z_]+)[\'"]', transport_source))
    check(
        'the transport uses reason codes (%s)' % ', '.join(sorted(codes)),
        codes and codes <= set(conversations.ZALO_DELIVERY_REASONS),
    )
    check(
        'the transport stops writing English sentences into a receipt',
        not re.search(
            r'_set_delivery\((?:receipt_row|row), [\'"][a-z]+[\'"], [\'"][A-Z]', transport_source
        ),
    )
    for lang in ('vi', 'en'):
        catalog_path = ROOT / 'dashboard' / 'i18n' / f'{lang}.json'
        catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
        for code in conversations.ZALO_DELIVERY_REASONS + ('stale',):
            key = 'ht.zalo_why.' + code
            check(
                f"{lang}: reason '{code}' is worded and wired into the inbox",
                bool(catalog.get(key)) and key in INBOX_SCRIPT,
            )
        check(f'{lang}: no wording for a reply that went out', 'ht.zalo_accepted' not in catalog)
    check('an accepted reply gets no mark in the inbox', 'ht.zalo_accepted' not in INBOX_SCRIPT)


def uncertain_sends():
    # `gui` reports in either language; partial and timed-out sends count as uncertain.
    uncertain = zp.send_uncertain
    check(
        'a timeout is uncertain',
        uncertain('MCP call timed out') and uncertain('hết giờ chờ Zalo'),
    )
    check(
        'part 2 of 3 failing is uncertain, since part 1 went out',
        uncertain('part 2/3: Zalo refused') and uncertain('đoạn 2/3: Zalo từ chối'),
    )
    check(
        'part 1 failing with a clear refusal is a plain failure',
        not uncertain('part 1/3: Zalo refused') and not uncertain('đoạn 1/3: Zalo từ chối'),
    )
    check(
        "a refusal that just happens to contain 'part' is a plain failure",
        not uncertain('You are not part of this group'),
    )


def age_message(message_id, seconds):
    with conversations._lock:
        db = conversations._conn()
        db.execute('UPDATE messages SET created_at=created_at-? WHERE id=?', (seconds, message_id))
        db.commit()


def stuck_sending():
    # If the server stopped mid-send the transport never settles the row; it cannot say "sending" forever.
    stuck_id, _row = record_reply('Stuck answer')
    check('a new pending reply still shows as sending', state_of(stuck_id) == 'sending')
    age_message(stuck_id, conversations.ZALO_SENDING_STALE + 5)
    stale = receipt(stuck_id)
    check(
        "past ZALO_SENDING_STALE it shows as unknown with reason 'stale'",
        stale.get('state') == 'unknown' and stale.get('reason') == 'stale',
    )
    check(
        'a transport that settles afterwards still takes over',
        send_through(stuck_id, gateway_accepts) is True and state_of(stuck_id) == 'accepted',
    )


first_id, first_row = record_reply()
check(
    'the model output is stored as SENDING, not as delivered',
    first_id > 0 and first_row['metadata']['zalo_delivery']['state'] == 'sending',
)
check(
    'an unknown status cannot settle a receipt',
    not conversations.set_zalo_delivery(first_id, 'delivered_to_human'),
)

try:
    settled_outcomes(first_id)
    cancel_reasons()
    reason_codes_are_translated()
    uncertain_sends()
    stuck_sending()
finally:
    zp.gui = original_gui

telegram_event = conversations.ghi_su_kien(
    {
        'channel': 'telegram',
        'account_id': 'tg-test',
        'bot_id': 'bot_t',
        'external_chat_id': 'user',
        'chat_type': 'private',
        'sender_type': 'ai',
        'sender_name': 'Other',
        'text': 'hi',
        'metadata': {'zalo_delivery': {'state': 'sending'}},
    }
)
check(
    'a message from another channel cannot be settled',
    not conversations.set_zalo_delivery(telegram_event['message_id'], 'accepted'),
)

check(
    'the inbox draws receipts',
    'zalo_delivery' in INBOX_SCRIPT and 'RECEIPT_KEYS[zaloDelivery.state]' in INBOX_SCRIPT,
)
check(
    'polling refreshes metadata for messages already on screen', 'messages?limit=30' in INBOX_SCRIPT
)
check(
    'the extra request continues only while a reply in the refreshed window is pending',
    '_msgs.slice(-30).some(' in INBOX_SCRIPT,
)

if failed_labels:
    sys.exit(1)
print('ALL PASS')
