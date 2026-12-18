"""Dedicated bots: three permission levels, and what each one costs.

    python tests/run.py chatbot_muc_quyen      (offline)

The request: bots gain a write level and Full access (before, read only), with a
risk notice when used.

Loosening permissions for a bot that talks to STRANGERS is the most dangerous
change this feature has had, so this file guards exactly the four places where a
careless edit would throw it wide open:

1. **Fail-closed.** Only the two declared words open tools. An old record missing
   the key, a hand-edited file with a typo, a None value: all fall back to Read
   only. Written the other way round ("anything but suggest opens tools"), a
   single typo in chatbots.json would be enough to hand tools to a bot chatting
   with customers.

2. **Raising the level must be DELIBERATE.** Same reason as "new bots start off":
   from the moment it is clicked, every customer message runs at the new level.
   The guard lives in the STORE, not just the route, because the route is only
   one of several ways in.

3. **The level goes straight to the hub, on the bot's own brain.** `muc_quyen`
   becomes the hub's `mode` with no mapping table, and `vault_root` is the BOT'S
   brain. Get either wrong and the bot either gets the wrong rights or the
   owner's brain is laid open.

4. **All eight brains get tools.** Naota's founding promise: switching brains
   does not change capabilities. Giving tools to the six API engines while
   leaving the two subscription plans behind is the worst kind of silent
   failure: the owner sets Full access, the bot keeps answering politely, and
   does nothing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import os
import sys
import tempfile

_STATE = tempfile.mkdtemp(prefix='naota-mucquyen-')
os.environ['NAOTA_STATE_DIR'] = _STATE

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_store  # noqa: E402

_failed_names = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failed_names.append(name)


if _STATE not in str(chatbot_store.STORE_PATH):
    print(f'FAIL kho không nằm trong thư mục tạm: {chatbot_store.STORE_PATH}. DỪNG.')
    sys.exit(1)


def level_of(bot_id):
    return chatbot_store.get_bot(bot_id)['muc_quyen']


def new_bot(name, **fields):
    return chatbot_store.create_bot({'name': name, 'agent_slug': 'cskh', 'brain': 'shop', **fields})


def warning_text(level):
    return ' '.join(chatbot_store.canh_bao_muc(level)).lower()


# Part 1: the store. Read only by default; raising the level needs confirmation.
plain_id, reason = new_bot('Bot mặc định', token='1:AA')
check(
    'a bot created with no word on permissions is Read only',
    bool(plain_id) and level_of(plain_id) == 'suggest',
)

for level, label in (('auto', 'Write'), ('full', 'Full access')):
    refused_id, reason = new_bot('Bot ' + level, muc_quyen=level)
    check(f'creating a {label} bot without confirming is REFUSED', refused_id is None and reason)

writer_id, _ = new_bot('Bot ghi', muc_quyen='auto', xac_nhan_rui_ro=True, token='2:BB')
check(
    'with confirmation a Write bot can be created',
    bool(writer_id) and level_of(writer_id) == 'auto',
)

# This is the more common path: a bot lives for months at Read only, then one day
# is raised. Without a guard on update the creation gate is mere decoration.
updated, reason = chatbot_store.update_bot(plain_id, {'muc_quyen': 'full'})
check('RAISING the level by patch without confirming is REFUSED', updated is False and reason)
check('and the bot stays at its old level', level_of(plain_id) == 'suggest')

updated, _ = chatbot_store.update_bot(plain_id, {'muc_quyen': 'full', 'xac_nhan_rui_ro': True})
check('with confirmation it can be raised', updated and level_of(plain_id) == 'full')

# LOWERING asks for nothing: dropping rights is always safe, and demanding a
# confirmation only makes the owner hesitate right when they want to stop an
# incident.
updated, _ = chatbot_store.update_bot(plain_id, {'muc_quyen': 'suggest'})
check(
    'LOWERING to Read only needs no confirmation',
    updated and level_of(plain_id) == 'suggest',
)

# An unknown value KEEPS the old level rather than falling back to the default:
# if a Full-access bot were quietly lowered by a mistyped patch, the owner would
# think it was still working while it refused every tool.
chatbot_store.update_bot(writer_id, {'muc_quyen': 'toan-quyen-luon'})
check('an unknown level is ignored and the old one kept', level_of(writer_id) == 'auto')

# Records created earlier have no such key. Read with .get() a missing key is
# None, and None lands in the CALLER's default branch, not the one chosen here.
stored = chatbot_store._load()
for stored_bot in stored['bots']:
    stored_bot.pop('muc_quyen', None)
chatbot_store._save(stored)
check(
    'an OLD record (without the key) still reads as Read only',
    all(row['muc_quyen'] == 'suggest' for row in chatbot_store.list_bots()),
)
chatbot_store.update_bot(writer_id, {'muc_quyen': 'auto', 'xac_nhan_rui_ro': True})


# Part 2: warnings name what can be LOST, not just "be careful".
check(
    'Read only carries no warning (it takes nothing away)',
    chatbot_store.canh_bao_muc('suggest') == [],
)
for level in ('auto', 'full'):
    check(f"level '{level}' has a list of warnings", len(chatbot_store.canh_bao_muc(level)) >= 3)
    check(f"level '{level}' has a Vietnamese label", bool(chatbot_store.MUC_NHAN.get(level)))

full_warning = warning_text('full')
check(
    'the Full access warning names the kinds of action that can be lost',
    'gửi đi' in full_warning and 'thanh toán' in full_warning and 'xoá' in full_warning,
)
check('the Full access warning says who is in control', 'người nhắn cho nó' in full_warning)
check('the Full access warning says it cannot be undone', 'hoàn tác' in full_warning)

# Full access = the admin channel (as decided). The warning must state EXACTLY
# what is handed over: shell commands, every file including other brains, every
# connection the owner has. The old line "no shell commands, cannot see other
# brains" is now a lie, and the owner reads it BEFORE agreeing.
check(
    'the Full access warning says plainly it is admin channel rights', 'kênh admin' in full_warning
)
check(
    'and lists shell commands, every file including other brains, every connection',
    'chạy lệnh' in full_warning and 'bộ não khác' in full_warning and 'kết nối' in full_warning,
)
check(
    'it NO LONGER promises a fence around shell or other brains at Full access',
    'không chạy lệnh máy' not in full_warning and 'không thấy bộ não khác' not in full_warning,
)
check(
    'it shows how to reduce the risk: only trusted people may message',
    'bot trả lời ai' in full_warning,
)
write_warning = warning_text('auto')
check(
    'the Write warning says outside actions are still BLOCKED',
    'không gửi đi' in write_warning and 'không thanh toán' in write_warning,
)

# CANARY: warnings describe KINDS OF ACTION, not one industry's jobs. The first
# version said "create orders, spend ad money, publish posts": fine for a seller,
# meaningless for someone using Naota for projects, health or teaching. Worse,
# that person reads it, decides it does not apply to them, and turns on Full
# access thinking there is nothing to lose. Exactly here the bot must not be
# over-tailored to the owner.
INDUSTRY_WORDS = (
    'đơn hàng',
    'tạo đơn',
    'quảng cáo',
    'khách hàng',
    'cửa hàng',
    'bán hàng',
    'bảng giá',
    'POS',
    'shop',
)
for industry_word in INDUSTRY_WORDS:
    check(
        f"CANARY: warnings do NOT name one industry's job - '{industry_word}'",
        all(industry_word.lower() not in warning_text(level) for level in chatbot_store.MUC_QUYEN),
    )
# Two fences stay in place at the Write level. Not saying so makes owners wary of
# raising the level for no reason; saying it wrongly makes them trust a fence
# that does not exist. (Full access NO LONGER has these two, see just above.)
for level in ('auto',):
    text = warning_text(level)
    check(
        f"level '{level}' mentions the two fences that stay (other brains + shell)",
        'bộ não khác' in text and 'lệnh máy' in text,
    )

check(
    'NO em dash in the warnings',
    all(
        '\u2014' not in line
        for level in chatbot_store.MUC_QUYEN
        for line in chatbot_store.canh_bao_muc(level)
    ),
)


# Part 3: a turn takes the right path, and fails closed.
import main  # noqa: E402
import mcp_hub  # noqa: E402

BOT = {
    'id': 'bot_x',
    'name': 'Bot',
    'brain': 'brain-bot',
    'agent': {'brain': 'brain', 'slug': 'coach'},
    '_tai_lieu': {'co': True, 'khoi': '### Giá\n\n185.000đ', 'nguon': ['gia.md']},
}
READ_TOOL = {
    'fn': 'naota_doc_file',
    'server': 'naota',
    'name': 'naota_doc_file',
    'schema': {'type': 'object', 'properties': {}},
}

hub_request = {}  # what the hub was asked for: mode and vault_root
engine_calls = []  # one entry per stream the turn opened


async def fake_discover(mode='full', vault_root=None, **kw):
    hub_request['mode'] = mode
    hub_request['vault_root'] = str(vault_root or '')
    return [READ_TOOL], {'naota_doc_file': {'call': None}}


mcp_hub.discover_all = fake_discover


def plain_stream(prov, key, model, messages, reasoning='off'):
    engine_calls.append(
        {'prov': prov, 'co_tool': False, 'messages': [dict(item) for item in messages]}
    )

    async def events():
        yield {'type': 'text', 'content': 'Chào anh chị.'}
        yield {'type': 'usage', 'input': 10, 'output': 5}

    return events()


def tool_stream_for(prov):
    def stream(*a, **kw):
        engine_calls.append({'prov': prov, 'co_tool': True})

        async def events():
            yield {'type': 'tool_call', 'name': 'naota_doc_file'}
            yield {'type': 'text', 'content': 'Em làm xong rồi ạ.'}
            yield {'type': 'usage', 'input': 20, 'output': 7}

        return events()

    return stream


MCP_ENGINE_FUNCTIONS = (
    'openrouter_chat_with_mcp',
    'openai_chat_with_mcp',
    'gemini_chat_with_mcp',
    'groq_chat_with_mcp',
    'deepseek_chat_with_mcp',
    'ollama_chat_with_mcp',
    'ollama_local_chat_with_mcp',
    'openai_compat_chat_with_mcp',
    'anthropic_chat_with_mcp',
    'anthropic_compat_chat_with_mcp',
    'muse_chat_with_mcp',
    'responses_with_mcp',
)

main._api_stream = plain_stream
for function_name in MCP_ENGINE_FUNCTIONS:
    setattr(main.engine, function_name, tool_stream_for(function_name))
main.openai_oauth.valid_creds = lambda: {'access_token': 'tok', 'account_id': 'acc'}
# The Claude Code plan no longer goes through engine.*_chat_with_mcp: it builds
# the real Claude Code engine (the borrowed OAuth token path was removed, see
# server/claude_auth.py). Faked at that level. This branch's safety fences are
# guarded separately in test_chatbot_cach_ly.py, section "bốn lớp".
main._claude_sub_stream_tools = tool_stream_for('_claude_sub_stream_tools')
# Antigravity: the bot's hub tools in an isolated `agy acp` session. Its layers
# are tested in test_agy_bot_isolated.py; faked here at the same level as Claude
# Code's.
main._antigravity_bot_stream = tool_stream_for('_antigravity_bot_stream')


# Full access takes THE ADMIN CHANNEL'S PATH. Fake exactly the layers of that
# path: API engines through `_api_stream_mcp`, the four CLI/subscription engines
# through their engine objects. Every turn records its prompt so the Agent role
# can be checked.
async def fake_admin_api(prov, key, model, messages, reasoning='off', brain=None, **kw):
    engine_calls.append(
        {
            'prov': prov,
            'co_tool': True,
            'duong': 'admin',
            'brain': brain,
            'prompt': messages[0]['content'],
            'hoi': messages[-1]['content'],
        }
    )

    async def events():
        yield {'type': 'text', 'content': 'Em làm xong rồi ạ.'}

    return events()


class FakeAdminEngine:
    def __init__(self, *a, **kw) -> None:
        self.session_id = None
        self.cwd = kw.get('cwd')
        self.model = kw.get('model')
        self.instructions = kw.get('instructions', '')
        self.system_prompt = kw.get('system_prompt', '')
        self.tag = kw.get('tag', '')
        # Codex takes its thinking level as `-c model_reasoning_effort=...` here
        # (claude_cli.CodexCLI). Since the default level became "high", a turn
        # with no settings reaches that code, as it does on a real machine.
        self.extra_config = []
        self.effort = None

    def is_available(self):
        return True

    async def query(self, prompt):
        engine_calls.append(
            {
                'prov': 'cli',
                'co_tool': True,
                'duong': 'admin',
                'brain': self.cwd,
                'prompt': self.instructions or self.system_prompt,
                'hoi': prompt,
            }
        )
        yield {'type': 'final', 'content': 'Em làm xong rồi ạ.'}


main._api_stream_mcp = fake_admin_api
main.grok_cli.GrokCLI = FakeAdminEngine
main.antigravity_cli.AntigravityCLI = FakeAdminEngine
main.CodexCLI = FakeAdminEngine
main.claude_engine = lambda **kw: FakeAdminEngine(**kw)
for hub_setup in ('_apply_grok_hub', '_apply_antigravity_hub', '_apply_codex_hub', '_apply_mcp'):
    setattr(main, hub_setup, lambda *a, **kw: None)
main.openai_oauth.write_codex_auth = lambda *a, **kw: None


def run_turn(prov, kind, bot, sess=None, hoi='giá bao nhiêu'):
    session = sess if sess is not None else {'last': None, 'sent': set(), 'or': None, 'cli': None}
    return asyncio.run(
        main._tg_answer_engine(
            hoi,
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
            bot=bot,
        )
    )


def bot_at(level, **extra):
    return {**BOT, 'muc_quyen': level, **extra}


def last_call():
    return engine_calls[-1] if engine_calls else {}


def answered(outcome):
    return isinstance(outcome, dict) and outcome.get('text')


engine_calls.clear()
outcome = run_turn('openrouter', 'api', bot_at('suggest'))
check(
    'Read only takes the path WITHOUT tools',
    isinstance(outcome, dict) and engine_calls and engine_calls[-1]['co_tool'] is False,
)

# Fail-closed, and the most important part of the file: every value NOT in the
# declared list must fall back to the no-tool path, not "anything but suggest
# opens tools".
for odd_value in (None, '', 'sugest', 'toan_quyen', 'FULL ', 'auto ', 1, True, 'readonly'):
    engine_calls.clear()
    run_turn('openrouter', 'api', bot_at(odd_value))
    used_tools = bool(engine_calls) and engine_calls[-1]['co_tool']
    # "FULL " and "auto " have stray spaces: the code normalises with
    # strip().lower(), so they are VALID and do open tools. They stay in the list
    # so that dropping strip() turns the test red at once.
    should_open = str(odd_value).strip().lower() in chatbot_store.MUC_NANG
    check(
        f"odd level {odd_value!r} -> {'with' if should_open else 'NO'} tools",
        used_tools is should_open,
    )

# A record missing the key entirely (an old bot read straight from the old file,
# not through _public).
engine_calls.clear()
run_turn('openrouter', 'api', dict(BOT))
check('a record WITHOUT the muc_quyen key -> no tools', engine_calls[-1]['co_tool'] is False)


# Part 4: the level goes straight to the hub, plugged into the BOT's brain.
for level in ('auto',):
    engine_calls.clear()
    hub_request.clear()
    outcome = run_turn('openrouter', 'api', bot_at(level))
    check(
        f"level '{level}' takes the path WITH tools",
        isinstance(outcome, dict) and engine_calls[-1]['co_tool'] is True,
    )
    check(
        f"level '{level}' goes STRAIGHT to the hub, no mapping table",
        hub_request.get('mode') == level,
    )
    check(
        f"level '{level}' plugs the hub into the BOT's brain",
        hub_request.get('vault_root') == str(main._brain_root('brain-bot')),
    )


# Part 4b: Full access = the admin channel. The problem seen: Full access on a bot
# could not use MCP, while it should behave like the admin channel. Before, Full
# access still took the bot's narrow path: Grok Build and Antigravity had no
# branch (they called the Anthropic API with the wrong key), Claude Code switched
# off claude.ai connections, ChatGPT went through a home-made tool loop. Now every
# brain runs the admin channel's OWN engine branch while keeping the Agent role.
BOT_BRAIN_VALUES = ('brain-bot', str(main._brain_root('brain-bot')))
off_track = []
for prov, kind in [(entry['id'], entry['kind']) for entry in main.PROVIDER_DEFS]:
    engine_calls.clear()
    outcome = run_turn(prov, kind, bot_at('full'))
    call = last_call()
    prompt = call.get('prompt') or ''
    if not (call.get('duong') == 'admin' and answered(outcome)):
        off_track.append(prov)
    elif not prompt.startswith(main.BOT_FULL_HEAD) or 'YOUR ROLE IN THIS CHAT' not in prompt:
        off_track.append(prov + ' (thiếu vai Agent)')
    elif str(call.get('brain') or '') not in BOT_BRAIN_VALUES:
        off_track.append(prov + f" (sai brain: {call.get('brain')})")
check(
    f'all {len(main.PROVIDER_DEFS)} brains at Full access take the admin path, keep the Agent role, use the bot brain',
    off_track == [],
)
if off_track:
    print('     lệch: ' + ', '.join(off_track))

engine_calls.clear()
run_turn('openrouter', 'api', bot_at('full', _anh=['/tmp/anh-khach.jpg']))
check(
    "Full access: the customer's image reaches the engine as a path to open with a tool",
    '/tmp/anh-khach.jpg' in str(last_call().get('hoi')),
)
# A full-access bot's first "Xin chào" was answered as Naota greeting the owner.
# Its prompt now opens with the bot's identity, and the message carries the
# customer label the narrow paths already had.
engine_calls.clear()
run_turn('openrouter', 'api', bot_at('full'), hoi='Xin chào')
greeting_call = last_call()
check(
    'Full access: the customer message carries the customer label',
    (main.chatbot_runtime.customer_label() + '\nXin chào') in str(greeting_call.get('hoi')),
)
check(
    "Full access: the prompt opens with the bot's identity, not Naota's",
    str(greeting_call.get('prompt') or '').startswith(main.BOT_FULL_HEAD)
    and 'You are not Naota here' in main.BOT_FULL_HEAD,
)

# Part 5: at the Write level every brain with a narrow tool path can use it; the
# remaining CLI tells the truth. This is Naota's founding promise and the easiest
# place to fall short: `_api_stream_mcp` only serves the six API engines, so
# copying it over leaves the two subscription plans silently running without
# tools. The owner sets Full access, the bot keeps answering politely, and does
# nothing. Grok Build has no safe narrow path (the CLI has its own shell). It
# used to fall into `anthropic_chat_with_mcp` with the wrong key, and this section
# stayed GREEN because that function is faked as succeeding above, which is just
# how the bug the owner reported slipped through. Now it is handled separately
# and must tell the owner the truth. Antigravity has a narrow path
# (`_antigravity_bot_stream`), so it joins the loop.
CLI_WITHOUT_NARROW_PATH = ('grok-cli',)
left_behind = []
for prov, kind in [
    (entry['id'], entry['kind'])
    for entry in main.PROVIDER_DEFS
    if entry['id'] not in CLI_WITHOUT_NARROW_PATH
]:
    engine_calls.clear()
    outcome = run_turn(prov, kind, bot_at('auto'))
    if not (engine_calls and engine_calls[-1]['co_tool'] and answered(outcome)):
        left_behind.append(prov)
check(f'every brain with a narrow path can call tools at the Write level', left_behind == [])
if left_behind:
    print('     bị bỏ lại: ' + ', '.join(left_behind))

real_anthropic = main.engine.anthropic_chat_with_mcp
main.engine.anthropic_chat_with_mcp = lambda *a, **kw: (_ for _ in ()).throw(
    AssertionError('gọi sai engine')
)
main._grok_sub_stream = main._antigravity_sub_stream = lambda *a, **kw: plain_stream(
    'cli', '', '', []
)
for prov in CLI_WITHOUT_NARROW_PATH:
    engine_calls.clear()
    outcome = run_turn(prov, 'cli', bot_at('auto'))
    warning = (outcome or {}).get('canh_bao') if isinstance(outcome, dict) else ''
    check(
        f'{prov} at the Write level: still answers, does NOT wrongly call the Anthropic API',
        answered(outcome) and not any(call.get('co_tool') for call in engine_calls),
    )
    check(
        f'{prov} at the Write level: tells the owner the truth and the way out (Full access)',
        bool(warning) and 'Toàn quyền' in warning,
    )
main.engine.anthropic_chat_with_mcp = real_anthropic


# Part 5b: when an engine cannot run the tool loop, the bot must still ANSWER.
# This really HAPPENED, it is not hypothetical. An old version wired the ChatGPT
# plan's Write level to `engine.responses_with_mcp`, a function nobody had ever
# called and whose own docstring said EXPERIMENTAL. For real it returned nothing,
# and the damage went beyond "a new feature does not work yet": EVERY message
# sent to the bot got a technical apology. The rule drawn, which this file
# guards: **raising the permission level must never TAKE AWAY an ability the bot
# already had.** A bot that works at Read only, raised to Write, must at worst
# still work like Read only, with a clear note to the owner, never die.
def empty_tool_stream_for(prov):
    def stream(*a, **kw):
        engine_calls.append({'prov': prov, 'co_tool': True})

        async def events():
            yield {
                'type': 'error',
                'content': 'ChatGPT trả về rỗng (backend Codex chưa hỗ trợ tool).',
            }

        return events()

    return stream


FLAKY_TOOL_FUNCTIONS = ('openrouter_chat_with_mcp', 'responses_with_mcp')
for function_name in FLAKY_TOOL_FUNCTIONS:
    setattr(main.engine, function_name, empty_tool_stream_for(function_name))

engine_calls.clear()
outcome = run_turn('openai-oauth', 'oauth', bot_at('auto'))
check('an engine that cannot call tools -> the bot STILL answers', answered(outcome))
check(
    'and that turn is rerun on the stream WITHOUT tools',
    len(engine_calls) == 2
    and engine_calls[0]['co_tool'] is True
    and engine_calls[1]['co_tool'] is False,
)
# It answers, but with FEWER rights than the owner set. Silence here is the worst
# kind of failure: the owner thinks the bot is doing real work while it is only
# talking.
fallback_warning = (outcome or {}).get('canh_bao') or ''
check('and a warning goes to the owner, no silent downgrade', bool(fallback_warning))
check(
    'the warning says the running level differs from the set one',
    'Chỉ đọc' in fallback_warning and 'Được ghi' in fallback_warning,
)
check(
    'the warning also says what to do',
    'trang Models' in fallback_warning or 'hạ mức' in fallback_warning,
)

# The warning must reach the BOT CARD, not just sit in a variable. And it must be
# kept apart from `loi`: `loi` drives the stuck counter, which calls in the person
# on duty, while this is a normal answered turn.
import chatbot_log  # noqa: E402

chatbot_log.ghi('bot_cb', {'hoi': 'x', 'dap': 'y', 'canh_bao': 'chạy thiếu quyền'})
check(
    'the log keeps the warning separate from errors',
    chatbot_log.canh_bao_gan_nhat('bot_cb') == 'chạy thiếu quyền'
    and chatbot_log.loi_gan_nhat('bot_cb') == '',
)
check(
    'a turn with a warning is NOT counted as stuck (nobody is called in for nothing)',
    chatbot_log.doc('bot_cb')[0].get('bi') is False,
)
check(
    "the bot card receives the last turn's warning",
    'card["canh_bao_luot"] = chatbot_log.canh_bao_gan_nhat(bot_id)'
    in (SERVER / 'main.py').read_text(encoding='utf-8'),
)


def quota_error_stream():
    async def events():
        yield {'type': 'error', 'content': 'hết quota'}

    return events()


main._api_stream = lambda *a, **kw: quota_error_stream()
outcome = run_turn('openai-oauth', 'oauth', bot_at('auto'))
check(
    'only when both paths break is it reported as failed, with the real reason',
    isinstance(outcome, str) and 'quota' in outcome,
)
main._api_stream = plain_stream
for function_name in FLAKY_TOOL_FUNCTIONS:
    setattr(main.engine, function_name, tool_stream_for(function_name))


# The hub returns no tools (nothing connected yet, or the hub is off): the bot
# must still ANSWER instead of going quiet. But that turn is "chat only", so it
# must take the proper no-tool stream rather than an empty tool loop, which some
# API engine or other always rejects as a schema error.
async def discover_nothing(mode='full', vault_root=None, **kw):
    return [], {}


mcp_hub.discover_all = discover_nothing
engine_calls.clear()
outcome = run_turn('openrouter', 'api', bot_at('auto'))
check('a hub with no tools -> the bot still answers', answered(outcome))
check('and that turn falls back to the no-tool stream', engine_calls[-1]['co_tool'] is False)
check(
    'with nothing connected there must be a warning too, so the owner does not think the bot is working',
    bool((outcome or {}).get('canh_bao')),
)


async def discover_crashes(mode='full', vault_root=None, **kw) -> None:
    raise RuntimeError('hub sập')


mcp_hub.discover_all = discover_crashes
outcome = run_turn('openrouter', 'api', bot_at('auto'))
check('the hub blows up -> the bot still answers, the turn does not break', answered(outcome))
mcp_hub.discover_all = fake_discover


# Part 6: the log records the level the turn ACTUALLY ran at. Once the owner
# lowers the level after an incident, the current settings no longer tell "what
# the bot did that day".
chatbot_log.ghi('bot_test_muc', {'hoi': 'x', 'dap': 'y', 'muc_quyen': 'full'})
check(
    'the log keeps the permission level of each turn',
    chatbot_log.doc('bot_test_muc')[0].get('muc_quyen') == 'full',
)
chatbot_log.ghi('bot_test_muc2', {'hoi': 'x', 'dap': 'y'})
check(
    'a turn with no level declared is logged as Read only',
    chatbot_log.doc('bot_test_muc2')[0].get('muc_quyen') == 'suggest',
)


# Part 7: the route blocks raising the level, and returns EVERYTHING the UI needs
# to ask again.
MAIN_SRC = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'the create-bot route accepts a level and a confirmation',
    'muc_quyen: str = Form("")' in MAIN_SRC and 'xac_nhan_rui_ro: str = Form("")' in MAIN_SRC,
)
check(
    'the route returns can_force with the reason, no silent downgrade',
    '"can_force": True' in MAIN_SRC
    and 'body["canh_bao"] = chatbot_store.canh_bao_muc(level)' in MAIN_SRC,
)
check(
    'the bot list carries labels and warnings for each level (the UI hard-codes nothing)',
    '"muc_quyen": levels,' in MAIN_SRC and '"nhan": chatbot_store.nhan_muc(level),' in MAIN_SRC,
)
# 404 is ONLY for "no bot with that id". Every other refusal (risk confirmation,
# broken Agent slug) is a 400: the bot exists, the request is just wrong. Listing
# it the other way round (404 by default, minus one case) would send every new
# refusal reason out as "bot not found".
check(
    'the confirmation fence answers 400, not 404',
    'status = 404 if problem == chatbot_store.LOI_KHONG_CO_BOT else 400' in MAIN_SRC,
)

print()
if _failed_names:
    print(f'ĐỎ {len(_failed_names)} mục: ' + ', '.join(_failed_names))
    sys.exit(1)
print('Tất cả xanh.')
