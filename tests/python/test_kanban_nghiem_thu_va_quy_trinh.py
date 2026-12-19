"""Twelve bugs once found in Kanban acceptance and in workflow runs, each held here so it stays fixed.

- Before Done, Kanban checks the job against its acceptance criteria (one job used to land in
  Done while its own text said "chưa xong").
- The reason shown for a block is the [[NEEDS_INPUT]] line or the verdict, never the disclaimer
  at the bottom (one block read "Đây là duyệt tự động của worker...").
- A parent that gets blocked names the jobs waiting on it (a waiting job once sat in Todo with
  nobody told).
- The "image" capability grants the image tools and nothing else; a workflow step can declare
  its own `tools:`.
- naota_task takes a `route` (wf:<slug> of a workflow that exists) and warns when routing is left
  to chance.
- Workflow verification fails closed, and a step that still fails after its retries ends the run.
- Kanban never starts a switched-off workflow; `status: off`, which YAML reads as False, is off.
- Script reminders do not wait behind the lock used by task reminders.
- Chat threads that were rotated still count as chat on the usage page.

Run on its own with: python tests/python/test_kanban_nghiem_thu_va_quy_trinh.py
"""

from _paths import ROOT  # noqa: E402
import asyncio
import copy
import importlib
import importlib.util
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

import plugins_host
import verify_rubric
import workflow_graph as wg
from tasks import TasksDeps
from tasks import TasksFeature
from tasks import asks_for_input

DONE_VERDICT = '{"pass": true, "missing": ""}'
ROUTED_WORKFLOW = 'quy-trinh-chuan-bai-dang-va-anh'
DISCLAIMER = 'Đây là duyệt tự động của worker, không phải chủ duyệt.'
TASK_PLUGIN_FILE = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'


async def no_workflow_events(*_args, **_kwargs):
    for event in ():
        yield event


def make_feature(tmp_path, reports=None):
    """A TasksFeature on a throwaway brain; every report lands in `reports` when one is given."""
    brain = tmp_path / 'brain'
    brain.mkdir(exist_ok=True)
    brain_dir = str(brain)
    sent = reports if reports is not None else []

    async def collect_report(*args, **kwargs):
        sent.append((args, kwargs))
        return True

    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda _name: brain_dir,
            atomic_write_text=lambda _path, _text: None,
            execute_workflow=no_workflow_events,
            workflows_dir=lambda _name: brain / 'workflows',
            build_system_prompt=lambda _name: '',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep', 'LS'],
            state_dir=tmp_path / 'state',
            report=collect_report,
        )
    )
    return feature, brain


def fake_checker(feature, answer):
    """Make the acceptance checker answer with `answer`: a fixed tuple, or a function of the
    prompt it is given."""

    async def checker_reply(cli, prompt):
        return answer(prompt) if callable(answer) else answer

    feature._base_cli = lambda *a, **k: object()
    feature._query = checker_reply


def worker_reply(text, meta=None):
    async def fixed_result(task):
        return text, '', False, meta or {}

    return fixed_result


def write_metadata(store, task_id, metadata):
    with store._lock:
        store._db.execute(
            'UPDATE tasks SET metadata_json=? WHERE id=?', (json.dumps(metadata), task_id)
        )
        store._db.commit()


def run_task(feature, brain, title, execute, *, intent='x', acceptance=None):
    """Queue a single ready task (optionally with acceptance items), run its worker to the end
    and return the stored row."""
    feature._execute = execute

    async def scenario():
        task_id = feature.store.enqueue(
            feature._ensure(str(brain)), title, intent, capability='files', status='ready'
        )
        if acceptance:
            write_metadata(feature.store, task_id, {'acceptance': acceptance})
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        return feature.store.get_task(task_id)

    return asyncio.run(scenario())


def block_reason(worker_output):
    return TasksFeature._needs_input_reason(worker_output)


# -- the reason a job is shown as blocked --


def test_block_reason_uses_the_marker_line_and_skips_the_disclaimer():
    worker_output = (
        "[[NEEDS_INPUT]] KHÔNG ĐẠT: chữ trên ảnh sai, ghi 'Mẫu S70' thay vì 'Mẫu S07'.\n"
        '## Chi tiết\n- Ảnh gốc thấy: có\n- Ảnh thành phẩm thấy: có\n\n' + DISCLAIMER
    )
    reason = block_reason(worker_output)
    assert 'Mẫu S70' in reason and 'duyệt tự động' not in reason


def test_a_bare_marker_lets_the_verdict_line_be_the_reason():
    worker_output = (
        '[[NEEDS_INPUT]]\n# Duyệt ảnh nháp Mẫu S07\n'
        '**Kết luận: KHÔNG ĐẠT** - sai chữ trên ảnh.\n' + DISCLAIMER
    )
    reason = block_reason(worker_output)
    assert reason.startswith('Kết luận: KHÔNG ĐẠT') and '**' not in reason


def test_without_a_verdict_the_last_line_is_the_reason():
    worker_output = (
        '[[NEEDS_INPUT]]\nTôi đã đọc file A.\nTôi đã đọc file B.\nBonus cộng theo gói nào?'
    )
    assert 'Bonus cộng theo gói nào' in block_reason(worker_output)


def test_the_marker_only_counts_when_it_opens_a_line():
    # A finished job once got blocked because the worker wrote the marker in the middle of a
    # sentence saying it did NOT need one.
    opening_a_line = (
        '[[NEEDS_INPUT]] Thiếu ảnh vuông.',
        'Báo cáo\n- **[[NEEDS_INPUT]]** thiếu ảnh',
        '> [[NEEDS_INPUT]] cần chủ chọn mẫu',
        'Bước 3 xong\n[[NEEDS_INPUT]] Workflow dừng chờ duyệt bước 4',
    )
    merely_mentioned = (
        'Đủ đầu ra theo điều kiện hoàn thành, không cần ghi [[NEEDS_INPUT]].',
        'Theo mục 9, chỉ mở đầu bằng [[NEEDS_INPUT]] khi thiếu đầu ra; ở đây đã đủ.',
        '',
    )
    for text in opening_a_line:
        assert asks_for_input(text)
    for text in merely_mentioned:
        assert not asks_for_input(text)


def test_a_marker_quoted_later_in_a_sentence_is_not_the_reason():
    worker_output = (
        '[[NEEDS_INPUT]] Thiếu ảnh thành phẩm của F10Z.\n'
        'Ghi chú: theo luật thì [[NEEDS_INPUT]] chỉ dùng khi thiếu đầu ra.'
    )
    assert block_reason(worker_output).startswith('Thiếu ảnh thành phẩm')


def test_a_finished_worker_that_only_mentions_the_marker_reaches_done(tmp_path):
    feature, brain = make_feature(tmp_path)
    worker_text = (
        'Đã xem kết quả kiểm chứng 2 ảnh F10Z 8.0 lắp máy và quyết định giữ ảnh 1.\n'
        'Đạt đủ điều kiện hoàn thành nên không cần ghi [[NEEDS_INPUT]].'
    )

    def one_engine_for_both(prompt):
        # The same fake answers the worker run and the acceptance check.
        if 'autonomous worker' in prompt:
            return worker_text, '', []
        return DONE_VERDICT, '', []

    fake_checker(feature, one_engine_for_both)
    task = run_task(
        feature,
        brain,
        'F10Z',
        feature._execute,
        intent='Xem kết quả kiểm chứng và quyết định',
        acceptance=['Có quyết định giữ ảnh nào'],
    )
    assert task['status'] == 'done', (task['status'], task.get('block_reason'))


# -- acceptance is checked before Done --


def test_only_the_opening_lines_can_admit_the_job_is_unfinished():
    assert TasksFeature._admits_unfinished('Chạy thử chưa xong: 3 bước ảnh không chạy được.\n...')
    later_mention = (
        'Đã tạo bài và ảnh vuông.\nĐã kiểm chứng.\nGhi chú: lần thử đầu bước ảnh chưa xong, '
        'lần hai thì được.'
    )
    assert not TasksFeature._admits_unfinished(later_mention)


def test_a_worker_admitting_it_is_unfinished_does_not_reach_done(tmp_path):
    feature, brain = make_feature(tmp_path)
    unfinished = worker_reply(
        'Chạy thử chưa xong. 3 bước ảnh (4-6) không chạy được vì thiếu công cụ ảnh.'
    )
    task = run_task(feature, brain, 'S07', unfinished)
    assert task['status'] == 'blocked', task['status']
    assert 'chưa xong' in (task.get('block_reason') or '')


def test_the_checker_verdict_has_the_last_word(tmp_path):
    feature, brain = make_feature(tmp_path)
    checker_prompts = []

    def reject(prompt):
        checker_prompts.append(prompt)
        return '{"pass": false, "missing": "Không có ảnh vuông nào trong attachments/."}', '', []

    fake_checker(feature, reject)
    task = run_task(
        feature,
        brain,
        'S07b',
        worker_reply('Đã làm xong bài đăng và ảnh.'),
        acceptance=['Có ảnh vuông 1:1 trong attachments/'],
    )
    # After a first miss the task goes back to the worker carrying the checker's reason; it is
    # certainly not Done.
    assert task['status'] == 'ready' and task['status'] != 'done'
    assert 'ảnh vuông' in task['metadata']['qa'][-1]['q']
    first_prompt = checker_prompts[0] if checker_prompts else ''
    assert (
        checker_prompts
        and 'Có ảnh vuông 1:1' in first_prompt
        and 'Đã làm xong bài đăng' in first_prompt
    )


def test_a_passing_check_reaches_done_and_says_who_checked(tmp_path):
    feature, brain = make_feature(tmp_path)
    fake_checker(feature, (DONE_VERDICT, '', []))
    task = run_task(
        feature,
        brain,
        'S07c',
        worker_reply('Đã làm xong.', {'provider': 't'}),
        acceptance=['file a.md có'],
    )
    assert task['status'] == 'done'
    assert task['metadata'].get('acceptance_check') == 'ai'


def test_a_checker_that_cannot_start_neither_reruns_nor_blocks_the_job(tmp_path):
    feature, brain = make_feature(tmp_path)
    fake_checker(feature, ('', 'Engine chưa sẵn sàng', []))
    task = run_task(
        feature, brain, 'S07d', worker_reply('Đã làm xong.'), acceptance=['file a.md có']
    )
    assert task['status'] == 'done'
    assert task['metadata'].get('acceptance_check') == 'unverified'


# -- jobs that wait on a blocked parent --


def test_a_blocked_parent_lists_the_jobs_waiting_for_it(tmp_path):
    sent = []
    feature, brain = make_feature(tmp_path, sent)
    brain_key = feature._ensure(str(brain))
    parent = feature.store.enqueue(brain_key, 'Duyệt ảnh', 'x', capability='files', status='ready')
    feature.store.enqueue(
        brain_key, 'Bóc lỗi', 'y', deps=[parent], capability='files', status='todo'
    )
    assert [task['title'] for task in feature.store.waiting_on(parent)] == ['Bóc lỗi']

    blocked_parent = {
        'id': parent,
        'title': 'Duyệt ảnh',
        'chat_id': 'web:s',
        'block_reason': 'KHÔNG ĐẠT',
    }

    async def block_then_send():
        await feature._gom_bao(blocked_parent)
        await feature._xa_bao('web:s')

    asyncio.run(block_then_send())
    positional, _keywords = sent[-1]
    message = positional[1]
    assert 'Bóc lỗi' in message and 'KHÔNG ĐẠT' in message


# -- the image capability --


def test_the_image_capability_grants_the_image_tools_and_nothing_more(tmp_path):
    feature, _brain = make_feature(tmp_path)
    lane = {'capability': 'image', 'execution_mode': 'auto'}
    tools, mode, disallowed = feature._lane_tools(lane)
    assert 'mcp__naota-plugins__naota_generate_image' in tools
    assert 'mcp__naota-plugins__naota_describe_image' in tools
    assert not any('fb_' in tool or 'zalo' in tool for tool in tools)
    assert 'Bash' in disallowed and mode == 'auto'
    assert plugins_host.granted_plugin_tools(tools) == {
        'naota_generate_image',
        'naota_describe_image',
    }


def test_the_title_guess_finds_pictures_but_not_anh_huong(tmp_path):
    feature, _brain = make_feature(tmp_path)

    def guessed_capability(title):
        return feature._heuristic_spec({'title': title})['capability']

    assert guessed_capability('Tạo ảnh vuông cho bài S07') == 'image'
    # In "ảnh hưởng" the word means influence, there is no picture.
    assert guessed_capability('Ghi chú ảnh hưởng của giá') == 'files'


def test_grant_patterns_drop_names_that_are_not_tool_names():
    granted = plugins_host.grant_patterns(['naota_generate_image', 'Bash', 'x;rm', ''])
    assert granted == [
        'mcp__naota-plugins__naota_generate_image',
        'mcp__naota__naota_generate_image',
    ]


# -- workflow helpers --

YAML_STATUSES = (
    ({'status': False}, 'off'),  # `status: off` written without quotes
    ({'status': True}, 'active'),  # `status: on`
    ({'status': 'active'}, 'active'),
    ({'status': 'off'}, 'off'),
    ({}, 'off'),
)


def test_workflow_status_understands_yaml_booleans():
    for frontmatter, expected in YAML_STATUSES:
        assert wg.workflow_status(frontmatter) == expected


def test_step_tools_are_read_from_a_list_or_a_string():
    repeated = ['naota_generate_image', 'naota_generate_image', 'x y']
    assert wg.step_tools({'tools': repeated}) == ('naota_generate_image',)
    assert wg.step_tools({'tools': 'WebFetch, naota_describe_image'}) == (
        'WebFetch',
        'naota_describe_image',
    )
    assert wg.step_tools({}) == ()
    steps = [
        {'agent': 'a', 'task': 't', 'tools': ['naota_generate_image']},
        {'agent': 'b', 'task': 't'},
    ]
    graph = wg.compile_legacy_workflow({'steps': steps}, 'demo')
    assert graph.nodes[0].metadata.get('tools') == ['naota_generate_image']
    assert 'tools' not in graph.nodes[1].metadata


# -- naota_task with a route --


def load_task_plugin():
    spec = importlib.util.spec_from_file_location('naota_task_plugin_t', TASK_PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_workflow(folder, slug, name, status):
    frontmatter = f'---\nname: {name}\nstatus: {status}\nsteps: []\n---\n'
    (folder / f'{slug}.md').write_text(frontmatter, encoding='utf-8')


def test_naota_task_accepts_and_checks_a_route(tmp_path, monkeypatch):
    plugin = load_task_plugin()
    feature, brain = make_feature(tmp_path)
    workflows = brain / 'workflows'
    workflows.mkdir()
    write_workflow(workflows, ROUTED_WORKFLOW, 'Quy trình chuẩn bài đăng và ảnh', 'active')
    write_workflow(workflows, 'ban-nhap', 'Bản nháp', 'off')
    monkeypatch.setattr(importlib.import_module('tasks'), 'current', lambda: feature)
    plugin_context = SimpleNamespace(vault_root=str(brain))

    def add(title, route=None):
        args = {'title': title, 'chat_id': 'web:s'}
        if route:
            args['route'] = route
        return plugin._them(args, plugin_context)

    # A route to a workflow that does not exist is refused, and the real one is offered.
    reply = add('Chạy S07', 'wf:khong-co')
    assert reply.startswith('ERROR') and ROUTED_WORKFLOW in reply

    reply = add('Chạy S07', 'wf:' + ROUTED_WORKFLOW)
    assert 'Chạy quy trình: wf:quy-trinh-chuan-bai-dang-va-anh' in reply
    task_id = reply.split('Mã việc: ')[1].split('\n')[0]
    assert feature.store.get_task(task_id)['route'] == 'wf:quy-trinh-chuan-bai-dang-va-anh'

    assert 'đang TẮT' in add('Chạy nháp', 'wf:ban-nhap')

    # No route given, yet the title names a workflow: the reply warns and points to it.
    reply = add('S07 theo Quy trình chuẩn bài đăng và ảnh')
    assert 'CẢNH BÁO' in reply and 'wf:quy-trinh-chuan-bai-dang-va-anh' in reply


def test_a_workflow_stopping_for_input_blocks_the_kanban_job_for_input(tmp_path):
    async def workflow_waiting_for_input(
        brain_root, slug, intent, tools, source='other', mode=None
    ):
        assert mode == 'auto'
        yield {'type': 'error', 'needs_input': True, 'content': 'Bước 2 chưa qua kiểm chứng'}

    feature, brain = make_feature(tmp_path)
    feature.deps.execute_workflow = workflow_waiting_for_input
    routed_task = {
        'route': 'wf:demo',
        'intent': 'x',
        'brain_root': str(brain),
        'capability': 'files',
        'execution_mode': 'auto',
    }
    output, error, needs_input, _ = asyncio.run(feature._execute(routed_task))
    assert needs_input and not error and 'Bước 2 chưa qua kiểm chứng' in output


# -- the workflow runner inside main --

ERROR_AFTER = '__ERROR_AFTER__'
AGENT_SLUGS = ('writer', 'checker', 'poster')


def demo_workflow_text(status, step_extra):
    return (
        '---\ntype: workflow\nname: Demo\nslug: demo\nstatus: ' + status + '\nsteps:\n'
        "  - agent: writer\n    task: 'Viết {{input}}'\n    verify_agent: checker\n"
        '    max_retries: 1\n' + step_extra + "  - agent: poster\n    task: 'Đăng {{prev}}'\n---\n"
    )


def demo_brain(tmp_path, monkeypatch, verifier_answers, status='active', step_extra=''):
    """Set up a brain whose workflow `demo` runs writer (checked by checker) then poster, with a
    fake engine in place of the real one.

    Verification prompts are answered from `verifier_answers` in order: '__ERROR__' yields only an
    engine error, '__ERROR_AFTER__<text>' yields <text> followed by an error. Any other prompt gets
    'KQ(<n>)'. Returns (main, prompts seen, engines built).
    """
    main = importlib.import_module('main')
    brain = tmp_path / 'brain'
    workflows = brain / 'workflows'
    agents = brain / 'agents'
    workflows.mkdir(parents=True)
    agents.mkdir(parents=True)
    (workflows / 'demo.md').write_text(demo_workflow_text(status, step_extra), encoding='utf-8')
    for slug in AGENT_SLUGS:
        agent_text = (
            f'---\ntype: agent\nname: {slug}\nslug: {slug}\nrole: r\nskills: []\n---\nthân\n'
        )
        (agents / f'{slug}.md').write_text(agent_text, encoding='utf-8')
    prompts = []
    engines = []
    queued_answers = list(verifier_answers)

    class FakeEngine:
        def __init__(self, **kw):
            self.model = None
            self.kw = kw
            engines.append(self)

        async def query(self, prompt):
            prompts.append(prompt)
            if verify_rubric.STEP_RESULT_HEADING not in prompt:
                yield {'type': 'final', 'content': f'KQ({len(prompts)})'}
                return
            answer = queued_answers.pop(0) if queued_answers else ''
            if answer == '__ERROR__':
                yield {'type': 'error', 'content': 'engine chết'}
                return
            if answer.startswith(ERROR_AFTER):
                yield {'type': 'final', 'content': answer[len(ERROR_AFTER) :]}
                yield {'type': 'error', 'content': 'engine chết'}
                return
            yield {'type': 'final', 'content': answer}

    replacements = {
        'claude_engine': lambda **kw: FakeEngine(**kw),
        '_brain_root': lambda _name: str(brain),
        '_workflows_dir': lambda _name: workflows,
        '_agents_dir': lambda _name: agents,
        '_agent_memory': lambda _name, _slug: '',
        '_log_agent_run': lambda *a, **k: None,
    }
    for attribute, value in replacements.items():
        monkeypatch.setattr(main, attribute, value)
    monkeypatch.setattr(main.system_sync, 'ensure_synced', lambda *a, **k: None)
    monkeypatch.setattr(main.system_sync, 'mirror_skills', lambda *a, **k: None)
    default_settings = main.cfgmod._DEFAULT
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: copy.deepcopy(default_settings))
    return main, prompts, engines


def collect(async_events):
    async def drain():
        return [event async for event in async_events]

    return asyncio.run(drain())


def run_demo(main, **kwargs):
    return collect(main._execute_workflow_raw('brain', 'demo', **kwargs))


def of_type(events, kind):
    return [event for event in events if event['type'] == kind]


def event_types(events):
    return [event['type'] for event in events]


def posting_started(prompts):
    return any(prompt.startswith('Đăng') for prompt in prompts)


def all_verdicts_failed(events):
    verdicts = of_type(events, 'step_verify_result')
    return bool(verdicts) and all(verdict['passed'] is False for verdict in verdicts)


def test_verdict_parsing_fails_closed():
    main = importlib.import_module('main')

    def passed(*args):
        return main._workflow_verdict(*args)[0]

    assert passed('{"pass": true, "reason": "ok"}') is True
    assert passed('{"pass": "false"}') is False
    # An engine error is never a pass, no matter what the text claims.
    for text in (
        '',
        '{"pass": true, "reason": "ok"}',
        'CỔNG NỘI DUNG: ĐẠT',
        'PASS',
        '{"pass": true',
    ):
        assert passed(text, 'engine chết') is False
    assert passed('Tôi thấy bài ổn.') is False
    assert passed('CỔNG NỘI DUNG: CHƯA ĐẠT - thiếu giá') is False
    assert passed('CỔNG NỘI DUNG: ĐẠT') is True


def test_a_step_failing_after_its_retries_ends_the_run(tmp_path, monkeypatch):
    rejection = '{"pass": false, "reason": "thiếu giá", "fixes": "thêm giá"}'
    main, prompts, _ = demo_brain(tmp_path, monkeypatch, [rejection, rejection])
    events = run_demo(main, input='S07')
    assert 'done' not in event_types(events)
    final_error = of_type(events, 'error')[-1]
    assert final_error.get('needs_input') and 'thiếu giá' in final_error['content']
    assert not posting_started(prompts), 'bước sau không được chạy'


def test_an_engine_error_while_verifying_is_no_pass(tmp_path, monkeypatch):
    main, _prompts, _ = demo_brain(tmp_path, monkeypatch, ['__ERROR__', '__ERROR__'])
    events = run_demo(main, input='S07')
    assert 'done' not in event_types(events)
    assert all_verdicts_failed(events)


PASS_THEN_ERROR = ['__ERROR_AFTER__{"pass": true, "reason": "ok"}', '__ERROR_AFTER__ĐẠT']


@pytest.mark.parametrize('answer', PASS_THEN_ERROR)
def test_a_pass_followed_by_an_engine_error_fails_in_the_legacy_runner(
    tmp_path, monkeypatch, answer
):
    main, prompts, _ = demo_brain(tmp_path, monkeypatch, [answer, answer])
    events = run_demo(main, input='S07')
    assert 'done' not in event_types(events)
    assert all_verdicts_failed(events)
    assert not posting_started(prompts), 'bước sau không được chạy'


@pytest.mark.parametrize('answer', PASS_THEN_ERROR)
def test_a_pass_followed_by_an_engine_error_fails_in_the_graph_runner(
    tmp_path, monkeypatch, answer
):
    main, _prompts, _engines = demo_brain(tmp_path, monkeypatch, [answer, answer])
    node = SimpleNamespace(
        id='n1',
        kind='model_step',
        agent='writer',
        verify_agent='checker',
        max_retries=1,
        metadata={'legacy_index': 0},
    )
    events = []

    async def sink(event):
        events.append(event)

    def make_engine(sysprompt, model=None, provider='', extra_tools=()):
        return main.claude_engine()

    def resolve_agent(slug, surface=None):
        return slug, 'thân', 'claude-sonnet-4', 'anthropic-cli'

    step = main._run_workflow_step(
        node, 'viết bài', make_engine, resolve_agent, sink, session_id='s1'
    )
    result = asyncio.run(step)
    assert result['verified'] is False and result['error'] and not result['output']
    assert all_verdicts_failed(events)
    assert of_type(events, 'step_error')


def test_a_passing_verification_carries_on(tmp_path, monkeypatch):
    main, _prompts, _ = demo_brain(tmp_path, monkeypatch, ['{"pass": true, "reason": "ok"}'])
    assert run_demo(main, input='S07')[-1]['type'] == 'done'


def test_kanban_does_not_start_a_switched_off_workflow(tmp_path, monkeypatch):
    # Unquoted `off` is what YAML turns into False.
    main, prompts, _ = demo_brain(tmp_path, monkeypatch, [], status='off')
    events = collect(main.execute_workflow('brain', 'demo', input='x', source='kanban'))
    assert len(events) == 1 and events[0]['type'] == 'error' and events[0].get('needs_input')
    assert not prompts


def test_declared_step_tools_reach_a_gated_run(tmp_path, monkeypatch):
    main, _prompts, engines = demo_brain(
        tmp_path,
        monkeypatch,
        ['{"pass": true}'],
        step_extra='    tools: [naota_generate_image, WebSearch, Bash]\n',
    )
    run_demo(main, input='x', tools=['Read', 'Write'], mode='auto')
    writer = engines[0]
    allowed = writer.kw['allowed_tools']
    assert 'mcp__naota-plugins__naota_generate_image' in allowed and 'WebSearch' in allowed
    assert 'Bash' not in allowed and 'Bash' in writer.disallowed_tools
    assert 'WebSearch' not in writer.disallowed_tools
    assert getattr(writer, 'naota_mode', None) == 'auto'
    # The tools belong to the step that declared them; checker and poster get none.
    for later_engine in engines[1:]:
        assert not any('naota-plugins' in tool for tool in later_engine.kw['allowed_tools'])


# -- reminders --


def test_script_reminders_have_their_own_lock():
    reminders = importlib.import_module('reminders')
    feature = reminders.RemindersFeature.__new__(reminders.RemindersFeature)
    feature.lock = asyncio.Lock()
    feature.script_lock = asyncio.Lock()
    assert feature._khoa('script') is feature.script_lock
    assert feature._khoa('task') is feature.lock


# -- the usage page --


def test_the_resume_marker_matches_what_compaction_writes():
    compaction = importlib.import_module('compaction')
    usage_index = importlib.import_module('usage_index')
    prompt = compaction.bootstrap_prompt([{'role': 'user', 'content': 'chào'}], 'hỏi tiếp')
    assert prompt.startswith(usage_index.CHAT_RESUME_MARKER)


CHAT_DB_SETUP = (
    'CREATE TABLE sessions(id TEXT, cli_session_id TEXT)',
    'CREATE TABLE cli_session_history(cli_session_id TEXT PRIMARY KEY, session_id TEXT, bound_at REAL)',
    "INSERT INTO sessions VALUES('conv', 'thread-3')",
    "INSERT INTO cli_session_history VALUES('thread-1', 'conv', 1)",
)


def test_rotated_chat_threads_still_count_as_chat(tmp_path, monkeypatch):
    usage_index = importlib.import_module('usage_index')
    db_path = tmp_path / 'conversations.db'
    with closing(sqlite3.connect(db_path)) as connection:
        for statement in CHAT_DB_SETUP:
            connection.execute(statement)
        connection.commit()
    monkeypatch.setattr(usage_index, '_conversations_db', lambda: db_path)
    assert usage_index._chat_sessions() == {'thread-3', 'thread-1'}

    resumed_turn = {
        'type': 'user',
        'sessionId': 'thread-2',
        'message': {'content': usage_index.CHAT_RESUME_MARKER + '\nlịch sử...'},
    }
    assert usage_index._mo_dau_khoi_phuc(resumed_turn)
    assert not usage_index._mo_dau_khoi_phuc({'type': 'user', 'message': {'content': 'chào'}})


def test_the_session_store_keeps_each_thread_once(tmp_path):
    sessions = importlib.import_module('sessions')
    db_path = tmp_path / 'c.db'
    store = sessions.SessionStore(db_path)
    session_id = store.create_session(title='t', brain='brain')
    for thread in ('a', 'b', 'a'):
        store.set_cli_session_id(session_id, thread)
    rows = (
        sqlite3.connect(db_path)
        .execute('SELECT cli_session_id FROM cli_session_history ORDER BY bound_at')
        .fetchall()
    )
    assert [row[0] for row in rows] == ['a', 'b']


if __name__ == '__main__':
    import sys

    sys.exit(pytest.main([__file__, '-q']))
