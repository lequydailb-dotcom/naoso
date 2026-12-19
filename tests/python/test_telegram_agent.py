"""The owner's Telegram bot can hand a message to an agent (partner): `@<agent> ...` for a single
message, /agent to choose one for the chat.

    python tests/python/test_telegram_agent.py        (no network, scratch brains)

The bug: "@TEST-Thẩm định viên ..." sent over Telegram was answered by main Naota, the partner's
run log stayed empty, and /agents only printed the list. This test drives the real owner bot
functions and the real shell (`_tg_answer`); only the model engine is a stand-in.
  1. Mentions: name or slug, ignoring case and diacritics; the longest name wins; the bot's own
     @username is skipped; one name shared by several agents is ambiguous; no match is unknown.
  2. A whitelisted chat writing `@<agent> ...` runs a turn of THAT agent (its prompt, model, own
     session and run log, lesson lines removed) and the reply carries the agent's name.
  3. An unknown or ambiguous mention is answered with the list before any turn starts.
  4. /agent <name> lets the agent answer the whole chat, `@naota` asks Naota once, /agent off
     returns to Naota, and /reset resets the agent's session too.
  5. Chats off the whitelist (or an empty whitelist) never reach an agent, and the bot accounts
     that face customers never get the owner functions.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tg-agent-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-tg-agent-brains-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402
import telegram_bot  # noqa: E402

failed = []


def check(label, passed, info=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{info!r}]'))
    if not passed:
        failed.append(label)


def write_agent(brain, slug, name, body, model=''):
    folder = Path(brain) / 'agents'
    folder.mkdir(parents=True, exist_ok=True)
    head = ['---', 'type: agent', f'name: {name}', 'role: reviewer', 'skills: [appraise]']
    head += [f'model: {model}'] if model else []
    head.append('---')
    text = '\n'.join(head) + '\n' + body + '\n'
    (folder / f'{slug}.md').write_text(text, encoding='utf-8')


APPRAISER = 'test-tham-dinh-vien'
APPRAISER_NAME = 'TEST-Thẩm định viên'
BRAIN = str(main._default_brain_dir())
for slug, name, body, model in [
    (APPRAISER, APPRAISER_NAME, 'APPRAISER ROLE BODY', 'sonnet'),
    ('writer', 'Writer', 'WRITER ROLE BODY', ''),
    ('writer-pro', 'Writer Pro', 'WRITER PRO ROLE BODY', ''),
    ('twin-a', 'Twin', 'TWIN A BODY', ''),
    ('twin-b', 'Twin', 'TWIN B BODY', ''),
]:
    write_agent(BRAIN, slug, name, body, model=model)

OWNER, STRANGER = '111', '222'


def set_whitelist(chat_id):
    settings = main.cfgmod.read_settings()
    if chat_id is None:
        settings['telegram'] = {'enabled': False, 'token': '', 'chat_id': OWNER}
    else:
        settings['telegram']['chat_id'] = chat_id
    main.cfgmod.write_settings(settings)


set_whitelist(None)

LESSON = 'quote the source of every figure'


class FakeClaude:
    runs = []

    def __init__(self, **kw):
        self.system_prompt = kw.get('system_prompt') or ''
        self.cwd = kw.get('cwd')
        self.model = self.session_id = None

    def reset_session(self):
        self.session_id = None

    async def query(self, prompt):
        record = {'system_prompt': self.system_prompt, 'model': self.model, 'prompt': prompt}
        record['engine'] = id(self)
        FakeClaude.runs.append(record)
        yield {'type': 'text', 'content': 'Done.'}
        final = {'type': 'final', 'content': 'Done.\nNAOTA_LESSON: ' + LESSON}
        final.update(session_id='fake-1', tokens_in=1, tokens_out=1, cost_usd=0)
        yield final


class SkipEverything:
    def prepare(self, *a, **k):
        return SimpleNamespace(action='skip', system_prompt='')


async def do_nothing(*a, **k):
    return None


main._FAST_PATH = SkipEverything()
main._get_adaptive_context = SkipEverything
main.claude_engine = FakeClaude
main._apply_mcp = lambda *a, **k: None
main._chat_provider = lambda mcfg: ('anthropic-cli', 'cli', '', 'opus')
main.build_system_prompt = lambda *a, **k: 'NAOTA MAIN PROMPT'
main.usage_store.record = lambda *a, **k: None
main.channel_context.collect_turn_files = lambda *a, **k: []
main._schedule_cancel_action = do_nothing
main.learn_feature.enqueue = do_nothing


def answer(text, chat=OWNER):
    meta = {'chat_id': chat, 'bot_username': 'my_naota_bot'}
    return asyncio.run(main._tg_owner_answer(text, meta))


def command(cmd, arg='', chat=OWNER):
    return asyncio.run(main._tg_owner_command(cmd, arg, chat, {'chat_id': chat}))


def last_prompt():
    return FakeClaude.runs[-1]['system_prompt']


def picked_slug(chat=OWNER):
    return main._TG_AGENT_MAP.get(chat, {}).get('slug')


def precheck(text, chat=OWNER):
    return main._tg_owner_precheck(text, {'chat_id': chat})


ROWS = main._tg_agent_rows(BRAIN)


def mention(text, *bot):
    kind, hits, rest = main._tg_agent_mention(text, ROWS, *bot)
    return kind, hits, rest, (hits[0]['slug'] if hits else None)


# --- 1. reading a mention
kind, hits, rest, slug = mention('@TEST-Thẩm định viên đánh giá giúp bản này')
check(
    'mention: whole display name, spaces and diacritics included',
    (kind, slug, rest) == ('agent', APPRAISER, 'đánh giá giúp bản này'),
    (kind, hits, rest),
)
kind, hits, rest, slug = mention('@test tham dinh vien: check this')
check(
    'mention: without diacritics, different case, colon after it',
    (kind, slug, rest) == ('agent', APPRAISER, 'check this'),
    (kind, rest),
)
kind, hits, rest, slug = mention('@test-tham-dinh-vien check')
check('mention: by slug', (kind, slug) == ('agent', APPRAISER), (kind, hits))
kind, hits, rest, slug = mention('@Writer Pro draft a post')
check(
    'mention: longest name wins (Writer Pro beats Writer)',
    (kind, slug, rest) == ('agent', 'writer-pro', 'draft a post'),
    (kind, hits, rest),
)
kind, hits, rest, slug = mention('@writer, draft a post')
check(
    'mention: the shorter name still resolves',
    (kind, slug, rest) == ('agent', 'writer', 'draft a post'),
    (kind, hits, rest),
)
kind, hits, rest, slug = mention('@my_naota_bot @Writer hi', 'my_naota_bot')
check(
    "mention: the bot's own leading @username is skipped",
    (kind, slug, rest) == ('agent', 'writer', 'hi'),
    (kind, rest),
)
kind, hits, rest, slug = mention('@Twin hello')
check(
    'mention: one name on two agents is ambiguous',
    kind == 'ambiguous' and len(hits) == 2,
    (kind, hits),
)
kind = mention('@Nobody hello')[0]
check('mention: an agent that does not exist is unknown', kind == 'unknown', kind)
kind, _, rest, _ = mention('@naota what time is it')
check('mention: @naota means Naota', (kind, rest) == ('naota', 'what time is it'), (kind, rest))
kind, _, rest, _ = mention('hello @Writer')
check(
    'mention: only a mention at the START counts',
    (kind, rest) == ('', 'hello @Writer'),
    (kind, rest),
)


def found_slugs(name):
    return [row['slug'] for row in main._tg_agent_find(ROWS, name)]


check(
    'picking by name: exact match only, no partial guessing',
    found_slugs('thẩm định') == [] and found_slugs('TEST-THAM-DINH-VIEN') == [APPRAISER],
)

# --- 2. a whitelisted chat mentions an agent and gets that agent's turn
QUESTION = 'đánh giá giúp bản đề xuất'
out = answer('@TEST-Thẩm định viên ' + QUESTION)
run = FakeClaude.runs[-1] if FakeClaude.runs else {}
prompt = run.get('system_prompt') or ''
check(
    "agent turn: the prompt is the agent's role body",
    'APPRAISER ROLE BODY' in prompt and 'NAOTA MAIN PROMPT' not in prompt,
    prompt[:200],
)
check(
    'agent turn: the final channel line says Telegram',
    'with your owner on Telegram' in prompt,
    prompt[-400:],
)
check("agent turn: uses the agent's own model", run.get('model') == 'sonnet', run.get('model'))
sent = str(run.get('prompt'))
check(
    'agent turn: the agent receives the message without the mention',
    '@TEST' not in sent and QUESTION in sent,
    run.get('prompt'),
)
check(
    'agent turn: the reply carries the agent name and no lesson line',
    isinstance(out, dict)
    and out['text'].startswith('🤝 TEST-Thẩm định viên')
    and 'NAOTA_LESSON' not in out['text'],
    out,
)
runs_dir = main._brain_memory_dir(BRAIN) / 'agents' / APPRAISER / 'runs'
logged = ''
if runs_dir.is_dir():
    logged = ''.join(f.read_text(encoding='utf-8') for f in runs_dir.glob('*.md'))
check("agent turn: logged in the partner's run log", QUESTION in logged, logged[:200])
agent_sid = main._TG_SID_MAP.get(OWNER + '@' + APPRAISER)
check(
    'agent turn: has its own saved conversation under <chat>@<slug>',
    bool(agent_sid) and agent_sid != main._TG_SID_MAP.get(OWNER),
)
check(
    'agent turn: /retry sends the message exactly as typed',
    main._tg_session(OWNER).get('last') == '@TEST-Thẩm định viên ' + QUESTION,
)

out = answer('plain question')
check(
    'no mention and no pick: Naota replies',
    'NAOTA MAIN PROMPT' in last_prompt() and not out['text'].startswith('🤝'),
    out,
)

# --- 3. unknown or ambiguous mention: the list comes back, no turn runs
runs_before = len(FakeClaude.runs)
pre = precheck('@Nobody hi')
check(
    'unknown mention: precheck replies with the agent list',
    isinstance(pre, dict)
    and APPRAISER_NAME in pre.get('reply', '')
    and '/agent' in pre.get('reply', ''),
    pre,
)
pre = precheck('@Twin hi')
check(
    'ambiguous mention: only the matching agents, listed by slug',
    isinstance(pre, dict)
    and 'twin-a' in pre['reply']
    and 'twin-b' in pre['reply']
    and 'Writer' not in pre['reply'],
    pre,
)
pre = precheck('@Writer')
check(
    'mention without a question: a hint instead of an empty turn',
    isinstance(pre, dict) and '/agent writer' in pre['reply'],
    pre,
)
check('plain message: precheck passes it on', precheck('hello') is None)
check(
    'none of these started a turn',
    len(FakeClaude.runs) == runs_before,
    len(FakeClaude.runs) - runs_before,
)

# --- 4. /agent chooses a partner for the chat
res = command('agent', 'test tham dinh vien')
check(
    '/agent <name>: chosen',
    APPRAISER_NAME in res.get('reply', '') and picked_slug() == APPRAISER,
    res,
)
answer('next message without a mention')
check('/agent: a plain message now reaches the agent', 'APPRAISER ROLE BODY' in last_prompt())
answer('@naota quick question')
check('/agent: @naota still asks Naota for one message', 'NAOTA MAIN PROMPT' in last_prompt())
answer('@Writer one for the writer')
check('/agent: mentioning another agent wins for that message', 'WRITER ROLE BODY' in last_prompt())
check('/status shows the chosen partner', APPRAISER in command('status').get('reply', ''))
check(
    '/agent with no name says who is answering', APPRAISER_NAME in command('agent').get('reply', '')
)
res = command('agent', 'Twin')
check(
    '/agent with an ambiguous name: list shown, choice kept',
    'twin-a' in res.get('reply', '') and picked_slug() == APPRAISER,
    res,
)
res = command('agent', 'nobody')
check(
    '/agent with an unknown name: list shown, choice kept',
    'nobody' in res.get('reply', '') and picked_slug() == APPRAISER,
    res,
)
check(
    'the choice is saved on disk and survives a restart',
    main._tg_load_agent_map().get(OWNER, {}).get('slug') == APPRAISER,
)
command('reset')
agent_key = OWNER + '@' + APPRAISER
check(
    '/reset restarts the agent conversation as well',
    not main._TG_SID_MAP.get(agent_key) and main._tg_session(agent_key).get('sid') is None,
)
res = command('agent', 'off')
check(
    '/agent off: Naota again',
    OWNER not in main._TG_AGENT_MAP and 'Naota' in res.get('reply', ''),
    res,
)
answer('after off')
check('/agent off: Naota replies', 'NAOTA MAIN PROMPT' in last_prompt())

# If the chosen agent has been deleted, the choice is dropped with a notice rather than Naota
# quietly answering in its place.
command('agent', 'writer-pro')
(Path(BRAIN) / 'agents' / 'writer-pro.md').unlink()
out = answer('still there?')
check(
    'deleted agent: Naota replies and mentions the dropped choice',
    'NAOTA MAIN PROMPT' in last_prompt()
    and 'writer-pro' in out['text']
    and OWNER not in main._TG_AGENT_MAP,
    out,
)
check('/help talks about /agent and @<name>', '/agent' in command('help').get('reply', ''))

# --- 5. only whitelisted owner chats
out = answer('@TEST-Thẩm định viên hi', chat=STRANGER)
check('off the whitelist: no agent turn', 'NAOTA MAIN PROMPT' in last_prompt())
check(
    'off the whitelist: precheck keeps the agent list hidden',
    precheck('@Nobody hi', STRANGER) is None,
)
res = command('agent', 'writer', chat=STRANGER)
check(
    'off the whitelist: /agent is refused and nothing is chosen',
    STRANGER not in main._TG_AGENT_MAP and 'Writer' not in res.get('reply', ''),
    res,
)
set_whitelist('')
check(
    'empty whitelist (anyone may talk): no routing to agents',
    not main._tg_owner_chat(OWNER) and main._tg_agent_route(OWNER, '@Writer hi')['agent'] is None,
)

check('the bot menu includes /agent', 'agent' in {c['command'] for c in telegram_bot.BOT_COMMANDS})
main_src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
restart = main_src[main_src.index('def restart_telegram():') :]
restart = restart[: restart.index('\n\n\n')]
check(
    'the owner bot is connected to the owner functions',
    all(fn in restart for fn in ('_tg_owner_answer', '_tg_owner_command', '_tg_owner_precheck')),
)
customer_src = (Path(SERVER) / 'chatbot_runtime.py').read_text(encoding='utf-8')
check(
    'bot accounts facing customers never get the owner functions', '_tg_owner_' not in customer_src
)

print()
if failed:
    print(f'{len(failed)} FAIL')
    sys.exit(1)
print('ALL PASS')
