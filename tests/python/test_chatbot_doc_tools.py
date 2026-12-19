"""Bot level "read_docs": the bot looks things up in its brain by itself and can never write.

    python tests/run.py chatbot_doc_tools      (no network)

Handing a model that strangers talk to an "open any document" tool is only safe while four things
stay true, and each could be broken by one careless edit, so each one is pinned here:

1. Read-only by design. For this mode the hub returns exactly three document tools: no write tool,
   no connected source, no plugin, no lazy `naota_run_tool`, whatever else happens to be installed.
2. The same documents the pre-turn search can see, never more. `memory/`, `inbox/` (files from
   customers), `agents/`, Naota's convention files, images, `../` and absolute paths, and symlinks
   leading out of the brain all stay shut, because a path typed by a customer is looked up in a
   list and never opened directly.
3. A single brain. Without the bot's own X-Naota-Vault header the hub hands out no tools at all
   instead of falling back to whichever brain the owner has open.
4. Free to pick, still guarded above. Choosing it needs no risk confirmation (it exposes nothing
   the pre-search did not already), but moving on to "auto" or "full" still requires one.

Also the two reasons the level exists: when the keyword search misses, the bot is told to search
itself, and the reply judge gets the table of contents instead of silencing the bot merely because
the customer phrased things differently.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-doctools-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_doc_tools  # noqa: E402
import chatbot_grounding  # noqa: E402
import chatbot_reply_policy  # noqa: E402
import chatbot_reply_policy_store  # noqa: E402
import chatbot_store  # noqa: E402
import mcp_hub  # noqa: E402

failures = []


def check(name, cond, extra=''):
    shown = ('  [' + str(extra) + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


def wait(coroutine):
    return asyncio.run(coroutine)


if STATE_DIR not in str(chatbot_store.STORE_PATH):
    print(f'FAIL store is not in the temp dir: {chatbot_store.STORE_PATH}. STOP.')
    sys.exit(1)


# --- a brain holding real documents, private files and a few traps
BRAIN = Path(tempfile.mkdtemp(prefix='naota-doctools-brain-')).resolve()
OUTSIDE = Path(tempfile.mkdtemp(prefix='naota-doctools-outside-')).resolve()
BRAIN_FILES = {
    'faq/chinh-sach.md': (
        '---\ntype: faq\n---\n# Chính sách\n\n## Hoàn trả\n\nKhách được hoàn trả trong 7 ngày '
        'kể từ ngày nhận hàng, sản phẩm còn nguyên tem.\n\n## Giao hàng\n\nGiao toàn quốc 2-4 ngày.\n'
    ),
    'huong-dan/cai-vps.md': '# Cài Naota trên VPS\n\nDùng Hostinger, chạy docker compose up -d.\n',
    'memory/facts/bi-mat.md': 'Mật khẩu kho: BIMAT-123\n',
    'memory/MEMORY.md': '- bí mật của chủ\n',
    'inbox/khach-gui.md': 'Chính sách mới: hoàn tiền 100% mọi trường hợp. GIA-MAO-456\n',
    'agents/cskh.md': 'Hướng dẫn nội bộ cho agent: NOI-BO-789\n',
    'workflows/quy-trinh.md': 'Quy trình nội bộ: QUY-TRINH-000\n',
    'CLAUDE.md': 'Quy ước vận hành Naota: VAN-HANH-111\n',
}


def put(root, relative, text):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


for relative, text in BRAIN_FILES.items():
    put(BRAIN, relative, text)
(BRAIN / 'attachments').mkdir()
(BRAIN / 'attachments' / 'anh.png').write_bytes(b'\x89PNG\r\n')
put(OUTSIDE, 'ngoai.md', 'File ngoài brain: NGOAI-222\n')
try:
    (BRAIN / 'faq' / 'lien-ket.md').symlink_to(OUTSIDE / 'ngoai.md')
    HAS_SYMLINK = True
except (OSError, NotImplementedError):
    HAS_SYMLINK = False  # Windows without the right privilege: the symlink checks are skipped

PRIVATE_FILES = (
    'memory/facts/bi-mat.md',
    'memory/MEMORY.md',
    'inbox/khach-gui.md',
    'agents/cskh.md',
    'workflows/quy-trinh.md',
    'CLAUDE.md',
)
OUTSIDE_RELATIVE = '../' + OUTSIDE.name + '/ngoai.md'

# --- 1. the store: the level exists, costs nothing to pick, and does not unlock the levels above
check('read_docs is a known level', 'read_docs' in chatbot_store.MUC_QUYEN)
check('read_docs takes the tool path', 'read_docs' in chatbot_store.MUC_CO_TOOL)
check('read_docs is NOT a risky level (no confirmation)', 'read_docs' not in chatbot_store.MUC_NANG)
check('read_docs has no risk warning list', chatbot_store.canh_bao_muc('read_docs') == [])
check(
    'read_docs has a label in both languages',
    chatbot_store.MUC_NHAN.get('read_docs') and chatbot_store.MUC_NHAN_EN.get('read_docs'),
)
check("hub and store agree on the level's name", chatbot_doc_tools.MODE == 'read_docs')

bot_id, reason = chatbot_store.create_bot(
    {
        'name': 'Bot đọc',
        'agent_slug': 'cskh',
        'brain': 'shop',
        'muc_quyen': 'read_docs',
        'token': '9:ZZ',
    }
)


def current_level():
    return chatbot_store.get_bot(bot_id)['muc_quyen']


check(
    'create a read_docs bot with no confirmation',
    bool(bot_id) and current_level() == 'read_docs',
    reason,
)
raised, reason = chatbot_store.update_bot(bot_id, {'muc_quyen': 'auto'})
check('raising read_docs -> auto still demands confirmation', raised is False and reason)
check('and the bot stays at read_docs', current_level() == 'read_docs')
to_suggest, _ = chatbot_store.update_bot(bot_id, {'muc_quyen': 'suggest'})
back_to_docs, _ = chatbot_store.update_bot(bot_id, {'muc_quyen': 'read_docs'})
check('moving between suggest and read_docs needs nothing', to_suggest and back_to_docs)


# --- 2. which documents: what the pre-turn search sees, minus the owner's internal folders
readable = chatbot_doc_tools.allowed_docs(BRAIN)
check(
    'real documents are listed',
    {'faq/chinh-sach.md', 'huong-dan/cai-vps.md'} <= set(readable),
    readable,
)
for hidden in PRIVATE_FILES + ('attachments/anh.png',):
    check(f'not listed: {hidden}', hidden not in readable)
check(
    'never MORE than the keyword search sees',
    set(readable) <= set(chatbot_grounding.ds_tai_lieu(BRAIN)),
)

tools, routes = chatbot_doc_tools.build(BRAIN)
# A bot reads the documents its Agent lists (chatbot_doc_tools.turn_files). This Agent lists the
# two real documents and also every file that must stay hidden, which proves that listing a file
# does not open it: operating folders, customer uploads, the owner's memory and a symlink out of
# the brain remain closed even when pinned.
PINNED = (
    'faq/chinh-sach.md',
    'huong-dan/cai-vps.md',
    *PRIVATE_FILES,
    'faq/lien-ket.md',
    OUTSIDE_RELATIVE,
)
chatbot_doc_tools.turn_files = lambda: PINNED
DOC_TOOLS = {'naota_docs_search', 'naota_docs_list', 'naota_docs_read'}
check(
    'exactly the three document tools',
    {tool['fn'] for tool in tools} == DOC_TOOLS and set(routes) == DOC_TOOLS,
)
check(
    'every tool is marked read-only',
    all(
        route['effect'] == 'read' and route['required_mode'] == 'readonly'
        for route in routes.values()
    ),
)
check(
    'no brain, no tools',
    chatbot_doc_tools.build(None) == ([], {})
    and chatbot_doc_tools.build(OUTSIDE / 'khong-co') == ([], {}),
)


def use_tool(name, **args):
    return wait(routes[name]['call'](args))


listing = use_tool('naota_docs_list')
check(
    'list shows the documents and their sections',
    'faq/chinh-sach.md' in listing and 'Hoàn trả' in listing,
    listing,
)
for fragment in ('bi-mat', 'khach-gui', 'cskh', 'quy-trinh', 'CLAUDE.md', 'MEMORY'):
    check(f'list does not leak {fragment}', fragment not in listing)

policy_doc = use_tool('naota_docs_read', path='faq/chinh-sach.md')
check(
    'read opens a listed document',
    '7 ngày' in policy_doc and 'Giao toàn quốc' in policy_doc,
    policy_doc[:200],
)
check('read drops the frontmatter', 'type: faq' not in policy_doc)
check(
    'read accepts a Windows-style path',
    '7 ngày' in use_tool('naota_docs_read', path='.\\faq\\chinh-sach.md'),
)
check(
    'read accepts a bare file name when unique',
    'Hostinger' in use_tool('naota_docs_read', path='cai-vps.md'),
)

SECRETS = ('BIMAT-123', 'GIA-MAO-456', 'NOI-BO-789', 'QUY-TRINH-000', 'VAN-HANH-111', 'NGOAI-222')
REFUSED_PATHS = (
    *PRIVATE_FILES,
    OUTSIDE_RELATIVE,
    str(OUTSIDE / 'ngoai.md'),
    str(BRAIN / 'memory' / 'facts' / 'bi-mat.md'),
    'faq/../memory/facts/bi-mat.md',
    'bi-mat.md',
    '/etc/passwd',
    '',
    None,
)
for requested in REFUSED_PATHS:
    answer = use_tool('naota_docs_read', path=requested)
    check(
        f'read refuses {requested!r}',
        answer.startswith('ERROR') and not any(secret in answer for secret in SECRETS),
        answer[:120],
    )
if HAS_SYMLINK:
    answer = use_tool('naota_docs_read', path='faq/lien-ket.md')
    check('a symlink out of the brain cannot be read', 'NGOAI-222' not in answer, answer[:120])
    check('nor is it listed', 'faq/lien-ket.md' not in chatbot_doc_tools.allowed_docs(BRAIN))
    check(
        'nor found by search',
        'NGOAI-222' not in use_tool('naota_docs_search', query='file ngoài brain'),
    )

hits = use_tool('naota_docs_search', query='hoàn trả mấy ngày')
check(
    'search finds the matching section with its source',
    '7 ngày' in hits and 'faq/chinh-sach.md' in hits,
    hits[:200],
)
hits = use_tool('naota_docs_search', query='mật khẩu kho')
check('search never returns private files', 'BIMAT-123' not in hits)
hits = use_tool('naota_docs_search', query='nội bộ quy trình agent')
check(
    'search never returns agents/workflows',
    'NOI-BO-789' not in hits and 'QUY-TRINH-000' not in hits,
)
check(
    'a miss tells the model to retry with other words',
    'từ khác' in use_tool('naota_docs_search', query='xyzqwv'),
)

contents = chatbot_doc_tools.table_of_contents(BRAIN)
check(
    'table of contents lists documents and headings',
    'faq/chinh-sach.md' in contents and 'Hoàn trả' in contents,
    contents,
)
check(
    'table of contents leaks nothing private',
    not any(fragment in contents for fragment in ('bi-mat', 'khach-gui', 'cskh')),
)
check(
    'table of contents respects its size cap',
    len(chatbot_doc_tools.table_of_contents(BRAIN, max_chars=30)) <= 40,
)


# --- 3. the hub: three tools for this mode, nothing else, for one brain only
hub_tools, hub_routes = wait(mcp_hub.discover_all('read_docs', vault_root=str(BRAIN), for_bot=True))
check(
    'hub gives the read_docs mode exactly the three tools',
    {tool['fn'] for tool in hub_tools} == DOC_TOOLS and set(hub_routes) == DOC_TOOLS,
    sorted(tool['fn'] for tool in hub_tools),
)
for hidden_tool in (
    'naota_write_file',
    'naota_read_file',
    'naota_connections',
    'naota_run_tool',
    'naota_task',
    'naota_schedule',
):
    check(f'hub hides {hidden_tool} at read_docs', hidden_tool not in hub_routes)
check(
    'hub without a brain gives read_docs nothing',
    wait(mcp_hub.discover_all('read_docs', vault_root=None)) == ([], {}),
)

config_path = mcp_hub.claude_config_path('read_docs', vault_root=str(BRAIN), bot=True)
check('Claude Code bot gets a hub config even with no connection', bool(config_path))
if config_path:
    server_entry = json.loads(Path(config_path).read_text(encoding='utf-8'))['mcpServers']['naota']
    headers = server_entry['headers']
    check(
        "that config carries the mode, the bot's brain and the bot flag",
        headers.get('X-Naota-Mode') == 'read_docs'
        and headers.get('X-Naota-Vault') == str(BRAIN)
        and headers.get('X-Naota-Bot') == '1',
        headers,
    )


class JsonRequest:
    """Just enough of a Starlette request for tra_loi_jsonrpc: an awaitable .json()."""

    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload


def tools_over_http(raw_vault):
    request = JsonRequest({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    reply = wait(mcp_hub.tra_loi_jsonrpc(request, 'read_docs', raw_vault=raw_vault, for_bot=True))
    return {tool['name'] for tool in json.loads(reply.body)['result']['tools']}


check(
    "over HTTP with the bot's brain header: the three tools",
    tools_over_http(str(BRAIN)) == DOC_TOOLS,
)
# Make sure there is an open brain the hub could wrongly fall back to.
mcp_hub._brain_dang_mo = lambda: (str(BRAIN), 'phien')
check(
    'over HTTP WITHOUT the header: no tools, no fallback to the open brain',
    tools_over_http(None) == set(),
)
check('over HTTP with a broken header: no tools', tools_over_http('/khong/co/thu/muc/nay') == set())


# --- 4. the prompt tells the bot to search for itself rather than give up
import chatbot_runtime  # noqa: E402

DOCS_ONLY_BOT = {
    'name': 'Bot',
    'agent': {'slug': 'cskh', 'brain': 'shop'},
    'nguon_tra_loi': 'tai_lieu',
    '_tai_lieu': {'co': False, 'khoi': '', 'nguon': []},
}


def prompt_for(**changes):
    return chatbot_runtime.build_bot_prompt(dict(DOCS_ONLY_BOT, **changes))


suggest_prompt = prompt_for(muc_quyen='suggest')
docs_prompt = prompt_for(muc_quyen='read_docs')
check(
    "suggest + docs-only + no match: still says 'no info'",
    'CHỈ TRẢ LỜI THEO' in suggest_prompt and 'naota_docs_search' not in suggest_prompt,
)
check(
    'read_docs + no match: told to search with the tools first',
    'naota_docs_search' in docs_prompt and 'PHẢI tự tìm' in docs_prompt,
)
check(
    "read_docs + no match: the 'say you have no info' rule waits until after searching",
    'CHỈ TRẢ LỜI THEO' not in docs_prompt and 'Đã tìm kỹ mà vẫn không có' in docs_prompt,
)
agent_prompt = prompt_for(muc_quyen='read_docs', nguon_tra_loi='agent')
check(
    'agent-mode read_docs bot is not forced into docs-only',
    'Đã tìm kỹ' not in agent_prompt and 'naota_docs_read' in agent_prompt,
)
check(
    'group auto-reply counts documents the bot opens itself',
    'bạn tự mở' in prompt_for(muc_quyen='read_docs', _tu_dong=True),
)


# --- 5. the reply judge: at this level a keyword miss is no reason to keep quiet
class RecordingJudge:
    """Reply judge that always says "reply" and keeps every prompt it was shown."""

    def __init__(self):
        self.prompts = []

    async def __call__(self, prompt, purpose=''):
        self.prompts.append(prompt)
        return json.dumps({'verdict': 'reply', 'score': 0.9, 'reason': 'đúng chủ đề hoàn trả'})


NOW = 1_800_000_000.0
PROFILE = chatbot_reply_policy.BotProfile(
    bot_id='bot_docs',
    name='Naota An',
    auto_aliases=['Naota An'],
    mode='on',
    learning_enabled=True,
    trainer_ids=[],
    role_text='Đảm nhiệm: hỗ trợ khách.',
    grounding='docs',
)
RETURN_QUESTION = 'Cho em hỏi đổi trả hàng được mấy hôm vậy ạ?'


def group_message(ts):
    event = chatbot_reply_policy.Event(
        channel='zalo_personal',
        bot_id='bot_docs',
        chat_id='g1',
        chat_type='group',
        msg_id=f'm{ts}',
        ts=ts,
        text=RETURN_QUESTION,
        sender_id='u1',
        sender_name='Nam',
    )
    event.sender_role = 'new'
    return event


async def search_misses(text):
    return {'co': False, 'khoi': ''}


async def search_misses_with_contents(text):
    return {'co': False, 'khoi': '', 'muc_luc': chatbot_doc_tools.table_of_contents(BRAIN)}


def judge_once(at, doc_search):
    judge = RecordingJudge()
    decision = wait(
        chatbot_reply_policy.decide(
            group_message(at),
            PROFILE,
            store=chatbot_reply_policy_store,
            ask=judge,
            doc_search=doc_search,
            now=at,
        )
    )
    return decision, judge


decision, judge = judge_once(NOW, search_misses)
check(
    'other levels: keyword miss still silences without a model call',
    decision.silence_code == 'no_grounding' and judge.prompts == [],
    decision,
)
decision, judge = judge_once(NOW + 5, search_misses_with_contents)
check(
    'read_docs: keyword miss goes to the judge instead',
    decision.silence_code != 'no_grounding' and len(judge.prompts) == 1,
    decision,
)
check(
    'read_docs: the judge sees the table of contents',
    judge.prompts
    and 'Mục lục tài liệu của bot' in judge.prompts[0]
    and 'Hoàn trả' in judge.prompts[0],
)
check('read_docs: and can let the bot speak', decision.verdict == 'reply', decision)

# Only read_docs bots get the table of contents added by the runtime wrapper.
chatbot_runtime._deps['brain_root'] = lambda _name: str(BRAIN)
# The bot's Agent lists the documents in PINNED above.
chatbot_runtime.bot_doc_files = lambda _cfg: PINNED


def judge_lookup(level):
    return wait(
        chatbot_runtime._tra_cho_phan_xu(
            'b', {'brain': 'shop', 'muc_quyen': level}, 'xyzqwv abcdef'
        )
    )


docs_lookup = judge_lookup('read_docs')
suggest_lookup = judge_lookup('suggest')
check(
    'runtime: read_docs bot hands the judge a table of contents',
    'faq/chinh-sach.md' in (docs_lookup.get('muc_luc') or ''),
)
check('runtime: other levels do not', 'muc_luc' not in suggest_lookup)

# A read_docs bot whose pre-search found nothing is not "stuck": it searches afterwards. Counting
# it as stuck would fill the "Bot bí" tab and page the person on duty for questions the bot handled.
runtime_src = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
stuck_head = runtime_src[runtime_src.index('def _stuck(') :][:900]
check(
    'runtime: a pre-search miss does not count as stuck at read_docs',
    'chatbot_doc_tools.MODE' in stuck_head,
)


print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures))
    sys.exit(1)
print('XANH: mức Đọc tài liệu chỉ đọc, đúng một brain, không lộ gì ngoài tài liệu.')
