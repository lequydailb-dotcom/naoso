"""The compiled (token-saving) prompt of the Claude Code lane is identical from one new chat to the next (#1329).

    python tests/run.py stable_compiled_prompt      (no network)

From a 0.526.1 field report (issue #1329, regressing #975): at a token-saving level the Claude Code
lane does not ship `build_system_prompt` directly but runs it through `context_compiler._compile`.
That put a minute-precision clock roughly 1,200 characters into the system prompt, glued the whole
regular prompt BEHIND it, and then added blocks that differ per message (conversation state,
recalled memory, the chosen skill). Claude Code caches the appended prompt as a single block, so
each new chat rewrote some 25k tokens of cache instead of reading them back.

When `stable_system=True` the compiled prompt:
1. shows the fixed clock note rather than the time;
2. contains only the base contract plus the legacy base, the same bytes for any chat, hour or question;
3. returns the per-turn blocks in `turn_context` with nothing dropped (stable part plus turn
   context covers the whole prompt);
4. looks exactly as before to every other caller (`stable_system=False` is the default).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

WORK = Path(tempfile.mkdtemp(prefix='naota-stable-compiled-'))
STATE = WORK / 'state'
os.environ.update(
    NAOTA_STATE_DIR=str(STATE),
    NAOTA_NO_REAL_JUDGE_ENGINE='1',
    NAOTA_NO_REAL_REVIEW_ENGINE='1',
)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import context_compiler as cc  # noqa: E402
from adaptive_context_runtime import AdaptiveContextCanary  # noqa: E402
from capability_registry import CapabilityRegistry  # noqa: E402
from context_runtime import ObserveRuntime  # noqa: E402

bad = []


def check(label, passed, hint=''):
    trailer = f'  [{hint}]' if hint and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + trailer)
    if not passed:
        bad.append(label)


def where_they_split(left, right):
    """Describe the first differing position of two strings, for a failure message."""
    for pos, (x, y) in enumerate(zip(left, right)):
        if x != y:
            return f'first diff at {pos}: {left[pos : pos + 60]!r} vs {right[pos : pos + 60]!r}'
    return 'length'


now_text = ['Bây giờ là 09:01 Thứ Hai 02/11/2026.']


def at(text):
    now_text[0] = text


cc.dong_ho = lambda now=None, lang='': now_text[0]

registry = CapabilityRegistry(STATE)
compiler = cc.ContextCompiler(registry)
BASE = 'Naota base contract. ' + 'luật hành xử ' * 400
CONTRACT_ID = 'source_fallback_contract'
SALES_Q = 'Doanh thu tuần này thế nào?'
EMAIL_Q = 'Viết giúp anh email chào hàng'
ACME = 'Khách Acme thích báo cáo ngắn.'
SALES_FOLDER = 'Email mẫu nằm ở thư mục sales.'
REQUEST_LIMITS = {
    'model_kind': 'cli',
    'hard_max_input_tokens': 200_000,
    'rolling_tpm_remaining': 200_000,
    'reserved_output_tokens': 1000,
    'execution_mode': 'canary',
    'stable_context_ids': (CONTRACT_ID,),
}
NO_SKILLS = {'selected': [], 'selected_count': 0, 'candidate_count': 0, 'miss_class': ''}


def piece(name, kind, text, required=False):
    """A fully trusted context item; only the cost depends on the text."""
    return cc.ContextItem(
        name, kind, text, f'test:{name}', len(text) // 3, 1.0, 1.0, 1.0, 1.0, required, 'system'
    )


def compiled(question, recalled, stable):
    items = (
        piece(CONTRACT_ID, CONTRACT_ID, BASE, required=True),
        piece('conversation_state', 'conversation_state', f'Đang bàn: {question}', required=True),
        piece('mem-1', 'retrieved_memory', recalled),
    )
    request = cc.CompileRequest(
        f't-{question[:8]}',
        's',
        question,
        str(WORK / 'brain'),
        'dashboard',
        'anthropic-cli',
        'fable',
        context_items=items,
        stable_system=stable,
        **REQUEST_LIMITS,
    )
    outcome = compiler.compile_canary(request, NO_SKILLS)
    assert outcome.status == 'compiled', outcome.trace_report
    messages = outcome.capsule.rendered_request['messages']
    system_text = [m['content'] for m in messages if m['role'] == 'system'][0]
    return outcome.capsule, system_text


# Part 1: the compiler keeps one stable half and hands the per-turn half back.
first, first_full = compiled(SALES_Q, ACME, True)
at('Bây giờ là 23:59 Chủ Nhật 08/11/2026.')
second, _ = compiled(EMAIL_Q, SALES_FOLDER, True)
stable_a, stable_b = first.stable_system, second.stable_system
check(
    'stable part is byte-identical across two chats, times and questions',
    bool(stable_a) and stable_a == stable_b,
    where_they_split(stable_a, stable_b),
)
check('no clock time in the stable part', not ('09:01' in stable_a or '23:59' in stable_b))
check('the stable clock note is there', cc.STABLE_CLOCK_NOTE in stable_a)
check('the legacy base is in the stable part', BASE.strip() in stable_a)
check(
    'per-turn blocks are NOT in the stable part',
    all(s not in stable_a for s in ('Đang bàn:', 'Khách Acme')),
)
turn_a = first.turn_context
check(
    'per-turn blocks come back in turn_context',
    'Đang bàn: Doanh thu tuần này' in turn_a
    and ACME in turn_a
    and SALES_FOLDER in second.turn_context,
)
headings = ('# Context: conversation_state', '# Context: retrieved_memory')
check('turn_context keeps the block headings the model reads', all(h in turn_a for h in headings))
pieces = first_full.split('\n\n# Context: ')[1:]
covered = all(chunk in stable_a or chunk in turn_a for chunk in pieces)
check('nothing is lost: every block of the full prompt is in one of the two parts', covered)
still_counted = 'Khách Acme' in first_full and 'Đang bàn:' in first_full
check(
    'the budget still counts the per-turn blocks (they stay in the rendered request)', still_counted
)

# Part 2: callers that do not opt in see the old output.
at('Bây giờ là 10:10 Thứ Ba 03/11/2026.')
legacy, legacy_full = compiled(SALES_Q, ACME, False)
check(
    'default request still carries the clock',
    '10:10' in legacy_full and cc.STABLE_CLOCK_NOTE not in legacy_full,
)
check(
    'default request fills neither new field',
    (legacy.stable_system, legacy.turn_context) == ('', ''),
)
check(
    'default request keeps every block in the system prompt',
    'Khách Acme' in legacy_full and 'Đang bàn:' in legacy_full,
)
bare = cc.CompileRequest('t', 's', 'o', 'b', 'dashboard', 'p', 'm')
check('CompileRequest defaults to the old behaviour', bare.stable_system is False)


# Part 3: the adaptive runtime returns the stable prompt and the turn context separately.
def canary_policy(version, salt, share):
    return dict(
        policy_version=version,
        salt=salt,
        channels=['dashboard'],
        provider_kinds=['cli'],
        allocation_basis_points=share,
    )


quota = dict(
    id='test',
    provider='anthropic-cli',
    model_pattern='*',
    rolling_tpm=200_000,
    max_input_tokens=150_000,
    reserved_output_tokens=1000,
)
SETTINGS = {
    'context_runtime': dict(
        mode='canary',
        context_sources={'quota_profiles': [quota]},
        conversation_state_canary=canary_policy('s-test', 's', 10_000),
        memory_canary=canary_policy('m-test', 'm', 0),
        lazy_skill_canary=canary_policy('k-test', 'k', 0),
    )
}
observe = ObserveRuntime(STATE, settings_reader=lambda: SETTINGS)
adaptive = AdaptiveContextCanary(STATE, registry, compiler, observe, lambda: SETTINGS)
brain_dir = WORK / 'brain'
brain_dir.mkdir(parents=True, exist_ok=True)
LANE = ('dashboard', 'anthropic-cli', 'fable', 'cli')


def plan(session, question, stable):
    history = [dict(id=1, role='user', content=question)]
    return adaptive.prepare(
        None,
        question,
        brain_dir,
        session,
        history,
        *LANE,
        lambda _m, _s: BASE,
        stable_system=stable,
    )


at('Bây giờ là 08:00 Thứ Tư 04/11/2026.')
morning = plan('sess-aaa', SALES_Q, True)
at('Bây giờ là 21:30 Thứ Năm 05/11/2026.')
evening = plan('sess-bbb', EMAIL_Q, True)
check(
    'the plan is used',
    morning.action == evening.action == 'use',
    (morning.reason, evening.reason),
)
check(
    'two new chats get the SAME system prompt from the token-saving path',
    bool(morning.system_prompt) and morning.system_prompt == evening.system_prompt,
    where_they_split(morning.system_prompt, evening.system_prompt),
)
check(
    'that system prompt has no clock time',
    '08:00' not in morning.system_prompt and '21:30' not in evening.system_prompt,
)
state_head = '# Context: conversation_state'
check(
    'the conversation state of each chat is in its turn_context, not in the system prompt',
    bool(morning.turn_context and evening.turn_context)
    and morning.turn_context != evening.turn_context
    and state_head in morning.turn_context
    and state_head not in morning.system_prompt,
)
old_way = plan('sess-ccc', SALES_Q, False)
check(
    'without stable_system the plan is as before: clock and state in the system prompt, no turn_context',
    old_way.action == 'use'
    and '21:30' in old_way.system_prompt
    and state_head in old_way.system_prompt
    and old_way.turn_context == '',
)

# Part 4: the Claude Code lane in main.py uses both halves.
main_text = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
check(
    'the subscription prompt asks the compiled path for a stable system prompt',
    'stable_system=stable,' in main_text,
)
handoff = 'prompt, instructions = _with_turn_context(cli, plan, prompt, instructions)'
lane_ok = handoff in main_text
if lane_ok:
    # The turn context must be added first; the facts header is stacked on top afterwards.
    call_at = main_text.index('_with_turn_context(cli, plan')
    lane_ok = call_at < main_text.index('prompt = _with_skills(facts, prompt, "\\n")')
check(
    'the Claude Code lane hands its prompt to _with_turn_context, before the turn facts header goes on top',
    lane_ok,
)


class StubCli:
    """Only the two attributes `_with_turn_context` reads or writes."""

    def __init__(self, session_id=None):
        self.session_id = session_id
        self.system_prompt = 'SYS'


class StubPlan:
    turn_context = '# Context: retrieved_memory\nKhách Acme thích báo cáo ngắn.'


import main  # noqa: E402

wrap = main._with_turn_context
text, sys_text = wrap(StubCli(), StubPlan(), 'Doanh thu tuần này?', 'SYS')
check(
    'first message of a thread: the turn context opens it, the system prompt is untouched',
    text == f'{StubPlan.turn_context}\n\nDoanh thu tuần này?' and sys_text == 'SYS',
)
for label, cli_stub, plan_stub, question in (
    ('a resumed thread gets nothing added', StubCli('thread-1'), StubPlan(), 'Còn tuần trước?'),
    ('no plan (legacy prompt): nothing added', StubCli(), None, 'Xin chào'),
):
    text, sys_text = wrap(cli_stub, plan_stub, question, 'SYS')
    check(label, text == question and sys_text == 'SYS')
image_blocks = [{'type': 'text', 'text': 'ảnh này là gì'}]
holder = StubCli()
text, sys_text = wrap(holder, StubPlan(), image_blocks, 'SYS')
check(
    'a prompt that is not plain text keeps the context in the system prompt for that turn',
    text is image_blocks
    and sys_text == f'SYS\n\n{StubPlan.turn_context}'
    and holder.system_prompt == sys_text,
)
check(
    'main and the compiler share one clock note',
    '_STABLE_CLOCK_NOTE = context_compiler.STABLE_CLOCK_NOTE' in main_text,
)

if bad:
    print(f'\nFAIL: {len(bad)} check(s)')
    sys.exit(1)
print('\nAll checks passed.')
