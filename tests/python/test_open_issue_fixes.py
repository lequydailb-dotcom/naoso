"""The small bugs confirmed when the open issues were triaged, one check group per issue.

    python tests/run.py open_issue_fixes

A scheduled job's hub file tools wrote in the brain of the last chat; a code loop at Full access could not
write under Naota/; naota_query refused a long text inside a stored JSON result; the model-change notice had
no number to undo it with, and a skipped model was blamed for a run; a customer bot did not know the time; the
inbox draft was squeezed by the phone keyboard; the memory receipt listed other chats' memories and the Tasks
page threw after leaving it during an undo countdown. Windows finding Claude Code has its own checks in test_cai_windows.py.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import time
import types
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-triage-fixes-'))

fails = []


def check(name, cond, extra=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (f'  {str(extra)[:400]}' if extra and not cond else '')
    )
    if not cond:
        fails.append(name)


MAIN_SRC = (SERVER / 'main.py').read_text(encoding='utf-8')

# ---- the run's brain goes to the hub, so its file tools stay in that brain.
import main  # noqa: E402
import mcp_hub  # noqa: E402

brain = Path(tempfile.mkdtemp(prefix='naota-triage-brain-')).resolve()
saved = (main._hub_enabled, mcp_hub._has_connections)
try:
    main._hub_enabled = lambda: True
    mcp_hub._has_connections = lambda: True
    cli = types.SimpleNamespace()
    main._apply_mcp(cli, 'full', brain=str(brain))
    cfg = (
        json.loads(Path(cli.mcp_config).read_text(encoding='utf-8'))
        if getattr(cli, 'mcp_config', None)
        else {}
    )
    hdr = ((cfg.get('mcpServers') or {}).get('naota') or {}).get('headers') or {}
    check(
        "the hub config of a run names that run's brain",
        hdr.get('X-Naota-Vault') == str(brain),
        hdr,
    )
finally:
    main._hub_enabled, mcp_hub._has_connections = saved

# ---- a code loop carries its level, so Full access may write.
import claude_write_scope_hook as scope  # noqa: E402

eng = types.SimpleNamespace(
    allowed_tools=['Read', 'Write', 'Bash'], team_gate=None, naota_mode='full'
)
check('a code loop at Full access is not restricted', scope.restricted(eng) is False)
eng.naota_mode = 'auto'
check('the same loop at auto still is', scope.restricted(eng) is True)
si = (SERVER / 'self_improve.py').read_text(encoding='utf-8')
check(
    'the code branch sets the level (verify stays read-only)',
    "cli.naota_mode = 'suggest' if for_verify else mode" in si,
)

# ---- a path to one long text or an object is read, not refused.
import tool_result_query as q  # noqa: E402

doc = json.dumps(
    {'status': 'done', 'answer': 'line one\nline two ' + 'x' * 3000, 'meta': {'sources': 3}, 'n': 7}
)
got = q.load(doc, '/answer')
check(
    'a text at the path reads as text',
    got['kind'] == 'text' and got['text'].startswith('line one'),
    got.get('kind'),
)
got = q.load(doc, '/meta')
check(
    'an object at the path reads as a document',
    got['kind'] == 'document' and got['data'] == {'sources': 3},
)
try:
    q.load(doc, '/n')
    refused = ''
except q.QueryError as e:
    refused = str(e)
check('a single number says what it is', 'int' in refused and '7' in refused, refused)

# ---- the notice is sent after the write gave the change its id; a skipped model is not blamed.
import job_scorecard as js  # noqa: E402

seen = {}


async def run_persist():
    box = {}

    def write(c):
        time.sleep(0.05)
        box['id'] = 42

    def after():
        seen['id'] = box.get('id')

    js._persist(write, after=after)
    for _ in range(100):
        if 'id' in seen:
            break
        await asyncio.sleep(0.02)


asyncio.run(run_persist())
check(
    "the notice runs after the write (it carries the change's number)", seen.get('id') == 42, seen
)
js_src = (SERVER / 'job_scorecard.py').read_text(encoding='utf-8')
check(
    'another link answering blames the model only when the chosen one failed',
    "outcome = 'fail'\n        cause = r.link_cause or CAUSE_OTHER" in js_src,
)

# ---- a customer bot's message carries the time.
check(
    'a narrow bot turn gets the clock line',
    'clock = context_compiler.dong_ho_ngan()' in MAIN_SRC and MAIN_SRC.count('images=photos, clock=clock)') == 2,
)
hist = [
    {'role': 'user', 'content': 'Hi'},
    {'role': 'assistant', 'content': 'Hello'},
    {'role': 'user', 'content': 'Giờ?'},
]
sent_now = main._bot_turn_messages(hist, main._bot_with_clock('[10:00]', 'Giờ?'), None)
check(
    "the clock rides on this turn's message only",
    sent_now[-1]['content'] == '[10:00]\nGiờ?' and sent_now[:-1] == hist[:-1],
    sent_now,
)
check(
    "the stored history keeps the customer's words (the inbox match needs them)",
    hist[-1]['content'] == 'Giờ?',
)
check('no clock given, the message is unchanged', main._bot_with_clock('', 'x') == 'x')
import context_compiler  # noqa: E402

line = context_compiler.dong_ho_ngan()
check(
    'the clock line names hour and date', line.startswith('[') and time.strftime('%Y') in line, line
)

# ---- room for the draft while the phone keyboard is up.
css = (ROOT / 'dashboard/inbox-v5.css').read_text(encoding='utf-8')
js_chat = (ROOT / 'dashboard/inbox-agent-chat.js').read_text(encoding='utf-8')
check(
    'chips, composer and footer step aside while a draft is edited with the keyboard up',
    'body.kb-open .ht-info.ag-on:has(.ag-edit:focus) .ag-compose' in css,
)
check(
    "the draft's buttons are scrolled into view",
    "addEventListener('focusin'" in js_chat and '.ag-sendc, .ag-copy' in js_chat,
)

# ---- the memory receipt lists this turn's memories only.
import memory_receipt as mr  # noqa: E402

mem = Path(tempfile.mkdtemp(prefix='naota-triage-mem-'))
(mem / 'facts').mkdir()
(mem / 'facts' / 'old.md').write_text('---\ntype: user\n---\nAlready there.\n', encoding='utf-8')
snap = mr.snapshot(str(mem))
time.sleep(0.02)
(mem / 'facts' / 'mine.md').write_text(
    '---\ntype: user\nsource: chat 2026-12-02 (abcd1234)\n---\nMine.\n', encoding='utf-8'
)
(mem / 'facts' / 'other.md').write_text(
    '---\ntype: user\nsource: chat 2026-12-02 (zzzz9999)\n---\nOther chat.\n', encoding='utf-8'
)
(mem / 'facts' / 'nosource.md').write_text(
    '---\ntype: user\n---\nNo source yet.\n', encoding='utf-8'
)
slugs = {x['slug'] for x in mr.facts_diff(snap, str(mem), 'abcd1234-5678')}
check("another chat's new memory is left out of this turn's receipt", 'other' not in slugs, slugs)
check(
    "this chat's memory and one with no source yet are listed", {'mine', 'nosource'} <= slugs, slugs
)
check(
    'without a chat id nothing is filtered (old callers)',
    'other' in {x['slug'] for x in mr.facts_diff(snap, str(mem))},
)
check(
    'the turn passes its chat id',
    'memory_receipt.facts_diff, t.mem_before, _brain_memory_dir(t.brain), t.sid' in MAIN_SRC,
)

tasks_js = (ROOT / 'dashboard/tasks.js').read_text(encoding='utf-8')
check(
    'an undo countdown keeps its own page state and stops drawing once the page is gone',
    'const page = state;' in tasks_js
    and 'if (state !== page) return;' in tasks_js
    and 'delete page.hidden[id]' in tasks_js,
)

if fails:
    print(f'\nFAIL - test_open_issue_fixes: {len(fails)}')
    raise SystemExit(1)
print('\nOK - test_open_issue_fixes: all pass')
