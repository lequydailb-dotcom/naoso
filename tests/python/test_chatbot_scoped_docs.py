"""Documents scoped to one chat: a single bot in many customer groups, each group reading only its
own customer's file.

    python tests/run.py chatbot_scoped_docs      (no network)

A wedding studio runs one "read_docs" bot in many Zalo groups (one group per signed customer) and
keeps one file per customer: contract, deposit, promises. In a given chat the bot must be able to
read that customer's whole file and nothing of anyone else's: no chunk in the prompt, no search
hit, no file name in a listing. A user proposed this and wrote the acceptance checks pinned here:

  - files A and B both mention "cọc": searching in group A shows only A, in group B only B;
  - in group A, naota_docs_read on B's path answers "không có tài liệu";
  - in group A, naota_docs_list never names B;
  - the same holds in-process (API engines) and through the hub over HTTP (Claude Code, Codex).

Plus the rules that keep it fail-closed: the chat id comes from the turn the server bound, never
from a tool argument; no turn means no scoped document at all; a scoped file is never part of the
shared index or of the role profile.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-scoped-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_doc_tools  # noqa: E402
import chatbot_grounding  # noqa: E402
import chatbot_reply_policy  # noqa: E402
import mcp_hub  # noqa: E402
import turn_context  # noqa: E402

failures = []


def check(name, cond, more=''):
    shown = ('  [' + str(more)[:300] + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


def wait(coroutine):
    return asyncio.run(coroutine)


BRAIN = Path(tempfile.mkdtemp(prefix='naota-scoped-brain-')).resolve()
GROUP_A, GROUP_B, GROUP_C = '7012345678901234567', '7098765432109876543', '-1001234567'
LAN_FILE = f'rieng-theo-nhom/{GROUP_A}/ho-so-lan.md'
HOA_FILE = f'rieng-theo-nhom/{GROUP_B}/ho-so-hoa.md'

BRAIN_FILES = {
    'faq/bang-gia.md': '# Bảng giá chụp cưới\n\n## Gói cơ bản\n\nGói cơ bản 15 triệu, gồm 2 váy.\n',
    LAN_FILE: (
        '---\ntype: ho-so\n---\n# Hồ sơ cô dâu Lan\n\n## Tiền cọc\n\n'
        'Đã cọc 5 triệu ngày 01/10. Còn lại 10 triệu.\n\n## Hẹn\n\nHẹn gửi album thử 20/10.\n'
    ),
    HOA_FILE: '# Hồ sơ cô dâu Hoa\n\n## Tiền cọc\n\nĐã cọc 8 triệu ngày 05/10. Còn lại 12 triệu.\n',
    # The frontmatter decides, not the folder: this one sits in another folder but belongs to A.
    'rieng-theo-nhom/tam/phu-luc-lan.md': (
        f'---\nchat_scope: {GROUP_A}\n---\n# Phụ lục Lan\n\nThêm một váy cưới đỏ.\n'
    ),
    # Scoped by frontmatter outside the folder, as an inline list with a Telegram-style negative id
    # that has to stay text.
    'khach/ho-so-minh.md': (
        f'---\nchat_scope: ["{GROUP_C}", 7000000000000000001]\n---\n# Hồ sơ Minh\n\n'
        '## Tiền cọc\n\nĐã cọc 3 triệu.\n'
    ),
    # The block-list form.
    'khach/ho-so-tuan.md': (
        f'---\ntitle: Tuấn\nchat_scope:\n  - {GROUP_B}\n  - nhom-khac\n---\n# Hồ sơ Tuấn\n\nCọc 2 triệu.\n'
    ),
    # Directly inside the folder with no scope: nobody sees it.
    'rieng-theo-nhom/ghi-chu-chung.md': '# Ghi chú\n\nTiền cọc của mọi khách: xem từng hồ sơ.\n',
    # A folder of that name further down is hidden from everyone, not shared with everyone.
    'cu/rieng-theo-nhom/ho-so-cu.md': '# Hồ sơ cũ\n\nĐã cọc 1 triệu.\n',
    # `chat_scope:` followed by nothing: nobody.
    'khach/rong.md': '---\nchat_scope:\n---\n# Rỗng\n\nCọc gì đó.\n',
}
for relative, text in BRAIN_FILES.items():
    target = BRAIN / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def hit_paths(hits):
    return {str(hit.get('path') or '').replace('\\', '/') for hit in hits}


def visible(chat=None):
    if chat is None:
        return set(chatbot_grounding.ds_tai_lieu(BRAIN))
    return set(chatbot_grounding.ds_tai_lieu(BRAIN, chat))


# --- 1. the frontmatter parser keeps ids as exact text
parse_scope = chatbot_grounding._parse_scope
SCOPE_CASES = (
    ('scalar id', f'chat_scope: {GROUP_A}', (GROUP_A,)),
    ('quoted negative id stays text', 'chat_scope: "-100123"', ('-100123',)),
    ('leading zero kept (YAML would make it a number)', 'chat_scope: 0123', ('0123',)),
    ('inline list', 'chat_scope: [a, \'b\', "c"]', ('a', 'b', 'c')),
    ('block list', 'x: 1\nchat_scope:\n  - a\n  - b\ny: 2', ('a', 'b')),
    ('empty value: nobody', 'chat_scope:', ()),
)
for label, frontmatter, expected in SCOPE_CASES:
    check(label, parse_scope(frontmatter) == expected)
check('no key: not scoped', parse_scope('type: faq') is None)
check('an indented key is not the key', parse_scope('meta:\n  chat_scope: a') is None)

# --- 2. a scoped file never enters the shared index
shared = visible()
check('shared documents: only the price list', shared == {'faq/bang-gia.md'}, shared)
indexed = hit_paths(chatbot_grounding.chi_muc(BRAIN)['manh'])
check('shared keyword index has no scoped chunk', indexed == {'faq/bang-gia.md'}, indexed)
check(
    "search without a chat: no 'cọc' file at all",
    not hit_paths(chatbot_grounding.tim(BRAIN, 'tiền cọc còn lại bao nhiêu', 10))
    & {LAN_FILE, HOA_FILE},
)

seen_in_a = visible(GROUP_A)
check(
    'group A sees the shared list plus its own two files',
    seen_in_a == {'faq/bang-gia.md', LAN_FILE, 'rieng-theo-nhom/tam/phu-luc-lan.md'},
    seen_in_a,
)
seen_in_b = visible(GROUP_B)
check(
    'group B sees its folder file and the block-list file',
    seen_in_b == {'faq/bang-gia.md', HOA_FILE, 'khach/ho-so-tuan.md'},
    seen_in_b,
)
check('an inline-list id matches', 'khach/ho-so-minh.md' in visible(GROUP_C))
check('the second id of a list matches', 'khach/ho-so-minh.md' in visible('7000000000000000001'))
for chat in (GROUP_A, GROUP_B, GROUP_C, 'nhom-khac', 'tam'):
    seen = visible(chat)
    check(
        f'nobody sees the unscoped folder file ({chat})',
        'rieng-theo-nhom/ghi-chu-chung.md' not in seen,
    )
    check(
        f'nobody sees a nested rieng-theo-nhom folder ({chat})',
        'cu/rieng-theo-nhom/ho-so-cu.md' not in seen,
    )
    check(f'nobody sees an empty chat_scope ({chat})', 'khach/rong.md' not in seen)
check(
    'the folder name loses to the frontmatter line',
    'rieng-theo-nhom/tam/phu-luc-lan.md' not in visible('tam'),
)
check('a blank chat id is no chat', visible('  ') == shared)

# --- 3. pre-turn search: both files mention "cọc", each group gets its own
DEPOSIT_QUESTION = 'Em đã cọc bao nhiêu tiền rồi, tiền cọc còn lại bao nhiêu?'


def pre_search(chat=None, limit=4, linked=None):
    if chat is None and linked is None:
        return chatbot_grounding.thu_thap(BRAIN, DEPOSIT_QUESTION, limit)
    return chatbot_grounding.thu_thap(BRAIN, DEPOSIT_QUESTION, limit, linked, chat)


def sources_mention(found, name):
    return any(name in source for source in found['nguon'])


found_a = pre_search(GROUP_A)
found_b = pre_search(GROUP_B)
check(
    'group A: found, from A only',
    found_a['co']
    and sources_mention(found_a, 'ho-so-lan')
    and not sources_mention(found_a, 'ho-so-hoa'),
    found_a['nguon'],
)
check(
    "group A: B's numbers never reach the prompt",
    '8 triệu' not in found_a['khoi'] and '5 triệu' in found_a['khoi'],
)
check(
    'group B: found, from B only',
    found_b['co']
    and sources_mention(found_b, 'ho-so-hoa')
    and not sources_mention(found_b, 'ho-so-lan'),
    found_b['nguon'],
)
check("group B: A's numbers never reach the prompt", '5 triệu' not in found_b['khoi'])
check(
    'again in A after B (per-chat cache slots do not mix)',
    '8 triệu' not in pre_search(GROUP_A)['khoi'],
)
found_nowhere = pre_search()
check(
    'no chat: no customer file in the prompt',
    '5 triệu' not in found_nowhere['khoi'] and '8 triệu' not in found_nowhere['khoi'],
)
LINKED_DOCS = [
    {'path': 'gdoc:abc', 'title': 'Chính sách cọc', 'text': 'Cọc tối thiểu 30% giá trị gói.'}
]
found_linked = pre_search(GROUP_A, limit=6, linked=LINKED_DOCS)
check(
    "linked Google docs and the chat's file search together",
    'gdoc:abc' in found_linked['nguon'] or sources_mention(found_linked, 'ho-so-lan'),
    found_linked['nguon'],
)

# --- 4. the three tools in-process (API engines): the chat comes from the bound turn
tools, routes = chatbot_doc_tools.build(BRAIN)
# The document tools read the documents of the bot's Agent (chatbot_doc_tools.turn_files). This
# Agent lists the price list plus the files scoped by frontmatter, since a scoped file outside
# `rieng-theo-nhom/` can only be reached when it is listed.
chatbot_doc_tools.turn_files = lambda: (
    'faq/bang-gia.md',
    'khach/ho-so-minh.md',
    'khach/ho-so-tuan.md',
    'khach/rong.md',
    'cu/rieng-theo-nhom/ho-so-cu.md',
)


def use_tool(name, args=None):
    return wait(routes[name]['call'](args or {}))


def bind_group(chat):
    return turn_context.bind(turn_context.make('zalo_personal', 'u1', 'group', chat, False))


def inside_group(chat, name, args=None):
    token = bind_group(chat)
    try:
        return use_tool(name, args)
    finally:
        turn_context.reset(token)


search_a = inside_group(GROUP_A, 'naota_docs_search', {'query': 'cọc'})
search_b = inside_group(GROUP_B, 'naota_docs_search', {'query': 'cọc'})
check(
    "search 'cọc' in group A: A only",
    'ho-so-lan' in search_a and 'ho-so-hoa' not in search_a and '8 triệu' not in search_a,
    search_a,
)
check(
    "search 'cọc' in group B: B only",
    'ho-so-hoa' in search_b and 'ho-so-lan' not in search_b and '5 triệu' not in search_b,
    search_b,
)
cross_read = inside_group(GROUP_A, 'naota_docs_read', {'path': HOA_FILE})
check(
    "read B's file from group A: 'không có tài liệu'",
    cross_read.startswith('ERROR: không có tài liệu'),
    cross_read,
)
check(
    'read B by bare file name from group A: no',
    inside_group(GROUP_A, 'naota_docs_read', {'path': 'ho-so-hoa.md'}).startswith('ERROR'),
)
check(
    'read B with ../ tricks from group A: no',
    inside_group(
        GROUP_A, 'naota_docs_read', {'path': f'rieng-theo-nhom/{GROUP_A}/../{GROUP_B}/ho-so-hoa.md'}
    ).startswith('ERROR'),
)
own_read = inside_group(GROUP_A, 'naota_docs_read', {'path': 'ho-so-lan.md'})
check(
    'read own file in group A: whole file, frontmatter stripped',
    'Hẹn gửi album thử' in own_read and 'type: ho-so' not in own_read,
    own_read[:200],
)
listing_a = inside_group(GROUP_A, 'naota_docs_list')
check(
    "list in group A: own files, never B's name",
    'ho-so-lan' in listing_a
    and 'phu-luc-lan' in listing_a
    and not any(other in listing_a for other in ('ho-so-hoa', 'ho-so-tuan', 'ho-so-minh')),
    listing_a,
)
listing_unbound = use_tool('naota_docs_list')
check(
    'list with no turn: shared documents only',
    'bang-gia' in listing_unbound and 'ho-so' not in listing_unbound,
    listing_unbound,
)
check(
    'read with no turn: a scoped file does not open',
    use_tool('naota_docs_read', {'path': LAN_FILE}).startswith('ERROR'),
)
check(
    "a 'chat_id' tool argument is ignored",
    'ho-so-hoa' not in use_tool('naota_docs_search', {'query': 'cọc', 'chat_id': GROUP_B}),
)
contents_a = chatbot_doc_tools.table_of_contents(BRAIN, chat_id=GROUP_A)
check(
    "reply judge's table of contents in group A: A's file, not B's",
    'ho-so-lan' in contents_a and 'ho-so-hoa' not in contents_a,
    contents_a,
)
check(
    'table of contents with no chat: no scoped file',
    'ho-so' not in chatbot_doc_tools.table_of_contents(BRAIN),
)


# --- 5. the hub over HTTP (Claude Code / Codex): the chat comes from the X-Naota-Turn key
class HubRequest:
    """The few parts of a Starlette request that mcp_hub.handle_http touches."""

    def __init__(self, payload, headers):
        self.payload = payload
        self.headers = {key.lower(): value for key, value in headers.items()}

    async def json(self):
        return self.payload


def over_http(name, args, turn_key):
    headers = {
        'authorization': f'Bearer {mcp_hub.hub_token()}',
        'x-naota-mode': 'read_docs',
        'x-naota-vault': str(BRAIN),
        'x-naota-bot': '1',
    }
    if turn_key:
        headers[turn_context.HEADER] = turn_key
    payload = {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {'name': name, 'arguments': args},
    }
    reply = wait(mcp_hub.handle_http(HubRequest(payload, headers)))
    return json.loads(reply.body)['result']['content'][0]['text']


token_a = bind_group(GROUP_A)
key_a = turn_context.issue_key()
try:
    http_search_a = over_http('naota_docs_search', {'query': 'cọc'}, key_a)
    http_cross_read = over_http('naota_docs_read', {'path': HOA_FILE}, key_a)
    http_listing_a = over_http('naota_docs_list', {}, key_a)
finally:
    turn_context.reset(token_a)
check(
    "HTTP search 'cọc' with group A's key: A only",
    'ho-so-lan' in http_search_a and 'ho-so-hoa' not in http_search_a,
    http_search_a,
)
check(
    "HTTP read of B with group A's key: 'không có tài liệu'",
    http_cross_read.startswith('ERROR: không có tài liệu'),
    http_cross_read,
)
check(
    "HTTP list with group A's key: never B's name",
    'ho-so-lan' in http_listing_a and 'ho-so-hoa' not in http_listing_a,
    http_listing_a,
)
token_b = bind_group(GROUP_B)
key_b = turn_context.issue_key()
try:
    http_search_b = over_http('naota_docs_search', {'query': 'cọc'}, key_b)
finally:
    turn_context.reset(token_b)
check(
    "HTTP search 'cọc' with group B's key: B only",
    'ho-so-hoa' in http_search_b and 'ho-so-lan' not in http_search_b,
    http_search_b,
)
for label, key in (
    ('HTTP with no key: no scoped file', None),
    ('HTTP with a forged key: no scoped file', 'gia-mao-khoa'),
    ('HTTP with a key whose turn ended: no scoped file', key_a),
):
    check(label, 'ho-so' not in over_http('naota_docs_list', {}, key))

# --- 6. the role profile, shared by every chat, never names a customer's file
titles = chatbot_reply_policy.list_doc_titles(str(BRAIN))
check(
    'role profile titles: no scoped file',
    not any(title.startswith('ho-so') or title in ('phu-luc-lan', 'rong') for title in titles),
    titles,
)
check('role profile titles: shared file still there', 'bang-gia' in titles, titles)
check(
    'a brain whose only documents are scoped still has documents',
    chatbot_grounding.has_scoped_docs(BRAIN),
)

# --- 7. the bot runtime hands the message's chat to the pre-turn search
import chatbot_runtime  # noqa: E402

chatbot_runtime._deps['brain_root'] = lambda _b: str(BRAIN)
STUDIO_BOT = {'id': 'bot_soho', 'brain': 'soho', 'muc_quyen': 'read_docs'}
runtime_a = wait(chatbot_runtime._tra_tai_lieu('bot_soho', STUDIO_BOT, DEPOSIT_QUESTION, GROUP_A))
check(
    "runtime pre-turn search in group A: A's file",
    sources_mention(runtime_a, 'ho-so-lan') and '8 triệu' not in runtime_a['khoi'],
    runtime_a['nguon'],
)
runtime_none = wait(chatbot_runtime._tra_tai_lieu('bot_soho', STUDIO_BOT, DEPOSIT_QUESTION))
check(
    'runtime pre-turn search without a chat (Try bot): no customer file',
    '5 triệu' not in runtime_none['khoi'] and '8 triệu' not in runtime_none['khoi'],
)
judge_b = wait(
    chatbot_runtime._tra_cho_phan_xu('bot_soho', STUDIO_BOT, 'album thử gửi chưa', GROUP_B)
)
check(
    "reply judge lookup in group B never shows A's file",
    'ho-so-lan' not in json.dumps(judge_b, ensure_ascii=False),
    judge_b,
)

print()
if failures:
    print(f'{len(failures)} FAIL: {failures}')
    sys.exit(1)
print('all ok')
