"""Files a bot turn happens to write never go out to the chat with the bot's reply.

    python tests/run.py bot_no_turn_files      (offline: fake Zalo MCP calls and a fake CLI)

A bot turn at "full" (a whole bot set to full, or a single private chat raised to full by a per-chat
exception, which is usually the owner's own chat with the bot) runs through the owner's engine path.
That path collects every file the turn wrote or mentioned (`channel_context.collect_turn_files`) so
the owner's Telegram can receive them. Before the fix this list also reached Zalo: three Zalo bots
kept logging "Zalo send failed ... (N images)" in the owner's full chat, because Zalo rejected the
work log, the agent file and the /tmp script the turn had produced. Had the turn produced only
pictures (a /tmp draft, a contract preview), they would have been delivered, and for a bot at "full"
for everyone, delivered to customers as well."""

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

failed_labels = []


def record(label, passed, info=''):
    tail = '' if passed else f'  [{str(info)[:300]}]'
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed_labels.append(label)


# ----- files a turn might leave behind -----------------------------------------------------------

BRAIN_DIR = Path(tempfile.mkdtemp(prefix='brain-noturnfiles-')).resolve()
OUTSIDE_DIR = Path(tempfile.mkdtemp(prefix='tmp-noturnfiles-')).resolve()
BRAIN = str(BRAIN_DIR)
JPEG_BYTES = b'\xff\xd8\xff' + b'0' * 100
FIXTURE_FILES = {
    BRAIN_DIR / 'attachments' / 'a.jpg': JPEG_BYTES,
    BRAIN_DIR / 'attachments' / 'draft.png': b'\x89PNG' + b'0' * 100,
    BRAIN_DIR / 'nhat-ky-thao-tac.md': 'work log',
    BRAIN_DIR / 'agents' / 'sales.md': '---\nname: sales\n---\n',
    BRAIN_DIR / 'contract.doc': b'doc',
    OUTSIDE_DIR / 'script.py': 'print(1)',
    OUTSIDE_DIR / 'preview.jpg': JPEG_BYTES,
}
for fixture_path, content in FIXTURE_FILES.items():
    fixture_path.parent.mkdir(exist_ok=True)
    if isinstance(content, bytes):
        fixture_path.write_bytes(content)
    else:
        fixture_path.write_text(content, encoding='utf-8')


def in_brain(relative):
    return str((BRAIN_DIR / relative).resolve())


SAMPLE_IMAGE = in_brain('attachments/a.jpg')
DRAFT_IMAGES = [in_brain('attachments/draft.png'), str(OUTSIDE_DIR / 'preview.jpg')]
# The list the owner's engine path built in the reported turn: brain files, a /tmp script, drafts.
WRITTEN_FILES = [
    in_brain('nhat-ky-thao-tac.md'),
    in_brain('agents/sales.md'),
    str(OUTSIDE_DIR / 'script.py'),
    in_brain('contract.doc'),
    DRAFT_IMAGES[0],
    DRAFT_IMAGES[1],
]
EMBEDDED_REPLY = 'Dạ mẫu đây ạ ![Mẫu A](attachments/a.jpg)'


# ----- part 1: chatbot_runtime.drop_engine_files -------------------------------------------------


def check_drop_engine_files():
    engine_answer = {'text': 'Dạ', 'files': list(WRITTEN_FILES), 'canh_bao': 'x'}
    cleaned = chatbot_runtime.drop_engine_files(engine_answer)
    record('engine files are dropped', cleaned['files'] == [], cleaned)
    record(
        'the rest of the answer is kept',
        cleaned['text'] == 'Dạ' and cleaned['canh_bao'] == 'x',
        cleaned,
    )
    record(
        "the engine's dict itself is not mutated",
        engine_answer['files'] == WRITTEN_FILES,
        engine_answer,
    )
    record(
        'a failed turn (a string) passes unchanged',
        chatbot_runtime.drop_engine_files('⚠ boom') == '⚠ boom',
    )
    no_files = {'text': 'Dạ', 'files': []}
    record(
        'an answer without files passes unchanged',
        chatbot_runtime.drop_engine_files(no_files) is no_files,
    )


# ----- part 2: the engine core in main.py --------------------------------------------------------


def check_engine_core():
    source = (SERVER / 'main.py').read_text(encoding='utf-8')
    start = source.index('async def _tg_answer_engine(')
    core = source[start : source.index('async def _tg_help_text(')]
    # Codex, Claude Code, the API engines and Antigravity CLI with Grok Build all answer through
    # `_engine_reply`, the single place where turn files are collected.
    collects = core.count('collect_turn_files(')
    replies = core.count('return _engine_reply(')
    record(
        'the engine core gathers turn files in one shared reply helper used by every branch',
        collects == 1 and replies == 4,
        (collects, replies),
    )
    guarded = (
        'if turn.bot_full:\n        files = []\n'
        '    else:\n        files = channel_context.collect_turn_files('
    )
    record('CANARY: it never runs for a full-access bot', guarded in core)

    import main

    for_owner = main._tg_ket('Dạ', ['a.jpg'])
    record('owner channel: the files still ride along', for_owner['files'] == ['a.jpg'], for_owner)
    for_customer = main._tg_ket('Dạ', ['a.jpg'], khach=True)
    record(
        'customer bot: `_tg_ket` carries no file at all', for_customer['files'] == [], for_customer
    )


def check_embedded_image_survives():
    # With no collected file the image written into the text stays there for bot_images.pick.
    without_blocks = channel_context.strip_control_blocks(EMBEDDED_REPLY)
    kept = channel_context.strip_attached_media(without_blocks, [], BRAIN)
    record(
        "a full-access bot's reply keeps its embedded image",
        '![Mẫu A](attachments/a.jpg)' in kept,
        kept,
    )
    _rest, picked = bot_images.pick(kept, BRAIN)
    record(
        'and bot_images.pick sends exactly that image',
        [image['path'] for image in picked] == [SAMPLE_IMAGE],
        picked,
    )


# ----- part 3: end to end on personal Zalo -------------------------------------------------------

ACCOUNT = {
    'id': 'zalo-1',
    'label': 'Shop',
    'connector_id': 'zalo',
    'env': {'HOME': '/state/zalo-1'},
}
CUSTOMER_ID = '8880001'
OWNER_ID = 'u_owner'
texts_sent = []
incoming = []
cli_calls = []
levels_seen = []
next_reply = {'text': '', 'files': []}


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        texts_sent.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        threads = [
            {'threadId': CUSTOMER_ID, 'name': 'Khách A', 'type': 'user'},
            {'threadId': OWNER_ID, 'name': 'Chủ shop', 'type': 'user'},
        ]
        return {'threads': threads}
    if tool == 'zalo_get_messages':
        batch = list(incoming)
        incoming.clear()
        return {'messages': batch, 'nextCursor': 'c' + str(time.time())}
    return {}


async def fake_zalo_cli(conn, command, positionals=None, options=None, timeout=120):
    cli_calls.append({'command': list(command), 'pos': list(positionals or [])})
    return True, {'msgId': 'm1'}, ''


async def engine_before_fix(text, meta, progress, *, channel='', bot=None):
    # Behaves like `main._tg_answer_engine` did before the fix: only a turn at "full" took the owner's
    # engine path and came back with every file it wrote; lower levels already returned none.
    level = str((bot or {}).get('muc_quyen') or '')
    levels_seen.append(level)
    files = list(next_reply['files']) if level == 'full' else []
    return {'text': next_reply['text'], 'files': files}


def install_fakes():
    zalo_mod._ket_noi = lambda: [dict(ACCOUNT)]
    zalo_mod._goi = fake_mcp
    zalo_mod.CHO_KHACH_IM = 0
    zalo_mod.THU_LAI_TEN_GIAY = 0
    zalo_cli.run_cli = fake_zalo_cli
    chatbot_runtime.wire(
        answer=engine_before_fix,
        brain_root=lambda brain: BRAIN,
        read_agent=lambda brain, slug: ({'name': 'Lan', 'role': 'Bán hàng'}, 'Trả lời khách.'),
    )


def create_bot():
    """A read-only bot on the Zalo account whose chat with the owner is raised to full."""
    bot_id, create_error = chatbot_store.create_bot(
        {
            'name': 'Lan',
            'agent_slug': 'lan',
            'brain': 'b',
            'account_ids': ['zalo-1'],
            'muc_quyen': 'suggest',
        }
    )
    owner_exception = {
        'account_id': 'zalo-1',
        'chat_id': OWNER_ID,
        'ten': 'Chủ shop',
        'muc_quyen': 'full',
        'cho_giay': None,
    }
    updated, update_reason = chatbot_store.update_bot(
        bot_id, {'xac_nhan_ngoai_le': True, 'ngoai_le': json.dumps([owner_exception])}
    )
    record(
        "bot created, read-only, with the owner's chat raised to full",
        bool(bot_id) and not create_error and updated,
        (create_error, update_reason),
    )
    return bot_id


def zalo_message(text, message_id, sender=CUSTOMER_ID):
    return {
        'threadId': sender,
        'from': sender,
        'senderName': 'Khách A' if sender == CUSTOMER_ID else 'Chủ shop',
        'type': 'text',
        'text': text,
        'id': message_id,
        'ts': int((time.time() - 2) * 1000),
        'threadType': 0,
    }


async def deliver(reply_text, reply_files, message_text, message_id, sender=CUSTOMER_ID):
    """Queue one incoming message, poll Zalo once and wait until the bot has finished replying."""
    texts_sent.clear()
    cli_calls.clear()
    levels_seen.clear()
    next_reply.update(text=reply_text, files=reply_files)
    incoming.append(zalo_message(message_text, message_id, sender))
    await zalo_mod.doc_mot_lan(dict(ACCOUNT))
    deadline = time.time() + 6
    while zalo_mod._VIEC and time.time() < deadline:
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.1)


def sent_texts():
    return [item['text'] for item in texts_sent]


def zalo_send_errors(bot_id):
    rows = chatbot_log.doc(bot_id, 50)
    return [row for row in rows if 'Gửi Zalo lỗi' in str(row.get('loi') or '')]


async def check_zalo_end_to_end(bot_id):
    started, start_reason = chatbot_runtime.start_bot(bot_id)
    record('bot started', started, start_reason)

    # The reported case: the owner's full chat, a text-only reply, a list full of working files.
    await deliver(
        'Dạ em ghi xong nhật ký rồi ạ', WRITTEN_FILES, 'ghi nhật ký giúp em', 'o1', OWNER_ID
    )
    record(
        "(setup) the owner's chat ran at full, through the per-chat exception",
        levels_seen == ['full'],
        levels_seen,
    )
    record('the text reply goes out', sent_texts() == ['Dạ em ghi xong nhật ký rồi ạ'], texts_sent)
    record('CANARY: no working file is sent (no send-image at all)', cli_calls == [], cli_calls)
    errors = zalo_send_errors(bot_id)
    record("no 'Gửi Zalo lỗi' line in the bot log", errors == [], errors)

    # Nothing but pictures in the list (a draft in the brain, a preview in /tmp): still nothing sent.
    await deliver('Dạ vâng ạ', DRAFT_IMAGES, 'ok em', 'o2', OWNER_ID)
    record('CANARY: draft images the turn wrote are never sent', cli_calls == [], cli_calls)
    record('and the text still goes out', sent_texts() == ['Dạ vâng ạ'], texts_sent)

    # The Agent writes one image into the reply: exactly that image is sent.
    await deliver(EMBEDDED_REPLY, WRITTEN_FILES, 'gửi anh mẫu A', 'o3', OWNER_ID)
    record(
        'full level: the embedded image is sent, alone',
        len(cli_calls) == 1 and cli_calls[0]['pos'] == [OWNER_ID, SAMPLE_IMAGE],
        cli_calls,
    )
    record(
        'full level: the text goes out without the image syntax',
        sent_texts() == ['Dạ mẫu đây ạ'],
        texts_sent,
    )

    # An ordinary customer chat at the bot's own read-only level works as it always did.
    await deliver(EMBEDDED_REPLY, WRITTEN_FILES, 'cho xem mẫu', 'k1')
    record(
        "(setup) the customer chat ran at the bot's own level",
        levels_seen == ['suggest'],
        levels_seen,
    )
    record(
        'customer chat: the embedded image is sent, alone',
        len(cli_calls) == 1 and cli_calls[0]['pos'] == [CUSTOMER_ID, SAMPLE_IMAGE],
        cli_calls,
    )
    record(
        'customer chat: the text goes out without the image syntax',
        sent_texts() == ['Dạ mẫu đây ạ'],
        texts_sent,
    )
    chatbot_runtime.stop_bot(bot_id)


def check_no_dashes():
    for checked in (SERVER / 'chatbot_runtime.py', Path(__file__)):
        content = checked.read_text(encoding='utf-8')
        record(
            f'no em or en dash in {checked.name}',
            chr(0x2014) not in content and chr(0x2013) not in content,
        )


def main_run():
    check_drop_engine_files()
    check_engine_core()
    check_embedded_image_survives()
    install_fakes()
    bot_id = create_bot()
    asyncio.run(check_zalo_end_to_end(bot_id))
    check_no_dashes()
    print()
    if failed_labels:
        print(f'FAIL - test_bot_no_turn_files: {len(failed_labels)}: ' + ', '.join(failed_labels))
        sys.exit(1)
    print('OK - test_bot_no_turn_files: all pass')


if __name__ == '__main__':
    main_run()
