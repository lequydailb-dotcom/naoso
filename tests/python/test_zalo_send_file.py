"""Zalo FILES are sent through the MCP tool `zalo_send_file`, not the one-shot CLI
(server/zalo_cli.py `send_files`).

    python tests/run.py zalo_send_file      (offline: no real Zalo, no npx)

The incident: Naota had to send an 11 KB Excel list to a staff member. `msg send-file` hung twice
until it was killed at 120 seconds and the file never arrived, while PNG images on the same path went
through. The cause, found in zca-js 2.2.0 (`apis/uploadAttachment.js`, `apis/listen.js`): anything
that is not an image is only confirmed (`file_done`) over the live WebSocket, which the one-shot CLI
never opens, so zca-js waits forever. Opening one there would push out the inbox's MCP listener (it
quits on a duplicate connection). Files therefore travel through the MCP process that already holds
the connection.

Checked here:
  1. Which files need that route (anything but jpg/png/webp/gif) and where the outbox lives.
  2. send_files copies into a private subfolder of the session outbox, calls the right tool with the
     right arguments, and deletes the subfolder afterwards whether it worked or not.
  3. Every failure comes back as a sentence a person can follow: an older MCP without the tool, Zalo
     not confirming, the MCP call timing out (flagged so callers never resend), a missing connection,
     a strange result.
  4. The three naota-zalo pins match, and the catalog lists the tool as dangerous (it sends).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import sys
import tempfile
import types
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import zalo_cli as Z  # noqa: E402

failures = []


def check(name, cond, context=''):
    note = f'  [{context}]' if context and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


def routes_and_outbox():
    check(
        'images and GIFs stay on the CLI route (their URL returns over HTTP)',
        not any(
            Z.needs_live_confirm(name) for name in ['a.jpg', 'b.JPEG', 'c.png', 'd.webp', 'e.gif']
        ),
    )
    check(
        'CANARY: xlsx, pdf, docx, zip, mp4, bmp and files without an extension need the live connection',
        all(
            Z.needs_live_confirm(name)
            for name in ['Danh sach.xlsx', 'r.pdf', 'd.docx', 'z.zip', 'v.mp4', 'x.bmp', 'noext']
        ),
    )
    check(
        "the outbox is the session's ~/.zalo-agent-cli/outbox (naota-zalo's OUTBOX_DIR)",
        Z.outbox_dir('/data/zalo/home').as_posix() == '/data/zalo/home/.zalo-agent-cli/outbox',
        Z.outbox_dir('/data/zalo/home'),
    )


SESSION_HOME = Path(tempfile.mkdtemp(prefix='zsf-home-'))
SOURCES = Path(tempfile.mkdtemp(prefix='zsf-src-'))
SHEET = SOURCES / 'Danh sach.xlsx'
SHEET.write_bytes(b'PK' + b'x' * 11000)
(SOURCES / 'sub').mkdir()
SAME_NAME = SOURCES / 'sub' / 'Danh sach.xlsx'
SAME_NAME.write_bytes(b'other')

tool_calls = []
CONNECTION = {'id': 'z1', 'label': 'Lớp Toán Mẫu', 'env': {'HOME': str(SESSION_HOME)}}
files_seen_by_tool = {}
mcp_reply = {'value': None, 'raise': None}


async def fake_mcp(conn, tool, args):
    tool_calls.append((conn, tool, args))
    files_seen_by_tool['files'] = {path: Path(path).read_bytes() for path in args['paths']}
    if mcp_reply['raise']:
        raise mcp_reply['raise']
    return mcp_reply['value']


stand_in_channel = types.ModuleType('zalo_personal_channel')
stand_in_channel.ket_noi_theo_id = lambda cid: CONNECTION if cid == 'z1' else None
stand_in_channel._goi = fake_mcp
sys.modules['zalo_personal_channel'] = stand_in_channel
OUTBOX = Z.outbox_dir(str(SESSION_HOME)).resolve()


def send(files, conn_id='z1', **options):
    return asyncio.run(Z.send_files(conn_id, str(SESSION_HOME), '8899', files, **options))


def outbox_contents():
    return list(OUTBOX.iterdir())


def copy_call_clean():
    mcp_reply['value'] = {
        'success': True,
        'sent': 1,
        'files': ['Danh sach.xlsx'],
        'messageIds': ['123'],
    }
    ok, data, error = send([SHEET], thread_type=0, caption='Gửi chị Hằng danh sách')
    conn, tool, args = tool_calls[-1]
    check(
        'success: ok, the MCP result and no error',
        ok is True and data['messageIds'] == ['123'] and error == '',
        (ok, data, error),
    )
    check(
        'zalo_send_file is called on that connection',
        tool == 'zalo_send_file' and conn is CONNECTION,
        (tool, conn),
    )
    check(
        'threadId, threadType and caption are passed on',
        args['threadId'] == '8899'
        and args['threadType'] == 0
        and args['caption'] == 'Gửi chị Hằng danh sách',
        args,
    )
    check(
        'CANARY: every path handed to the tool is inside the session outbox (the tool refuses others)',
        all(Path(path).resolve().parent.parent == OUTBOX for path in args['paths']),
        args['paths'],
    )
    check(
        'the file reached the outbox complete and under its own name',
        list(files_seen_by_tool['files'].values()) == [SHEET.read_bytes()]
        and Path(args['paths'][0]).name == 'Danh sach.xlsx',
        list(files_seen_by_tool['files']),
    )
    check(
        'the per-send subfolder is removed afterwards', outbox_contents() == [], outbox_contents()
    )

    send([SHEET, SAME_NAME], thread_type=1)
    names = [Path(path).name for path in tool_calls[-1][2]['paths']]
    check(
        'two files with the same name both go, the second renamed rather than overwritten',
        names == ['Danh sach.xlsx', 'Danh sach (2).xlsx']
        and set(files_seen_by_tool['files'].values()) == {SHEET.read_bytes(), b'other'},
        names,
    )
    check('the group thread type is passed through', tool_calls[-1][2]['threadType'] == 1)


def failures_in_words():
    mcp_reply['value'] = None
    mcp_reply['raise'] = RuntimeError(
        'Error: Zalo did not confirm the upload of Danh sach.xlsx within 60s. Nothing was sent.'
    )
    ok, _data, error = send([SHEET])
    check(
        "Zalo not confirming fails with the reason and without the 'Error:' prefix",
        ok is False and error.startswith('Zalo did not confirm') and 'Nothing was sent' in error,
        error,
    )
    check(
        'that is NOT a call timeout (nothing went out, so retrying is safe)',
        not Z.is_timeout(error),
    )
    check(
        'CANARY: the outbox is cleaned after a failure as well',
        outbox_contents() == [],
        outbox_contents(),
    )

    mcp_reply['raise'] = RuntimeError('MCP error -32602: Tool zalo_send_file not found')
    ok, _data, error = send([SHEET])
    check(
        'an older naota-zalo without the tool: update Naota and restart the connection, no QR needed',
        ok is False and 'bản naota-zalo cũ' in error and 'Cập nhật Naota' in error,
        error,
    )

    mcp_reply['raise'] = TimeoutError('tool không phản hồi sau 120s')
    ok, _data, error = send([SHEET])
    check(
        'a timed-out MCP call is flagged as a timeout (the file may be out, so callers must not resend)',
        ok is False and Z.is_timeout(error),
        error,
    )

    mcp_reply['raise'] = None
    mcp_reply['value'] = {'text': '???'}
    ok, _data, error = send([SHEET])
    check("a strange result is a failure, not a quiet 'sent'", ok is False and 'lạ' in error, error)

    calls_before = len(tool_calls)
    ok, _data, error = send([SHEET], conn_id='gone')
    check(
        'a connection that is no longer there fails without calling the MCP',
        ok is False and 'z1' not in error and 'gone' in error and len(tool_calls) == calls_before,
        error,
    )

    ok, _data, error = send([SOURCES / 'missing.pdf'])
    check(
        'an unreadable source fails before the MCP is called and leaves the outbox clean',
        ok is False
        and 'hộp gửi' in error
        and len(tool_calls) == calls_before
        and outbox_contents() == [],
        error,
    )


def zalo_connector(node):
    """Find the Zalo connector entry however deep the catalog nests it."""
    if isinstance(node, dict):
        if node.get('id') == 'zalo' and 'args' in node:
            return node
        node = list(node.values())
    for child in node if isinstance(node, list) else []:
        found = zalo_connector(child)
        if found:
            return found
    return None


# Pin history:
# v1.5.0 keeps history across restarts and reports `sync` coverage on reads; zalo_send_file dates from v1.4.0.
# v1.6.1 adds zalo_get_labels (the chat tags the bot reads); tools use the live API after a re-login.
# v1.7.0 adds emoji reactions in the live feed, zalo_add_reaction, and cliMsgId on every message.
# v1.8.0 adds the group note list and a note edit that keeps the pin (Store tools zalo_list_notes / zalo_edit_note).
# v1.9.0 adds zalo_send_typing ("đang soạn tin") and styles on zalo_send_message.
# v1.9.1 replays messages into the live feed after a short drop; one bad message no longer loses its frame.
# v1.10.0 is live push: naota-zalo wakes Naota when a message arrives (zalo_push.py), no timed reads.
# v1.11.0 lets zalo_send_message take replyToMsgId (quote-replying one earlier text message).
EARLIER_PINS = (
    'v1.3.0',
    'v1.4.0',
    'v1.5.0',
    'v1.6.0',
    'v1.6.1',
    'v1.7.0',
    'v1.8.0',
    'v1.9.0',
    'v1.9.1',
    'v1.10.0',
)


def pins_and_catalog():
    import zalo_login

    catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
    zalo = zalo_connector(catalog)
    check(
        'CANARY: all three naota-zalo pins match and are v1.4.0 or newer (the first with zalo_send_file)',
        Z.CLI_PACKAGE == zalo_login._CLI_PACKAGE
        and Z.CLI_PACKAGE in zalo['args']
        and Z.CLI_PACKAGE.endswith('/v1.11.0'),
        (Z.CLI_PACKAGE, zalo_login._CLI_PACKAGE, zalo['args']),
    )
    old_args = [arg for command in zalo['lenh_cu'] for arg in (command.get('args') or [])]
    check(
        'earlier pins are listed as old commands so existing connections move to the new one',
        all(Z.CLI_PACKAGE.replace('v1.11.0', version) in old_args for version in EARLIER_PINS),
    )
    dangerous = zalo['tool_meta']['danger']
    check(
        'zalo_send_file is dangerous (it sends, like zalo_send_message)',
        'zalo_send_file' in dangerous and 'zalo_send_message' in dangerous,
    )
    check(
        'zalo_add_reaction is dangerous too: the contact sees the reaction',
        'zalo_add_reaction' in dangerous,
    )
    check('zalo_send_link is dangerous: it sends a message', 'zalo_send_link' in dangerous)
    check(
        'zalo_send_typing is dangerous: the contact sees "typing"', 'zalo_send_typing' in dangerous
    )


routes_and_outbox()
copy_call_clean()
failures_in_words()
pins_and_catalog()

check(
    'no em dash in this file or in zalo_cli.py',
    chr(0x2014) not in open(__file__, encoding='utf-8').read()
    and chr(0x2014) not in (SERVER / 'zalo_cli.py').read_text(encoding='utf-8'),
)

if failures:
    print('\nFAIL - test_zalo_send_file: ' + str(len(failures)) + ' lỗi: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_zalo_send_file: tất cả pass')
