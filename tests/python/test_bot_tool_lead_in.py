"""A customer bot never sends the line its model wrote right before a tool call.

    python tests/run.py bot_tool_lead_in      (NO network, fake engines)

A model often writes "Let me check the free slots.", calls a tool, then answers. Claude Code, Grok
and Antigravity stream every text block of the turn, and a customer bot joined them all, so the
customer got the lead-in glued to the answer. Codex already left it out (test_codex_lead_in.py);
API engines send only the text of the last round.

This file guards, through the real assembly of a bot turn (`main._tg_answer_engine`):
  1. the rule (`turn_lead_in.TurnText`), the same as Codex's;
  2. a bot with tools below "full" on Claude Code (`_bot_tra_loi_co_tool` ->
     `_claude_sub_stream_tools` -> `_claude_sub_doc` -> `_bot_doc_stream`): neither the reply nor
     the bot's history has the lead-in;
  and the remaining paths covered below."""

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

_failures = []


def record(label, passed, info=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{str(info)[:300]}]'))
    if not passed:
        _failures.append(label)


LEAD_TEXT = 'Để em kiểm tra lịch còn trống ạ.'
ANSWER_TEXT = 'Dạ chiều mai 15h còn trống ạ. Anh muốn em giữ chỗ không ạ?'


def make_turn(*items):
    turn_text = turn_lead_in.TurnText()
    for it in items:
        if it is None:
            turn_text.step()
        else:
            turn_text.add(it)
    return turn_text


# Part 1: the rule. The lead-in bound is the same one Codex uses.
record("the bound is Codex's", turn_lead_in.LEAD_IN_MAX == claude_cli.CODEX_LEAD_IN_MAX)
record(
    'a lead-in before a tool call is left out',
    make_turn(LEAD_TEXT, None, '\n\n', ANSWER_TEXT).answer() == ANSWER_TEXT,
    make_turn(LEAD_TEXT, None, '\n\n', ANSWER_TEXT).answer(),
)
record(
    'two lead-ins around two tool calls are left out',
    make_turn('Em xem ạ.', None, 'Em xem tiếp ạ.', None, ANSWER_TEXT).answer() == ANSWER_TEXT,
)
record(
    'a turn without a tool call is returned exactly as it came',
    make_turn('Dạ ', 'còn ạ.\n').answer() == 'Dạ còn ạ.\n',
)
long_text = 'Dạ. ' + 'x' * (turn_lead_in.LEAD_IN_MAX + 5)
record(
    'long text before a tool call is content, kept',
    make_turn(long_text, None, 'Đã lưu.').answer() == long_text + 'Đã lưu.',
)
record(
    'lead-ins only (the turn ended on a tool call): all kept',
    make_turn(LEAD_TEXT, None).answer() == LEAD_TEXT,
)
record(
    "an engine's own final built from the same pieces gets the same cut, its added tail kept",
    make_turn(LEAD_TEXT, None, '\n\n' + ANSWER_TEXT).answer(
        LEAD_TEXT + '\n\n' + ANSWER_TEXT + '\n\n(note)'
    )
    == ANSWER_TEXT + '\n\n(note)',
)
record(
    "a final that is not that text (Claude Code's last message) is kept as it is",
    make_turn(LEAD_TEXT, None, '\n\n' + ANSWER_TEXT).answer(ANSWER_TEXT) == ANSWER_TEXT,
)
record('nothing streamed: the final as it is', turn_lead_in.TurnText().answer('Dạ') == 'Dạ')


# Parts 2 and 3: real bot turns.
import chatbot_runtime  # noqa: E402

chatbot_runtime.wire(
    answer=None,
    brain_root=lambda b: tempfile.gettempdir(),
    read_agent=lambda brain, slug: ({'name': 'Sales', 'role': 'Books slots.'}, 'Be brief.'),
)
import main  # noqa: E402

main.context_compiler.dong_ho_ngan = lambda *a, **k: '[CLOCK]'
BOT = {
    'id': 'bot_l',
    'name': 'Shop bot',
    'brain': 'brain-bot',
    'channel': 'zalo',
    'agent': {'brain': 'brain', 'slug': 'sales'},
    '_tai_lieu': {'co': False, 'khoi': '', 'nguon': []},
}


# What each fake engine sends in this turn, in its own event shape.
CLAUDE_FRAMES = [
    {'type': 'text', 'content': LEAD_TEXT},
    {'type': 'tool_call', 'name': 'mcp__naota__naota_calendar', 'input': {}},
    {'type': 'tool_result', 'content': '15h free'},
    {'type': 'text', 'content': '\n\n' + ANSWER_TEXT},
    {'type': 'final', 'content': ANSWER_TEXT, 'tokens_in': 9, 'tokens_out': 4},
]
CLI_FRAMES = [
    {'type': 'delta', 'content': LEAD_TEXT},
    {'type': 'tool_call', 'name': 'calendar', 'input': {}},
    {'type': 'tool_result', 'content': '15h free'},
    {'type': 'delta', 'content': '\n\n' + ANSWER_TEXT},
    {'type': 'final', 'content': LEAD_TEXT + '\n\n' + ANSWER_TEXT},
]
ENGINE_FRAMES = {'events': CLAUDE_FRAMES}


class FakeEngine:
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
        for ev in ENGINE_FRAMES['events']:
            yield dict(ev)


async def _tools(mode, **kw):
    return [{'name': 'naota_calendar', 'description': '', 'inputSchema': {'type': 'object'}}], {
        'naota_calendar': 'x'
    }


main.claude_engine = lambda **kw: FakeEngine(**kw)
main.grok_cli.GrokCLI = FakeEngine
main.antigravity_cli.AntigravityCLI = FakeEngine
main.mcp_hub.discover_all = _tools
main.claude_warm.cold_query = lambda cli, prompt: cli.query(prompt)
for _f in ('_apply_grok_hub', '_apply_antigravity_hub', '_apply_mcp', '_plan_account_apply'):
    setattr(main, _f, lambda *a, **kw: None)


def run_turn(prov, run_level, events, bot=True, sess=None):
    ENGINE_FRAMES['events'] = events
    sess = sess if sess is not None else {'last': None, 'sent': set(), 'or': None, 'cli': None}
    b = {**BOT, 'muc_quyen': run_level} if bot else None
    kind = 'cli' if prov in ('anthropic-cli', 'grok-cli', 'antigravity-cli') else 'api'
    result = asyncio.run(
        main._tg_answer_engine(
            'chiều mai còn lịch không?',
            {'chat_id': 'c1', 'chat_type': 'private', 'user_id': 'u1'},
            None,
            chat_id='c1',
            sess=sess,
            brain='brain-bot',
            mcfg={},
            prov=prov,
            kind=kind,
            api_key='',
            api_model='',
            bot=b,
        )
    )
    return result, sess


# Part 2: a bot with tools below "full", on Claude Code.
for run_level in ('auto', 'read_docs'):
    result, sess = run_turn('anthropic-cli', run_level, CLAUDE_FRAMES)
    reply_text = result.get('text') if isinstance(result, dict) else result
    record(
        f"CANARY: Claude Code bot at '{run_level}': the customer gets the answer only",
        reply_text == ANSWER_TEXT,
        reply_text,
    )
    hist = sess.get('bot') or [{}]
    record(
        f"Claude Code bot at '{run_level}': the bot's history keeps the answer only",
        hist[-1].get('content') == ANSWER_TEXT,
        hist[-1],
    )


# Part 3: a bot at "full", on the owner's engine branches.
for prov in ('grok-cli', 'antigravity-cli'):
    result, _ = run_turn(prov, 'full', CLI_FRAMES)
    reply_text = result.get('text') if isinstance(result, dict) else result
    record(
        f"CANARY: {prov} bot at 'full': the customer gets the answer only",
        reply_text == ANSWER_TEXT,
        reply_text,
    )
result, _ = run_turn('anthropic-cli', 'full', CLAUDE_FRAMES)
record(
    "Claude Code bot at 'full': its final (the last message) is the reply",
    isinstance(result, dict) and result.get('text') == ANSWER_TEXT,
    result,
)
result, _ = run_turn('anthropic-cli', 'full', CLAUDE_FRAMES[:-1])
record(
    "Claude Code bot at 'full', no final event: the streamed fallback has no lead-in",
    isinstance(result, dict) and result.get('text') == ANSWER_TEXT,
    result,
)


# Part 4: the owner's own chat and a turn without a tool call.
result, _ = run_turn('grok-cli', '', CLI_FRAMES, bot=False)
record(
    "the owner's own chat keeps the whole text",
    isinstance(result, dict) and result.get('text') == LEAD_TEXT + '\n\n' + ANSWER_TEXT,
    result,
)
plain = [{'type': 'delta', 'content': 'Dạ còn ạ.'}, {'type': 'final', 'content': 'Dạ còn ạ.'}]
result, _ = run_turn('grok-cli', 'full', plain)
record(
    'a full bot turn without a tool call is unchanged',
    isinstance(result, dict) and result.get('text') == 'Dạ còn ạ.',
    result,
)

print()
if _failures:
    print(f'FAIL - {len(_failures)} check(s) failed')
    sys.exit(1)
print('ALL PASS')
