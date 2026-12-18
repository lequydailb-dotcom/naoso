"""A reply too long for one personal-Zalo message is split into several messages.

    python tests/run.py zalo_tin_dai      (offline)

The recurring bug: `gui` pushed the whole reply into a single `zalo_send_message` call, Zalo
rejects anything around 2000 characters, and the customer received nothing at all.

Four things are guarded here; lose any one and the bug comes back in another shape:
1. Splits fall where a reader would pause (paragraph, sentence), never inside a word or a link.
2. Every piece is sent, in order, and sending stops at the first piece that fails.
3. EACH piece is remembered as the bot's own echo, otherwise the read loop takes it for the
   owner typing by hand and the bot goes quiet for 10 minutes.
4. In a group the person being answered is tagged only once.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-dai-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


def letters_only(text):
    """Drop all whitespace so a split can be compared with the original character for character."""
    return ''.join(text.split())


def within_limit(pieces):
    return all(len(piece) <= zp.TIN_TOI_DA for piece in pieces)


SHORT_GREETING = 'Dạ em chào anh ạ'
PARAGRAPHS = [
    'Đoạn ' + str(i) + '. ' + 'Nước mắm nhĩ cá cơm ủ chượp mười hai tháng. ' * 12 for i in range(6)
]
LONG_REPLY = '\n\n'.join(PARAGRAPHS)

# ------------------------------------------------------------
# Part 1: where the text is cut
# ------------------------------------------------------------
check('a short reply stays a single message', zp.cat_tin(SHORT_GREETING) == [SHORT_GREETING])
check('a blank reply yields no pieces', zp.cat_tin('   ') == [])

pieces = zp.cat_tin(LONG_REPLY)
check('a long reply is split into several pieces', len(pieces) > 1, len(pieces))
check('no piece exceeds the limit', within_limit(pieces), [len(p) for p in pieces])
check(
    'joining the pieces loses no character',
    letters_only(LONG_REPLY) == letters_only(''.join(pieces)),
)
check(
    'cuts fall at paragraph ends when there are any',
    all(p.rstrip().endswith('.') for p in pieces[:-1]),
    [p[-20:] for p in pieces],
)

one_line = (
    'Giá sỉ áp dụng từ 100 chai trở lên, giao toàn quốc trong ba ngày làm việc ' * 40
).strip()
pieces = zp.cat_tin(one_line)
check(
    'with no line breaks the cut lands on a space, never mid-word',
    within_limit(pieces)
    and all(not p.endswith('ngà') for p in pieces)
    and letters_only(one_line) == letters_only(''.join(pieces)),
)

link = 'https://shop.example.vn/san-pham/nuoc-mam-nhi-ca-com?utm_source=zalo&utm_campaign=thang10'
pieces = zp.cat_tin(('Anh xem thêm ở đây nhé ' + link + ' ') * 30)
check(
    'CANARY: no link is split in two',
    sum(p.count(link) for p in pieces) == 30,
    [p[-60:] for p in pieces],
)

unbroken_length = zp.TIN_TOI_DA * 2 + 10
pieces = zp.cat_tin('x' * unbroken_length)
check(
    'a run with no spaces is hard-cut and still respects the limit',
    within_limit(pieces) and sum(len(p) for p in pieces) == unbroken_length,
)

# ------------------------------------------------------------
# Part 2: sending the pieces
# ------------------------------------------------------------
sent = []
reject_call_number = 0  # 0 means every send succeeds


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        sent.append(dict(args))
        if reject_call_number and len(sent) == reject_call_number:
            return {'success': False, 'error': 'Zalo từ chối'}
        return {'success': True}
    return {}


zc._ket_noi = lambda: [{'id': 'zalo-1', 'label': 'Zalo', 'connector_id': 'zalo'}]
zc._goi = fake_mcp
zp.NGHI_GIUA_DOAN = 0
ACCOUNT = {'id': 'zalo-1'}


def send(chat_id, text, *extra):
    sent.clear()
    return asyncio.run(zp.gui(ACCOUNT, chat_id, text, *extra))


expected_pieces = zp.cat_tin(LONG_REPLY)
ok, error = send('u1', LONG_REPLY)
check('long reply: delivered', ok and not error, error)
check(
    'long reply: one call per piece, all of them',
    len(sent) == len(expected_pieces),
    len(sent),
)
check('long reply: in the right order', [a['text'] for a in sent] == expected_pieces)
check('long reply: no call exceeds the limit', within_limit([a['text'] for a in sent]))

# Echo memory: the caller (Transport._gui, the Inbox) only records the WHOLE reply. Each piece
# comes back through the read loop as its own message, and any piece not recognised looks like
# the owner typing by hand.
zc._DA_GUI.clear()
zc.ghi_da_gui('zalo-1', 'u2', LONG_REPLY)  # exactly what Transport._gui does before calling gui
send('u2', LONG_REPLY)
check(
    'CANARY: every piece read back is recognised as the bot echoing itself',
    all(zc._la_tieng_vong('zalo-1', 'u2', a['text']) for a in sent),
)

send('u3', SHORT_GREETING)
check(
    'short reply: still one call as before',
    len(sent) == 1 and sent[0]['text'] == SHORT_GREETING,
)

reject_call_number = 2
ok, error = send('u4', LONG_REPLY)
reject_call_number = 0
check('a failed piece stops the rest from being sent', not ok and len(sent) == 2, len(sent))
check('the error names which piece failed', '2/' in error, error)

# ------------------------------------------------------------
# Part 3: in a group only the first piece tags the person
# ------------------------------------------------------------
mentions = []


async def record_mention(conn, chat_id, text, mention, styles=()):
    mentions.append(mention)
    return None  # fall back to a plain send; we only care who was tagged


real_send_tagged = zp._send_tagged
zp._send_tagged = record_mention
try:
    send('g1', LONG_REPLY, 'group', {'uid': '123', 'name': 'Lan'})
finally:
    zp._send_tagged = real_send_tagged
check(
    'group: the person answered is tagged on the first piece only',
    mentions
    and mentions[0] == {'uid': '123', 'name': 'Lan'}
    and all(m is None for m in mentions[1:]),
    mentions,
)
check('group: every piece is still sent', len(sent) == len(expected_pieces))

print()
if failures:
    print(f'{len(failures)} FAIL: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
