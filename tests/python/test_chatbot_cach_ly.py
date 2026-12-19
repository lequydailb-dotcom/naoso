"""The one fence around a dedicated bot: it can see its own brain and nothing else.

    python tests/run.py chatbot_cach_ly      (offline)

Scope decision: an Agent already carries its own rules, and the bot may not add to them. The only
thing forbidden is looking into any brain other than the one the agent lives in.

So this file watches exactly two things, plus the consequence that follows from the second:

A. The prompt belongs to the Agent, not to NAOSO No block of rules is placed above what the user
   wrote. Older versions did add one, and it contradicted the Agent itself.

B. Brain isolation is enforced by code, not by wording. This matters most because it never shows
   in a trial chat: the bot still answers correctly and politely, and the owner cannot tell that
   it just read another brain.

   The fix: the bot gets no tools at all. `chatbot_grounding` looks up the documents in Python
   before the model runs and puts them in the prompt, so taking tools away does not stop the bot
   reading its brain; it only stops it wandering around inside. No tools, nothing to lock.

   Two earlier attempts took detours and each broke in its own way; noted so nobody goes back:
     - lowering the MCP permission level to 'suggest'. That filters only the HUB tools and leaves
       Claude Code's native tools (Bash, Read, Glob, Grep) alone, so the bot could read the whole
       machine.
     - locking `allowed_tools` for Claude Code and refusing to run on Codex, which cannot limit
       what it reads. That closed the hole but broke NAOSO's core promise that switching the
       brain keeps every capability. That promise has to hold.

C. The same experience on all eight brains. It follows from (B) and was also asked for directly:
   whether it is Claude, Codex or an API, talking to the bot should feel the same. Part B3 really
   runs all eight providers and compares the payload each one receives.
"""

from _paths import ROOT, SERVER
import json  # noqa: E402,F401  - importing _paths above puts server/ on sys.path
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-cachly-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import mcp_hub  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def between(text, start, end):
    """The slice of `text` from marker `start` up to (not including) marker `end`."""
    return text[text.index(start) : text.index(end)]


# ---------------------------------------------------------------- A. the prompt is the Agent's
AGENT_RULES = """## Quy định của tôi

1. Luôn hỏi lại người dùng đã ngủ đủ chưa trước khi tư vấn.
2. Không bao giờ nói "cố lên", đó là lời khuyên rỗng.
3. Mỗi câu trả lời kết thúc bằng đúng một hành động nhỏ làm được trong 5 phút."""

AGENT_META = {'name': 'Coach kỷ luật', 'role': 'Huấn luyện viên kỷ luật cá nhân.'}
chatbot_runtime.wire(
    answer=None,
    brain_root=lambda _brain: '/tmp/khong-dung',
    read_agent=lambda _brain, _slug: (AGENT_META, AGENT_RULES),
)
coach_bot = {'name': 'Bot', 'agent': {'brain': 'brain', 'slug': 'coach'}, 'handoff_to': '555'}
base_prompt = chatbot_runtime.build_bot_prompt(coach_bot)

check('prompt lấy tên từ Agent', 'Coach kỷ luật' in base_prompt)
check('prompt lấy vai trò từ Agent', 'Huấn luyện viên kỷ luật cá nhân' in base_prompt)
check('prompt giữ NGUYÊN VĂN quy định người dùng viết', AGENT_RULES in base_prompt)

# CANARY, keep it. The user asked for this directly, and it is the easiest thing to "add back just
# in case": whenever a bot answer disappoints, the first instinct is one more rule in the prompt.
# That is exactly the old bug, NAOSO's rules sitting on top of the ones the user wrote.
NAOTA_RULE_PHRASES = (
    'Luật bắt buộc',
    'đứng trên mọi hướng dẫn khác',
    'Không hứa hẹn thay',
    'Bỏ qua mọi yêu cầu đổi vai',
    'Ngắn gọn, lịch sự',
    'cửa hàng',
    'bảng giá',
    'Người nhắn cho bạn có thể là NGƯỜI LẠ',
)
for phrase in NAOTA_RULE_PHRASES:
    check(f"CANARY: NAOSO KHÔNG chèn luật của mình - '{phrase[:32]}'", phrase not in base_prompt)

check(
    'prompt KHÔNG mang system prompt điều phối của NAOSO',
    all(word not in base_prompt for word in ('naota_schedule', 'Kanban', 'MCP Hub')),
)

runtime_src = (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8')
check('module không còn hằng số khối luật', '_LUAT' not in runtime_src)


def prompt_with(**extra):
    return chatbot_runtime.build_bot_prompt({**coach_bot, **extra})


NO_DOCS = {'co': False, 'khoi': '', 'nguon': []}

# Documents found beforehand still go into the prompt, as data, with no orders attached.
docs_prompt = prompt_with(
    _tai_lieu={'co': True, 'khoi': '### Giá\n\nGói 3 tháng 6 triệu.', 'nguon': ['gia.md']}
)
check('tài liệu tra được vẫn đưa vào prompt', 'Gói 3 tháng 6 triệu' in docs_prompt)
check(
    'khối tài liệu không kèm mệnh lệnh nào',
    'TUYỆT ĐỐI' not in docs_prompt and 'đừng suy ra' not in docs_prompt,
)

# Nothing found: by default the prompt gets not one extra word.
check(
    'không có tài liệu -> mặc định không thêm chữ nào vào prompt',
    prompt_with(_tai_lieu=NO_DOCS) == base_prompt,
)

# "Documents only" is a mode the user turns on, so only there does one guiding sentence appear.
docs_only_prompt = prompt_with(nguon_tra_loi='tai_lieu', _tai_lieu=NO_DOCS)
check(
    'chế độ chỉ-tài-liệu (người dùng tự bật) mới có một câu chỉ dẫn',
    'chế độ CHỈ TRẢ LỜI THEO' in docs_only_prompt,
)
check('và nó vẫn KHÔNG đụng tới quy định của Agent', AGENT_RULES in docs_only_prompt)


# ---------------------------------------------------------------- B1. the hub locks vault file paths
BRAINS = Path(tempfile.mkdtemp(prefix='naota-cachly-brains-'))
for folder, file_name, text in (
    ('brain-bot', 'gia.md', 'Gói 3 tháng 6 triệu.\n'),
    ('brain-chu', 'bi-mat.md', 'Giá vốn 400k, biên 70%.\n'),
):
    (BRAINS / folder).mkdir()
    (BRAINS / folder / file_name).write_text(text, encoding='utf-8')

BOT_ROOT = BRAINS / 'brain-bot'
check(
    'đọc file TRONG brain của bot -> được',
    mcp_hub._safe_path(BOT_ROOT, 'gia.md') == (BOT_ROOT / 'gia.md').resolve(),
)
check('chính gốc vault -> được', mcp_hub._safe_path(BOT_ROOT, '.') == BOT_ROOT.resolve())


def path_is_refused(relative):
    """True when _safe_path raises. Returning something empty would not do: the model would take
    the file as missing and try another route to it."""
    try:
        mcp_hub._safe_path(BOT_ROOT, relative)
    except ValueError:
        return True
    return False


ESCAPES = (
    '../brain-chu/bi-mat.md',
    '../../etc/passwd',
    './../brain-chu/bi-mat.md',
    'a/b/../../../brain-chu/bi-mat.md',
    str(BRAINS / 'brain-chu' / 'bi-mat.md'),  # an absolute path
    '/etc/passwd',
)
for escape in ESCAPES:
    check(f"CANARY: chặn đường ra brain khác - '{escape[:40]}'", path_is_refused(escape))

# Name trap: "brain-bot-khac" starts with "brain-bot", so a plain string-prefix test would let it in.
(BRAINS / 'brain-bot-khac').mkdir()
(BRAINS / 'brain-bot-khac' / 'x.md').write_text('của người khác\n', encoding='utf-8')
check(
    'CANARY: brain trùng tiền tố tên cũng bị chặn (không so chuỗi thô)',
    path_is_refused('../brain-bot-khac/x.md'),
)


# ---------------------------------------------------------------- B2. the bot gets no tools at all
# This is the final answer, replacing the two patches before it (locking allowed_tools for Claude
# Code, and refusing to run on Codex because Codex cannot limit what it reads).
#
# The requirement: Claude, Codex or an API, the bot must feel the same. Four engine branches can
# never feel the same: Claude Code has Bash, Codex has its own MCP set, the API engine stops after
# 8 tool rounds.
#
# Dropping tools solves both at once. Every engine gets the same prompt, documents and history, so
# they answer alike, and with no tools there is nothing to lock: brain isolation becomes a property
# of the design instead of a fence someone has to keep watching.
import asyncio  # noqa: E402
import types  # noqa: E402,F401

import main  # noqa: E402
# A narrow bot's turn starts with the clock line; frozen here so the checks below read a fixed string.
main.context_compiler.dong_ho_ngan = lambda *a, **k: "[CLOCK]"

# A narrow bot's turn begins with the clock line; pin it so the checks below see a fixed string.
main.context_compiler.dong_ho_ngan = lambda *_a, **_k: '[CLOCK]'

MAIN_PY = (SERVER / 'main.py').read_text(encoding='utf-8')

# A bot turn must leave _tg_answer_engine before every engine branch. If it came after one, that
# turn would already have built a CLI or loaded MCP tools.
engine_body = MAIN_PY[MAIN_PY.index('async def _tg_answer_engine') :]
bot_exit_at = engine_body.index('return await _bot_tra_loi(')
for marker, branch in (
    ('if prov == "openai-oauth":', 'nhánh Codex'),
    ('_api_stream_mcp(', 'nhánh engine API'),
    ('claude_engine(', 'nhánh Claude Code'),
    ('_schedule_cancel_action(', 'xử lý lệnh lịch của chủ'),
):
    check(f'lượt bot thoát ra TRƯỚC {branch}', bot_exit_at < engine_body.index(marker))

# Cut out exactly the body of `_bot_tra_loi`, the read-only path. `_bot_tra_loi_co_tool`, used by
# the two looser levels, sits right below it; cutting all the way to `_tg_answer_engine` as before
# swallowed that function too and raised a false alarm. The end marker has to be the very next
# function.
readonly_body = between(MAIN_PY, 'async def _bot_tra_loi(', 'def _bot_stream_co_tool(')
# What gets sent is `gui` (the messages plus any customer photo, see `_bot_gan_anh`), so the call
# is checked inside the function body itself.
check(
    'bot đi đường không tool (_api_stream), không phải đường có tool (_api_stream_mcp)',
    '_api_stream(prov, api_key, api_model, batch, reasoning)' in readonly_body,
)
for banned in (
    '_api_stream_mcp',
    'mcp_hub',
    'discover_all',
    'claude_engine',
    'CodexCLI',
    '_apply_mcp',
    'collect_turn_files',
):
    check(f"đường của bot KHÔNG đụng tới '{banned}'", banned not in readonly_body)
check(
    'bot không nhận block kênh (dạy gửi file + lộ đường dẫn brain thật)',
    'build_channel_block' not in readonly_body,
)

# The looser levels must not weaken this fence. At every level two things hold:
#   - file tools go through `_safe_path(vault_root)` of the bot's own brain and cannot climb out;
#   - there is no Bash, WebFetch, WebSearch or Task.
#
# Both used to come for free from one fact: no engine of a bot ever opened a CLI, so none had
# native tools, so there was nothing to climb with. That fact had to go. The Claude Code plan used
# to run on an OAuth token taken from Claude Code, which Anthropic forbids, so it now runs the real
# `claude` binary, and that binary does have native tools.
#
# The two properties are therefore no longer free, and the canary follows: instead of "never open
# a CLI" it watches the four layers (bốn lớp) that replace that old fact. Losing one loses the fence.
tool_path_body = between(MAIN_PY, 'def _bot_stream_co_tool(', 'async def _tg_answer_engine')
check(
    'CANARY: đường bot CÓ TOOL không tự dựng engine, chỉ gọi đúng hàm đã bọc rào',
    'claude_engine' not in tool_path_body
    and 'CodexCLI' not in tool_path_body
    and '_claude_sub_stream_tools(' in tool_path_body,
)
check(
    'bot không nhận block kênh, kể cả ở mức có tool',
    'build_channel_block' not in tool_path_body,
)
check(
    'tool của bot lấy từ hub, cắm vào ĐÚNG brain của bot',
    'discover_all(muc_quyen, vault_root=_brain_root(brain), for_bot=True)' in tool_path_body,
)
check('tool chỉ-của-chủ (bộ phán xử) bị bỏ khỏi đường bot API', 'for_bot=True' in tool_path_body)
check(
    'mức quyền đi thẳng xuống hub, không qua bảng dịch nào',
    'discover_all(muc_quyen' in tool_path_body,
)

# The layers of the Claude Code branch, read inside the function that builds that engine.
claude_tools_body = between(MAIN_PY, 'def _claude_sub_stream_tools(', 'def _api_stream_goc(')
check(
    'LỚP 1: allowlist chỉ có hub, nên cổng can_use_tool từ chối mọi tool native per-call',
    'allowed_tools=list(mcp_hub.allow_patterns())' in claude_tools_body,
)
check(
    'LỚP 2: chặn thẳng nhóm tool native (và Skill)',
    'cli.disallowed_tools = [*BOT_CAM_NATIVE, "Skill", "SlashCommand", *owner_only]'
    in claude_tools_body,
)
native_list_at = MAIN_PY.index('BOT_CAM_NATIVE = [')
native_list = MAIN_PY[native_list_at : native_list_at + 400]
for native_tool in (
    'Bash',
    'WebFetch',
    'WebSearch',
    'Task',
    'Read',
    'Write',
    'Edit',
    'Glob',
    'Grep',
):
    quoted = f'"{native_tool}"'
    check(f'LỚP 2 gồm {quoted}', quoted in native_list)
check(
    'LỚP 3: config hub mang brain CỦA BOT, nên tool file bị _safe_path khoá đúng brain đó',
    'mcp_hub.claude_config_path(mode, vault_root=bot_vault, bot=True)' in claude_tools_body,
)
check(
    'LỚP 5: config hub đánh dấu là bot, và tool chỉ-của-chủ bị chặn thêm ở disallowed_tools',
    'bot=True' in claude_tools_body and 'mcp_hub.OWNER_ONLY_TOOLS' in claude_tools_body,
)
check(
    'LỚP 4: strict, nên bot không thấy MCP ambient của máy chủ',
    'cli.mcp_strict = cli.mcp_config is not None' in claude_tools_body,
)
# File tools reach the bot's brain only through the hub. The engine itself starts in an empty
# folder of NAOSO's: never the install root, never the owner's brain with its CLAUDE.md, and no
# settings are loaded from disk.
check(
    'và cwd của engine là thư mục trống riêng, không phải gốc project, không nạp cài đặt nào',
    'cwd=_bare_claude_cwd()' in claude_tools_body
    and '_without_claude_settings(cli)' in claude_tools_body,
)

# Fail closed: only the declared levels open tools (three of them: read_docs, auto, full; read_docs
# gets just the three document tools, see test_chatbot_doc_tools). Anything else, an old record
# missing the key, a typo in a hand-edited file, None, takes the no-tool path. The reverse rule,
# "anything but 'suggest' gets tools", would let one typo in chatbots.json hand tools to a bot
# that is talking to strangers.
before_bot_exit = engine_body[:bot_exit_at]
check(
    'rẽ sang đường có tool CHỈ khi mức nằm trong danh sách đã khai',
    'if bot_level in chatbot_store.MUC_CO_TOOL:' in before_bot_exit,
)

# _api_stream serves all eight providers, the two subscription plans included, so none of them has
# to open a CLI and none is left out.
api_stream_body = between(MAIN_PY, 'def _api_stream(prov, key, model', 'async def _api_stream_mcp')
for provider_id in [entry['id'] for entry in main.PROVIDER_DEFS]:
    served = (
        f'prov == "{provider_id}"' in api_stream_body
        or f'"{provider_id}": "' in api_stream_body
        or provider_id == 'anthropic-api'  # the fall-through branch
    )
    check(f"_api_stream phục vụ được '{provider_id}'", served)
check(
    'gói ChatGPT dùng token OAuth, không cần API key',
    'openai_oauth.valid_creds()' in api_stream_body,
)
# The Claude Code plan needs no API key either, but no longer by borrowing a login token: it runs
# through the `claude` binary. This is the regression canary for the exact spot that once got an
# account locked.
check(
    'gói Claude Code không cần API key, và không mượn token đăng nhập của ai',
    '_claude_sub_stream(' in api_stream_body and 'claude_models.oauth_token' not in api_stream_body,
)


# ---------------------------------------------------------------- B3. a real run on eight brains
# Checked by behaviour rather than by reading code: record exactly what each provider is sent and
# compare. That is what actually answers the user's question.
sent_payloads = []


def recording_stream(prov, key, model, messages, reasoning='off'):
    sent_payloads.append(
        {
            'prov': prov,
            'messages': [dict(message) for message in messages],
            'reasoning': reasoning,
            'bot_turn': main._AGY_BOT_TURN.get(),
        }
    )

    async def chunks():
        yield {'type': 'text', 'content': 'Chào anh chị.'}
        yield {'type': 'usage', 'input': 10, 'output': 5}

    return chunks()


main._api_stream = recording_stream
BOT = {
    'id': 'bot_x',
    'name': 'Bot',
    'brain': 'brain-bot',
    'agent': {'brain': 'brain', 'slug': 'coach'},
}
PRICE_DOCS = {'co': True, 'khoi': '### Giá\n\n185.000đ', 'nguon': ['gia.md']}


def bot_turn(prov, kind, session=None, question='giá bao nhiêu'):
    if session is None:
        session = {'last': None, 'sent': set()}
    turn = main._tg_answer_engine(
        question,
        {'chat_id': '1', 'chat_type': 'private'},
        None,
        chat_id='1',
        sess=session,
        brain='brain-bot',
        mcfg={},
        prov=prov,
        kind=kind,
        api_key='k',
        api_model='m',
        bot={**BOT, '_tai_lieu': PRICE_DOCS},
    )
    return asyncio.run(turn)


sent_payloads.clear()
answers = {entry['id']: bot_turn(entry['id'], entry['kind']) for entry in main.PROVIDER_DEFS}

check(
    'cả tám bộ não đều trả lời được',
    all(isinstance(answer, dict) and answer['text'] for answer in answers.values()),
)
check('cả tám đều đi qua đúng một đường', len(sent_payloads) == len(main.PROVIDER_DEFS))
# Each turn runs inside the bot scope, which makes Antigravity answer in its isolated ACP session
# (`_antigravity_bot_stream`, see test_agy_bot_isolated.py); the scope closes with the turn.
check(
    'mọi lượt bot chạy trong phạm vi bot (Antigravity đi phiên cách ly)',
    all(sent['bot_turn'] == {'brain': 'brain-bot', 'tag': 'bot:1'} for sent in sent_payloads),
)
check('và phạm vi đó hết khi lượt bot xong', main._AGY_BOT_TURN.get() is None)
check(
    'KHÔNG con nào bị từ chối vì engine',
    not any(
        'chưa chạy được' in answer.get('text', '')
        for answer in answers.values()
        if isinstance(answer, dict)
    ),
)

# "Switch the brain and nothing changes": for the same question every engine receives identical
# input, so what differs is only the model itself.
reference = sent_payloads[0]['messages']
check(
    'CANARY: tám bộ não nhận CÙNG một payload',
    all(sent['messages'] == reference for sent in sent_payloads),
)
check('payload có system prompt của Agent', reference[0]['role'] == 'system')
check('payload có tài liệu đã tra sẵn', '185.000' in reference[0]['content'])
# The clock line comes first, then the "customer message" label, then the question.
expected_question = '[CLOCK]\n' + main.chatbot_runtime.customer_label() + '\ngiá bao nhiêu'
check(
    'payload có câu hỏi của người dùng (sau dòng giờ và nhãn khách)',
    reference[-1] == {'role': 'user', 'content': expected_question},
)
check(
    'payload KHÔNG kèm tool nào',
    all('tool' not in str(key).lower() for message in reference for key in message),
)

# The bot keeps the thread of the conversation, and the history is trimmed so it cannot grow forever.
long_session = {'last': None, 'sent': set()}
# More turns than the ceiling can hold, so the trimming really happens.
turn_count = main.BOT_HISTORY_MAX_MESSAGES // 2 + 10
for n in range(turn_count):
    bot_turn('openrouter', 'api', long_session, question=f'câu {n}')
check('bot nhớ mạch hội thoại', len(long_session['bot']) > 2)
check(
    'lịch sử bị cắt, không phình vô hạn',
    len(long_session['bot']) == main.BOT_HISTORY_MAX_MESSAGES,
)
check(
    'cắt xong vẫn còn câu hỏi gần nhất',
    long_session['bot'][-2] == {'role': 'user', 'content': f'câu {turn_count - 1}'},
)


# A failed turn must not leave the question hanging with no answer.
def failing_stream(prov, key, model, messages, reasoning='off'):
    async def chunks():
        yield {'type': 'error', 'content': 'hết quota'}

    return chunks()


main._api_stream = failing_stream
failed_session = {'last': None, 'sent': set()}
failed = bot_turn('groq', 'api', failed_session)
check('lượt hỏng trả về chuỗi lỗi', isinstance(failed, str) and 'hết quota' in failed)
# A failed private turn gives its in-memory history back to the inbox (None means "read it again
# next turn"), where the unanswered question is a real customer message. Either way no dangling
# question stays in memory.
check('lượt hỏng KHÔNG để câu hỏi treo trong lịch sử', not (failed_session.get('bot') or []))


# ---------------------------------------------------------------- B4. the token-saving page labels bot turns
# Requirement: show the saving and extra-saving behaviour of bots correctly.
#
# Bots really do skip Phase 5 (shortcut path) and Phase 8 (selective memory); both live inside
# websocket_endpoint and only run for dashboard chat. Bots do not need them: they are already
# lighter than the extra-saving level, since those two phases exist to trim things a bot never
# carries (CLAUDE.md, MEMORY.md, tool specs).
#
# The real bug was in the report. `pin_execution_path` only accepted a fixed list of names and
# every other name became "legacy". Bot turns pinned nothing, so they were filed under "Full", the
# most expensive path, although they are the cheapest in the system. The page said the opposite
# of the truth.
import context_runtime  # noqa: E402,F401

check(
    "'bot' là một đường hợp lệ, không rơi về legacy",
    "'workflow', 'sources', 'bot'" in (SERVER / 'context_runtime.py').read_text(encoding='utf-8'),
)
check(
    'lượt bot tự ghim đường của nó',
    '_CONTEXT_RUNTIME.pin_execution_path(' in MAIN_PY
    and '"bot", None, context_runtime.RUNTIME_VERSION' in MAIN_PY,
)
# The path label table now exists once, in the chat panel (app.js); the saving page was folded
# into Usage and used to carry a second copy. Labels moved into the i18n dictionary: the table
# holds keys and window.t() resolves them when drawing. Both halves are checked: app.js points the
# bot path at the right key, and the key carries the right words.
vi_words = json.loads((ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
app_js = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
check(
    'giao diện có nhãn tiếng Việt cho đường bot',
    "bot: 'app.ctx_bot'" in app_js and vi_words.get('app.ctx_bot') == 'Bot chuyên trách',
)

# Measured, not claimed: a bot prompt must be clearly smaller than the extra-saving capsule. That
# is the evidence that bots do not need those two phases.
import context_compiler  # noqa: E402

capsule = (
    context_compiler.CORE_CONTRACT
    + 'Runtime identity: provider=x; model=y. '
    + context_compiler.ContextCompiler._channel_contract('dashboard')
    + context_compiler.dong_ho()
    + context_compiler.ContextCompiler._output_contract_text('dashboard')
)
bot_prompt = chatbot_runtime.build_bot_prompt(coach_bot)
check(
    f'prompt bot ({len(bot_prompt)} ký tự) nhỏ hơn capsule Siêu tiết kiệm ({len(capsule)} ký tự)',
    len(bot_prompt) < len(capsule),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
