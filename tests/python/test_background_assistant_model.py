"""A reminder or loop created in an assistant's chat runs on that assistant's model and effort.

    python tests/run.py background_assistant_model        (no network, no model call)

A Kanban job handed to an assistant already ran on the assistant's model at its level
(`main._agent_job_spec` plus `main._aux_swap_spec`). A reminder or loop made in that assistant's
chat already ran AS the assistant (its prompt, memory and rules) but still on the background
model. It now goes the same way. The loop's independent verification still runs on the background
model, and an assistant that no longer exists, or one left on "Default" with no level of its own,
stays on the background model as before."""

import _paths  # noqa: F401  (adds server/ to sys.path)
import asyncio
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-bg-assistant-'))

import pytest  # noqa: E402

import reminders  # noqa: E402
import self_improve  # noqa: E402
import verify_rubric  # noqa: E402

MINH_SPEC = {'provider': 'openai-oauth', 'model': 'gpt-5.5', 'reasoning': 'low'}
KNOWN_ASSISTANTS = ('minh', 'lan')


class StubEngine:
    """Answers a verifier prompt with a pass, anything else with a short report."""

    max_wall_s = 0
    model = None

    def __init__(self, system_prompt='', **_options):
        self.system_prompt = system_prompt
        self.via = None

    def is_available(self):
        return True

    async def query(self, prompt):
        is_verifier = verify_rubric.LOOP_VERIFIER_ROLE in (self.system_prompt or '')
        answer = '{"pass": true, "reason": "ok"}' if is_verifier else 'Đã đăng 1 video.'
        yield {'type': 'final', 'content': answer}


def write_text(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def assistant_prompt(brain, agent_slug):
    if agent_slug not in KNOWN_ASSISTANTS:
        raise FileNotFoundError(agent_slug)
    return f'SYS-AGENT {agent_slug}'


def keep_output(brain, slug, task, output):
    return output


class RoutingLog:
    """Notes which background router each run went through.

    `aux_swap` is the plain background model; `aux_swap_spec` puts an explicit first link in front.
    Only "minh" has a model of its own here."""

    def __init__(self):
        self.background = []
        self.assistant = []
        self.lookups = []

    def agent_job_spec(self, brain, agent_slug):
        self.lookups.append(agent_slug)
        return dict(MINH_SPEC) if agent_slug == 'minh' else None

    def aux_swap(self, engine_cli, mode=None, tag=None):
        self.background.append((mode, tag))
        engine_cli.via = 'background'
        return engine_cli

    def aux_swap_spec(self, engine_cli, mode, tag, spec):
        self.assistant.append((mode, tag, spec))
        engine_cli.via = 'assistant'
        return engine_cli


@pytest.fixture
def stub_engines(monkeypatch):
    for module in (reminders, self_improve):
        monkeypatch.setattr(module, 'claude_engine', StubEngine)


# ---- reminders ----
def reminder_feature(brain_dir, log, with_assistant_helpers=True):
    async def send_telegram(chat_id, text, **_options):
        return True, ''

    helpers = {}
    if with_assistant_helpers:
        helpers = {'agent_job_spec': log.agent_job_spec, 'aux_swap_spec': log.aux_swap_spec}
    deps = reminders.RemindersDeps(
        brain_root=lambda _b: str(brain_dir),
        atomic_write_text=write_text,
        send_telegram=send_telegram,
        build_system_prompt=lambda _b: 'SYS-NAOTA',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [str(brain_dir)],
        build_agent_prompt=assistant_prompt,
        finish_agent_run=keep_output,
        aux_swap=log.aux_swap,
        **helpers,
    )
    return reminders.RemindersFeature(deps)


def run_reminder(feature, brain_dir, text, level, agent=None):
    options = {'agent': agent} if agent is not None else {}
    return asyncio.run(feature._run_task(str(brain_dir), text, level, **options))


@pytest.mark.parametrize('level', ['suggest', 'auto', 'full'])
def test_an_assistants_reminder_uses_its_model_and_effort(tmp_path, stub_engines, level):
    log = RoutingLog()
    out, err = run_reminder(reminder_feature(tmp_path, log), tmp_path, 'Đăng video.', level, 'minh')
    assert out and not err
    assert log.assistant == [(level, 'reminder', MINH_SPEC)], log.assistant
    assert log.background == [], "the assistant's own run does not use the background model"


def test_reminders_without_an_assistant_model_stay_on_the_background_model(tmp_path, stub_engines):
    log = RoutingLog()
    feature = reminder_feature(tmp_path, log)
    run_reminder(feature, tmp_path, 'Đăng video.', 'full', 'lan')
    run_reminder(feature, tmp_path, 'Đăng video.', 'full', 'gone')
    run_reminder(feature, tmp_path, 'Nhắc gọi khách.', 'full')
    assert log.assistant == []
    assert log.background == [('full', 'reminder')] * 3
    assert log.lookups == ['lan'], 'a deleted assistant or a plain reminder never looks up a model'


def test_older_reminder_deps_without_the_helpers_take_the_old_path(tmp_path, stub_engines):
    log = RoutingLog()
    feature = reminder_feature(tmp_path, log, with_assistant_helpers=False)
    run_reminder(feature, tmp_path, 'Đăng video.', 'full', 'minh')
    assert log.background == [('full', 'reminder')]
    assert log.assistant == []


# ---- loops ----
def loop_feature(brain_dir, log):
    deps = self_improve.LoopDeps(
        build_system_prompt=lambda b: 'SYS-NAOTA',
        brain_root=lambda b: str(brain_dir),
        aux_model=lambda: None,
        atomic_write_text=write_text,
        project_root=Path('.'),
        state_dir=brain_dir / 'state',
        safe_tools=['Read', 'Write'],
        readonly_tools=['Read'],
        build_agent_prompt=assistant_prompt,
        finish_agent_run=keep_output,
        aux_swap=log.aux_swap,
        agent_job_spec=log.agent_job_spec,
        aux_swap_spec=log.aux_swap_spec,
    )
    return self_improve.LoopFeature(deps)


def write_loop(brain_dir, slug, mode, agent):
    loops_dir = brain_dir / 'Naota' / 'loops'
    loops_dir.mkdir(parents=True, exist_ok=True)
    frontmatter = f'---\nname: Video\ngoal: custom\nmode: {mode}\nenabled: false\n'
    if agent:
        frontmatter += f'agent: {agent}\n'
    (loops_dir / f'{slug}.md').write_text(frontmatter + '---\nĐăng một video.\n', encoding='utf-8')


def run_loop(feature, slug):
    return asyncio.run(feature.run_cycle('brain', slug, 'manual'))


@pytest.mark.parametrize('mode', ['auto', 'full'])
def test_an_assistants_loop_uses_its_model_while_verification_stays_in_background(
    tmp_path, stub_engines, mode
):
    log = RoutingLog()
    feature = loop_feature(tmp_path, log)
    write_loop(tmp_path, 'video', mode, 'minh')
    result = run_loop(feature, 'video')
    assert result.get('ok'), result
    verdict = result.get('verify') or ''
    assert verdict.startswith('✓'), 'the verify run was recognised and its verdict read'
    assert log.assistant == [(mode, 'loop', MINH_SPEC)], log.assistant
    assert log.background == [
        ('suggest', 'loop')
    ], 'verification runs on the background model, read-only'


def test_loops_without_an_assistant_model_stay_on_the_background_model(tmp_path, stub_engines):
    log = RoutingLog()
    feature = loop_feature(tmp_path, log)
    write_loop(tmp_path, 'plain', 'suggest', '')
    write_loop(tmp_path, 'lan', 'suggest', 'lan')
    run_loop(feature, 'plain')
    run_loop(feature, 'lan')
    assert log.assistant == []
    assert log.background == [('suggest', 'loop')] * 2


# ---- the wiring in main.py ----
def test_main_hands_reminders_and_loops_the_assistant_helpers(monkeypatch):
    import main

    lookups = []

    def record_lookup(root, agent_slug, agent_key=None, tag='kanban'):
        lookups.append((root, agent_slug, agent_key, tag))
        return dict(MINH_SPEC)

    monkeypatch.setattr(main, '_agent_job_spec', record_lookup)
    assert main.reminders_feature.deps.agent_job_spec('b', 'minh') == MINH_SPEC
    assert main.loop_feature.deps.agent_job_spec('b', 'minh') == MINH_SPEC
    assert lookups == [('b', 'minh', None, 'reminder'), ('b', 'minh', None, 'loop')]
    for feature in (main.reminders_feature, main.loop_feature, main.tasks_feature):
        assert feature.deps.aux_swap_spec is main._aux_swap_spec


def test_a_default_model_assistant_reads_the_background_model_for_its_job_type(
    monkeypatch, tmp_path
):
    import main

    agents_dir = tmp_path / 'agents'
    agents_dir.mkdir()
    (agents_dir / 'lan.md').write_text(
        '---\nname: Lan\nrole: r\nreasoning: high\n---\nBạn là Lan.\n', encoding='utf-8'
    )
    tags_read = []

    def read_background_spec(settings=None, tag=None):
        tags_read.append(tag)
        return {'provider': 'anthropic-cli', 'model': ''}

    monkeypatch.setattr(main, '_agent_persona', lambda root, agent_slug, key=None: 'persona')
    monkeypatch.setattr(
        main, '_agent_md_path', lambda root, agent_slug: agents_dir / f'{agent_slug}.md'
    )
    monkeypatch.setattr(main.aux_engine, 'read_spec', read_background_spec)
    assert main._agent_job_spec(str(tmp_path), 'lan', tag='reminder')['reasoning'] == 'high'
    assert main._agent_job_spec(str(tmp_path), 'lan')['reasoning'] == 'high'
    assert tags_read == ['reminder', 'kanban']


if __name__ == '__main__':
    import sys

    sys.exit(pytest.main([__file__, '-q']))
