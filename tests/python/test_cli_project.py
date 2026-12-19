"""A conversation's project is honoured on every channel, not just the web chat.

    python tests/run.py cli_project        (no network, scratch brains, fake engines)

The bug: a project holding three rules was followed in the web chat (3/3) but ignored through the
CLI (POST /chat, session already inside the project) and Telegram (0/3). On top of that, a
Telegram/CLI conversation left idle for 12 hours rotated into a new stored session that belonged to
no project at all.

Pinned here through the real /chat endpoint and the real non-WebSocket shell (`_tg_answer`), with
only the model engines faked:
  1. An API engine on the CLI or Telegram sees the project's rules on the turn after the
     conversation joined the project. The system prompt used to be built once per RAM session
     (`sess["or"]`), so a project attached later never reached the model before a restart.
  2. The Claude Code engine sees them too (it always did; kept as a guard).
  3. `project` on POST /chat and /chat/stream attaches the conversation before the first turn, by
     id or by name of a project of the resolved brain. A project of another brain, a brain that
     does not exist, an unknown project, and `project` combined with `agent` give a 400 and run no
     turn.
  4. Rotation after 12 h idle (or 200 messages) keeps the project; a deleted project is not
     brought back; a conversation without a project stays without one.
  5. The fast path (whose capsule has no project block) is skipped for a project with rules and
     still offered to a conversation without one.
  6. `naota --project X "..."` sends the `project` field; without the option no field is sent.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-cli-project-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-cli-project-brains-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = '' if passed else f'  [{str(detail)[:300]!r}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


RULE = 'START WITH LABEL [EXECUTION BLOCK]'

# Fakes. Every engine call appends the system prompt it was given, in order.
SEEN_PROMPTS = []


class ClaudeStub:
    def __init__(self, **kw):
        self.system_prompt = kw.get('system_prompt') or ''
        self.cwd = kw.get('cwd')
        self.model = None
        self.session_id = None

    def reset_session(self):
        self.session_id = None

    async def query(self, prompt):
        SEEN_PROMPTS.append(self.system_prompt)
        yield {
            'type': 'final',
            'content': 'ok',
            'session_id': 'fake-1',
            'tokens_in': 1,
            'tokens_out': 1,
            'cost_usd': 0,
        }


async def api_stream_stub(prov, key, model, msgs, *a, **k):
    has_system = msgs and msgs[0].get('role') == 'system'
    SEEN_PROMPTS.append(msgs[0]['content'] if has_system else '')

    async def events():
        yield {'type': 'text', 'content': 'ok'}

    return events()


class CallCounter:
    """Stands in for the fast path and adaptive context: counts calls, never takes the turn."""

    def __init__(self):
        self.calls = 0

    def prepare(self, *a, **k):
        self.calls += 1
        return SimpleNamespace(action='skip', system_prompt='')


async def returns_none(*a, **k):
    return None


async def returns_empty(*a, **k):
    return ''


ENGINE = {'kind': 'api'}


def pick_provider(mcfg):
    if ENGINE['kind'] == 'api':
        return ('deepseek', 'api', 'test-key', 'deepseek-chat')
    return ('anthropic-cli', 'cli', '', 'opus')


FAST_PATH, ADAPTIVE = CallCounter(), CallCounter()
main._FAST_PATH = FAST_PATH
main._get_adaptive_context = lambda: ADAPTIVE
main.claude_engine = lambda **kw: ClaudeStub(**kw)
main._api_stream_mcp = api_stream_stub
main._tg_compact_bg = lambda *a, **k: None
main._apply_mcp = lambda *a, **k: None
main._chat_provider = pick_provider
main.usage_store.record = lambda *a, **k: None
main.channel_context.collect_turn_files = lambda *a, **k: []
main._schedule_cancel_action = returns_none
main.learn_feature.enqueue = returns_none
main._nhan_nuoi_tien_trinh = returns_empty
main._canh_bao_hua_suong = returns_empty

client = TestClient(main.app, base_url='http://127.0.0.1:8080')
store = main.get_store()

DEFAULT_BRAIN = str(main._default_brain_dir())
OTHER_BRAIN = tempfile.mkdtemp(prefix='naota-cli-project-other-')
PROJECT_ID = store.create_project('Execution Block', brain='brain')
store.update_project(PROJECT_ID, instructions=RULE)
OTHER_PROJECT_ID = store.create_project('Other brain project', brain=OTHER_BRAIN)
store.update_project(OTHER_PROJECT_ID, instructions='OTHER BRAIN RULE')


def chat(path='/chat', **form):
    form.setdefault('message', 'write the weekly report')
    return client.post(path, data=form)


def answered(response):
    return response.status_code == 200 and response.json().get('ok')


def session_for(key):
    return main._TG_SID_MAP.get(key) or (main._TG_SESS.get(key) or {}).get('sid')


def project_of(sid):
    return (store.get_session(sid) or {}).get('project_id')


def latest_prompt():
    return SEEN_PROMPTS[-1] if SEEN_PROMPTS else ''


def telegram(text):
    asyncio.run(main._tg_answer(text, meta={'chat_id': '9001'}, channel='telegram'))


def make_idle(sid, seconds=None):
    """Push a stored session's last activity back past the rotation threshold."""
    if seconds is None:
        seconds = main._TG_CONV_IDLE_S + 60
    store._write(
        lambda conn: conn.execute(
            'UPDATE sessions SET updated_at = ? WHERE id = ?', (time.time() - seconds, sid)
        )
    )


# 1. API engine over the CLI: a project attached after the first turn reaches the next one.
ENGINE['kind'] = 'api'
response = chat(session='late-api')
check('API/CLI: a turn before any project runs', answered(response), response.text)
check('API/CLI: no project yet, no rule in the prompt', RULE not in latest_prompt())
late_sid = session_for('cli:late-api')
store.set_project(late_sid, PROJECT_ID)  # what the dashboard's project panel does
chat(session='late-api', message='and now?')
check(
    'API/CLI: the turn after the conversation joined the project sees its rules',
    RULE in latest_prompt(),
    latest_prompt()[-300:],
)
chat(session='late-api', message='once more')
check('API/CLI: and the turn after that still does', RULE in latest_prompt())
store.set_project(late_sid, '')
chat(session='late-api', message='out of the project')
check(
    'API/CLI: taken out of the project, the rules leave the prompt too', RULE not in latest_prompt()
)

# 2. API engine over Telegram: same shell, same fix.
telegram('hello')
tg_sid = session_for('9001')
check('API/Telegram: a stored session exists', bool(tg_sid))
check('API/Telegram: no project yet, no rule', RULE not in latest_prompt())
store.set_project(tg_sid, PROJECT_ID)
telegram('next')
check(
    "API/Telegram: the session's project rules reach the model",
    RULE in latest_prompt(),
    latest_prompt()[-300:],
)

# 3. Claude Code engine (a guard: it already received the prompt every turn).
ENGINE['kind'] = 'cli'
chat(session='late-claude')
store.set_project(session_for('cli:late-claude'), PROJECT_ID)
chat(session='late-claude', message='and now?')
check("Claude/CLI: the session's project rules reach the model", RULE in latest_prompt())

# 4. `project` on POST /chat attaches the conversation before its first turn.
ENGINE['kind'] = 'api'
response = chat(session='first-id', project=PROJECT_ID)
check('project by id: 200', answered(response), response.text)
check('project by id: the FIRST turn already sees the rules', RULE in latest_prompt())
check(
    'project by id: the conversation is stored in the project',
    project_of(session_for('cli:first-id')) == PROJECT_ID,
)
chat(session='first-id', message='no field this time')
check(
    'project stays on the conversation for later turns without the field', RULE in latest_prompt()
)

response = chat(session='first-name', project='execution block')
check('project by name (case-insensitive): 200', answered(response), response.text)
check(
    'project by name: stored in the right project',
    project_of(session_for('cli:first-name')) == PROJECT_ID,
)

response = client.post(
    '/chat/stream', data={'message': 'stream', 'session': 'first-stream', 'project': PROJECT_ID}
)
check(
    '/chat/stream takes the field too',
    response.status_code == 200 and '"response"' in response.text,
    response.text[:300],
)
check(
    '/chat/stream: stored in the project', project_of(session_for('cli:first-stream')) == PROJECT_ID
)

response = chat(session='bad-1', project='no-such-project')
check(
    'unknown project: 400',
    response.status_code == 400 and 'no-such-project' in response.text,
    response.text,
)
response = chat(session='bad-2', project=OTHER_PROJECT_ID)
check(
    'project of ANOTHER brain: 400 (its rules belong there)',
    response.status_code == 400,
    response.text,
)
response = chat(session='bad-3', project=OTHER_PROJECT_ID, brain=OTHER_BRAIN)
check('the same project with its own brain: 200', answered(response), response.text)
# From here on every request is rejected, so the prompt count must not move.
turns_before_rejections = len(SEEN_PROMPTS)
response = chat(session='bad-4', project=PROJECT_ID, brain='/no/such/brain/folder')
check(
    'brain that does not exist: 400 (no fallback to the default brain)',
    response.status_code == 400,
    response.text,
)
agents_dir = Path(DEFAULT_BRAIN, 'agents')
agents_dir.mkdir(parents=True, exist_ok=True)
(agents_dir / 'helper.md').write_text(
    '---\ntype: agent\nname: helper\n---\nHELPER\n', encoding='utf-8'
)
response = chat(session='bad-5', project=PROJECT_ID, agent='helper')
check('project together with agent: 400', response.status_code == 400, response.text)
response = client.post('/chat/stream', data={'message': 'x', 'session': 'bad-6', 'project': 'nope'})
check(
    '/chat/stream checks before the stream opens: 400', response.status_code == 400, response.text
)
check(
    'no rejected request ran a turn',
    len(SEEN_PROMPTS) == turns_before_rejections,
    (len(SEEN_PROMPTS), turns_before_rejections),
)
check(
    'no rejected request created a stored conversation',
    not any(session_for(f'cli:bad-{i}') for i in (1, 2, 4, 5, 6)),
)

response = chat(session='plain')
check('no field: the old plain turn', response.status_code == 200 and RULE not in latest_prompt())
check('no field: the conversation is in no project', not project_of(session_for('cli:plain')))

# 5. Rotation after 12 h idle keeps the project (code 20).
before = session_for('cli:first-id')
make_idle(before)
chat(session='first-id', message='the next morning')
after = session_for('cli:first-id')
check(
    'idle 12 h: the conversation rotated to a new stored session',
    after and after != before,
    (before, after),
)
check('idle 12 h: the new session keeps the project', project_of(after) == PROJECT_ID)
check('idle 12 h: and the rules still reach the model', RULE in latest_prompt())
check('idle 12 h: the old session keeps its project too', project_of(before) == PROJECT_ID)

before = session_for('cli:plain')
make_idle(before)
chat(session='plain', message='the next morning')
after = session_for('cli:plain')
check(
    'rotation without a project: the new session is in no project',
    after != before and not project_of(after),
)

short_lived = store.create_project('Short lived', brain='brain')
chat(session='gone', project=short_lived)
before = session_for('cli:gone')
store.delete_project(short_lived)
store._write(
    lambda conn: conn.execute(
        'UPDATE sessions SET project_id = ? WHERE id = ?', (short_lived, before)
    )
)
make_idle(before)
chat(session='gone', message='later')
check('rotation does not revive a deleted project', not project_of(session_for('cli:gone')))

# Telegram rotates through the same shell.
make_idle(tg_sid)
telegram('good morning')
tg_after = session_for('9001')
check(
    'Telegram idle 12 h: rotated and kept the project',
    tg_after != tg_sid and project_of(tg_after) == PROJECT_ID,
    (tg_sid, tg_after),
)

# 6. Fast path: skipped for a project with rules, offered otherwise.
FAST_PATH.calls = 0
chat(session='first-id', message='hi')
check('project with rules: the fast path is not offered', FAST_PATH.calls == 0, FAST_PATH.calls)
chat(session='plain', message='hi')
check('no project: the fast path is still offered', FAST_PATH.calls == 1, FAST_PATH.calls)
rules_free = store.create_project('No rules', brain='brain')
chat(session='norules', project=rules_free)
check(
    'project without rules: the fast path is still offered', FAST_PATH.calls == 2, FAST_PATH.calls
)

main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'CANARY: the dashboard API Phase 8 base carries the project instructions',
    '(_project_block(project, chi_huong_dan=True) if project else "")' in main_src
    and 'project = t.row.get("project_id") or ""' in main_src,
)
check(
    'CANARY: both dashboard fast-path offers check the project',
    main_src.count('_project_has_rules(t.row.get("project_id") or "")') == 2,
)

# 7. The CLI client: --project sends the field.
sys.path.insert(0, str(ROOT / 'cli'))
import naota_cli.__main__ as cli_main  # noqa: E402
import naota_cli.commands as cli_cmd  # noqa: E402

parsed = {}
real_hoi, real_chat = cli_main.cmd.hoi, cli_main.cmd.chat


def record_hoi(args, cau, session=''):
    parsed.update(cau=cau, project=getattr(args, 'project', None))
    return 0


def record_chat(args):
    parsed.update(chat_project=getattr(args, 'project', None))
    return 0


cli_main.cmd.hoi, cli_main.cmd.chat = record_hoi, record_chat
cli_main.main(['--project', 'Execution Block', 'write the report'])
check(
    '--project before the question: the value goes to the option, not into the question',
    parsed.get('project') == 'Execution Block' and parsed.get('cau') == 'write the report',
    parsed,
)
cli_main.main(['chat', '--project', 'p1'])
check('naota chat --project keeps the project', parsed.get('chat_project') == 'p1', parsed)
cli_main.main(['--project', 'p2', 'chat'])
check('naota --project X chat keeps the project', parsed.get('chat_project') == 'p2', parsed)
cli_main.cmd.hoi, cli_main.cmd.chat = real_hoi, real_chat


class RecordingClient:
    sent = []

    def post(self, path, data):
        RecordingClient.sent.append((path, dict(data)))
        return {'ok': True, 'text': 'ok'}


cli_cmd._client = lambda args: RecordingClient()
cli_cmd.sys.stderr.isatty = lambda: False
cli_cmd.r.tra_loi = lambda *a, **k: None
cli_cmd.r.duong_chay = lambda *a, **k: None
for argv in (['-q', '--project', 'p3'], ['-q']):
    cli_cmd.hoi(cli_main._parser().parse_args(argv), 'q')
sent = RecordingClient.sent
check(
    '--project is sent as the `project` form field of /chat',
    sent and sent[0][1].get('project') == 'p3',
    sent,
)
check(
    'without --project no `project` field is sent',
    len(sent) == 2 and 'project' not in sent[1][1],
    sent,
)

print()
if failures:
    print(f'FAIL {len(failures)}: ' + '; '.join(failures))
    raise SystemExit(1)
print('ALL PASS')
