"""A connector's risk warning has to SHOW at the moment the user decides, not sit unused in a file.

    python tests/run.py canh_bao_rui_ro

No pytest needed, no network.

Background: the `risk` field of mcp-catalog.json used to be drawn ONLY in the QR flow (openQrFlow)
and in the change-permission dialog. For 15 of the 16 connectors that carry a warning, nothing was
ever shown when the user pressed Connect, google-keep (a token with full Google account access) and
zalo among them. This test keeps that bug from coming back.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import json
import re
import sys

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


CONSOLE = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')


def function_body(name):
    """The body of a JS function, from its first `{` to the brace that balances it."""
    start = CONSOLE.index('{', CONSOLE.index(f'function {name}('))
    depth = 0
    for pos in range(start, len(CONSOLE)):
        ch = CONSOLE[pos]
        if ch not in '{}':
            continue
        depth += 1 if ch == '{' else -1
        if depth == 0:
            return CONSOLE[start : pos + 1]
    raise AssertionError(f'không cắt được thân hàm {name}')


def second_param(name):
    return re.search(rf'function {name}\(\w+, (\w+)', CONSOLE).group(1)


def joined_or_pass(items):
    return ', '.join(items) or 'đạt'


# ---- every one of the three connect flows draws the warning ----
for flow in ('openApikeyFlow', 'openOauthFlow', 'openQrFlow'):
    body = function_body(flow)
    check(f'{flow} có vẽ khối cảnh báo rủi ro (conn-risk)', 'conn-risk' in body)
    # The connector is the second parameter, whatever the function calls it.
    guard = re.escape(second_param(flow)) + r'\.risk\s*\?'
    check(
        f'{flow} chỉ vẽ khi connector THẬT SỰ có cảnh báo (không hiện hộp rỗng)',
        bool(re.search(guard, body)),
    )

# ---- the catalog: every high-risk connector declares a warning ----
catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
connectors = catalog['connectors']
by_id = {entry['id']: entry for entry in connectors}


def tool_meta(entry):
    return entry.get('tool_meta') or {}


for cid in ['google-keep', 'zalo']:
    check(f'{cid} có khai risk', bool(by_id.get(cid, {}).get('risk')))

# ---- google-keep: the CARD text must spell out how far the damage reaches ----
# Users read this text from the list, before clicking in. The connector is called "Google Keep" so
# the text describes what it DOES, yet the token covers the whole account, and that must be said.
keep = by_id.get('google-keep', {})
card = keep.get('description', '').lower()
check(
    'mô tả thẻ google-keep cảnh báo token toàn quyền tài khoản',
    'google' in card and 'toàn quyền' in card,
)
check(
    'mô tả thẻ nói rõ KHÔNG phải OAuth giới hạn phạm vi',
    any(word in card for word in ('oauth', 'phạm vi')),
)

# What Naota can actually DO stays limited to Keep: that is the reassurance, it must stay true.
keep_tools = [t for level in ('read', 'write', 'danger') for t in tool_meta(keep).get(level) or []]
foreign = [t for t in keep_tools if t.startswith(('gmail', 'drive', 'mail_', 'file_'))]
check(
    'google-keep vẫn chỉ khai tool Keep, không lan sang Gmail/Drive',
    bool(keep_tools) and not foreign,
)

# ---- RULE 1: a connector with DANGER tools must have a warning ----
# pancake-pos (orders, transactions, debts, invoices), botcake (messages customers) and
# webcake-landing (publishes public pages) all once had danger tools and not one word of warning.
unwarned = [e['id'] for e in connectors if tool_meta(e).get('danger') and not e.get('risk')]
check(
    'mọi connector có tool nguy hiểm đều có cảnh báo: ' + joined_or_pass(unwarned),
    unwarned == [],
)

# ---- RULE 2: sharing data with outsiders is ALWAYS danger level ----
# Pushing data out to other people differs in KIND from editing things in house, so every
# connector has to hold the same line. Keep files add_note_collaborator as danger; google-sheets
# once filed *share* as plain write while defaulting to Draft, so sheets were shareable out of
# the box.
SHARING_HINTS = ('share', 'collaborator', 'permissionmember', 'invite')
misfiled = [
    f'{e["id"]}:{t}'
    for e in connectors
    for t in tool_meta(e).get('write') or []
    if any(hint in t.lower() for hint in SHARING_HINTS)
]
check(
    "tool chia sẻ dữ liệu không được xếp mức 'ghi': " + joined_or_pass(misfiled),
    misfiled == [],
)

# ---- RULE 3: a warning must be READABLE, like the instructions ----
# .conn-risk uses white-space: pre-line as well, so line breaks in the JSON show as written.
WRAP_AT = 200
unbroken, overlong = [], []
for entry in connectors:
    text = entry.get('risk') or ''
    if text and '\n' not in text and len(text) > WRAP_AT:
        unbroken.append(f'{entry["id"]}({len(text)})')
    if text and max(len(line) for line in text.split('\n')) > WRAP_AT:
        overlong.append(entry['id'])
check('cảnh báo dài đều có xuống dòng: ' + joined_or_pass(unbroken), unbroken == [])
check('không dòng cảnh báo nào quá dài: ' + joined_or_pass(overlong), overlong == [])

# ---- RULE 4: a warning must not sound LIGHTER than reality ----
# google-workspace once described Draft as "only drafts, creates events, creates documents" while
# its write list held *modify* and *move* as well (editing existing documents, moving Drive files).
workspace = by_id.get('google-workspace', {})
ws_risk = workspace.get('risk', '')
ws_writes = ' '.join(tool_meta(workspace).get('write') or [])
if any(verb in ws_writes for verb in ('modify', 'move')):
    check(
        "cảnh báo google-workspace không dùng chữ 'chỉ' để hạ thấp mức Ghi nháp",
        'chỉ soạn nháp' not in ws_risk,
    )
    mentions = ('sửa tài liệu', 'di chuyển', 'file có sẵn', 'sửa file')
    check(
        'cảnh báo google-workspace có nhắc sửa/di chuyển file có sẵn',
        any(m in ws_risk.lower() for m in mentions),
    )

# ---- RULE 5: a connector that defaults to Full access needs a blunt warning ----
for entry in (e for e in connectors if e.get('default_perm') == 'full'):
    low = (entry.get('risk') or '').lower()
    check(
        f'{entry["id"]} mặc định Toàn quyền -> cảnh báo phải nói rõ điều đó',
        'toàn quyền' in low and any(w in low for w in ('mặc định', 'đang bật')),
    )
    check(
        f'{entry["id"]} mặc định Toàn quyền -> phải chỉ cách hạ quyền xuống',
        any(w in low for w in ('hạ', 'chỉ đọc', 'ghi nháp')),
    )

# ---- CANARY: proves the body cutter really narrows things down ----
qr_body = function_body('openQrFlow')
check(
    'CANARY: thân openQrFlow cắt ra phải NGẮN hơn cả file rất nhiều '
    '-> tức đang soi đúng một hàm chứ không phải quét cả console.js',
    0 < len(qr_body) < len(CONSOLE) / 4,
)

if failures:
    print(f'\nFAIL - test_canh_bao_rui_ro: {len(failures)} lỗi: {failures}')
    sys.exit(1)
print('\nOK - test_canh_bao_rui_ro: tất cả pass')
