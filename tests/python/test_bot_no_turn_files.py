"""A customer bot never sends the files its turn happened to write.

    python tests/run.py bot_no_turn_files      (NO network, fake MCP and CLI)

A bot turn at "full" (the whole bot, or one private chat raised by a per-chat exception, as the
owner's own chat with the bot usually is) runs the owner's engine path, which lists every file the
turn wrote or named (`channel_context.collect_turn_files`) so that the owner's Telegram receives
them. Before the fix that list reached the Zalo channel: three Zalo bots kept logging "Zalo send
failed ... (N images)" in the owner's full-level chat because Zalo refused the work log, the agent
file and the /tmp script that the turn had written. Had the turn written only images (a draft in
/tmp, a contract preview), they would have gone out, and on a bot at "full" for everyone, to
customers too."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-noturnfiles-')
os.environ['NAOTA_REPLY_POLICY_SHADOW'] = '1'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_images  # noqa: E402
import channel_context  # noqa: E402
import chatbot_log  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_personal_channel as zalo_mod  # noqa: E402

_failures = []


def record(name, passed, info=''):
    print(('ok   ' if passed else 'FAIL ') + name + ('' if passed else f'  [{str(info)[:300]}]'))
    if not passed:
        _failures.append(name)


BRAIN_DIR = Path(tempfile.mkdtemp(prefix='brain-noturnfiles-')).resolve()
(BRAIN_DIR / 'attachments').mkdir()
(BRAIN_DIR / 'agents').mkdir()
(BRAIN_DIR / 'attachments' / 'a.jpg').write_bytes(b'\xff\xd8\xff' + b'0' * 100)
(BRAIN_DIR / 'attachments' / 'draft.png').write_bytes(b'\x89PNG' + b'0' * 100)
(BRAIN_DIR / 'nhat-ky-thao-tac.md').write_text('work log', encoding='utf-8')
(BRAIN_DIR / 'agents' / 'sales.md').write_text('---\nname: sales\n---\n', encoding='utf-8')
(BRAIN_DIR / 'contract.doc').write_bytes(b'doc')
OUTSIDE_DIR = Path(tempfile.mkdtemp(prefix='tmp-noturnfiles-')).resolve()
(OUTSIDE_DIR / 'script.py').write_text('print(1)', encoding='utf-8')
(OUTSIDE_DIR / 'preview.jpg').write_bytes(b'\xff\xd8\xff' + b'0' * 100)
B = str(BRAIN_DIR)


def path_at(rel):
    return str((BRAIN_DIR / rel).resolve())


# What the owner's engine path gathers in the reported turn: brain files, a /tmp script and draft images.
WRITTEN_FILES = [
    path_at('nhat-ky-thao-tac.md'),
    path_at('agents/sales.md'),
    str(OUTSIDE_DIR / 'script.py'),
    path_at('contract.doc'),
    path_at('attachments/draft.png'),
    str(OUTSIDE_DIR / 'preview.jpg'),
]


out = {'text': 'Dạ', 'files': list(WRITTEN_FILES), 'canh_bao': 'x'}
# Part 1: drop_engine_files.
dropped_files = chatbot_runtime.drop_engine_files(out)
record('engine files are dropped', dropped_files['files'] == [], dropped_files)
record(
    'the rest of the answer is kept',
    dropped_files['text'] == 'Dạ' and dropped_files['canh_bao'] == 'x',
    dropped_files,
)
record("the engine's dict itself is not mutated", out['files'] == WRITTEN_FILES, out)
record(
    'a failed turn (a string) passes unchanged',
    chatbot_runtime.drop_engine_files('⚠ boom') == '⚠ boom',
)
plain = {'text': 'Dạ', 'files': []}
record(
    'an answer without files passes unchanged', chatbot_runtime.drop_engine_files(plain) is plain
)


# Part 2: the engine core of main.py (source text and `_tg_ket`).
src = (SERVER / 'main.py').read_text(encoding='utf-8')
core = src[src.index('async def _tg_answer_engine(') : src.index('async def _tg_help_text(')]

# Four branch functions (Codex, Claude Code, the API engines, and Antigravity CLI with Grok Build) reply through one
# helper, `_engine_reply`, which is the only place turn files are gathered.
record(
    'the engine core gathers turn files in one shared reply helper used by every branch',
    core.count('collect_turn_files(') == 1 and core.count('return _engine_reply(') == 4,
    (core.count('collect_turn_files('), core.count('return _engine_reply(')),
)
record(
    'CANARY: it never runs for a full-access bot',
    'if turn.bot_full:\n        files = []\n    else:\n        files = channel_context.collect_turn_files(' in core,
)

import main  # noqa: E402

owner = main._tg_ket('Dạ', ['a.jpg'])
record('owner channel: the files still ride along', owner['files'] == ['a.jpg'], owner)
customer = main._tg_ket('Dạ', ['a.jpg'], khach=True)
record('customer bot: `_tg_ket` carries no file at all', customer['files'] == [], customer)


# With no gathered file, an image embedded in the text stays there, so `bot_images.pick` can still send it.
reply = 'Dạ mẫu đây ạ ![Mẫu A](attachments/a.jpg)'
kept = channel_context.strip_attached_media(channel_context.strip_control_blocks(reply), [], B)
record(
    "a full-access bot's reply keeps its embedded image",
    '![Mẫu A](attachments/a.jpg)' in kept,
    kept,
)
text, picked = bot_images.pick(kept, B)
record(
    'and bot_images.pick sends exactly that image',
    [src_file['path'] for src_file in picked] == [path_at('attachments/a.jpg')],
    picked,
)


# Part 3: end to end on personal Zalo (fake MCP and CLI).
CONN = {'id': 'zalo-1', 'label': 'Shop', 'connector_id': 'zalo', 'env': {'HOME': '/state/zalo-1'}}
CUSTOMER_ID = '8880001'
OWNER_ID = 'u_owner'
SENT_LOG, INBOX_LOG, CLI_LOG, LEVEL_LOG = [], [], [], []
REPLY_BOX = {'text': '', 'files': []}


async def _fake_call(conn, tool, args):
    if tool == 'zalo_send_message':
        SENT_LOG.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {
            'threads': [
                {'threadId': CUSTOMER_ID, 'name': 'Khách A', 'type': 'user'},
                {'threadId': OWNER_ID, 'name': 'Chủ shop', 'type': 'user'},
            ]
        }
    if tool == 'zalo_get_messages':
        msgs = list(INBOX_LOG)
        INBOX_LOG.clear()
        return {'messages': msgs, 'nextCursor': 'c' + str(time.time())}
    return {}


async def _fake_cli(conn, command, positionals=None, options=None, timeout=120):
    CLI_LOG.append({'command': list(command), 'pos': list(positionals or [])})
    return True, {'msgId': 'm1'}, ''


async def _engine(text, meta, progress, *, channel='', bot=None):
    # Mirrors `main._tg_answer_engine` as it behaved before this fix: only a turn at "full" takes the
    # owner's engine path, which returned the reply plus every file the turn wrote. Lower levels already
    # returned no file.
    level = str((bot or {}).get('muc_quyen') or '')
    LEVEL_LOG.append(level)
    return {'text': REPLY_BOX['text'], 'files': list(REPLY_BOX['files']) if level == 'full' else []}


zalo_mod._ket_noi = lambda: [dict(CONN)]
zalo_mod._goi = _fake_call
zalo_mod.CHO_KHACH_IM = 0
zalo_mod.THU_LAI_TEN_GIAY = 0
zalo_cli.run_cli = _fake_cli
chatbot_runtime.wire(
    answer=_engine,
    brain_root=lambda b: B,
    read_agent=lambda br, slug: ({'name': 'Lan', 'role': 'Bán hàng'}, 'Trả lời khách.'),
)

new_bot_id, err = chatbot_store.create_bot(
    {
        'name': 'Lan',
        'agent_slug': 'lan',
        'brain': 'b',
        'account_ids': ['zalo-1'],
        'muc_quyen': 'suggest',
    }
)
ok, why = chatbot_store.update_bot(
    new_bot_id,
    {
        'xac_nhan_ngoai_le': True,
        'ngoai_le': json.dumps(
            [
                {
                    'account_id': 'zalo-1',
                    'chat_id': OWNER_ID,
                    'ten': 'Chủ shop',
                    'muc_quyen': 'full',
                    'cho_giay': None,
                }
            ]
        ),
    },
)
record(
    "bot created, read-only, with the owner's chat raised to full",
    bool(new_bot_id) and not err and ok,
    (err, why),
)


def message(text, mid, who=CUSTOMER_ID):
    return {
        'threadId': who,
        'from': who,
        'senderName': 'Khách A' if who == CUSTOMER_ID else 'Chủ shop',
        'type': 'text',
        'text': text,
        'id': mid,
        'ts': int((time.time() - 2) * 1000),
        'threadType': 0,
    }


def clear():
    SENT_LOG.clear()
    CLI_LOG.clear()
    LEVEL_LOG.clear()


async def read_once():
    await zalo_mod.doc_mot_lan(dict(CONN))
    t0 = time.time()
    while zalo_mod._VIEC and time.time() - t0 < 6:
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)


def send_errors():
    return [r for r in chatbot_log.doc(new_bot_id, 50) if 'Gửi Zalo lỗi' in str(r.get('loi') or '')]


async def run():
    ok, why = chatbot_runtime.start_bot(new_bot_id)
    record('bot started', ok, why)

    # The reported turn: the owner's full-level chat, a plain text reply, and an engine list full of working files.
    REPLY_BOX.update(text='Dạ em ghi xong nhật ký rồi ạ', files=WRITTEN_FILES)
    INBOX_LOG.append(message('ghi nhật ký giúp em', 'o1', OWNER_ID))
    await read_once()
    record(
        "(setup) the owner's chat ran at full, through the per-chat exception",
        LEVEL_LOG == ['full'],
        LEVEL_LOG,
    )
    record(
        'the text reply goes out',
        [msg['text'] for msg in SENT_LOG] == ['Dạ em ghi xong nhật ký rồi ạ'],
        SENT_LOG,
    )
    record('CANARY: no working file is sent (no send-image at all)', CLI_LOG == [], CLI_LOG)
    record("no 'Gửi Zalo lỗi' line in the bot log", send_errors() == [], send_errors())

    # Only images in the list (a draft in the brain, a preview in /tmp): still nothing leaves.
    clear()
    REPLY_BOX.update(
        text='Dạ vâng ạ', files=[path_at('attachments/draft.png'), str(OUTSIDE_DIR / 'preview.jpg')]
    )
    INBOX_LOG.append(message('ok em', 'o2', OWNER_ID))
    await read_once()
    record('CANARY: draft images the turn wrote are never sent', CLI_LOG == [], CLI_LOG)
    record(
        'and the text still goes out', [msg['text'] for msg in SENT_LOG] == ['Dạ vâng ạ'], SENT_LOG
    )

    # The Agent embeds one image: that image, and only that one, is sent.
    clear()
    REPLY_BOX.update(text='Dạ mẫu đây ạ ![Mẫu A](attachments/a.jpg)', files=WRITTEN_FILES)
    INBOX_LOG.append(message('gửi anh mẫu A', 'o3', OWNER_ID))
    await read_once()
    record(
        'full level: the embedded image is sent, alone',
        len(CLI_LOG) == 1 and CLI_LOG[0]['pos'] == [OWNER_ID, path_at('attachments/a.jpg')],
        CLI_LOG,
    )
    record(
        'full level: the text goes out without the image syntax',
        [msg['text'] for msg in SENT_LOG] == ['Dạ mẫu đây ạ'],
        SENT_LOG,
    )

    # A customer chat (the bot's own read-only level) behaves exactly as before.
    clear()
    REPLY_BOX.update(text='Dạ mẫu đây ạ ![Mẫu A](attachments/a.jpg)', files=WRITTEN_FILES)
    INBOX_LOG.append(message('cho xem mẫu', 'k1'))
    await read_once()
    record(
        "(setup) the customer chat ran at the bot's own level", LEVEL_LOG == ['suggest'], LEVEL_LOG
    )
    record(
        'customer chat: the embedded image is sent, alone',
        len(CLI_LOG) == 1 and CLI_LOG[0]['pos'] == [CUSTOMER_ID, path_at('attachments/a.jpg')],
        CLI_LOG,
    )
    record(
        'customer chat: the text goes out without the image syntax',
        [msg['text'] for msg in SENT_LOG] == ['Dạ mẫu đây ạ'],
        SENT_LOG,
    )
    chatbot_runtime.stop_bot(new_bot_id)


asyncio.run(run())

for src_file in (SERVER / 'chatbot_runtime.py', Path(__file__)):
    body = src_file.read_text(encoding='utf-8')
    record(
        f'no em or en dash in {src_file.name}', chr(0x2014) not in body and chr(0x2013) not in body
    )

print()
if _failures:
    print(f'FAIL - test_bot_no_turn_files: {len(_failures)}: ' + ', '.join(_failures))
    sys.exit(1)
print('OK - test_bot_no_turn_files: all pass')
