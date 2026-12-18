"""When a gated Team step is refused, the message must offer a way out that works on this machine.

    python tests/python/test_team_gated_provider_help.py

The official Docker image runs Codex with its sandbox off, so a gated Work step on Codex is turned
down before the engine even starts. The message has to open with what to do next (the runner keeps
only 300 characters, the job list 200), name the assistant, list only providers able to run the
step, and never propose full mode.
"""

from _paths import ROOT, SERVER  # noqa: F401
import contextlib
import localefmt
import team_gate

# Most checks below read the Vietnamese wording; the English text is covered in its own test.
localefmt.dat_ngon_ngu_yeu_cau('vi')

# Prefix added by team_runner `_run_turn` before the job list trims to 200 (agent_jobs `_excerpt`).
RUNNER_PREFIX = 'Trợ lý gặp lỗi khi làm: Không dựng được engine: '
REFUSED_PROVIDERS = (team_gate.CODEX, team_gate.GROK, team_gate.ANTIGRAVITY)
LONGEST_REASON = max(
    (team_gate.provider_support(p, codex_sandbox=None)['reason'] for p in REFUSED_PROVIDERS),
    key=len,
)


@contextlib.contextmanager
def english_screen():
    token = localefmt.dat_ngon_ngu_yeu_cau('en')
    try:
        yield
    finally:
        localefmt.bo_ngon_ngu_yeu_cau(token)


def test_recovery_first_survives_the_cuts():
    message = team_gate.unsupported_text(
        LONGEST_REASON,
        assistant='Trợ lý Marketing Tổng Hợp',
        choices=('Claude Code', 'OpenRouter', 'DeepSeek'),
    )
    assert message.startswith('Bước này chưa chạy.')
    runner_view = message[:300]
    job_list_view = (RUNNER_PREFIX + message)[:200]
    assert 'Thử lại' in runner_view and 'Thử lại' in job_list_view, job_list_view
    assert 'Trợ lý Marketing Tổng Hợp' in job_list_view
    assert 'Claude Code, OpenRouter hoặc DeepSeek' in message
    assert LONGEST_REASON in message


def test_no_full_mode_and_no_fixed_provider_list():
    message = team_gate.unsupported_text('x', choices=('OpenRouter',))
    assert 'Nhóm tự làm hành động ra ngoài' not in message
    assert 'sang OpenRouter rồi' in message and 'Codex' not in message and 'Claude' not in message
    assert 'trợ lý làm bước này' in message


def test_no_connected_choice_sends_to_models():
    message = team_gate.unsupported_text('x')
    assert 'trang Models' in message and 'Thử lại' in message and 'Cộng sự' in message


def test_at_most_three_choices():
    message = team_gate.unsupported_text('x', choices=('A', 'B', 'C', 'D', ''))
    before_reason = message.split('Lý do')[0]
    assert 'A, B hoặc C' in message and 'D' not in before_reason


def test_english_screen():
    with english_screen():
        message = team_gate.unsupported_text(
            'x', assistant='Writer', choices=('Claude Code', 'OpenRouter')
        )
        no_choices = team_gate.unsupported_text('x')
    assert (
        message.startswith('This step did not run.')
        and 'switch Writer to Claude Code or OpenRouter' in message
    ), message
    assert 'Try again' in message and 'Partners page' in message
    assert 'Models page' in no_choices and 'the assistant of this step' in no_choices


def test_gate_contract_unchanged():
    support = team_gate.provider_support
    assert not support(team_gate.CODEX, codex_sandbox=None)['ok']
    assert support(team_gate.CODEX, codex_sandbox='workspace-write')['ok']
    assert support(team_gate.CLAUDE)['ok']
    assert support('openrouter', api_providers=('openrouter',))['ok']
    assert not support(team_gate.GROK)['ok']
    assert not support(team_gate.ANTIGRAVITY)['ok']


def test_official_docker_image_is_the_refused_case():
    dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert 'ENV NAOTA_CODEX_SANDBOX=off' in dockerfile


def test_codex_refusal_names_the_docker_way_out():
    # An owner on Docker with a ChatGPT plan was only told "switch to Claude Code". The reason now
    # names the setting that re-enables the Codex sandbox, in the screen's language, and the docs
    # explain how.
    def codex_reason():
        return team_gate.provider_support(team_gate.CODEX, codex_sandbox=None)['reason']

    vietnamese = codex_reason()
    assert 'NAOTA_CODEX_SANDBOX=auto' in vietnamese and 'Docker' in vietnamese
    with english_screen():
        english = codex_reason()
    assert (
        english.startswith('Codex runs without its own sandbox')
        and 'NAOTA_CODEX_SANDBOX=auto' in english
    )
    for doc in ('docs/16-cau-hinh-env.md', 'docs/en/16-env-configuration.md'):
        assert 'seccomp:unconfined' in (ROOT / doc).read_text(encoding='utf-8'), doc


if __name__ == '__main__':
    for name, test in list(globals().items()):
        if name.startswith('test_') and callable(test):
            test()
            print('ok  ', name)
    print('\nALL OK')
