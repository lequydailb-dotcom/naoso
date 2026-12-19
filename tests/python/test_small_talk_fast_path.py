"""Small talk rides the lean fast path on every engine.

    python tests/run.py small_talk_fast_path

Measured on Claude Code, "chào em" cost about 48k input tokens on the full path, and 27,665
even on the old fast path, because Claude Code still shipped every tool schema plus the skill
list although no tool may run there. This file pins two things:
  1. A message that is ONLY a greeting or a thank-you takes the fast path at any saving level,
     and nothing else rides along with it ("ok làm đi", "chào em, doanh thu hôm nay?").
  2. Claude Code's no-tool path sends no tool whatsoever (`disallowed_tools=["*"]`, measured at
     183 input tokens).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-smalltalk-'))
from capability_registry import CapabilityRegistry  # noqa: E402
from capability_resolver import DeterministicResolver  # noqa: E402
from context_compiler import ContextCompiler  # noqa: E402
from context_runtime import ObserveRuntime  # noqa: E402
import fast_path_runtime as fp  # noqa: E402

fails = []


def check(name, cond, extra=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{extra}]' if extra else ''))
    fails.append(name)


# ---- 1. What counts as small talk ----
SMALL_TALK = [
    'chào em',
    'Chào em 👋',
    'cảm ơn em nhé',
    'Cảm ơn nhiều ạ',
    'hi Naota',
    'thanks!',
    'Xin chào',
    'chào buổi sáng anh',
    'Thank you so much',
    'em cảm ơn ạ',
]
NOT_SMALL_TALK = [
    'ok',
    'ok làm đi',
    'ok cảm ơn',
    'chào em, doanh thu hôm nay thế nào?',
    'cảm ơn, gửi tin cho Lan nhé',
    'cảm ơn em, nhắc anh 7h sáng mai',
    'em ơi',
    'hi, đọc file báo cáo giúp anh',
    'chào ' * 20,
    '',
    'chào em\nxóa lịch họp mai',
    'thanks, now delete the draft',
]
for msg in SMALL_TALK:
    check(f'small talk: {msg!r}', fp.is_small_talk(msg))
for msg in NOT_SMALL_TALK:
    check(f'not small talk: {msg[:40]!r}', not fp.is_small_talk(msg))


# ---- 2. It takes the fast path with the saving level OFF, on Claude Code ----
def _stack(settings):
    """A fresh registry, runtime and canary in a temp folder; returns (brain, trace, canary)."""
    root = Path(tempfile.mkdtemp(prefix='naota-smalltalk-stack-'))
    brain = root / 'brain'
    reg = CapabilityRegistry(root / 'registry')
    reg.refresh_tools(brain, [], {})
    read = lambda: settings  # noqa: E731
    rt = ObserveRuntime(root / 'runtime', settings_reader=read)
    turn = rt.start_turn('session-small-talk', str(brain), 'dashboard')
    turn.registry_revision = reg.revision(brain)
    gate = fp.FastPathCanary(
        reg, DeterministicResolver(reg), ContextCompiler(reg), rt, settings_reader=read
    )
    return brain, turn, gate


# The "off" saving level on the Usage page is mode "shadow" underneath (config.py), the default.
OFF = {'context_runtime': {'mode': 'shadow'}}
CLAUDE = ('anthropic-cli', 'claude-opus-5-5', 'cli')


def plan_for(text, channel='dashboard', engine=CLAUDE, attached=False):
    brain, turn, gate = _stack(OFF)
    provider, model, kind = engine
    return gate.prepare(turn, text, str(brain), channel, provider, model, kind, attached, '', '')


plan = plan_for('chào em')
check('greeting with saving level off: fast path executes', plan.action == 'execute', plan)
sizes = [len(str(m.get('content') or '')) for m in plan.messages]
check(
    'the capsule carries the greeting and a small system prompt',
    plan.messages
    and plan.messages[-1].get('content', '').endswith('chào em')
    and sum(sizes) < 6_000,
    sizes,
)

plan = plan_for('chào em, doanh thu hôm nay thế nào?')
check(
    'a real question with saving level off stays on the full path',
    (plan.action, plan.reason) == ('legacy', 'mode_not_canary'),
    plan,
)

plan = plan_for('cảm ơn em', attached=True)
check('a greeting with an attachment stays on the full path', plan.action == 'legacy', plan)

plan = plan_for('thanks!', channel='telegram', engine=('groq', 'llama-3.3-70b', 'api'))
check('other channels and API engines too', plan.action == 'execute', plan)


# ---- 3. Claude Code's no-tool path sends no tool schema ----
import main  # noqa: E402

_real_sub_doc = main._claude_sub_doc
main._claude_sub_doc = lambda cli, prompt, model: cli
convo = [{'role': 'system', 'content': 'x'}, {'role': 'user', 'content': 'chào em'}]
try:
    cli = main._claude_sub_stream('', convo, tiet_kiem=True)
finally:
    main._claude_sub_doc = _real_sub_doc
check(
    'Claude Code no-tool path disallows every tool',
    cli.disallowed_tools == ['*'],
    cli.disallowed_tools,
)
blocked = getattr(cli._options(), 'disallowed_tools', None)
check('...and the SDK options carry it', '*' in (blocked or []), blocked)
check('...with the bare system prompt (no claude_code preset)', cli.system_prompt_raw is True)

print()
if fails:
    raise SystemExit(f'FAIL {len(fails)}: ' + '; '.join(fails[:4]))
print('All green.')
