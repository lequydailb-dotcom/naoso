"""Which engines may cross-review a GitHub job.

    python tests/run.py github_reviewers_text_only      (offline)

From a screenshot of the owner: every job written by Claude said "review chéo bằng openai-oauth
không chạy được, bỏ qua lần này". The ChatGPT plan (Codex CLI) was on the reviewer list, yet a review
turn reads a diff it did not write in text-only mode, and `resonance.pick_text_only_link` turns away
any engine that keeps its native file and shell tools (Codex, Grok, Antigravity). That review could
never happen. The list now only holds engines that can run text-only and are not resting.
"""

from _paths import ROOT, SERVER  # noqa: F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ghrev-'))

import aux_engine  # noqa: E402
import main  # noqa: E402

failures = []


def check(name, cond, detail=''):
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        failures.append(name)


CLI_WITH_TOOLS = {'openai-oauth', 'grok-cli', 'antigravity-cli'}
current = {
    'model': {
        'order': [
            'anthropic-cli',
            'openai-oauth',
            'grok-cli',
            'antigravity-cli',
            'gemini',
            'deepseek',
        ]
    }
}
resting = set()
saved = (
    main.cfgmod.read_settings,
    aux_engine.availability,
    aux_engine._co_binary,
    main._route_ready,
)
main.cfgmod.read_settings = lambda: current
aux_engine.availability = lambda spec, s=None: (True, '')
aux_engine._co_binary = lambda p: '/usr/bin/x'
main._route_ready = lambda m, p: p not in resting


def use_settings(model_section):
    current.clear()
    current['model'] = model_section


try:
    offered = main._github_reviewers()
    check(
        'a plan that runs through a CLI with native tools is never offered for review',
        not CLI_WITH_TOOLS & set(offered),
        offered,
    )
    check(
        'Claude and the API cards are offered, ordered as on the Models page',
        offered[:3] == ['anthropic-cli', 'gemini', 'deepseek'],
        offered,
    )
    resting.add('gemini')
    offered = main._github_reviewers()
    check(
        'a card resting after its quota ran out is dropped',
        'gemini' not in offered and 'deepseek' in offered,
        offered,
    )
    resting.clear()
    aux_engine._co_binary = lambda p: ''
    check(
        'Claude Code is dropped when its binary is missing',
        'anthropic-cli' not in main._github_reviewers(),
    )

    # "Review with the background model, not one I never configured." Reviews used to send an empty
    # model, so Groq fell back to llama-3.3-70b-versatile (retired by Groq) and replied 404.
    use_settings(
        {
            'order': ['anthropic-cli', 'deepseek', 'groq'],
            'auxiliary': {'provider': 'groq', 'model': 'openai/gpt-oss-120b', 'reasoning': 'high'},
            'profiles': {
                'deepseek': {'model': 'deepseek-v4-pro', 'reasoning': 'medium'},
                'groq': {'model': 'qwen3-32b', 'reasoning': 'off'},
            },
        }
    )
    offered = main._github_reviewers()
    check('the card of the background model is first to review', offered[:1] == ['groq'], offered)
    expected_specs = [
        (
            'groq',
            'the background card reviews with the background model and effort',
            {'provider': 'groq', 'model': 'openai/gpt-oss-120b', 'reasoning': 'high'},
        ),
        (
            'deepseek',
            'any other card reviews with the model and effort set on it, never an empty model',
            {'provider': 'deepseek', 'model': 'deepseek-v4-pro', 'reasoning': 'medium'},
        ),
    ]
    for provider, label, want in expected_specs:
        spec = main._github_reviewer_spec(provider)
        check(label, spec == want, spec)
    label = main._github_reviewer_label('groq')
    check('the chat states the exact model', label == 'groq (openai/gpt-oss-120b)', label)
    label = main._github_reviewer_label('groq', 'qwen3-32b')
    check(
        'reviewing its own work, the chat names its own model', label == 'groq (qwen3-32b)', label
    )
    use_settings(
        {
            'order': ['anthropic-cli', 'gemini'],
            'auxiliary': {'provider': 'openai-oauth', 'model': 'gpt-5'},
        }
    )
    offered = main._github_reviewers()
    check(
        'a background plan that keeps its file tools still never reviews',
        'openai-oauth' not in offered,
        offered,
    )
finally:
    main.cfgmod.read_settings, aux_engine.availability, aux_engine._co_binary, main._route_ready = (
        saved
    )

import engine  # noqa: E402

check(
    'the Groq default is not the model Groq retired',
    engine.GROQ_DEFAULT_MODEL != 'llama-3.3-70b-versatile',
)

resonance_src = (SERVER / 'resonance.py').read_text(encoding='utf-8')
check(
    "the rule behind this still holds: text-only takes Claude's gate or the no_tools of an API engine",
    "getattr(head, 'no_tools', False) is True" in resonance_src,
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục')
    raise SystemExit(1)
print('Tất cả xanh.')
