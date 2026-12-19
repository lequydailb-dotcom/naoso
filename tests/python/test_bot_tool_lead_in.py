"""Customer bots drop the sentence a model writes just before calling a tool.

    python tests/run.py bot_tool_lead_in      (offline, the engines are fakes)

Models like to say something such as "Let me check the free slots.", call a tool, and only then
answer. Claude Code, Grok and Antigravity stream every text block of a turn, and customer bots used
to concatenate them, so the customer received that lead-in stuck to the front of the answer. Codex
already dropped it (test_codex_lead_in.py), and the API engines only send the last round's text.

Everything here goes through the real assembly of a bot turn (`main._tg_answer_engine`):
  1. the rule itself (`turn_lead_in.TurnText`), identical to the Codex one;
  2. a bot with tools below "full" on Claude Code (`_bot_tra_loi_co_tool` ->
     `_claude_sub_stream_tools` -> `_claude_sub_doc` -> `_bot_doc_stream`): the lead-in is in
     neither the reply nor the bot's history;
  plus the other engine paths further down."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-lead-in-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-lead-in-brains-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import claude_cli  # noqa: E402
import turn_lead_in  # noqa: E402

failures = []


def record(label, passed, info=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{str(info)[:300]}]'))
    if not passed:
        failures.append(label)


LEAD_TEXT = 'Để em kiểm tra lịch còn trống ạ.'
ANSWER_TEXT = 'Dạ chiều mai 15h còn trống ạ. Anh muốn em giữ chỗ không ạ?'
TOOL_STEP = None  # marks a tool call between two text blocks


def streamed(*pieces):
    """Build a TurnText from text pieces, with TOOL_STEP standing for a tool call."""
    turn = turn_lead_in.TurnText()
    for piece in pieces:
        if piece is TOOL_STEP:
            turn.step()
        else:
            turn.add(piece)
    return turn


# 1. The rule. The size limit for a lead-in matches Codex's.
record("the bound is Codex's", turn_lead_in.LEAD_IN_MAX == claude_cli.CODEX_LEAD_IN_MAX)
one_lead_in = streamed(LEAD_TEXT, TOOL_STEP, '\n\n', ANSWER_TEXT).answer()
record('a lead-in before a tool call is left out', one_lead_in == ANSWER_TEXT, one_lead_in)
record(
    'two lead-ins around two tool calls are left out',
    streamed('Em xem ạ.', TOOL_STEP, 'Em xem tiếp ạ.', TOOL_STEP, ANSWER_TEXT).answer()
    == ANSWER_TEXT,
)
record(
    'a turn without a tool call is returned exactly as it came',
    streamed('Dạ ', 'còn ạ.\n').answer() == 'Dạ còn ạ.\n',
)
too_long_for_lead_in = 'Dạ. ' + 'x' * (turn_lead_in.LEAD_IN_MAX + 5)
record(
    'long text before a tool call is content, kept',
    streamed(too_long_for_lead_in, TOOL_STEP, 'Đã lưu.').answer()
    == too_long_for_lead_in + 'Đã lưu.',
)
record(
    'lead-ins only (the turn ended on a tool call): all kept',
    streamed(LEAD_TEXT, TOOL_STEP).answer() == LEAD_TEXT,
)
lead_then_answer = streamed(LEAD_TEXT, TOOL_STEP, '\n\n' + ANSWER_TEXT)
record(
    "an engine's own final built from the same pieces gets the same cut, its added tail kept",
    lead_then_answer.answer(LEAD_TEXT + '\n\n' + ANSWER_TEXT + '\n\n(note)')
    == ANSWER_TEXT + '\n\n(note)',
)
record(
    "a final that is not that text (Claude Code's last message) is kept as it is",
    streamed(LEAD_TEXT, TOOL_STEP, '\n\n' + ANSWER_TEXT).answer(ANSWER_TEXT) == ANSWER_TEXT,
)
record('nothing streamed: the final as it is', turn_lead_in.TurnText().answer('Dạ') == 'Dạ')


# 2 and 3. Whole bot turns through main.
import chatbot_runtime  # noqa: E402

chatbot_runtime.wire(
    answer=None,
    brain_root=lambda b: tempfile.gettempdir(),
    read_agent=lambda brain, slug: ({'name': 'Sales', 'role': 'Books slots.'}, 'Be brief.'),
)
import main  # noqa: E402

main.context_compiler.dong_ho_ngan = lambda *a, **k: '[CLOCK]'
SHOP_BOT = {
    'id': 'bot_l',
    'name': 'Shop bot',
    'brain': 'brain-bot',
    'channel': 'zalo',
    'agent': {'brain': 'brain', 'slug': 'sales'},
    '_tai_lieu': {'co': False, 'khoi': '', 'nguon': []},
}

# The same turn as each fake engine would stream it, in that engine's event format.
CLAUDE_EVENTS = [
    {'type': 'text', 'content': LEAD_TEXT},
    {'type': 'tool_call', 'name': 'mcp__naota__naota_calendar', 'input': {}},
    {'type': 'tool_result', 'content': '15h free'},
    {'type': 'text', 'content': '\n\n' + ANSWER_TEXT},
    {'type': 'final', 'content': ANSWER_TEXT, 'tokens_in': 9, 'tokens_out': 4},
]
OTHER_CLI_EVENTS = [
    {'type': 'delta', 'content': LEAD_TEXT},
    {'type': 'tool_call', 'name': 'calendar', 'input': {}},
    {'type': 'tool_result', 'content': '15h free'},
    {'type': 'delta', 'content': '\n\n' + ANSWER_TEXT},
    {'type': 'final', 'content': LEAD_TEXT + '\n\n' + ANSWER_TEXT},
]
script = {'events': CLAUDE_EVENTS}


class ScriptedCli:
    """Stands in for every CLI engine class and replays `script['events']`."""

    def __init__(self, *a, **kw):
        self.session_id = None
        self.cwd = kw.get('cwd')
        self.model = kw.get('model')
        self.instructions = kw.get('instructions', '')
        self.system_prompt = kw.get('system_prompt', '')
        self.tag = kw.get('tag', '')
        self.extra_config = []
        self.effort = None

    def _options(self, *a, **k):
        return type('Opts', (), {})()

    def is_available(self):
        return True

    async def query(self, prompt):
        for event in script['events']:
            yield dict(event)


async def one_calendar_tool(mode, **kw):
    tools = [{'name': 'naota_calendar', 'description': '', 'inputSchema': {'type': 'object'}}]
    return tools, {'naota_calendar': 'x'}


main.claude_engine = lambda **kw: ScriptedCli(**kw)
main.grok_cli.GrokCLI = ScriptedCli
main.antigravity_cli.AntigravityCLI = ScriptedCli
main.mcp_hub.discover_all = one_calendar_tool
main.claude_warm.cold_query = lambda cli, prompt: cli.query(prompt)
for hook_name in ('_apply_grok_hub', '_apply_antigravity_hub', '_apply_mcp', '_plan_account_apply'):
    setattr(main, hook_name, lambda *a, **kw: None)

CLI_PROVIDERS = ('anthropic-cli', 'grok-cli', 'antigravity-cli')


def run_turn(prov, access_level, events, as_bot=True):
    script['events'] = events
    session = {'last': None, 'sent': set(), 'or': None, 'cli': None}
    result = asyncio.run(
        main._tg_answer_engine(
            'chiều mai còn lịch không?',
            {'chat_id': 'c1', 'chat_type': 'private', 'user_id': 'u1'},
            None,
            chat_id='c1',
            sess=session,
            brain='brain-bot',
            mcfg={},
            prov=prov,
            kind='cli' if prov in CLI_PROVIDERS else 'api',
            api_key='',
            api_model='',
            bot={**SHOP_BOT, 'muc_quyen': access_level} if as_bot else None,
        )
    )
    return result, session


def text_of(result):
    return result.get('text') if isinstance(result, dict) else result


def is_reply(result, expected):
    return isinstance(result, dict) and result.get('text') == expected


# 2. Bots with tools below "full", on Claude Code.
for access_level in ('auto', 'read_docs'):
    result, session = run_turn('anthropic-cli', access_level, CLAUDE_EVENTS)
    sent = text_of(result)
    record(
        f"CANARY: Claude Code bot at '{access_level}': the customer gets the answer only",
        sent == ANSWER_TEXT,
        sent,
    )
    last_history = (session.get('bot') or [{}])[-1]
    record(
        f"Claude Code bot at '{access_level}': the bot's history keeps the answer only",
        last_history.get('content') == ANSWER_TEXT,
        last_history,
    )

# 3. Bots at "full" go through the owner's engine branches.
for prov in ('grok-cli', 'antigravity-cli'):
    result, _ = run_turn(prov, 'full', OTHER_CLI_EVENTS)
    sent = text_of(result)
    record(
        f"CANARY: {prov} bot at 'full': the customer gets the answer only",
        sent == ANSWER_TEXT,
        sent,
    )
result, _ = run_turn('anthropic-cli', 'full', CLAUDE_EVENTS)
record(
    "Claude Code bot at 'full': its final (the last message) is the reply",
    is_reply(result, ANSWER_TEXT),
    result,
)
result, _ = run_turn('anthropic-cli', 'full', CLAUDE_EVENTS[:-1])
record(
    "Claude Code bot at 'full', no final event: the streamed fallback has no lead-in",
    is_reply(result, ANSWER_TEXT),
    result,
)

# 4. The owner's own chat, and a turn that calls no tool.
result, _ = run_turn('grok-cli', '', OTHER_CLI_EVENTS, as_bot=False)
record(
    "the owner's own chat keeps the whole text",
    is_reply(result, LEAD_TEXT + '\n\n' + ANSWER_TEXT),
    result,
)
NO_TOOL_EVENTS = [
    {'type': 'delta', 'content': 'Dạ còn ạ.'},
    {'type': 'final', 'content': 'Dạ còn ạ.'},
]
result, _ = run_turn('grok-cli', 'full', NO_TOOL_EVENTS)
record('a full bot turn without a tool call is unchanged', is_reply(result, 'Dạ còn ạ.'), result)

print()
if failures:
    print(f'FAIL - {len(failures)} check(s) failed')
    sys.exit(1)
print('ALL PASS')
