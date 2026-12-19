"""The `agent` field of POST /chat and /chat/stream: an agent slug looked up in the chosen brain.

    python tests/run.py cli_agent        (no network, scratch brains)

Integrations that run a fixed job through Naota over HTTP want a quick pass on the agent's own
(faster) model and a full pass on the main model. Until this field existed the endpoints dropped
`agent` without a word, and every call ran Naota Core on the main model.

Everything below goes through the real endpoints and the real CLI shell (`_tg_answer`); only the
model engine is a fake. Pinned here:
  1. When `agent` names an agent of the resolved brain, the turn uses that agent's prompt (role,
     body, skills) and model and runs inside that brain. It finishes the way an agent chat on the
     dashboard finishes (the /chat caller is the signed-in owner): NAOTA_LESSON and NAOTA_RULE
     lines are cut out of the answer and saved (lesson store, owner rules), and the run is logged.
  2. When the agent is not in the resolved brain, or that brain does not exist, the reply is 400
     and no turn runs. A mistyped brain must NOT drop back to the default brain, where an agent
     with the same slug would answer in its place.
  3. Without `agent` the turn is the old one: main model, Naota's prompt, and a wrong brain still
     drops back to the default brain as it always did.
"""

from _paths import ROOT  # noqa: F401
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-cli-agent-')
# BRAINS_DIR holds the default brain. A scratch folder keeps this test out of the repo's brains/.
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-cli-agent-brains-')

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond else f'  [{detail!r}]'))
    if not cond:
        failures.append(name)


def add_agent(brain, slug, body, model=''):
    """Write agents/<slug>.md into a brain with a fixed role and two skills."""
    front = ['---', 'type: agent', f'name: {slug}', 'role: analyst']
    front.append('skills: [check-merchant, cpc-estimate]')
    if model:
        front.append(f'model: {model}')
    front.append('---')
    folder = Path(brain) / 'agents'
    folder.mkdir(parents=True, exist_ok=True)
    text = '\n'.join(front) + '\n' + body + '\n'
    (folder / f'{slug}.md').write_text(text, encoding='utf-8')


BRAIN = tempfile.mkdtemp(prefix='naota-cli-agent-spy-')
OTHER_BRAIN = tempfile.mkdtemp(prefix='naota-cli-agent-other-')
DEFAULT_BRAIN = str(main._default_brain_dir())
add_agent(BRAIN, 'quick-check', 'QUICK CHECK ROLE BODY', model='sonnet')
add_agent(OTHER_BRAIN, 'other-only', 'OTHER BRAIN AGENT BODY', model='haiku')
# api-one and api-two stay on "Default" (the main model) for the API-engine isolation part.
add_agent(BRAIN, 'api-one', 'API ONE ROLE BODY')
add_agent(BRAIN, 'api-two', 'API TWO ROLE BODY')
# codex-stale still names an API model Codex cannot run, so the Codex branch has to correct it.
add_agent(BRAIN, 'codex-stale', 'CODEX STALE ROLE BODY', model='gpt-4o')
# The default brain gets an agent with BRAIN's slug: a mistyped brain must never land on it.
add_agent(DEFAULT_BRAIN, 'quick-check', 'DEFAULT BRAIN IMPOSTOR BODY', model='haiku')


# ---------------------------------------------------------------- stand-ins
# Every fake answer ends with this lesson line and this rule line, as an agent's answer would.
LESSON = (
    'when: writing a merchant report | do: cite the merchant domain | evidence: the owner asked '
    'which site the figures came from'
)
RULE = 'always answer in short bullet points'

claude_runs = []


class FakeClaudeEngine:
    """Takes the place of the Claude Code engine: notes what the turn gave it and answers with a
    lesson line and a rule line at the end."""

    def __init__(self, **kwargs):
        self.system_prompt = kwargs.get('system_prompt') or ''
        self.cwd = kwargs.get('cwd')
        self.model = None
        self.session_id = None

    def reset_session(self):
        self.session_id = None

    async def query(self, prompt):
        seen = {'system_prompt': self.system_prompt, 'model': self.model, 'cwd': self.cwd}
        seen['engine'] = id(self)
        claude_runs.append(seen)
        yield {'type': 'text', 'content': 'Report ready.'}
        full_answer = 'Report ready.\nNAOTA_LESSON: ' + LESSON + '\nNAOTA_RULE: ' + RULE
        yield {
            'type': 'final',
            'content': full_answer,
            'session_id': 'fake-1',
            'tokens_in': 10,
            'tokens_out': 5,
            'cost_usd': 0,
        }


class CallCounter:
    """Plays the fast path or the adaptive context: counts how often it is asked, always skips."""

    def __init__(self):
        self.calls = 0

    def prepare(self, *args, **kwargs):
        self.calls += 1
        return SimpleNamespace(action='skip', system_prompt='')


async def no_cancel_action(message, brain):
    return None


async def no_learning(*args, **kwargs):
    return None


def make_claude_engine(**kwargs):
    return FakeClaudeEngine(**kwargs)


def nothing(*args, **kwargs):
    return None


def no_turn_files(*args, **kwargs):
    return []


fast_path = CallCounter()
adaptive = CallCounter()
main._FAST_PATH = fast_path
main._get_adaptive_context = lambda: adaptive
main.claude_engine = make_claude_engine
main._apply_mcp = nothing
main._chat_provider = lambda mcfg: ('anthropic-cli', 'cli', '', 'opus')  # the main model
main.build_system_prompt = lambda *args, **kwargs: 'NAOTA MAIN PROMPT'
main.usage_store.record = nothing
main.channel_context.collect_turn_files = no_turn_files
main._schedule_cancel_action = no_cancel_action
main.learn_feature.enqueue = no_learning

client = TestClient(main.app, base_url='http://127.0.0.1:8080')


def chat(path='/chat', **form):
    form.setdefault('message', 'analyse merchant.example')
    return client.post(path, data=form)


def same_dir(a, b):
    return bool(a) and Path(a).resolve() == Path(b).resolve()


def response_events(reply):
    events = [json.loads(line[6:]) for line in reply.text.splitlines() if line.startswith('data: ')]
    return [event for event in events if event.get('type') == 'response']


def json_or_empty(reply):
    is_json = reply.headers.get('content-type', '').startswith('application/json')
    return reply.json() if is_json else {}


def read_or_empty(path):
    return path.read_text(encoding='utf-8') if path.is_file() else ''


def stored_texts(conversation_id):
    if not conversation_id:
        return []
    return [msg.get('content') for msg in main.get_store().get_messages(conversation_id)]


# ================================================================
# 1. an agent of the resolved brain answers with its own prompt and model
# ================================================================
def check_agent_turn():
    reply = chat(brain=BRAIN, session='s1', agent='quick-check')
    payload = json_or_empty(reply)
    run = claude_runs[-1] if claude_runs else {}
    prompt = run.get('system_prompt') or ''
    check(
        'agent: 200 and ok',
        reply.status_code == 200 and payload.get('ok') is True,
        reply.text[:200],
    )
    check(
        "agent: runs on the agent's model, not the main model",
        run.get('model') == 'sonnet',
        run.get('model'),
    )
    check(
        "agent: system prompt carries the agent's role body",
        'QUICK CHECK ROLE BODY' in prompt,
        prompt[:200],
    )
    check(
        "agent: system prompt lists the agent's skills",
        'check-merchant' in prompt and 'cpc-estimate' in prompt,
    )
    check("agent: Naota's own prompt is not used", 'NAOTA MAIN PROMPT' not in prompt)
    check(
        'agent: the CLI channel block is still there',
        'The terminal does NOT render markdown' in prompt,
        prompt[-300:],
    )
    check('agent: runs inside the chosen brain', same_dir(run.get('cwd'), BRAIN), run.get('cwd'))
    check(
        "agent: fast path and adaptive context are skipped (both answer in Naota's voice)",
        fast_path.calls == 0 and adaptive.calls == 0,
        (fast_path.calls, adaptive.calls),
    )
    check(
        'agent: NAOTA_LESSON / NAOTA_RULE never reach the client',
        payload.get('text') == 'Report ready.',
        payload.get('text'),
    )

    # The turn closes in the dashboard's agent handler (_ket_luot_agent): the lesson lands in the
    # agent's private-chat lesson store, the owner rule in its MEMORY.md, the run in its run log.
    memory_dir = main._brain_memory_dir(BRAIN)
    check(
        'precondition: learning is on for the test brain',
        main.memory_control.learning_enabled(memory_dir),
    )
    check(
        "agent: the NAOTA_LESSON line is recorded in the agent's lesson store",
        LESSON in main._dm_lessons_prompt(BRAIN, 'quick-check', ''),
    )
    agent_memory = memory_dir / 'agents' / 'quick-check'
    memory_text = read_or_empty(agent_memory / 'MEMORY.md')
    check(
        'agent: the NAOTA_RULE line is recorded as an owner rule',
        RULE in memory_text and main.agent_rules.OWNER_RULES_HEADER in memory_text,
        memory_text[:300],
    )
    run_log_dir = agent_memory / 'runs'
    run_log = ''
    if run_log_dir.is_dir():
        run_log = ''.join(f.read_text(encoding='utf-8') for f in run_log_dir.glob('*.md'))
    check(
        "agent: the run is logged in the agent's run log",
        'analyse merchant.example' in run_log,
        run_log[:200],
    )
    conversation = main._TG_SID_MAP.get('cli:s1@quick-check')
    saved = [text or '' for text in stored_texts(conversation)]
    check(
        'agent: the stored conversation holds the stripped answer',
        'Report ready.' in saved
        and not any('NAOTA_LESSON' in text or 'NAOTA_RULE' in text for text in saved),
        saved,
    )


def check_agent_stream_and_session_brain():
    reply = chat('/chat/stream', brain=BRAIN, session='s2', agent='quick-check')
    responses = response_events(reply)
    check(
        "agent stream: the response event carries the agent's answer",
        reply.status_code == 200
        and bool(responses)
        and responses[-1].get('ok') is True
        and responses[-1].get('text') == 'Report ready.',
        reply.text[:200],
    )
    check("agent stream: ran on the agent's model", claude_runs[-1].get('model') == 'sonnet')

    # With no brain in the request, the agent comes from the session's brain (the default one
    # here), which is also where the turn runs.
    reply = chat(session='s3', agent='quick-check')
    run = claude_runs[-1]
    check(
        "agent without brain: resolved in the session's brain",
        reply.status_code == 200
        and same_dir(run.get('cwd'), DEFAULT_BRAIN)
        and 'DEFAULT BRAIN IMPOSTOR BODY' in run.get('system_prompt', '')
        and run.get('model') == 'haiku',
        (reply.status_code, run.get('cwd'), run.get('model')),
    )


# ================================================================
# 2. agent missing from the resolved brain, or no such brain: 400 and no turn
# ================================================================
def check_rejected_requests():
    runs_before = len(claude_runs)
    typo_brain = BRAIN + '-typo'
    reply = chat(brain=BRAIN, session='s6', agent='no-such-agent')
    check(
        'missing agent: 400 with ok=false naming the slug',
        reply.status_code == 400
        and reply.json().get('ok') is False
        and 'no-such-agent' in reply.json().get('error', ''),
        reply.text[:200],
    )
    reply = chat(brain=BRAIN, session='s6', agent='other-only')
    check('agent of another brain: 400', reply.status_code == 400, reply.text[:200])
    reply = chat(brain=typo_brain, session='s6', agent='quick-check')
    check(
        "wrong brain: 400, no fall back to the default brain's agent of the same slug",
        reply.status_code == 400 and reply.json().get('ok') is False,
        reply.text[:200],
    )
    expected_wording = (
        'path of a brain folder on the server',
        'đường dẫn tới một thư mục brain trên máy chủ',
    )
    error = reply.json().get('error', '')
    check(
        'wrong brain: the error says brain must be a brain folder path on the server',
        any(wording in error for wording in expected_wording),
        reply.text[:200],
    )
    reply = chat(brain=BRAIN, session='s6', agent='../agents/quick-check')
    check('slug that leaves the agents folder: 400', reply.status_code == 400, reply.text[:200])
    reply = chat('/chat/stream', brain=BRAIN, session='s6', agent='no-such-agent')
    check(
        'stream: missing agent is a real 400, not an error inside a 200 stream',
        reply.status_code == 400,
        reply.status_code,
    )
    reply = chat('/chat/stream', brain=typo_brain, session='s6', agent='quick-check')
    check('stream: wrong brain is a real 400', reply.status_code == 400, reply.status_code)
    check(
        'no turn ran for any rejected request',
        len(claude_runs) == runs_before,
        len(claude_runs) - runs_before,
    )


# ================================================================
# 3. without an agent the turn is exactly the old one
# ================================================================
def check_plain_turns():
    fast_path.calls = 0
    adaptive.calls = 0
    reply = chat(brain=BRAIN, session='s4')
    run = claude_runs[-1]
    prompt = run.get('system_prompt', '')
    check(
        'no agent: 200 and ok',
        reply.status_code == 200 and reply.json().get('ok') is True,
        reply.text[:200],
    )
    check('no agent: main model as before', run.get('model') == 'opus', run.get('model'))
    check("no agent: Naota's prompt as before", 'NAOTA MAIN PROMPT' in prompt)
    check('no agent: no agent role leaks in', 'QUICK CHECK ROLE BODY' not in prompt)
    check(
        'no agent: fast path and adaptive context still consulted',
        fast_path.calls >= 1 and adaptive.calls >= 1,
        (fast_path.calls, adaptive.calls),
    )

    reply = chat(brain=BRAIN + '-typo', session='s5')
    run = claude_runs[-1]
    check(
        'no agent: a wrong brain still falls back to the default brain, as before',
        reply.status_code == 200 and same_dir(run.get('cwd'), DEFAULT_BRAIN),
        (reply.status_code, run.get('cwd')),
    )
    reply = chat('/chat/stream', brain=BRAIN, session='s7')
    responses = response_events(reply)
    check(
        'no agent stream: answers as before',
        reply.status_code == 200 and bool(responses) and responses[-1].get('ok') is True,
    )
    check('no agent stream: main model', claude_runs[-1].get('model') == 'opus')


# ================================================================
# 4. one `session` used with and without `agent`, and with two different agents
# ================================================================
def check_claude_session_isolation():
    # Claude Code keeps one engine per RAM session and resumes its own thread, so a shared session
    # would run the agent turn inside Naota's thread, and the other way round.
    first = chat(brain=BRAIN, session='iso', message='plain question')
    plain_run = claude_runs[-1]
    agent_reply = chat(brain=BRAIN, session='iso', agent='quick-check', message='agent question')
    agent_run = claude_runs[-1]
    third = chat(brain=BRAIN, session='iso', message='plain again')
    plain_again = claude_runs[-1]
    replies = (first, agent_reply, third)
    check(
        'isolation: all three turns answered',
        all(reply.status_code == 200 for reply in replies),
        [reply.status_code for reply in replies],
    )
    check(
        "isolation (Claude Code): the agent turn gets its own engine, not the plain session's",
        agent_run['engine'] != plain_run['engine'],
        (agent_run['engine'], plain_run['engine']),
    )
    check(
        'isolation (Claude Code): the plain session keeps its engine after an agent turn',
        plain_again['engine'] == plain_run['engine'],
    )
    check(
        "isolation (Claude Code): the plain turn after an agent turn has Naota's prompt, no agent role",
        'NAOTA MAIN PROMPT' in plain_again['system_prompt']
        and 'QUICK CHECK ROLE BODY' not in plain_again['system_prompt'],
    )
    plain_conversation = main._TG_SID_MAP.get('cli:iso')
    agent_conversation = main._TG_SID_MAP.get('cli:iso@quick-check')
    check(
        'isolation: the agent turn has its own stored conversation',
        bool(plain_conversation)
        and bool(agent_conversation)
        and plain_conversation != agent_conversation,
        (plain_conversation, agent_conversation),
    )
    plain_texts = stored_texts(plain_conversation)
    agent_texts = stored_texts(agent_conversation)
    check(
        'isolation: the agent question is stored only in the agent conversation',
        'agent question' in agent_texts and 'agent question' not in plain_texts,
        (plain_texts, agent_texts),
    )
    check(
        'isolation: the reply still names the plain session the client sent',
        agent_reply.json().get('session') == 'cli:iso',
        agent_reply.json().get('session'),
    )


# An API engine writes the system prompt only when its RAM session is new (`sess["or"] is None`),
# so with a shared session the FIRST turn's prompt stuck to every later turn of that session.
api_runs = []


async def fake_api_stream(prov, api_key, api_model, msgs, reasoning, **kw):
    system_text = '\n'.join(m['content'] for m in msgs if m.get('role') == 'system')
    user_texts = [m['content'] for m in msgs if m.get('role') == 'user']
    api_runs.append({'system': system_text, 'user': user_texts})

    async def answer():
        yield {'type': 'text', 'content': 'api answer'}

    return answer()


@contextlib.contextmanager
def on_fake_api_engine():
    """Turns inside the block run on a fake API engine (OpenRouter shape) as the main model."""
    saved = (main._chat_provider, main._api_stream_mcp, main._tg_compact_bg)
    main._chat_provider = lambda mcfg: ('openrouter', 'api', 'sk-test', 'test/model')
    main._api_stream_mcp = fake_api_stream
    main._tg_compact_bg = nothing
    try:
        yield
    finally:
        main._chat_provider, main._api_stream_mcp, main._tg_compact_bg = saved


def api_turn(message, agent=None):
    form = {'brain': BRAIN, 'session': 'apiiso', 'message': message}
    if agent:
        form['agent'] = agent
    chat(**form)
    return api_runs[-1]


def check_api_session_isolation():
    with on_fake_api_engine():
        api_turn('api plain 1')
        agent_one = api_turn('api agent one', agent='api-one')
        agent_two = api_turn('api agent two', agent='api-two')
        plain_later = api_turn('api plain 2')
    check(
        "isolation (API): plain turn first, then agent: the agent turn runs with the agent's prompt",
        'API ONE ROLE BODY' in agent_one['system']
        and 'NAOTA MAIN PROMPT' not in agent_one['system'],
        agent_one['system'][:200],
    )
    check(
        "isolation (API): agent one then agent two: agent two runs with its own prompt, not agent one's",
        'API TWO ROLE BODY' in agent_two['system']
        and 'API ONE ROLE BODY' not in agent_two['system'],
        agent_two['system'][:200],
    )
    check(
        "isolation (API): the plain session keeps Naota's prompt and none of the agent turns",
        'NAOTA MAIN PROMPT' in plain_later['system']
        and 'API ONE ROLE BODY' not in plain_later['system']
        and plain_later['user'] == ['api plain 1', 'api plain 2'],
        plain_later['user'],
    )
    check(
        "isolation (API): each agent's history holds only its own turn",
        agent_one['user'] == ['api agent one'] and agent_two['user'] == ['api agent two'],
        (agent_one['user'], agent_two['user']),
    )


# ================================================================
# 5. the CLI agent prompt matches the dashboard agent chat
# ================================================================
def check_prompt_parity():
    # An agent turn from the CLI must get what a Partners-page agent chat gets: the builder block
    # (where agents, workflows and skills are written), the lesson rule and the learned lessons.
    main._ket_luot_agent(
        BRAIN,
        'api-one',
        'earlier dashboard question',
        'ok\nNAOTA_LESSON: when: PARITY LESSON MARKER | do: answer | evidence: parity test run',
        conv_sid='',
    )
    dashboard_prompt = main._agent_turn_system_prompt(BRAIN, 'api-one', '')
    with on_fake_api_engine():
        chat(brain=BRAIN, session='parity', agent='api-one', message='parity question')
    cli_prompt = api_runs[-1]['system']
    builder_block = main._agent_builder_block(BRAIN)
    check(
        'parity: the dashboard agent prompt has the builder block and the learned lesson (precondition)',
        builder_block in dashboard_prompt and 'PARITY LESSON MARKER' in dashboard_prompt,
    )
    check('parity: the CLI agent prompt has the builder block', builder_block in cli_prompt)
    check(
        'parity: the CLI agent prompt has the lesson rule',
        main.agent_lessons.DM_LESSON_RULE in cli_prompt,
    )
    check(
        "parity: the CLI agent prompt has the agent's learned lessons",
        'PARITY LESSON MARKER' in cli_prompt,
        cli_prompt[-600:],
    )
    check(
        'parity: the CLI agent prompt names the CLI, not the Partners page',
        'Partners page, Cộng sự). Answer' not in cli_prompt
        and 'through the Naota CLI' in cli_prompt,
    )
    check(
        'parity: the dashboard agent prompt still names the Partners page',
        'on the Naota dashboard (the Partners page, Cộng sự). Answer' in dashboard_prompt,
    )


# ================================================================
# 6. an agent's stale Codex model never rewrites the owner's MAIN model
# ================================================================
# To heal a stale model the Codex branch saves the corrected one as the main model. That is right
# on the owner's own turn and wrong on an agent turn, where the stale model belongs to the agent
# (the dedicated bots had the same bug and got the same fix).
codex_runs = []


class FakeCodexEngine:
    def __init__(self, **kwargs):
        self.cwd = kwargs.get('cwd')
        self.model = kwargs.get('model')
        self.instructions = kwargs.get('instructions') or ''
        self.session_id = None
        self.extra_config = []
        self.steer = False

    def is_available(self):
        return True

    async def query(self, prompt):
        codex_runs.append({'instructions': self.instructions, 'model': self.model})
        yield {'type': 'final', 'content': 'codex answer', 'tokens_in': 1, 'tokens_out': 1}


def make_codex_engine(**kwargs):
    return FakeCodexEngine(**kwargs)


def main_model_now():
    return dict(main.cfgmod.read_settings()['model'].get('main') or {})


def check_stale_codex_model():
    settings = main.cfgmod.read_settings()
    main._set_main_model(settings, 'anthropic-cli', 'opus')
    main.cfgmod.write_settings(settings)
    main_before = main_model_now()
    saved = (main.CodexCLI, main._apply_codex_hub, main.openai_oauth.write_codex_auth)
    main.CodexCLI = make_codex_engine
    main._apply_codex_hub = lambda cli, vault_root=None: cli
    main.openai_oauth.write_codex_auth = nothing
    try:
        reply = chat(brain=BRAIN, session='codex', agent='codex-stale')
    finally:
        main.CodexCLI, main._apply_codex_hub, main.openai_oauth.write_codex_auth = saved
    main_after = main_model_now()
    check(
        "stale Codex model: the agent turn ran on Codex with the agent's prompt",
        reply.status_code == 200
        and bool(codex_runs)
        and 'CODEX STALE ROLE BODY' in codex_runs[-1]['instructions'],
        reply.text[:200],
    )
    check(
        "stale Codex model: the owner's main model is unchanged after the agent turn",
        main_before == main_after == {'provider': 'anthropic-cli', 'model': 'opus'},
        (main_before, main_after),
    )
    notice = reply.json().get('text') or ''
    check(
        'stale Codex model: the notice names the agent and its settings, not the Models page',
        'codex-stale' in notice and 'gpt-4o' in notice and 'Models' not in notice,
        notice[:300],
    )


check_agent_turn()
check_agent_stream_and_session_brain()
check_rejected_requests()
check_plain_turns()
check_claude_session_isolation()
check_api_session_isolation()
check_prompt_parity()
check_stale_codex_model()

print()
if failures:
    print(f'FAILED {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_cli_agent: all pass')
