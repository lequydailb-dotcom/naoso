"""End-to-end encrypted personal Zalo chats show a plain sentence instead of ciphertext (`zalo_e2ee`).

    python tests/run.py zalo_e2ee      (no network)

After a Zalo account was signed into Naota, one private chat displayed lines such as
"AzMo6XoI..." in place of every message, old or new. That chat has Zalo's end-to-end encryption
switched on; naota-zalo signs in the way Zalo Web does and never receives the keys, so only the
Zalo app can read it. Covered here:
1. The detector recognises a Signal-protocol ciphertext (one taken from the report) and nothing
   ordinary.
2. The inbox event carries the sentence and an `e2ee` flag, and so does a quote of such a message.
3. Such a message is never given to the bot (it used to be, and was read as the customer asking
   for A.I.).
4. Rows saved before the fix are relabelled once at start-up, including the chat list's last line.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import base64
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-e2ee-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import zalo_e2ee  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402

failures = []


def check(name, cond, extra=''):
    suffix = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


# Taken from the owner's screenshot: a PreKeySignalMessage (03, version 0x33, protobuf field 5).
REPORTED_CIPHERTEXT = (
    'AzMo6XoI2Qow1goSlQVA+XAu8TEhg5qqAYbJZXwzy0ODJJ4baChPvHACAUibBBohBeBsWEnwsulAeMsZXVEt5sMWVjwhpo+m1T594NEkmYx1'
    'lllzCiEF0FBcy5t+Bbb8s2yjY26JC3QlUoclgbu0u2zB6qAcQ10QAhgAIiCfX1GSQJkK400fu/rEO0gjhpxcWBZzs6cESVhGujBRPuuMxcgfEYIK'
)
# A SignalMessage with no type byte: version 0x33 followed by field 1 (the ratchet key).
BARE_SIGNAL_MESSAGE = base64.b64encode(bytes([0x33, 0x0A, 0x21]) + bytes(range(70))).decode()
PLACEHOLDER = zalo_e2ee.placeholder()

# ------------------------------------------------------------
# 1. Detection
# ------------------------------------------------------------
is_ciphertext = zalo_e2ee.is_ciphertext
SHOULD_DETECT = [
    ('the reported line is ciphertext', REPORTED_CIPHERTEXT),
    ('so is it with surrounding whitespace', '  ' + REPORTED_CIPHERTEXT + '\n'),
    ('so is a Signal message without the type byte', BARE_SIGNAL_MESSAGE),
]
SHOULD_IGNORE = [
    ('ordinary text is not', 'Chào shop, còn nước mắm 500ml không ạ?'),
    ('one long word is not', 'a' * 120),
    (
        'unrelated base64 is not',
        base64.b64encode(b'hello world, this is a plain file' * 3).decode(),
    ),
    ('a link is not', 'https://example.com/' + 'x' * 80),
    ('a short slice is not', REPORTED_CIPHERTEXT[:40]),
]
for label, text in SHOULD_DETECT:
    check(label, is_ciphertext(text))
for label, text in SHOULD_IGNORE:
    check(label, not is_ciphertext(text))
check('empty input is not', not is_ciphertext('') and not is_ciphertext(None))
check(
    'the sentence contains no long dash',
    '\u2014' not in PLACEHOLDER and '\u2013' not in PLACEHOLDER,
)

# ------------------------------------------------------------
# 2. The inbox event
# ------------------------------------------------------------
ACCOUNT = {'id': 'zalo-1', 'label': 'Kim Khí'}
THREAD_NAMES = {'u1': {'name': 'Lan', 'type': 'dm'}}


def raw_message(text, message_id='m1', **extra):
    message = {
        'msgId': message_id,
        'threadId': 'u1',
        'threadType': 'dm',
        'senderId': 'u-khach',
        'senderName': 'Lan',
        'isSelf': False,
        'text': text,
        'timestamp': 1_795_000_000_000,
        'type': 'text',
    }
    message.update(extra)
    return message


def normalise(message):
    return zc.chuan_hoa_tin(ACCOUNT, message, THREAD_NAMES)


encrypted_event = normalise(raw_message(REPORTED_CIPHERTEXT))
check(
    'the event shows the sentence',
    encrypted_event['text'] == PLACEHOLDER,
    encrypted_event['text'][:40],
)
check('and carries the e2ee flag', (encrypted_event.get('metadata') or {}).get('e2ee') is True)
check("it still counts as the customer's message", encrypted_event['sender_type'] == 'customer')
plain_event = normalise(raw_message('Em lấy 2 chai nhé', message_id='m2'))
check(
    'an ordinary message is untouched',
    plain_event['text'] == 'Em lấy 2 chai nhé' and 'e2ee' not in plain_event['metadata'],
)
quoting_event = normalise(
    raw_message(
        'Dạ vâng',
        message_id='m3',
        replyTo={'senderId': 'u-khach', 'text': REPORTED_CIPHERTEXT, 'msgId': 'm1'},
    )
)
check(
    'quoting an encrypted message shows the sentence',
    quoting_event['metadata']['replyTo']['text'] == PLACEHOLDER
    and quoting_event['text'] == 'Dạ vâng',
)

# ------------------------------------------------------------
# 3. Never handed to the bot
# ------------------------------------------------------------
bot_runs = []
zc._chay = lambda transport, event: bot_runs.append(event)
zc._cho_cua = lambda transport, thread: 0
zc._BOTS['zalo-1'] = object()
zc._giao_cho_bot(ACCOUNT, encrypted_event)
check('the bot does not receive the encrypted message', bot_runs == [])
zc._giao_cho_bot(ACCOUNT, plain_event)
check('the bot still receives an ordinary one', len(bot_runs) == 1)
zc._BOTS.pop('zalo-1', None)

# ------------------------------------------------------------
# 4. Rows saved before the fix
# ------------------------------------------------------------
conversations.ghi_su_kien(
    dict(plain_event, text=REPORTED_CIPHERTEXT, external_message_id='old-1', metadata={})
)
conversations.ghi_su_kien(
    dict(plain_event, external_chat_id='u2', external_message_id='ok-1', text='Shop ơi')
)
conversations.ghi_su_kien(
    dict(
        plain_event,
        channel='telegram',
        account_id='tg-1',
        external_chat_id='t1',
        external_message_id='t-1',
        text=REPORTED_CIPHERTEXT,
    )
)

# A failure part-way through must roll everything back and keep the shared connection usable.
real_detector = zalo_e2ee.is_ciphertext
detector_calls = 0


def detector_that_breaks_after_one(text):
    global detector_calls
    detector_calls += 1
    if detector_calls > 1:
        raise OSError('disk full')
    return real_detector(text)


zalo_e2ee.is_ciphertext = detector_that_breaks_after_one
try:
    failed_run = conversations.relabel_e2ee()
finally:
    zalo_e2ee.is_ciphertext = real_detector

db = conversations._conn()


def stored_text(message_id):
    return db.execute(
        'SELECT text FROM messages WHERE external_message_id=?', (message_id,)
    ).fetchone()['text']


check(
    'a failed run changes nothing',
    failed_run['messages'] == 0 and stored_text('old-1') == REPORTED_CIPHERTEXT,
)
check('and leaves no transaction open', not db.in_transaction)
written_after = conversations.ghi_su_kien(
    dict(plain_event, external_chat_id='u3', external_message_id='after-1', text='Còn hàng không')
)
check('the inbox can still write afterwards', written_after.get('ok') is True)

first_run = conversations.relabel_e2ee()
check(
    'one stored message is relabelled',
    first_run['messages'] == 1 and first_run['chats'] == 1,
    first_run,
)
relabelled = db.execute(
    "SELECT text, metadata_json FROM messages WHERE external_message_id='old-1'"
).fetchone()
check('its text is now the sentence', relabelled['text'] == PLACEHOLDER)
check(
    'and it is flagged', '"e2ee": true' in relabelled['metadata_json'], relabelled['metadata_json']
)
chat_row = db.execute(
    "SELECT last_message FROM conversations WHERE external_chat_id='u1'"
).fetchone()
check(
    "the chat list's last line too",
    chat_row['last_message'] == PLACEHOLDER,
    chat_row['last_message'][:40],
)
check('another channel is left alone', stored_text('t-1') == REPORTED_CIPHERTEXT)
check('an ordinary message is left alone', stored_text('ok-1') == 'Shop ơi')
check('it runs only once', conversations.relabel_e2ee().get('done_before') is True)

print()
if failures:
    print(f'{len(failures)} FAIL: {failures}')
    sys.exit(1)
print('all ok')
