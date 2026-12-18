"""Personal Zalo: styled, coloured replies and the "typing..." indicator.

    python tests/run.py zalo_formatting      (no network)

Under Hermes the bot showed "đang soạn tin" and sent coloured, styled messages, so customers
could not tell it from a person; Naota was sending literal Markdown stars. Guarded here, worst
damage first:

  1. Customers never see Markdown symbols: bold/italic/strike/colour turn into Zalo styles,
     with offsets counted in UTF-16 units.
  2. The echo of a styled reply is still recognised as the bot's own; otherwise the bot thinks
     the owner typed and falls silent in that chat.
  3. If the styled send cannot run, plain text goes out through the MCP; a timeout is never
     sent twice.
  4. In a group, the "@Name " added in front shifts every style along.
  5. "Đang soạn tin" is best effort: an MCP lacking the tool is not asked again, and the reply
     never waits for it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-fmt-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_markup  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{detail}]'))
    if not cond:
        failures.append(name)


# ------------------------------------------------------------
# 1. Markdown -> Zalo styles
# ------------------------------------------------------------
to_zalo = zalo_markup.to_zalo
MARKUP_CASES = [
    (
        'bold spans',
        'Dạ chai **500ml** giá **85.000đ** ạ.',
        ('Dạ chai 500ml giá 85.000đ ạ.', [(8, 5, 'bold'), (18, 7, 'bold')]),
    ),
    (
        'colour inside bold',
        '**{red:Giảm 50%}** hôm nay',
        ('Giảm 50% hôm nay', [(0, 8, 'bold'), (0, 8, 'red')]),
    ),
    (
        'italic, strike and underscore italic',
        '~~120k~~ còn *99k* _thôi_',
        ('120k còn 99k thôi', [(0, 4, 'strikethrough'), (9, 3, 'italic'), (13, 4, 'italic')]),
    ),
    ('an emoji counts as two UTF-16 units', '😀 **đậm**', ('😀 đậm', [(3, 3, 'bold')])),
    (
        'a heading turns into a bold line, a bullet into •',
        '### Bảng giá\n- Gói A\n- Gói B',
        ('Bảng giá\n• Gói A\n• Gói B', [(0, 8, 'bold')]),
    ),
    (
        'links and code drop their symbols',
        '[Đặt hàng](https://x.vn/a) mã `KM10`',
        ('Đặt hàng (https://x.vn/a) mã KM10', []),
    ),
    (
        'arithmetic and snake_case stay as typed',
        '2 * 3 * 4 = 24, file_name_here',
        ('2 * 3 * 4 = 24, file_name_here', []),
    ),
    ('half a pair loses its stray stars', 'giá **85.000đ', ('giá 85.000đ', [])),
]
for label, source, expected in MARKUP_CASES:
    check(label, to_zalo(source) == expected)
check(
    'stray stars ahead of a style shift it back',
    to_zalo('** đầu, **đậm**') == (' đầu, đậm', [(6, 3, 'bold')]),
    to_zalo('** đầu, **đậm**'),
)
check('plain text passes through', to_zalo('Dạ em chào anh ạ') == ('Dạ em chào anh ạ', []))
size_and_colour_styles = to_zalo('{big:A} {small:B} {orange:C} {yellow:D}')[1]
check(
    'only style names naota-zalo understands',
    all(style in zalo_markup.STYLE_NAMES for _start, _length, style in size_and_colour_styles),
)

# ------------------------------------------------------------
# 2. Sending
# ------------------------------------------------------------
ACCOUNT_ID = 'zalo-1'
ACCOUNT = {
    'id': ACCOUNT_ID,
    'label': 'Naota An',
    'connector_id': 'zalo',
    'env': {'HOME': '/state/zalo-1'},
}
CLI_SUCCESS = (True, {'message': {'msgId': '1'}}, '')
mcp_sends = []
cli_calls = []
typing_calls = []
behaviour = {'cli': CLI_SUCCESS, 'typing': 'ok'}


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        mcp_sends.append(dict(args))
        return {'success': True, 'messageId': 'm1'}
    if tool == 'zalo_send_typing':
        typing_calls.append(dict(args))
        if behaviour['typing'] == 'missing':
            raise RuntimeError('Tool zalo_send_typing not found')
        return {'success': True}
    return {}


async def fake_cli(conn, command, positionals=None, options=None, timeout=120):
    cli_calls.append(
        {'command': list(command), 'pos': list(positionals or []), 'opts': list(options or [])}
    )
    return behaviour['cli']


zc.ket_noi_theo_id = lambda cid: dict(ACCOUNT) if cid == ACCOUNT_ID else None
zc._ket_noi = lambda: [dict(ACCOUNT)]
zc._goi = fake_mcp
zalo_cli.run_cli = fake_cli
zalo_cli.home_of = lambda conn: '/state/zalo-1'


def start_fresh(cli_result=CLI_SUCCESS):
    mcp_sends.clear()
    cli_calls.clear()
    behaviour['cli'] = cli_result
    zp._TAG_STATE.clear()
    zc._DA_GUI.clear()


def send(chat_id, text, *extra):
    return asyncio.run(zp.gui({'id': ACCOUNT_ID}, chat_id, text, *extra))


CLI_CRASH = (False, None, '✗ boom')
PRICE_REPLY = 'Giá **85.000đ** ạ'

start_fresh()
ok, err = send('u1', 'Dạ chai **500ml** giá {red:85.000đ} ạ.')
check(
    'a styled reply goes out via `msg send --style`',
    ok
    and not mcp_sends
    and len(cli_calls) == 1
    and cli_calls[0]['command'] == ['msg', 'send']
    and cli_calls[0]['pos'] == ['u1', 'Dạ chai 500ml giá 85.000đ ạ.']
    and cli_calls[0]['opts'] == ['-t', '0', '--style', '8:5:bold', '18:7:red'],
    (ok, err, cli_calls, mcp_sends),
)

start_fresh()
send('u1', 'Dạ em chào anh ạ')
check(
    'a plain reply still goes out via the MCP as before',
    not cli_calls and mcp_sends and mcp_sends[0]['text'] == 'Dạ em chào anh ạ',
)

start_fresh(CLI_CRASH)
ok, err = send('u1', PRICE_REPLY)
check(
    'CLI error: the customer still gets plain text via the MCP, stars removed',
    ok and len(cli_calls) == 1 and mcp_sends and mcp_sends[0]['text'] == 'Giá 85.000đ ạ',
    (ok, err, mcp_sends),
)

start_fresh((False, None, f'40 {zalo_cli.TIMEOUT_MARK}'))
ok, err = send('u1', PRICE_REPLY)
check('CLI timeout: reported, not resent', not ok and not mcp_sends and err, (ok, err, mcp_sends))

start_fresh(CLI_CRASH)
for _ in range(zp.TAG_FAIL_LIMIT):
    send('u1', PRICE_REPLY)
cli_calls_before = len(cli_calls)
send('u1', PRICE_REPLY)
check(
    'repeated CLI failures pause the styled path while replies keep flowing',
    len(cli_calls) == cli_calls_before and len(mcp_sends) == cli_calls_before + 1,
    (len(cli_calls), len(mcp_sends)),
)

# Echo: Transport._gui records the raw reply, while Zalo hands back its plain text.
start_fresh()
zc.ghi_da_gui(ACCOUNT_ID, 'u9', 'Dạ chai **500ml** giá **85.000đ** ạ.')
check(
    "CANARY: the plain-text echo of a styled reply counts as the bot's own",
    zc._la_tieng_vong(ACCOUNT_ID, 'u9', 'Dạ chai 500ml giá 85.000đ ạ.'),
)

# Group: "@Lan " is put in front and the styles shift with it.
start_fresh()
zc._ID_MINH.pop(ACCOUNT_ID, None)
send('g1', PRICE_REPLY, 'group', {'uid': '123456', 'name': 'Lan'})
options = cli_calls[0]['opts'] if cli_calls else []
check(
    "group: tag and styles in a single send, the style shifted past '@Lan '",
    len(cli_calls) == 1
    and cli_calls[0]['pos'] == ['g1', '@Lan Giá 85.000đ ạ']
    and '--mention' in options
    and options[options.index('--style') + 1 :] == ['9:7:bold'],
    cli_calls,
)

# ------------------------------------------------------------
# 3. Typing indicator
# ------------------------------------------------------------
zp.TYPING_DELAY = 0
zp.TYPING_EVERY = 0.01
zp._TYPING_OFF_UNTIL.clear()


async def keep_typing_for(seconds):
    task = asyncio.create_task(zp.keep_typing(ACCOUNT_ID, 'u1', 'private'))
    await asyncio.sleep(seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


typing_calls.clear()
asyncio.run(keep_typing_for(0.05))
check(
    'typing is resent while the reply is being written',
    len(typing_calls) >= 2 and typing_calls[0] == {'threadId': 'u1', 'threadType': 0},
    typing_calls,
)

behaviour['typing'] = 'missing'
typing_calls.clear()
asyncio.run(keep_typing_for(0.05))
check(
    'an MCP without the tool is asked once and then left alone',
    len(typing_calls) == 1,
    typing_calls,
)
typing_calls.clear()
check(
    'and is not asked again for a good while',
    asyncio.run(zp.send_typing(ACCOUNT_ID, 'u1')) is False
    and not typing_calls
    and zp._TYPING_OFF_UNTIL[ACCOUNT_ID] > time.time() + 60,
)

# ------------------------------------------------------------
# 4. The bot is told what Zalo can render
# ------------------------------------------------------------
personal_prompt = chatbot_runtime._CAU_ZALO_CA_NHAN
check(
    'the personal-Zalo bot prompt mentions bold and colours',
    '**đậm**' in personal_prompt and '{red:...}' in personal_prompt,
)

print()
if failures:
    print(f'{len(failures)} FAIL: ' + ', '.join(failures))
    sys.exit(1)
print('ALL PASS')
