"""The six quality criteria that every independent check of finished work applies (verify_rubric.py, after Harness2).

    python tests/run.py verify_rubric        (no network, no model call)

Three checkers send them: the acceptance check of a Kanban job, the verify agent of a workflow
step (in both runners) and the verify run of a loop. Each one is driven below with a fake
engine, and the prompt it really sent is read back.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-rubric-'))

import pytest  # noqa: E402

import verify_rubric as VR  # noqa: E402
from test_workflow_stop_asks_owner import FAIL, PASS, _drain, _workflow_brain  # noqa: E402

CRITERION_NAMES = [name for name, _ in VR.CRITERIA]


def carries_rubric(text):
    """True when every criterion name and the rule for failing appear in `text`."""
    return all(name in text for name in CRITERION_NAMES) and VR.SHOW_RULE in text


# ---- the rubric text itself ----


def test_criteria_names_and_the_failing_rule():
    assert CRITERION_NAMES == [
        'Delivery',
        'Conformance',
        'Source fidelity',
        'Internal consistency',
        'Operational fitness',
        'Finish',
    ]
    default_block = VR.block()
    assert carries_rubric(default_block) and default_block.startswith('QUALITY CRITERIA')
    assert 'What you cannot check is not a failure' in default_block
    assert VR.block('ALSO CHECK').startswith('ALSO CHECK (check each one):')


def test_rounding_and_moving_figures_do_not_fail_work():
    """Re-adding rounded parts, or re-reading today's sales, must not fail correct work: that
    reruns a step (possibly one that publishes) and ends in a stop for the owner."""
    assert 'rounding' in VR.SHOW_RULE and '99 or 101 percent' in VR.SHOW_RULE
    assert 'live figure' in VR.SHOW_RULE and 'moved after the work read it' in VR.SHOW_RULE
    assert 'in the language of the task' in VR.SHOW_RULE
    assert (
        'fail only' not in VR.LOOP_FULL_NOTE.lower()
    ), 'the full-access note must not override the rubric'
    assert 'not a failure in itself' in VR.LOOP_FULL_NOTE


def test_clipped_report_is_labelled_as_clipped():
    assert VR.clip('short', 10) == 'short'
    clipped = VR.clip('x' * 20, 10)
    assert clipped == 'x' * 10 + '\n' + VR.CUT_NOTE and 'not part of the work' in VR.CUT_NOTE


def test_all_prompt_text_is_plain_english():
    prompt_texts = [
        VR.block(),
        VR.STEP_VERIFIER_ROLE,
        VR.LOOP_VERIFIER_ROLE,
        VR.LOOP_FULL_NOTE,
        VR.LOOP_READ_ONLY_NOTE,
        VR.CUT_NOTE,
        *VR.LOOP_FOCUS.values(),
        *VR.step_verifier('', '', ''),
        VR.step_retry('', '', '', ''),
        VR.loop_verifier('', ''),
    ]
    for text in prompt_texts:
        assert text.isascii(), text
        assert chr(0x2014) not in text and chr(0x2013) not in text  # neither em nor en dash


def test_step_verifier_keeps_agent_and_json_contract():
    system, prompt = VR.step_verifier('AGENT BODY', 'Viết bài về giá', 'Bài viết: giá 120k')
    assert system.startswith('AGENT BODY\n\n') and '"pass"' in system and '"fixes"' in system
    assert 'language of the task' in system
    assert 'ORIGINAL TASK:\nViết bài về giá' in prompt
    assert f'{VR.STEP_RESULT_HEADING}\nBài viết: giá 120k' in prompt
    assert carries_rubric(prompt)


def test_step_retry_includes_feedback_and_trims_old_result():
    retry_prompt = VR.step_retry('TASK', 'x' * 9000, 'tổng sai', 'cộng lại')
    assert (
        retry_prompt.startswith('TASK\n\n')
        and 'x' * 8000 in retry_prompt
        and 'x' * 8001 not in retry_prompt
    )
    assert '- Problem: tổng sai' in retry_prompt and '- To fix: cộng lại' in retry_prompt


@pytest.mark.parametrize(
    'profile,goal,mode,has,lacks',
    [
        (
            'code',
            'custom',
            'auto',
            ['py_compile', 'node --check'],
            [VR.LOOP_READ_ONLY_NOTE, VR.LOOP_FULL_NOTE],
        ),
        ('code', 'custom', 'full', ['py_compile', VR.LOOP_FULL_NOTE], [VR.LOOP_READ_ONLY_NOTE]),
        (
            'files',
            'business',
            'auto',
            ['invents no number', VR.LOOP_READ_ONLY_NOTE],
            [VR.LOOP_FULL_NOTE],
        ),
        ('files', 'brain', 'full', ['citation', VR.LOOP_FULL_NOTE], [VR.LOOP_READ_ONLY_NOTE]),
        ('files', 'anything', 'auto', [VR.LOOP_FOCUS['other'], VR.LOOP_READ_ONLY_NOTE], []),
    ],
)
def test_loop_focus_per_goal_and_permission_level(profile, goal, mode, has, lacks):
    focus = VR.loop_focus(profile, goal, mode)
    assert all(piece in focus for piece in has), focus
    assert not any(piece in focus for piece in lacks), focus


def test_loop_verifier_prompt_shape():
    prompt = VR.loop_verifier('Doanh thu tuần: 12.000.000', 'FOCUS')
    assert (
        'Doanh thu tuần: 12.000.000' in prompt
        and 'This loop: FOCUS.' in prompt
        and carries_rubric(prompt)
    )
    assert '"pass"' in prompt and '"reason"' in prompt


# ---- the checkers that really send it ----


@pytest.mark.parametrize('graph', [False, True])
def test_both_workflow_runners_send_the_rubric_and_the_feedback(tmp_path, monkeypatch, graph):
    main, calls = _workflow_brain(tmp_path, monkeypatch, [FAIL, PASS], graph=graph)
    _drain(main._execute_workflow_raw('brain', 'demo', input='S07', tools=['Read'], mode='auto'))
    verifier_prompts = [prompt for prompt in calls if VR.STEP_RESULT_HEADING in prompt]
    assert len(verifier_prompts) == 2, calls
    assert all(carries_rubric(p) and 'ORIGINAL TASK:' in p for p in verifier_prompts)
    retry_prompts = [prompt for prompt in calls if '# VERIFIER FEEDBACK:' in prompt]
    assert (
        retry_prompts
        and 'trang giá bị timeout' in retry_prompts[0]
        and '- To fix: thêm giá' in retry_prompts[0]
    )


def kanban_feature(brain_dir, state_dir, answer):
    """A TasksFeature wired to fakes; every model query is recorded and answered with `answer`."""
    from tasks import TasksDeps, TasksFeature

    async def no_workflow(*_a, **_k):
        if False:
            yield {}

    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda _b: str(brain_dir),
            atomic_write_text=lambda p, t: None,
            execute_workflow=no_workflow,
            workflows_dir=lambda _b: brain_dir / 'workflows',
            build_system_prompt=lambda _b: '',
            aux_model=lambda: None,
            safe_tools=['Read'],
            state_dir=state_dir,
            report=None,
        )
    )
    sent_prompts = []

    async def recording_query(_cli, prompt):
        sent_prompts.append(prompt)
        return answer, '', []

    feature._query = recording_query
    return feature, sent_prompts


def test_the_kanban_acceptance_checker_sends_the_rubric(tmp_path):
    brain = tmp_path / 'brain'
    brain.mkdir()
    feature, prompts = kanban_feature(
        brain,
        tmp_path / 'state',
        '{"pass": false, "missing": "Internal consistency: the parts add up to 11, not 12"}',
    )
    feature._base_cli = lambda *a, **k: object()
    job = {'intent': 'Báo cáo doanh thu tuần', 'metadata': {'acceptance': ['report.md exists']}}
    passed, why, how = asyncio.run(
        feature._check_acceptance(job, 'Tổng 12, gồm 5 và 6. Đã ghi report.md.')
    )
    first = prompts[0] if prompts else ''
    assert prompts and 'report.md exists' in first and carries_rubric(first)
    assert first.index('ALSO CHECK THE WORK ITSELF') < first.index('WORKER REPORT')
    assert 'in the language of the goal' in first, 'missing is shown to the owner on the card'
    assert VR.CUT_NOTE not in first
    assert (passed, how) == (False, 'ai') and 'Internal consistency' in why

    prompts.clear()
    oversized_report = '| kênh | doanh thu |\n' + '| online | 1.000.000 |\n' * 600
    asyncio.run(feature._check_acceptance(job, oversized_report))
    assert (
        VR.CUT_NOTE in prompts[0]
    ), 'a report over 8000 characters is marked as cut, not as unfinished'


def test_no_criteria_still_means_no_extra_model_call(tmp_path):
    """The rubric only rides along on checks that already happen: a job with no done
    conditions is never checked by a model."""
    feature, prompts = kanban_feature(tmp_path, tmp_path / 'state', '{"pass": true}')
    assert asyncio.run(feature._check_acceptance({'metadata': {}}, 'Done.')) == (True, '', 'none')
    assert not prompts


@pytest.mark.parametrize(
    'mode,note', [('auto', VR.LOOP_READ_ONLY_NOTE), ('full', VR.LOOP_FULL_NOTE)]
)
def test_the_loop_verify_run_sends_the_rubric(tmp_path, mode, note):
    """One real loop round at `auto` and at `full` with a fake engine: the round itself, then
    its read-only verify run."""
    from pathlib import Path
    import self_improve

    brain = tmp_path / 'brain'

    def write_file(path, text):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text, encoding='utf-8')

    loops = self_improve.LoopFeature(
        self_improve.LoopDeps(
            build_system_prompt=lambda b: 'SYS',
            brain_root=lambda b: str(brain),
            aux_model=lambda: None,
            atomic_write_text=write_file,
            project_root=Path('.'),
            state_dir=tmp_path / 'state',
            safe_tools=['Read', 'Write'],
            readonly_tools=['Read', 'Glob', 'Grep', 'LS'],
        )
    )
    prompts = []
    cli_roles = []
    # First the round's answer (with a sum that is off), then the verifier's verdict on it.
    scripted_answers = [
        'Doanh thu tuần 12.000.000, gồm 5.000.000 và 6.000.000.',
        '{"pass": false, "reason": "Internal consistency: 5 + 6 = 11, not 12"}',
    ]

    class ScriptedCli:
        max_wall_s = 0

        def is_available(self):
            return True

        async def query(self, prompt):
            prompts.append(prompt)
            yield {'type': 'final', 'content': scripted_answers.pop(0) if scripted_answers else ''}

    def make_cli(loop, cwd, sysprompt, for_verify=False, **_k):
        cli_roles.append((sysprompt, for_verify))
        return ScriptedCli()

    loops._make_cli = make_cli
    write_file(
        brain / 'Naota' / 'loops' / 'doanh-thu.md',
        f'---\nname: doanh-thu\ngoal: business\nmode: {mode}\nenabled: false\nnotify: false\n---\n'
        'Tổng hợp doanh thu tuần.\n',
    )
    outcome = asyncio.run(loops.run_cycle('brain', 'doanh-thu', 'manual'))
    assert len(prompts) == 2, prompts
    verify_prompt = prompts[1]
    assert cli_roles[1] == (VR.LOOP_VERIFIER_ROLE, True)
    assert carries_rubric(verify_prompt) and 'Doanh thu tuần 12.000.000' in verify_prompt
    assert 'invents no number' in verify_prompt and note in verify_prompt
    assert not outcome.get('ok') and 'Internal consistency' in (outcome.get('verify') or '')
