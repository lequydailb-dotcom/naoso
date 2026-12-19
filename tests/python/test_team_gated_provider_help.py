"""A refused gated Team step must tell the owner how to get unstuck on this very machine.

    python tests/python/test_team_gated_provider_help.py

Background: the official Docker image starts Codex with its sandbox switched off, so a gated Work
step on Codex is rejected before any engine runs. The text shown then must lead with the next
move (the runner only keeps 300 characters and the job list 200), say which assistant to change,
suggest only providers that can actually run the step, and never suggest full mode.
"""

from _paths import ROOT, SERVER  # noqa: F401
import contextlib
import localefmt
import team_gate

# The default screen language here is Vietnamese; English gets its own case further down.
localefmt.dat_ngon_ngu_yeu_cau('vi')

# What team_runner `_run_turn` puts in front of the message; agent_jobs `_excerpt` then cuts to 200.
JOB_LIST_PREFIX = 'Trợ lý gặp lỗi khi làm: Không dựng được engine: '
RUNNER_KEEPS = 300
JOB_LIST_KEEPS = 200


def refusal_reason(provider):
    return team_gate.provider_support(provider, codex_sandbox=None)['reason']


def accepted(provider, **options):
    return team_gate.provider_support(provider, **options)['ok']


# The worst case for the cuts is the wordiest refusal among the providers that get turned down.
WORDIEST_REASON = max(
    (refusal_reason(p) for p in (team_gate.CODEX, team_gate.GROK, team_gate.ANTIGRAVITY)),
    key=len,
)


@contextlib.contextmanager
def screen_in_english():
    """Switch the request language to English for the body of a `with` block."""
    previous = localefmt.dat_ngon_ngu_yeu_cau('en')
    try:
        yield
    finally:
        localefmt.bo_ngon_ngu_yeu_cau(previous)


def test_next_step_is_still_visible_after_trimming():
    text = team_gate.unsupported_text(
        WORDIEST_REASON,
        assistant='Trợ lý Marketing Tổng Hợp',
        choices=('Claude Code', 'OpenRouter', 'DeepSeek'),
    )
    assert text.startswith('Bước này chưa chạy.')
    in_runner = text[:RUNNER_KEEPS]
    in_job_list = (JOB_LIST_PREFIX + text)[:JOB_LIST_KEEPS]
    assert 'Thử lại' in in_runner and 'Thử lại' in in_job_list, in_job_list
    assert 'Trợ lý Marketing Tổng Hợp' in in_job_list
    assert 'Claude Code, OpenRouter hoặc DeepSeek' in text
    assert WORDIEST_REASON in text


def test_suggests_only_the_given_providers_and_never_full_mode():
    text = team_gate.unsupported_text('x', choices=('OpenRouter',))
    assert 'Nhóm tự làm hành động ra ngoài' not in text
    assert 'sang OpenRouter rồi' in text and 'Codex' not in text and 'Claude' not in text
    assert 'trợ lý làm bước này' in text


def test_without_choices_points_to_models_page():
    text = team_gate.unsupported_text('x')
    assert 'trang Models' in text and 'Thử lại' in text and 'Cộng sự' in text


def test_lists_three_providers_at_most():
    text = team_gate.unsupported_text('x', choices=('A', 'B', 'C', 'D', ''))
    advice = text.split('Lý do')[0]
    assert 'A, B hoặc C' in text and 'D' not in advice


def test_english_wording():
    with screen_in_english():
        with_choices = team_gate.unsupported_text(
            'x', assistant='Writer', choices=('Claude Code', 'OpenRouter')
        )
        bare = team_gate.unsupported_text('x')
    assert (
        with_choices.startswith('This step did not run.')
        and 'switch Writer to Claude Code or OpenRouter' in with_choices
    ), with_choices
    assert 'Try again' in with_choices and 'Partners page' in with_choices
    assert 'Models page' in bare and 'the assistant of this step' in bare


def test_which_providers_the_gate_accepts():
    assert not accepted(team_gate.CODEX, codex_sandbox=None)
    assert accepted(team_gate.CODEX, codex_sandbox='workspace-write')
    assert accepted(team_gate.CLAUDE)
    assert accepted('openrouter', api_providers=('openrouter',))
    assert not accepted(team_gate.GROK)
    assert not accepted(team_gate.ANTIGRAVITY)


def test_docker_image_turns_the_codex_sandbox_off():
    assert 'ENV NAOTA_CODEX_SANDBOX=off' in (ROOT / 'Dockerfile').read_text(encoding='utf-8')


def test_codex_reason_explains_the_docker_fix():
    # A Docker owner on a ChatGPT plan used to hear only "switch to Claude Code". Now the reason
    # names the setting that brings the Codex sandbox back, in the screen language, and both
    # configuration docs show how to allow it.
    in_vietnamese = refusal_reason(team_gate.CODEX)
    assert 'NAOTA_CODEX_SANDBOX=auto' in in_vietnamese and 'Docker' in in_vietnamese
    with screen_in_english():
        in_english = refusal_reason(team_gate.CODEX)
    assert (
        in_english.startswith('Codex runs without its own sandbox')
        and 'NAOTA_CODEX_SANDBOX=auto' in in_english
    )
    for doc in ('docs/16-cau-hinh-env.md', 'docs/en/16-env-configuration.md'):
        assert 'seccomp:unconfined' in (ROOT / doc).read_text(encoding='utf-8'), doc


if __name__ == '__main__':
    for name, case in list(globals().items()):
        if name.startswith('test_') and callable(case):
            case()
            print('ok  ', name)
    print('\nALL OK')
