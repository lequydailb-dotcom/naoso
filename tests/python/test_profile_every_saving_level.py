"""The owner's profile reaches the model on every route and at every token-saving level (#1349).

Run with: python tests/run.py profile_every_saving_level   (offline)

Reported against 0.541.0 (issue #1349): a rule typed on the Profile page (`user_profile.md`, one
file for every brain, 4,000 characters at most) never got to the model at the token-saving levels,
the default level among them. The profile is a standing instruction in the same sense as CLAUDE.md,
not a memory that has to be looked up, so no saving level is allowed to drop it.

0.546.2 repaired both prompt builders (`build_system_prompt` without the memory index, and
`build_adaptive_source_prompt`). What stayed broken until this test: the capsules that stand in for
the whole prompt. A greeting goes down the fast path at every level, a simple question does so at
"max", and the read-only routes of API engines also write their answer from a capsule. None of
these included the profile.

What is checked, for each level in `main.RUNTIME_PRESETS`:
1. an easy-to-spot profile line is in the system prompt of every owner route: the regular prompt,
   the Claude Code lane, the API lane, and the fast path of each;
2. on the Claude Code lane it is in the cached part (never the per-turn context), exactly once;
3. inside a capsule it sits ahead of the clock, so the start of the prompt does not change minute
   to minute;
4. read-only routes put it in the round that writes the answer and leave it out of the rounds that
   only plan or fill in tool arguments;
5. it is mandatory: when the budget cannot hold it the compile fails instead of quietly dropping it;
6. an empty profile adds nothing at all: the block is all that differs between the two capsules.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-profile-levels-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import context_compiler  # noqa: E402
import main  # noqa: E402
import memory_control  # noqa: E402
import test_readonly_orchestrator_phase7 as orchestrator_harness  # noqa: E402
import test_readonly_path_phase6 as readonly_harness  # noqa: E402
from context_compiler import CompileRequest  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:400]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


MARKER = 'PROFILE-MARKER-1349: luôn gọi tôi là sếp Bảy.'
HEADER = 'HỒ SƠ NGƯỜI DÙNG (user profile: every brain'
MONDAY_MORNING = 'Bây giờ là 09:01 Thứ Hai 02/11/2026.'
SUNDAY_NIGHT = 'Bây giờ là 23:59 Chủ Nhật 08/11/2026.'
QUESTION = 'Email liên hệ của Acme là gì?'
GREETING = 'chào em'
SIMPLE_QUESTION = 'Giải thích ngắn gọn lãi kép là gì'
# label: (provider, model, kind)
ENGINES = {
    'Claude Code': ('anthropic-cli', 'claude-opus-5-5', 'cli'),
    'API': ('groq', 'llama-3.3-70b-versatile', 'api'),
}
EVIDENCE = {
    'evidence_ref': 'evidence://task/t/step/s/ev_1',
    'source_type': 'capability_read',
    'capability_id': 'calendar_list',
    'capability_name': 'calendar_list',
    'capability_revision': 'r1',
    'content_hash': '0' * 64,
    'excerpt': 'review at 09:00',
}
NO_TOOL = {'selected': [], 'selected_count': 0, 'candidate_count': 0, 'miss_class': ''}

clock = {'now': MONDAY_MORNING}
context_compiler.dong_ho = lambda now=None, lang='': clock['now']
main.cfgmod.gate_active = lambda: False
client = TestClient(main.app, base_url='http://127.0.0.1')

BRAIN = Path(tempfile.mkdtemp(prefix='naota-profile-brain-'))
BRAIN_ROOT = main._brain_root(str(BRAIN))


def seed_memory():
    """One memory fact, so the lanes have a memory index they are able to leave out."""
    memory_dir = main._brain_memory_dir(str(BRAIN))
    (memory_dir / 'facts').mkdir(parents=True, exist_ok=True)
    (memory_dir / 'MEMORY.md').write_text(
        '# MEMORY\n- [Acme contact](facts/acme-contact.md) - email liên hệ của khách Acme\n',
        encoding='utf-8',
    )
    (memory_dir / 'facts' / 'acme-contact.md').write_text(
        '---\ntype: business\ncreated: 2026-11-01\nupdated: 2026-11-01\n---\n'
        '# Acme contact\nEmail liên hệ của khách hàng Acme: sales@acme.example.\n',
        encoding='utf-8',
    )
    main._CAPABILITY_REGISTRY.refresh_tools(BRAIN_ROOT, [], {})


def system_of(messages) -> str:
    system_messages = [message for message in messages or [] if message.get('role') == 'system']
    return ''.join(str(message.get('content') or '') for message in system_messages)


def rendered_system(result) -> str:
    return system_of(result.capsule.rendered_request['messages'])


def regular_prompt() -> str:
    return main.build_system_prompt(str(BRAIN), stable=True)


def lane_prompt(engine: str, session: str):
    """Build the system prompt of one chat turn the same way the owner lanes do.

    Follows `_subscription_system_prompt` in main.py for Claude Code (the regular prompt as a
    stable base) and `_phase8_base` for API engines (the small adaptive base). Hands back the
    prompt, the plan, and every (include_memory, include_skills) pair the base was built with.
    """
    provider, model, kind = ENGINES[engine]
    base_calls = []

    def build_base(include_memory: bool, include_skills: bool) -> str:
        base_calls.append((include_memory, include_skills))
        if kind == 'cli':
            return main.build_system_prompt(
                str(BRAIN),
                include_memory=include_memory,
                include_skills=include_skills,
                stable=True,
            )
        return main.build_adaptive_source_prompt(
            str(BRAIN),
            include_memory=include_memory,
            include_skills=include_skills,
            routing_overlays=True,
        )

    plan = main._get_adaptive_context().prepare(
        None,
        QUESTION,
        BRAIN_ROOT,
        session,
        [{'id': 1, 'role': 'user', 'content': QUESTION}],
        'dashboard',
        provider,
        model,
        kind,
        build_base,
        stable_system=kind == 'cli',
    )
    if plan.action == 'use' and plan.system_prompt:
        return plan.system_prompt, plan, base_calls
    fallback = regular_prompt() if kind == 'cli' else main.build_system_prompt(str(BRAIN))
    return fallback, plan, base_calls


def fast_plan(engine: str, session: str, text: str):
    provider, model, kind = ENGINES[engine]
    trace = main._CONTEXT_RUNTIME.start_turn(session, BRAIN_ROOT, 'dashboard')
    trace.registry_revision = main._CAPABILITY_REGISTRY.revision(BRAIN_ROOT)
    return main._FAST_PATH.prepare(
        trace, text, BRAIN_ROOT, 'dashboard', provider, model, kind, False, '', ''
    )


def set_level(level: str) -> None:
    response = client.post('/runtime/preset', data={'level': level})
    check(
        f'[{level}] the saving level is set',
        response.status_code == 200 and response.json().get('ok'),
        response.text,
    )
    in_force = main.current_preset(main.cfgmod.read_settings().get('context_runtime') or {})
    check(f'[{level}] and it is the level in force', in_force == level)


def small_talk_capsule(profile: str, budget: int = 32_000):
    request = CompileRequest(
        task_id='profile-budget',
        step_id='s',
        objective='chào em',
        brain=BRAIN_ROOT,
        channel='dashboard',
        provider='groq',
        model='llama-3.3-70b-versatile',
        model_kind='api',
        hard_max_input_tokens=budget,
        rolling_tpm_remaining=1_000_000,
        reserved_output_tokens=500,
        execution_mode='canary',
        profile=profile,
    )
    return main._CONTEXT_COMPILER.compile_canary(request, NO_TOOL)


def lane_carries_profile(level, engine, tally):
    prompt, plan, base_calls = lane_prompt(engine, f'profile-{level}-{engine}')
    check(
        f'[{level}] {engine} lane: the profile is in the system prompt',
        MARKER in prompt,
        (plan.action, plan.reason),
    )
    check(
        f'[{level}] {engine} lane: the profile block appears once',
        prompt.count(HEADER) == 1,
        prompt.count(HEADER),
    )
    if plan.action == 'use':
        tally['compiled_levels'].add(level)
        tally['lean_builds'] += sum(1 for with_memory, _ in base_calls if not with_memory)
        check(
            f'[{level}] {engine} lane: the profile is not in the per-turn context (it stays cached)',
            MARKER not in plan.turn_context,
        )
    if level == 'off':
        check(
            f'[off] {engine} lane: nothing is compiled, the regular prompt is sent',
            plan.action == 'legacy',
            (plan.action, plan.reason),
        )


def greeting_capsule_carries_profile(level, engine):
    # Since 0.345.0 a greeting takes the fast path at any level, and its capsule is the whole prompt.
    clock['now'] = MONDAY_MORNING
    greeting = fast_plan(engine, f'hello-{level}-{engine}', GREETING)
    system = system_of(greeting.messages)
    check(
        f'[{level}] {engine} fast path: a greeting takes it',
        greeting.action == 'execute',
        (greeting.action, greeting.reason),
    )
    check(
        f'[{level}] {engine} fast path: the profile is in the capsule, once',
        MARKER in system and system.count(HEADER) == 1,
        system[:300],
    )
    marker_at = system.find(MARKER)
    clock_at = system.find(clock['now'])
    check(
        f'[{level}] {engine} fast path: the profile comes before the clock',
        0 < marker_at < clock_at,
        (marker_at, clock_at),
    )
    head = system[:clock_at]
    clock['now'] = SUNDAY_NIGHT
    later = system_of(fast_plan(engine, f'hello-later-{level}-{engine}', GREETING).messages)
    check(
        f'[{level}] {engine} fast path: the head with the profile is the same a day later (cacheable)',
        MARKER in head and later.startswith(head) and '23:59' in later[len(head) :],
    )


def simple_question_shortcut(level, engine, tally):
    # A question that needs no lookup: the "max" shortcut, on engines allowed to use it.
    question = fast_plan(engine, f'simple-{level}-{engine}', SIMPLE_QUESTION)
    if question.action == 'execute':
        tally['fast_questions'] += 1
        check(
            f'[{level}] {engine} fast path: a simple question carries the profile too',
            MARKER in system_of(question.messages),
        )
    if level != 'max':
        check(
            f"[{level}] {engine}: a real question does not take the shortcut below 'max'",
            question.action != 'execute',
            (question.action, question.reason),
        )


def every_level_with_profile(levels):
    memory_control.write_profile(MARKER)
    # lean_builds: bases a lane really built WITHOUT the memory index, which is the #1349 case.
    tally = {'lean_builds': 0, 'compiled_levels': set(), 'fast_questions': 0}
    for level in levels:
        set_level(level)
        prompt = regular_prompt()
        check(
            f'[{level}] regular prompt: the profile is there, once',
            MARKER in prompt and prompt.count(HEADER) == 1,
        )
        for engine in ENGINES:
            lane_carries_profile(level, engine, tally)
            greeting_capsule_carries_profile(level, engine)
            simple_question_shortcut(level, engine, tally)

    # Unless the loop really hit the situation of the issue, its checks would prove nothing.
    check(
        'the saving levels really compiled a prompt',
        tally['compiled_levels'] == {'saving', 'max'},
        tally['compiled_levels'],
    )
    check(
        'a lane really built its base without the memory index (the case of the issue)',
        tally['lean_builds'] > 0,
    )
    check(
        "the shortcut of the 'max' level really ran for a simple question",
        tally['fast_questions'] > 0,
    )


def single_step_readonly():
    """API read-only route: the answer round has the profile, the arguments round does not."""
    stack = readonly_harness.build_stack(Path(tempfile.mkdtemp(prefix='naota-profile-readonly-')))
    plan = asyncio.run(
        stack.canary.prepare(
            stack.trace,
            'calendar list today events',
            str(stack.brain),
            'dashboard',
            'groq',
            'llama-3.3',
            'api',
            'actor-1',
        )
    )
    check('read-only route: the turn is admitted', plan.action == 'execute', plan.reason)
    check(
        'read-only route: the arguments round has no profile (it writes no prose)',
        HEADER not in system_of(plan.messages),
    )
    final = stack.canary.compiler.compile_evidence_final(plan.compile_request, EVIDENCE)
    final_system = rendered_system(final) if final.capsule else ''
    check(
        'read-only route: the answer round carries the profile',
        final.status == 'compiled' and MARKER in final_system and final_system.count(HEADER) == 1,
        final.status,
    )
    check(
        "read-only route: the profile comes before the round's own rules",
        0 < final_system.find(MARKER) < final_system.find('This is the final synthesis round'),
    )
    return stack, plan


def multi_step_readonly():
    scratch = Path(tempfile.mkdtemp(prefix='naota-profile-orchestrator-'))
    harness_stack = orchestrator_harness._stack(scratch)
    plan = asyncio.run(orchestrator_harness._prepare(harness_stack))
    check('multi-step read-only route: the turn is admitted', plan.action == 'execute', plan.reason)
    check(
        'multi-step read-only route: the request of the task carries the profile',
        MARKER in plan.compile_request.profile,
    )
    compiler = harness_stack['orchestrator'].compiler
    manifest_keys = ('capability_id', 'name', 'summary', 'capability_revision', 'score')
    manifests = [
        {key: candidate.get(key) for key in manifest_keys} for candidate in plan.candidates
    ]
    planner = compiler.compile_orchestrator_plan(plan.compile_request, manifests, [], 4)
    check(
        'multi-step read-only route: the planner round has no profile',
        planner.status == 'compiled' and HEADER not in rendered_system(planner),
        planner.status,
    )
    picked = {'selected': [{'capability_id': manifests[0]['capability_id']}], 'miss_class': ''}
    arguments = compiler.compile_canary(plan.compile_request, picked)
    check(
        'multi-step read-only route: an arguments round has no profile',
        arguments.status == 'compiled'
        and arguments.trace_report.get('selected_count') == 1
        and HEADER not in rendered_system(arguments),
        arguments.status,
    )
    bundle = compiler.compile_evidence_bundle_final(plan.compile_request, [EVIDENCE])
    bundle_system = rendered_system(bundle) if bundle.capsule else ''
    check(
        'multi-step read-only route: the answer round carries the profile',
        bundle.status == 'compiled'
        and MARKER in bundle_system
        and bundle_system.count(HEADER) == 1,
        bundle.status,
    )


def profile_is_required():
    """The profile is a required source: a budget that cannot fit it fails rather than drops it."""
    clock['now'] = MONDAY_MORNING
    bare = small_talk_capsule('')
    bare_tokens = int(bare.trace_report.get('estimated_input_tokens') or 0)
    largest = memory_control.main_prompt_rendering.render_profile_block(
        'x' * memory_control.PROFILE_MAX
    ).strip()
    fits = small_talk_capsule(largest)
    check(
        'a profile at its 4,000 character cap fits a small-talk budget',
        fits.status == 'compiled',
        fits.status,
    )
    check(
        'the budget counts the profile',
        int(fits.trace_report.get('estimated_input_tokens') or 0)
        > bare_tokens + memory_control.PROFILE_MAX // 4,
    )
    check(
        'the capsule records the profile as a required source',
        (fits.capsule.source_map.get('owner_profile') or {}).get('required') is True,
    )
    tight_budget = bare_tokens + 50
    tight = small_talk_capsule(largest, budget=tight_budget)
    check(
        'a budget too small for the profile fails the compile instead of dropping it',
        tight.status == 'required_items_too_large' and tight.capsule is None,
        tight.status,
    )
    check(
        'the same budget still serves a capsule with no profile',
        small_talk_capsule('', budget=tight_budget).status == 'compiled',
    )


def empty_profile_adds_nothing(levels, readonly_stack, readonly_plan):
    with_profile = rendered_system(small_talk_capsule(memory_control.profile_block().strip()))
    memory_control.write_profile('')
    check('an empty profile gives an empty block', context_compiler.owner_profile() == '')
    check(
        'CompileRequest carries no profile by default',
        CompileRequest('t', 's', 'o', 'b', 'dashboard', 'p', 'm').profile == '',
    )
    for level in levels:
        set_level(level)
        check(
            f'[{level}] empty profile: nothing in the regular prompt',
            HEADER not in regular_prompt(),
        )
        for engine in ENGINES:
            prompt, plan, _calls = lane_prompt(engine, f'empty-{level}-{engine}')
            check(
                f'[{level}] empty profile: nothing on the {engine} lane',
                HEADER not in prompt and HEADER not in plan.turn_context,
                (plan.action, plan.reason),
            )
            greeting = fast_plan(engine, f'empty-hello-{level}-{engine}', GREETING)
            system = system_of(greeting.messages)
            check(
                f'[{level}] empty profile: nothing in the {engine} fast capsule',
                greeting.action == 'execute'
                and HEADER not in system
                and context_compiler.PROFILE_END not in system,
            )

    empty_system = rendered_system(small_talk_capsule(context_compiler.owner_profile()))
    profile_block = memory_control.main_prompt_rendering.render_profile_block(MARKER).strip()
    inserted = '\n\n' + profile_block + '\n' + context_compiler.PROFILE_END + '\n\n'
    check(
        'the profile block is the only difference between a capsule with a profile and one without',
        with_profile.replace(inserted, '\n') == empty_system,
    )

    no_profile_request = CompileRequest(**{**readonly_plan.compile_request.__dict__, 'profile': ''})
    empty_final = readonly_stack.canary.compiler.compile_evidence_final(
        no_profile_request, EVIDENCE
    )
    check(
        'empty profile: nothing in the read-only answer round',
        empty_final.status == 'compiled' and HEADER not in rendered_system(empty_final),
    )


seed_memory()
LEVELS = list(main.RUNTIME_PRESETS)
check(
    'the three saving levels are the ones this test walks',
    set(LEVELS) == {'off', 'saving', 'max'},
    LEVELS,
)
every_level_with_profile(LEVELS)
readonly_stack, readonly_plan = single_step_readonly()
multi_step_readonly()
profile_is_required()
empty_profile_adds_nothing(LEVELS, readonly_stack, readonly_plan)

print()
if failures:
    print(f'FAIL: {len(failures)} check(s)')
    sys.exit(1)
print('All checks passed.')
