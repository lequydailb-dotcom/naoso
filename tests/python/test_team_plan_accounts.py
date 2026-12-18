"""Team turns rotate over a subscription plan card's accounts, as chat and background work do (10/11/2026).

    python tests/run.py team_plan_accounts      (no network, no CLI needed)

Customer report, 10/11/2026: a Claude Code card with two accounts. Account 1 hit its weekly
limit; chat and background work had already moved to the second account, yet every team member
answered "You've hit your weekly limit · resets 7am (Asia/Ho_Chi_Minh)". The team engine factory
(`main._team_engine_for`) never picked a plan account, so team turns always ran on account 1.

Runs through the REAL factory (only `team_engine.build` / `build_tools` are swapped for fake
engines); no model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch

_TMP = Path(tempfile.mkdtemp(prefix='naota-team-acc-'))
os.environ['NAOTA_STATE_DIR'] = str(_TMP / 'state')
_FAKE_HOME = _TMP / 'home'
(_FAKE_HOME / '.claude').mkdir(parents=True, exist_ok=True)
os.environ['HOME'] = str(_FAKE_HOME)
os.environ['USERPROFILE'] = str(_FAKE_HOME)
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
import team_engine  # noqa: E402
import team_runner as TR  # noqa: E402

fails = []
CLAUDE = 'anthropic-cli'
ACCOUNTS = ('main', 'acc_b')
WEEKLY = "You've hit your weekly limit · resets 7am (Asia/Ho_Chi_Minh)"
LIMIT_FINAL = [{'type': 'final', 'content': WEEKLY, 'is_error': True, 'subtype': 'success'}]
NOBODY_RESTING = {'main': False, 'acc_b': False}
ACCOUNT_1_RESTING = {'main': True, 'acc_b': False}


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


BRAIN = _TMP / 'brain'
(BRAIN / 'agents').mkdir(parents=True)
(BRAIN / 'agents' / 'mkt.md').write_text(
    '---\ntype: agent\nname: Trưởng phòng Marketing\nrole: Marketing\n---\nThân.\n',
    encoding='utf-8',
)
TEAM = {'brain_id': main._brain_key(str(BRAIN)), 'team_id': 'tm_accounts01', 'session_id': ''}
MEMBER = {
    'slug': 'mkt',
    'name': 'Trưởng phòng Marketing',
    'system': 's',
    'model': '',
    'model_provider': '',
}


def use_claude_plan(extra_account: bool):
    settings = cfgmod.read_settings()
    model = settings.setdefault('model', {})
    model['provider'] = CLAUDE
    model.pop('accounts', None)
    if extra_account:
        P.add(model, CLAUDE, 'acc_b', 'Tài khoản phụ')
        (P.home(CLAUDE, 'acc_b') / '.credentials.json').write_text('{}', encoding='utf-8')
    cfgmod.write_settings(settings)


def resting():
    return {account: bool(R.resting_until(CLAUDE, account)) for account in ACCOUNTS}


def wake_all():
    for account in ACCOUNTS:
        R.clear_rest(CLAUDE, account)
    main._PIN_LIMITED.clear()


class Engine:
    """Fake plan engine: `script[account id]` lists the events that account answers with."""

    ran = []

    def __init__(self, script):
        self.script = script
        self.session_id = None

    def is_available(self):
        return True

    async def query(self, prompt):
        account = getattr(self, 'account_id', 'untouched')
        Engine.ran.append(account)
        default = [{'type': 'final', 'content': f'Báo cáo quảng cáo, chạy trên {account}.'}]
        for event in self.script.get(account, default):
            yield event


class Turn(NamedTuple):
    result: object
    error: object
    ran: list


async def _engine_started(*_args):
    return None


def team_turn(script, tool_turn=False):
    """One team turn through the real factory: the result or None, the error or None, accounts used."""
    Engine.ran = []

    def build(spec, base, tag, settings=None):
        return Engine(script)

    def build_tools(spec, base, tag, settings=None, mode='full', codex_profile=None):
        return Engine(script)

    with (
        patch.object(main, '_team_agent_info', return_value=MEMBER),
        patch.multiple(team_engine, build=build, build_tools=build_tools),
    ):
        _provider, _model, run = main._team_engine_for(
            TEAM, 'agent-mkt', 'work' if tool_turn else 'member_reply'
        )
        request = {
            'team_id': TEAM['team_id'],
            'turn_id': 'turn-1',
            'system': 's',
            'prompt': 'p',
            'engine_started': _engine_started,
            'tool_turn': tool_turn,
        }
        try:
            return Turn(asyncio.run(run(request)), None, list(Engine.ran))
        except Exception as error:  # noqa: BLE001 - the runner turns this into the "Chưa trả lời được" line
            return Turn(None, error, list(Engine.ran))


def is_outcome_error(error):
    return isinstance(error, TR.EngineOutcomeError)


# ---- 1. One account: nothing changes, the provider's own sentence is the error ----
use_claude_plan(extra_account=False)
wake_all()
turn = team_turn({'main': LIMIT_FINAL})
check('one account: the turn runs once, on account 1', turn.ran == ['main'], turn.ran)
check(
    "one account: the provider's sentence is the turn's error, as before",
    is_outcome_error(turn.error)
    and turn.error.kind == 'final_error'
    and 'weekly limit' in turn.error.detail,
    turn.error,
)
check(
    'one account: no tool was called, so a job step may still retry on its own (team_retry)',
    getattr(turn.error, 'team_tool_calls', None) == 0,
)

# ---- 2. The customer's case: account 1 already resting, the team turn starts on the other ----
use_claude_plan(extra_account=True)
wake_all()
R.mark_rest(CLAUDE, 'main', seconds=3600)  # chat or background work found it out of quota earlier
turn = team_turn({'main': LIMIT_FINAL})
check(
    'account 1 resting: the team turn runs on the account that still has quota',
    turn.ran == ['acc_b'] and turn.error is None,
    (turn.ran, turn.error),
)
check('and answers', turn.result is not None and 'acc_b' in turn.result['text'], turn.result)
check(
    'a turn that did not move carries no note',
    turn.result is not None and turn.result['engine_note'] == '',
    turn.result,
)

# ---- 3. Account 1 runs out DURING a team turn: it rests and the turn reruns on the next account ----
wake_all()
turn = team_turn({'main': LIMIT_FINAL})
check(
    'out of quota mid-rotation: the turn runs again on the next account',
    turn.ran == ['main', 'acc_b'] and turn.error is None,
    (turn.ran, turn.error),
)
check(
    'the account that ran out rests, the other does not',
    resting() == ACCOUNT_1_RESTING,
    resting(),
)
check(
    'the message says which account answered and why',
    turn.result is not None
    and 'Tài khoản phụ' in turn.result['engine_note']
    and 'Claude Code' in turn.result['engine_note'],
    turn.result,
)
check(
    'the plan is not marked out of quota while an account can still run',
    not main._pin_limited_until(CLAUDE),
)
turn = team_turn({'main': LIMIT_FINAL})
check(
    'the next team turn starts on the account with quota, no wasted refusal',
    turn.ran == ['acc_b'] and turn.error is None,
    turn.ran,
)

# ---- 4. Claude Code prints the sentence as the ANSWER, not flagged as an error ----
wake_all()
turn = team_turn({'main': [{'type': 'final', 'content': WEEKLY}]})
check(
    "the out-of-quota sentence as a plain answer moves on too, it is never posted as the member's reply",
    turn.ran == ['main', 'acc_b']
    and turn.error is None
    and turn.result is not None
    and 'weekly limit' not in turn.result['text'],
    turn,
)
wake_all()
quoting_answer = (
    'Khi Claude báo "You\'ve hit your weekly limit" thì anh chờ tới giờ mở lại rồi thử lại ạ. ' * 8
)
turn = team_turn({'main': [{'type': 'final', 'content': quoting_answer}]})
check(
    'an answer that only QUOTES the sentence is a normal answer',
    turn.ran == ['main']
    and turn.error is None
    and turn.result is not None
    and turn.result['text'] == quoting_answer
    and resting() == NOBODY_RESTING,
    (turn.ran, turn.error),
)

# ---- 5. Every account out of quota: the error comes back, nothing loops ----
wake_all()
turn = team_turn({'main': LIMIT_FINAL, 'acc_b': LIMIT_FINAL})
check(
    "every account out: each is tried once, then the provider's sentence is the error",
    turn.ran == ['main', 'acc_b']
    and is_outcome_error(turn.error)
    and 'weekly limit' in turn.error.detail,
    (turn.ran, turn.error),
)
check('both accounts rest', resting() == {'main': True, 'acc_b': True}, resting())
check('the plan now counts as out of quota for chat too', bool(main._pin_limited_until(CLAUDE)))

# ---- 6. A Work step that already called a tool is never run twice ----
wake_all()
acted_first = [
    {'type': 'tool_call', 'name': 'Write', 'input': {'file_path': 'a.md'}},
    {'type': 'tool_result', 'content': 'ok'},
]
turn = team_turn({'main': acted_first + LIMIT_FINAL}, tool_turn=True)
check(
    'a tool step that acted before running out is not run again on another account',
    turn.ran == ['main']
    and is_outcome_error(turn.error)
    and getattr(turn.error, 'team_tool_calls', None) == 1,
    (turn.ran, turn.error),
)
check(
    "but its account rests, so the owner's Retry lands on the next account",
    resting() == ACCOUNT_1_RESTING,
    resting(),
)
turn = team_turn({'main': LIMIT_FINAL}, tool_turn=True)
check(
    'the retried tool step runs on the account with quota',
    turn.ran == ['acc_b'] and turn.error is None,
    (turn.ran, turn.error),
)
wake_all()
turn = team_turn({'main': LIMIT_FINAL}, tool_turn=True)
check(
    'a tool step refused before any tool call moves on at once',
    turn.ran == ['main', 'acc_b'] and turn.error is None,
    (turn.ran, turn.error),
)

# ---- 7. Any other kind of error is left alone ----
wake_all()
turn = team_turn({'main': [{'type': 'final', 'content': 'model not found', 'is_error': True}]})
check(
    'an error that is not about quota does not move or rest anything',
    turn.ran == ['main'] and is_outcome_error(turn.error) and resting() == NOBODY_RESTING,
    (turn.ran, turn.error, resting()),
)

# ---- 8. Claude Code on an API key has no plan account to rotate ----
wake_all()
settings = cfgmod.read_settings()
settings['model']['claude_auth'] = 'api_key'
cfgmod.write_settings(settings)
R.mark_rest(CLAUDE, 'main', seconds=3600)
turn = team_turn({})
check(
    'Claude Code on an API key: the engine is left as it is (the key pays, no plan account is picked)',
    turn.ran == ['untouched'] and turn.error is None,
    turn.ran,
)

print(f"\n{'ĐỎ' if fails else 'XANH'}: {len(fails)} lỗi")
raise SystemExit(1 if fails else 0)
