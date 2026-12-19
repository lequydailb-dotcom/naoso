"""Every chat box of the OWNER gets the same toolkit, not only the Code page.

    python tests/run.py moi_khung_chat

The request: not just the Code page, every chat box must offer the same functions. What must hold:
  - An ordinary chat box works in the pinned folder (if any) and then the brain root, at Full
    access, so it has a terminal, file edit and search, restore points and 150 tool rounds.
  - The Code page still follows the session's permission chip.
  - The owner's Telegram takes the same road; a customer bot (even one at Full access) gets NO
    terminal.
  - Notes in the brain are written as before: no line numbers added, no read required first.
"""

from _paths import ROOT, SERVER  # noqa: E402

import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-moikhung-'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH)

import coding_store  # noqa: E402
import main  # noqa: E402
import mcp_hub  # noqa: E402

failed = []


def check(label, passed, detail=''):
    note = '' if passed else f'  [{str(detail)[:300]}]'
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


brain_dir = SCRATCH / 'brain'
(brain_dir / 'notes').mkdir(parents=True)
(brain_dir / 'notes' / 'a.md').write_text('dòng một\ndòng hai\n', encoding='utf-8')
pinned_dir = SCRATCH / 'du-an-ghim'
pinned_dir.mkdir()
(pinned_dir / 'app.py').write_text('print(1)\n', encoding='utf-8')
BRAIN = str(brain_dir.resolve())
PINNED = str(pinned_dir.resolve())


def web_turn(session_id, channel='web'):
    return main._coding_ctx_luot({'id': session_id, 'channel': channel}, BRAIN)


def toolkit(mode, context=None):
    """(tools, route) of the built-in hub for one turn; no context means a bot or background turn."""
    if context is None:
        return mcp_hub._builtin_tools(mode, BRAIN)
    roots = list(context.workspace_roots)
    return mcp_hub._builtin_tools(mode, BRAIN, workspace_root=roots, coding_ctx_cua_phien=context)


def call(route, tool, args):
    return asyncio.run(route[tool]['call'](args))


# Part 1: the context of each kind of turn.
plain = web_turn('s-thuong')
check(
    'an ordinary chat box has a context rooted at the brain, at full',
    plain is not None and (plain.workspace_root, plain.permission_mode) == (BRAIN, 'full'),
    plain,
)
check('an ordinary chat box reports back to its own web chat', plain.chat_id == 'web:s-thuong')

folder = coding_store.them_thu_muc(str(pinned_dir), brain=BRAIN)
coding_store.dat_rang_buoc('s-ghim', thu_muc_id=folder['id'])
pinned = web_turn('s-ghim')
check(
    'with a pinned folder, that folder comes first and the brain stays in the list',
    pinned.workspace_root == PINNED and BRAIN in pinned.workspace_roots,
    pinned,
)

coding_store.dat_rang_buoc('s-code', thu_muc_id=folder['id'], muc_quyen='auto')
code_page = web_turn('s-code', channel=coding_store.KENH)
check(
    'the Code page still follows its permission chip',
    (code_page.permission_mode, code_page.workspace_root) == ('auto', PINNED),
    code_page,
)

telegram = main._coding_ctx_luot(None, BRAIN, sid='tg-123', chat_id='123')
check(
    "the owner's Telegram has a context that reports to the Telegram chat id",
    telegram is not None and (telegram.chat_id, telegram.permission_mode) == ('123', 'full'),
    telegram,
)
check('with no known session there is no context', main._coding_ctx_luot(None, BRAIN) is None)

main_text = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'the dashboard path hands over the session of every chat box (not only Coding)',
    'coding_row=t.row, owner_sid=t.sid' in main_text,
)
TELEGRAM_OWNER_ONLY = (
    'owner = not turn.bot',
    'owner_sid=str(turn.conv_sid or f"{turn.channel}-{turn.chat_id}") if owner else ""',
)
check(
    'Telegram: a customer bot gets NO context (a terminal is not for strangers)',
    all(line in main_text for line in TELEGRAM_OWNER_ONLY),
)
check(
    'a /plan turn in an ordinary chat box drops to suggest',
    'mode=_muc_quyen_luot_chat(t.row, t.message),' in main_text,
)

# Part 2: the toolkit of an ordinary chat box.
plain = web_turn('s-thuong')
tools, route = toolkit('full', plain)
available = set(route)
check(
    'an ordinary chat box has a terminal and process control',
    {'naota_terminal', 'naota_process'} <= available,
)
check(
    'an ordinary chat box has file edit, file search and the web',
    {'naota_edit_file', 'naota_search_files', 'naota_web_search', 'naota_web_fetch'} <= available,
)
shown, _deferred = mcp_hub._apply_lazy(tools, route, force=True)
check(
    'file edit and search are shown directly in an ordinary chat box',
    {'naota_edit_file', 'naota_search_files'} <= {tool['fn'] for tool in shown},
)
read_back = call(route, 'naota_read_file', {'path': 'notes/a.md'})
check(
    'a brain note reads as before, with no line numbers',
    read_back == 'dòng một\ndòng hai\n',
    read_back,
)
written = call(route, 'naota_write_file', {'path': 'notes/a.md', 'content': 'mới'})
check('overwriting a brain note needs no read first', written.startswith('Đã ghi'), written)
_tools, plan_route = toolkit('suggest', plain)
check('a /plan turn in an ordinary chat box has no terminal', 'naota_terminal' not in plan_route)

# A pinned folder OUTSIDE the brain is fenced the way the Code page is.
_tools, pinned_route = toolkit('full', web_turn('s-ghim'))
blind = call(pinned_route, 'naota_write_file', {'path': str(pinned_dir / 'app.py'), 'content': 'x'})
check(
    'a pinned folder outside the brain: overwriting an unread file is blocked',
    blind.startswith('ERROR'),
    blind,
)

if os.name == 'nt':
    print('bỏ qua: chạy terminal thật cần bash (Windows CI)')
else:
    where = call(route, 'naota_terminal', {'command': 'pwd'})
    check(
        "an ordinary chat box's terminal starts at the brain root",
        where.rstrip().endswith(BRAIN),
        where,
    )

# Part 3: customer bots.
_tools, bot_route = toolkit('full')
check(
    'a turn with no context (bot, background job) has no terminal',
    'naota_terminal' not in bot_route,
)
check(
    'a customer bot has no web tools',
    {'naota_web_search', 'naota_web_fetch'} <= mcp_hub.OWNER_ONLY_TOOLS,
)

# Part 4: undo in every chat box.
coding_js = (ROOT / 'dashboard' / 'coding.js').read_text(encoding='utf-8')
check(
    "the composer's + menu has an Undo entry",
    all(
        re.search(pattern, coding_js)
        for pattern in (r"id: ['\"]undo['\"]", r"label: ['\"]cp\.undo['\"]")
    ),
)

print()
if failed:
    print(f'THẤT BẠI {len(failed)}: {failed}')
    sys.exit(1)
print('OK - test_moi_khung_chat: tất cả pass')
