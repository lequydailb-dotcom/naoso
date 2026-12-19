"""Workflow steps move across a plan card's accounts, the same way chat, background jobs and teams do.

    python tests/run.py workflow_plan_accounts      (offline, no CLI installed)

Until 10/11/2026 the step engine factory (`main._workflow_agent_helpers`) created Claude Code or
Codex without choosing a plan account. Every step therefore used account 1, and once that account
ran dry the whole run ended with "the plan is out of quota", although the second account on the
card still had quota left.

The real runner (`main._execute_workflow_raw`) is used throughout; only `main.claude_engine` is
replaced by a scripted engine.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

SANDBOX = Path(tempfile.mkdtemp(prefix='naota-wf-acc-'))
os.environ['NAOTA_STATE_DIR'] = str(SANDBOX / 'state')
HOME_DIR = SANDBOX / 'home'
(HOME_DIR / '.claude').mkdir(parents=True, exist_ok=True)
os.environ['HOME'] = str(HOME_DIR)
os.environ['USERPROFILE'] = str(HOME_DIR)
for variable in ('CODEX_HOME', 'GROK_HOME', 'CLAUDE_CONFIG_DIR'):
    os.environ.pop(variable, None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402
import config as cfgmod  # noqa: E402
import model_routing as R  # noqa: E402
import plan_accounts as P  # noqa: E402

failed_labels = []
PROVIDER = 'anthropic-cli'
ACCOUNTS = ('main', 'acc_b')
WEEKLY_LIMIT = "You've hit your weekly limit · resets 7am (Asia/Ho_Chi_Minh)"


def expect(label, passed, shown=''):
    suffix = f'  {str(shown)[:500]}' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


BRAIN = SANDBOX / 'brain'
(BRAIN / 'workflows').mkdir(parents=True)
(BRAIN / 'agents').mkdir(parents=True)
workflow_front_matter = '\n'.join(
    (
        '---',
        'type: workflow',
        'name: Demo',
        'slug: demo',
        'status: active',
        'steps:',
        '  - agent: writer',
        "    task: 'Viết {{input}}'",
        '  - agent: poster',
        "    task: 'Đăng {{prev}}'",
        '---',
        '',
    )
)
(BRAIN / 'workflows' / 'demo.md').write_text(workflow_front_matter, encoding='utf-8')
for slug in ('writer', 'poster'):
    agent_card = (
        f'---\ntype: agent\nname: {slug}\nslug: {slug}\nrole: r\nskills: []\n'
        f'model: opus\nmodel_provider: {PROVIDER}\n---\nthân\n'
    )
    (BRAIN / 'agents' / f'{slug}.md').write_text(agent_card, encoding='utf-8')


def configure(second_account: bool, api_key: bool = False):
    settings = cfgmod.read_settings()
    model = settings.setdefault('model', {})
    model['provider'] = PROVIDER
    model.pop('accounts', None)
    model['claude_auth'] = 'api_key' if api_key else 'subscription'
    if second_account:
        P.add(model, PROVIDER, 'acc_b', 'Tài khoản phụ')
        (P.home(PROVIDER, 'acc_b') / '.credentials.json').write_text('{}', encoding='utf-8')
    cfgmod.write_settings(settings)


def resting():
    return {account: bool(R.resting_until(PROVIDER, account)) for account in ACCOUNTS}


def wake_everyone():
    for account in ACCOUNTS:
        R.clear_rest(PROVIDER, account)
    main._PIN_LIMITED.clear()


NOBODY_RESTS = {'main': False, 'acc_b': False}


class ScriptedEngine:
    """Fake Claude engine. `replies[account]` is what that account streams back; every call is
    logged in `calls` as (account, first word of the prompt)."""

    replies = {}
    calls = []

    def __init__(self, **options):
        self.model = None
        self.session_id = None
        self.cwd = options.get('cwd')

    async def query(self, prompt):
        account = getattr(self, 'account_id', 'untouched')
        ScriptedEngine.calls.append((account, prompt.split()[0]))
        default_answer = f'bài viết ({account})'
        events = ScriptedEngine.replies.get(
            account,
            [
                {'type': 'text', 'content': default_answer},
                {'type': 'final', 'content': default_answer},
            ],
        )
        for event in events:
            yield event


# Claude Code's real behaviour on an empty plan: the sentence streams as text, then comes back as
# the final answer marked as an error.
OUT_OF_QUOTA = [
    {'type': 'text', 'content': WEEKLY_LIMIT},
    {'type': 'final', 'content': WEEKLY_LIMIT, 'is_error': True},
]
OUT_OF_QUOTA_UNFLAGGED = [
    {'type': 'text', 'content': WEEKLY_LIMIT},
    {'type': 'final', 'content': WEEKLY_LIMIT},
]


def runner_patches():
    return (
        patch.object(main, 'claude_engine', lambda **options: ScriptedEngine(**options)),
        patch.object(main, '_brain_root', lambda brain: str(BRAIN)),
        patch.object(main, '_workflows_dir', lambda brain: BRAIN / 'workflows'),
        patch.object(main, '_agents_dir', lambda brain: BRAIN / 'agents'),
        patch.object(main, '_agent_memory', lambda brain, slug: ''),
        patch.object(main, '_log_agent_run', lambda *a, **k: None),
        patch.object(main, '_apply_mcp', lambda *a, **k: None),
        patch.object(main.system_sync, 'ensure_synced', lambda *a, **k: None),
        patch.object(main.system_sync, 'mirror_skills', lambda *a, **k: None),
    )


@dataclass
class Run:
    events: list
    accounts: list

    @property
    def kinds(self):
        return [event['type'] for event in self.events]

    @property
    def texts(self):
        return [event.get('content') for event in self.events if event['type'] == 'step_text']

    @property
    def finished(self):
        return self.kinds[-1] == 'done'

    @property
    def failed(self):
        return self.kinds[-1] == 'error'


def run_demo(replies, tools=None):
    """Run the two-step demo workflow once with the given scripted replies."""
    ScriptedEngine.replies, ScriptedEngine.calls = replies, []

    async def collect():
        stream = main._execute_workflow_raw('brain', 'demo', input='S07', tools=tools)
        return [event async for event in stream]

    with ExitStack() as stack:
        for replacement in runner_patches():
            stack.enter_context(replacement)
        events = asyncio.run(collect())
    return Run(events, [account for account, _word in ScriptedEngine.calls])


def mentions_limit(events):
    return [event for event in events if 'weekly limit' in str(event)]


ROTATED = ['main', 'acc_b', 'acc_b']

# Part 1: a single account behaves exactly as it always did.
configure(second_account=False)
wake_everyone()
run = run_demo({})
expect(
    'single account: both steps run and the run completes',
    run.finished and len(run.accounts) == 2,
    (run.kinds, run.accounts),
)
expect(
    'single account: step text streams as before', run.texts == ['bài viết (main)'] * 2, run.texts
)
run = run_demo({'main': OUT_OF_QUOTA})
expect(
    'single account out of quota: the run ends at step 1 with the quota message, as before',
    run.failed and 'done' not in run.kinds and run.accounts == ['main'],
    (run.kinds, run.accounts),
)
with (
    patch.object(main, 'claude_engine', lambda **options: ScriptedEngine(**options)),
    patch.object(main, '_brain_root', lambda brain: str(BRAIN)),
    patch.object(main, '_apply_mcp', lambda *a, **k: None),
):
    built = main._workflow_agent_helpers('brain', None)[0]('s', 'opus', PROVIDER)
expect(
    'single account: the factory returns the engine itself, no wrapper around it',
    isinstance(built, ScriptedEngine),
    type(built).__name__,
)

# Part 2: account 1 is already resting, so each step begins on the account that has quota.
configure(second_account=True)
wake_everyone()
R.mark_rest(PROVIDER, 'main', seconds=3600)
run = run_demo({'main': OUT_OF_QUOTA})
expect(
    'account 1 resting: both steps use the second account and the run completes',
    run.accounts == ['acc_b', 'acc_b'] and run.finished,
    (run.accounts, run.kinds),
)
expect(
    'the run result comes from the second account',
    run.events[-1].get('result') == 'bài viết (acc_b)',
    run.events[-1],
)

# Part 3: account 1 runs dry during the run; it rests and the step is retried at once elsewhere.
wake_everyone()
run = run_demo({'main': OUT_OF_QUOTA})
expect(
    'quota gone mid-run: step 1 is retried on the next account and step 2 starts there',
    run.accounts == ROTATED and run.finished,
    (run.accounts, run.kinds),
)
expect(
    'only the exhausted account is put to rest',
    resting() == {'main': True, 'acc_b': False},
    resting(),
)
expect(
    "the provider's limit sentence shows up in neither step text nor result",
    not mentions_limit(run.events),
    mentions_limit(run.events),
)
expect(
    'the refused attempt is not reported as a step error', 'step_error' not in run.kinds, run.kinds
)
wake_everyone()
run = run_demo({'main': OUT_OF_QUOTA_UNFLAGGED})
expect(
    'the limit sentence as an ordinary answer (no error flag) also moves to the next account',
    run.accounts == ROTATED and run.finished and not mentions_limit(run.events),
    (run.accounts, run.kinds),
)
wake_everyone()
run = run_demo({'main': [{'type': 'error', 'content': 'Claude AI usage limit reached|9999999999'}]})
expect(
    'an engine error event about the usage limit also moves on',
    run.accounts == ROTATED and run.finished,
    (run.accounts, run.kinds),
)

# Part 4: a gated background run keeps Claude Code as provider and still rotates accounts.
wake_everyone()
run = run_demo({'main': OUT_OF_QUOTA}, tools=['Read'])
expect(
    'a gated run (restricted tools) switches account but keeps its provider',
    run.accounts == ROTATED and run.finished,
    (run.accounts, run.kinds),
)

# Part 5: with every account dry the run ends with the quota message, and nothing loops.
wake_everyone()
run = run_demo({'main': OUT_OF_QUOTA, 'acc_b': OUT_OF_QUOTA})
expect(
    'all accounts dry: each one is tried once and the run ends at step 1',
    run.accounts == ['main', 'acc_b'] and run.failed and 'done' not in run.kinds,
    (run.accounts, run.kinds),
)
expect(
    'both accounts rest and the whole plan counts as out of quota',
    resting() == {'main': True, 'acc_b': True} and bool(main._pin_limited_until(PROVIDER)),
    resting(),
)

# Part 6: a step that has already done something is never repeated.
wake_everyone()
used_a_tool = [{'type': 'tool_call', 'name': 'Write', 'input': {}}] + OUT_OF_QUOTA
run = run_demo({'main': used_a_tool})
expect(
    'a step that called a tool before running dry is not retried on another account',
    run.accounts == ['main'] and run.failed and 'step_tool' in run.kinds,
    (run.accounts, run.kinds),
)
expect(
    'its account still rests, so the next run of the workflow goes to the other account',
    resting() == {'main': True, 'acc_b': False},
    resting(),
)
run = run_demo({'main': used_a_tool})
expect(
    'that next run starts on the account with quota',
    run.accounts == ['acc_b', 'acc_b'] and run.finished,
    (run.accounts, run.kinds),
)
wake_everyone()
draft = (
    'Đây là bản nháp bài viết về sản phẩm, đã viết được vài đoạn trước khi gói hết lượt giữa chừng. '
    * 2
)
run = run_demo({'main': [{'type': 'text', 'content': draft}] + OUT_OF_QUOTA[1:]})
expect(
    'a step that already streamed real text is not retried either',
    run.accounts == ['main'] and run.failed and run.texts == [draft],
    (run.accounts, run.kinds, run.texts),
)

# Part 7: normal answers and unrelated errors are left alone.
wake_everyone()
quoted = (
    'Khi Claude báo "You\'ve hit your weekly limit" thì anh chờ tới giờ mở lại rồi thử lại ạ. ' * 8
)
run = run_demo(
    {'main': [{'type': 'text', 'content': quoted}, {'type': 'final', 'content': quoted}]}
)
expect(
    'an answer that merely QUOTES the sentence is treated as a normal answer',
    run.accounts == ['main', 'main'] and run.finished and resting() == NOBODY_RESTS,
    (run.accounts, run.kinds, resting()),
)
run = run_demo({'main': [{'type': 'text', 'content': 'ok'}, {'type': 'final', 'content': 'ok'}]})
expect(
    'a short answer still reaches the step text in order',
    run.texts == ['ok', 'ok'] and run.finished,
    run.texts,
)
run = run_demo({'main': [{'type': 'text', 'content': 'đang viết'}]})
expect(
    'text from an engine that stopped without a final answer is still shown',
    'đang viết' in run.texts,
    run.texts,
)
run = run_demo({'main': [{'type': 'error', 'content': 'model not found'}]})
expect(
    'an error unrelated to quota ends the run as before and rests no account',
    run.accounts == ['main'] and run.failed and resting() == NOBODY_RESTS,
    (run.accounts, resting()),
)

# Part 8: Claude Code on an API key has no plan accounts to rotate between.
configure(second_account=True, api_key=True)
wake_everyone()
R.mark_rest(PROVIDER, 'main', seconds=3600)
run = run_demo({})
expect(
    'Claude Code with an API key: the engine is not touched',
    run.accounts == ['untouched', 'untouched'] and run.finished,
    run.accounts,
)

print(f"\n{'ĐỎ' if failed_labels else 'XANH'}: {len(failed_labels)} lỗi")
raise SystemExit(1 if failed_labels else 0)
