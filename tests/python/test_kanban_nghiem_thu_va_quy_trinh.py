"""Twelve regressions in Kanban acceptance and workflow running, pinned so they stay fixed.

- Kanban checks the acceptance criteria before Done (a job once reached Done while saying
  "chưa xong").
- The block reason is the [[NEEDS_INPUT]] line or the verdict, never the closing disclaimer
  (it once read "Đây là duyệt tự động của worker...").
- A blocked parent names the jobs waiting on it (one waiting job once sat in Todo unannounced).
- Capability "image" grants exactly the image tools, and a workflow step may declare `tools:`.
- naota_task accepts `route` (wf:<slug> of an existing workflow) and warns when routing is auto.
- Workflow verification fails closed, and a step still failing after its retries stops the run.
- A switched off workflow is not run from Kanban; `status: off` (YAML False) counts as off.
- Script reminders do not queue behind the task mode lock.
- Rotated chat threads still count as chat on the usage page.

    python tests/python/test_kanban_nghiem_thu_va_quy_trinh.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

import plugins_host
import verify_rubric
import workflow_graph as wg
from task_store import TaskStore
from tasks import TasksDeps, TasksFeature

DONE_VERDICT = '{"pass": true, "missing": ""}'
ROUTED_WORKFLOW = 'quy-trinh-chuan-bai-dang-va-anh'
DISCLAIMER = 'Đây là duyệt tự động của worker, không phải chủ duyệt.'


async def _no_workflow(*_a, **_k):
    if False:
        yield {}


def make_feature(tmp_path, reports=None):
    """A TasksFeature on a scratch brain. Reports are appended to `reports` when given."""
    brain = tmp_path / 'brain'
    brain.mkdir(exist_ok=True)

    async def report(*a, **k):
        if reports is not None:
            reports.append((a, k))
        return True

    deps = TasksDeps(
        brain_root=lambda b: str(brain),
        atomic_write_text=lambda p, t: None,
        execute_workflow=_no_workflow,
        workflows_dir=lambda b: brain / 'workflows',
        build_system_prompt=lambda b: '',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep', 'LS'],
        state_dir=tmp_path / 'state',
        report=report,
    )
    return TasksFeature(deps), brain


def with_checker(feature, answer):
    """Let the acceptance checker reply with `answer`, a fixed tuple or a function of the prompt."""
    feature._base_cli = lambda *a, **k: object()

    async def query(cli, prompt):
        return answer(prompt) if callable(answer) else answer

    feature._query = query


def worker_reply(text, meta=None):
    async def execute(task):
        return text, '', False, meta or {}

    return execute


def run_task(feature, brain, title, execute, *, intent='x', acceptance=None):
    """Queue one ready task (with optional acceptance list), run its worker, return the row."""
    feature._execute = execute

    async def scenario():
        root = feature._ensure(str(brain))
        task_id = feature.store.enqueue(root, title, intent, capability='files', status='ready')
        if acceptance:
            with feature.store._lock:
                feature.store._db.execute(
                    'UPDATE tasks SET metadata_json=? WHERE id=?',
                    (json.dumps({'acceptance': acceptance}), task_id),
                )
                feature.store._db.commit()
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        return feature.store.get_task(task_id)

    return asyncio.run(scenario())


# == why a task is blocked ==


def test_reason_is_the_needs_input_line_not_the_trailing_disclaimer():
    worker_output = (
        "[[NEEDS_INPUT]] KHÔNG ĐẠT: chữ trên ảnh sai, ghi 'Mẫu S70' thay vì 'Mẫu S07'.\n"
        '## Chi tiết\n- Ảnh gốc thấy: có\n- Ảnh thành phẩm thấy: có\n\n' + DISCLAIMER
    )
    reason = TasksFeature._needs_input_reason(worker_output)
    assert 'Mẫu S70' in reason and 'duyệt tự động' not in reason


def test_reason_prefers_the_verdict_line_when_the_marker_stands_alone():
    worker_output = (
        '[[NEEDS_INPUT]]\n# Duyệt ảnh nháp Mẫu S07\n'
        '**Kết luận: KHÔNG ĐẠT** - sai chữ trên ảnh.\n' + DISCLAIMER
    )
    reason = TasksFeature._needs_input_reason(worker_output)
    assert reason.startswith('Kết luận: KHÔNG ĐẠT') and '**' not in reason


def test_reason_still_falls_back_to_the_last_line():
    worker_output = (
        '[[NEEDS_INPUT]]\nTôi đã đọc file A.\nTôi đã đọc file B.\nBonus cộng theo gói nào?'
    )
    assert 'Bonus cộng theo gói nào' in TasksFeature._needs_input_reason(worker_output)


def test_marker_counts_only_at_the_start_of_a_line():
    # A finished job was once blocked because the worker wrote the marker inside a sentence
    # explaining that it was NOT needed.
    from tasks import asks_for_input

    asking = (
        '[[NEEDS_INPUT]] Thiếu ảnh vuông.',
        'Báo cáo\n- **[[NEEDS_INPUT]]** thiếu ảnh',
        '> [[NEEDS_INPUT]] cần chủ chọn mẫu',
        'Bước 3 xong\n[[NEEDS_INPUT]] Workflow dừng chờ duyệt bước 4',
    )
    only_mentioning = (
        'Đủ đầu ra theo điều kiện hoàn thành, không cần ghi [[NEEDS_INPUT]].',
        'Theo mục 9, chỉ mở đầu bằng [[NEEDS_INPUT]] khi thiếu đầu ra; ở đây đã đủ.',
        '',
    )
    for text in asking:
        assert asks_for_input(text)
    for text in only_mentioning:
        assert not asks_for_input(text)


def test_reason_ignores_a_marker_mentioned_mid_sentence():
    worker_output = (
        '[[NEEDS_INPUT]] Thiếu ảnh thành phẩm của F10Z.\n'
        'Ghi chú: theo luật thì [[NEEDS_INPUT]] chỉ dùng khi thiếu đầu ra.'
    )
    assert TasksFeature._needs_input_reason(worker_output).startswith('Thiếu ảnh thành phẩm')


def test_finished_worker_that_mentions_the_marker_is_done(tmp_path):
    feature, brain = make_feature(tmp_path)
    worker_text = (
        'Đã xem kết quả kiểm chứng 2 ảnh F10Z 8.0 lắp máy và quyết định giữ ảnh 1.\n'
        'Đạt đủ điều kiện hoàn thành nên không cần ghi [[NEEDS_INPUT]].'
    )
    # One fake engine answers both the worker run and the acceptance check.
    with_checker(
        feature,
        lambda prompt: (
            (worker_text, '', []) if 'autonomous worker' in prompt else (DONE_VERDICT, '', [])
        ),
    )
    task = run_task(
        feature,
        brain,
        'F10Z',
        feature._execute,
        intent='Xem kết quả kiểm chứng và quyết định',
        acceptance=['Có quyết định giữ ảnh nào'],
    )
    assert task['status'] == 'done', (task['status'], task.get('block_reason'))


# == acceptance before Done ==


def test_unfinished_admission_is_read_only_from_the_top():
    assert TasksFeature._admits_unfinished('Chạy thử chưa xong: 3 bước ảnh không chạy được.\n...')
    assert not TasksFeature._admits_unfinished(
        'Đã tạo bài và ảnh vuông.\nĐã kiểm chứng.\nGhi chú: lần thử đầu bước ảnh chưa xong, '
        'lần hai thì được.'
    )


def test_worker_that_says_it_did_not_finish_is_not_done(tmp_path):
    feature, brain = make_feature(tmp_path)
    admits = worker_reply(
        'Chạy thử chưa xong. 3 bước ảnh (4-6) không chạy được vì thiếu công cụ ảnh.'
    )
    task = run_task(feature, brain, 'S07', admits)
    assert task['status'] == 'blocked', task['status']
    assert 'chưa xong' in (task.get('block_reason') or '')


def test_acceptance_checker_verdict_decides(tmp_path):
    feature, brain = make_feature(tmp_path)
    checker_prompts = []

    def refuse(prompt):
        checker_prompts.append(prompt)
        return '{"pass": false, "missing": "Không có ảnh vuông nào trong attachments/."}', '', []

    with_checker(feature, refuse)
    task = run_task(
        feature,
        brain,
        'S07b',
        worker_reply('Đã làm xong bài đăng và ảnh.'),
        acceptance=['Có ảnh vuông 1:1 trong attachments/'],
    )
    # A first miss sends the task back to the worker with the checker's reason; it is not Done.
    assert task['status'] == 'ready' and task['status'] != 'done'
    assert 'ảnh vuông' in task['metadata']['qa'][-1]['q']
    first_prompt = checker_prompts[0] if checker_prompts else ''
    assert (
        checker_prompts
        and 'Có ảnh vuông 1:1' in first_prompt
        and 'Đã làm xong bài đăng' in first_prompt
    )


def test_acceptance_pass_marks_done_and_records_how(tmp_path):
    feature, brain = make_feature(tmp_path)
    with_checker(feature, (DONE_VERDICT, '', []))
    task = run_task(
        feature,
        brain,
        'S07c',
        worker_reply('Đã làm xong.', {'provider': 't'}),
        acceptance=['file a.md có'],
    )
    assert task['status'] == 'done'
    assert task['metadata'].get('acceptance_check') == 'ai'


def test_a_checker_that_cannot_run_does_not_rerun_or_block_the_job(tmp_path):
    feature, brain = make_feature(tmp_path)
    with_checker(feature, ('', 'Engine chưa sẵn sàng', []))
    task = run_task(
        feature, brain, 'S07d', worker_reply('Đã làm xong.'), acceptance=['file a.md có']
    )
    assert task['status'] == 'done'
    assert task['metadata'].get('acceptance_check') == 'unverified'


# == jobs waiting on a blocked parent ==


def test_blocked_parent_names_the_jobs_waiting_on_it(tmp_path):
    reports = []
    feature, brain = make_feature(tmp_path, reports)
    root = feature._ensure(str(brain))
    parent = feature.store.enqueue(root, 'Duyệt ảnh', 'x', capability='files', status='ready')
    feature.store.enqueue(root, 'Bóc lỗi', 'y', deps=[parent], capability='files', status='todo')
    assert [task['title'] for task in feature.store.waiting_on(parent)] == ['Bóc lỗi']

    async def block_and_flush():
        blocked = {
            'id': parent,
            'title': 'Duyệt ảnh',
            'chat_id': 'web:s',
            'block_reason': 'KHÔNG ĐẠT',
        }
        await feature._gom_bao(blocked)
        await feature._xa_bao('web:s')

    asyncio.run(block_and_flush())
    message = reports[-1][0][1]
    assert 'Bóc lỗi' in message and 'KHÔNG ĐẠT' in message


# == the image capability ==


def test_image_capability_grants_only_the_image_tools(tmp_path):
    feature, _brain = make_feature(tmp_path)
    tools, mode, disallowed = feature._lane_tools({'capability': 'image', 'execution_mode': 'auto'})
    assert 'mcp__naota-plugins__naota_generate_image' in tools
    assert 'mcp__naota-plugins__naota_describe_image' in tools
    assert not any('fb_' in tool or 'zalo' in tool for tool in tools)
    assert 'Bash' in disallowed and mode == 'auto'
    assert plugins_host.granted_plugin_tools(tools) == {
        'naota_generate_image',
        'naota_describe_image',
    }


def test_heuristic_spec_picks_image_without_eating_anh_huong(tmp_path):
    feature, _ = make_feature(tmp_path)

    def capability(title):
        return feature._heuristic_spec({'title': title})['capability']

    assert capability('Tạo ảnh vuông cho bài S07') == 'image'
    # "ảnh hưởng" means "influence", not a picture.
    assert capability('Ghi chú ảnh hưởng của giá') == 'files'


def test_grant_patterns_reject_odd_names():
    assert plugins_host.grant_patterns(['naota_generate_image', 'Bash', 'x;rm', '']) == [
        'mcp__naota-plugins__naota_generate_image',
        'mcp__naota__naota_generate_image',
    ]


# == workflow helpers ==


def test_workflow_status_reads_yaml_booleans():
    for raw, expected in (
        ({'status': False}, 'off'),  # `status: off` without quotes
        ({'status': True}, 'active'),  # `status: on`
        ({'status': 'active'}, 'active'),
        ({'status': 'off'}, 'off'),
        ({}, 'off'),
    ):
        assert wg.workflow_status(raw) == expected


def test_step_tools_parse():
    assert wg.step_tools({'tools': ['naota_generate_image', 'naota_generate_image', 'x y']}) == (
        'naota_generate_image',
    )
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


# == naota_task with a route ==


def load_task_plugin():
    plugin_file = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'
    spec = importlib.util.spec_from_file_location('naota_task_plugin_t', plugin_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_workflow(folder, slug, name, status):
    (folder / f'{slug}.md').write_text(
        f'---\nname: {name}\nstatus: {status}\nsteps: []\n---\n', encoding='utf-8'
    )


def test_naota_task_route(tmp_path, monkeypatch):
    import tasks as tasks_mod

    plugin = load_task_plugin()
    feature, brain = make_feature(tmp_path)
    workflows = brain / 'workflows'
    workflows.mkdir()
    write_workflow(workflows, ROUTED_WORKFLOW, 'Quy trình chuẩn bài đăng và ảnh', 'active')
    write_workflow(workflows, 'ban-nhap', 'Bản nháp', 'off')
    monkeypatch.setattr(tasks_mod, 'current', lambda: feature)

    class PluginContext:
        vault_root = str(brain)

    def add(title, route=None):
        args = {'title': title, 'chat_id': 'web:s'}
        if route:
            args['route'] = route
        return plugin._them(args, PluginContext())

    # An unknown route is refused and the real workflow is suggested.
    reply = add('Chạy S07', 'wf:khong-co')
    assert reply.startswith('ERROR') and ROUTED_WORKFLOW in reply

    reply = add('Chạy S07', 'wf:' + ROUTED_WORKFLOW)
    assert 'Chạy quy trình: wf:quy-trinh-chuan-bai-dang-va-anh' in reply
    task_id = reply.split('Mã việc: ')[1].split('\n')[0]
    assert feature.store.get_task(task_id)['route'] == 'wf:quy-trinh-chuan-bai-dang-va-anh'

    assert 'đang TẮT' in add('Chạy nháp', 'wf:ban-nhap')

    # No route but the title names a workflow: warn and point at it.
    reply = add('S07 theo Quy trình chuẩn bài đăng và ảnh')
    assert 'CẢNH BÁO' in reply and 'wf:quy-trinh-chuan-bai-dang-va-anh' in reply


def test_kanban_turns_a_needs_input_workflow_error_into_needs_input(tmp_path):
    async def stopped_workflow(brain_root, slug, intent, tools, source='other', mode=None):
        assert mode == 'auto'
        yield {'type': 'error', 'needs_input': True, 'content': 'Bước 2 chưa qua kiểm chứng'}

    feature, brain = make_feature(tmp_path)
    feature.deps.execute_workflow = stopped_workflow
    routed_task = {
        'route': 'wf:demo',
        'intent': 'x',
        'brain_root': str(brain),
        'capability': 'files',
        'execution_mode': 'auto',
    }
    output, error, needs_input, _ = asyncio.run(feature._execute(routed_task))
    assert needs_input and not error and 'Bước 2 chưa qua kiểm chứng' in output


# == the workflow runner in main ==

ERROR_AFTER = '__ERROR_AFTER__'


def demo_brain(tmp_path, monkeypatch, verifier_answers, status='active', step_extra=''):
    """A brain with workflow `demo` (writer, checked by checker, then poster) and a fake engine.

    The fake answers verification prompts from `verifier_answers` in order: '__ERROR__' emits
    only an engine error, '__ERROR_AFTER__<text>' emits <text> and then an error. Other prompts
    get 'KQ(<n>)'. Returns (main, prompts seen, engines built).
    """
    import config as cfgmod
    import copy
    import main

    brain = tmp_path / 'brain'
    (brain / 'workflows').mkdir(parents=True)
    (brain / 'agents').mkdir(parents=True)
    (brain / 'workflows' / 'demo.md').write_text(
        '---\ntype: workflow\nname: Demo\nslug: demo\nstatus: ' + status + '\nsteps:\n'
        "  - agent: writer\n    task: 'Viết {{input}}'\n    verify_agent: checker\n"
        '    max_retries: 1\n' + step_extra + "  - agent: poster\n    task: 'Đăng {{prev}}'\n---\n",
        encoding='utf-8',
    )
    for slug in ('writer', 'checker', 'poster'):
        (brain / 'agents' / f'{slug}.md').write_text(
            f'---\ntype: agent\nname: {slug}\nslug: {slug}\nrole: r\nskills: []\n---\nthân\n',
            encoding='utf-8',
        )
    prompts, engines = [], []
    pending = list(verifier_answers)

    class FakeEngine:
        def __init__(self, **k):
            self.model = None
            self.kw = k
            engines.append(self)

        async def query(self, prompt):
            prompts.append(prompt)
            if verify_rubric.STEP_RESULT_HEADING not in prompt:
                yield {'type': 'final', 'content': f'KQ({len(prompts)})'}
                return
            answer = pending.pop(0) if pending else ''
            if answer == '__ERROR__':
                yield {'type': 'error', 'content': 'engine chết'}
            elif answer.startswith(ERROR_AFTER):
                yield {'type': 'final', 'content': answer[len(ERROR_AFTER) :]}
                yield {'type': 'error', 'content': 'engine chết'}
            else:
                yield {'type': 'final', 'content': answer}

    for attribute, value in (
        ('claude_engine', lambda **k: FakeEngine(**k)),
        ('_brain_root', lambda b: str(brain)),
        ('_workflows_dir', lambda b: brain / 'workflows'),
        ('_agents_dir', lambda b: brain / 'agents'),
        ('_agent_memory', lambda b, s: ''),
        ('_log_agent_run', lambda *a, **k: None),
    ):
        monkeypatch.setattr(main, attribute, value)
    monkeypatch.setattr(main.system_sync, 'ensure_synced', lambda *a, **k: None)
    monkeypatch.setattr(main.system_sync, 'mirror_skills', lambda *a, **k: None)
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: copy.deepcopy(cfgmod._DEFAULT))
    return main, prompts, engines


def collect(async_events):
    async def gather():
        return [event async for event in async_events]

    return asyncio.run(gather())


def run_demo(main, **kwargs):
    return collect(main._execute_workflow_raw('brain', 'demo', **kwargs))


def of_type(events, kind):
    return [event for event in events if event['type'] == kind]


def posting_started(prompts):
    return any(prompt.startswith('Đăng') for prompt in prompts)


def test_verdict_parsing_is_fail_closed():
    import main

    def passed(*args):
        return main._workflow_verdict(*args)[0]

    assert passed('{"pass": true, "reason": "ok"}') is True
    assert passed('{"pass": "false"}') is False
    # Whatever the text says, an engine error is never a pass.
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


def test_step_still_failing_after_retries_stops_the_run(tmp_path, monkeypatch):
    refusal = '{"pass": false, "reason": "thiếu giá", "fixes": "thêm giá"}'
    main, prompts, _ = demo_brain(tmp_path, monkeypatch, [refusal, refusal])
    events = run_demo(main, input='S07')
    assert 'done' not in [event['type'] for event in events]
    last_error = of_type(events, 'error')[-1]
    assert last_error.get('needs_input') and 'thiếu giá' in last_error['content']
    assert not posting_started(prompts), 'bước sau không được chạy'


def test_verify_engine_error_is_not_a_pass(tmp_path, monkeypatch):
    main, prompts, _ = demo_brain(tmp_path, monkeypatch, ['__ERROR__', '__ERROR__'])
    events = run_demo(main, input='S07')
    assert 'done' not in [event['type'] for event in events]
    verdicts = of_type(events, 'step_verify_result')
    assert verdicts and all(verdict['passed'] is False for verdict in verdicts)


@pytest.mark.parametrize(
    'answer', ['__ERROR_AFTER__{"pass": true, "reason": "ok"}', '__ERROR_AFTER__ĐẠT']
)
def test_verify_pass_with_engine_error_is_not_a_pass_legacy(tmp_path, monkeypatch, answer):
    main, prompts, _ = demo_brain(tmp_path, monkeypatch, [answer, answer])
    events = run_demo(main, input='S07')
    assert 'done' not in [event['type'] for event in events]
    verdicts = of_type(events, 'step_verify_result')
    assert verdicts and all(verdict['passed'] is False for verdict in verdicts)
    assert not posting_started(prompts), 'bước sau không được chạy'


@pytest.mark.parametrize(
    'answer', ['__ERROR_AFTER__{"pass": true, "reason": "ok"}', '__ERROR_AFTER__ĐẠT']
)
def test_verify_pass_with_engine_error_is_not_a_pass_graph(tmp_path, monkeypatch, answer):
    from types import SimpleNamespace

    main, prompts, engines = demo_brain(tmp_path, monkeypatch, [answer, answer])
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

    result = asyncio.run(
        main._run_workflow_step(node, 'viết bài', make_engine, resolve_agent, sink, session_id='s1')
    )
    assert result['verified'] is False and result['error'] and not result['output']
    verdicts = of_type(events, 'step_verify_result')
    assert verdicts and all(verdict['passed'] is False for verdict in verdicts)
    assert of_type(events, 'step_error')


def test_verify_pass_runs_on(tmp_path, monkeypatch):
    main, prompts, _ = demo_brain(tmp_path, monkeypatch, ['{"pass": true, "reason": "ok"}'])
    assert run_demo(main, input='S07')[-1]['type'] == 'done'


def test_switched_off_workflow_does_not_run_from_kanban(tmp_path, monkeypatch):
    main, prompts, _ = demo_brain(tmp_path, monkeypatch, [], status='off')  # YAML reads False
    events = collect(main.execute_workflow('brain', 'demo', input='x', source='kanban'))
    assert len(events) == 1 and events[0]['type'] == 'error' and events[0].get('needs_input')
    assert not prompts


def test_step_tools_reach_a_gated_run(tmp_path, monkeypatch):
    main, prompts, engines = demo_brain(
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
    # Only the step that declared tools gets them; the checker and poster do not.
    for other in engines[1:]:
        assert not any('naota-plugins' in tool for tool in other.kw['allowed_tools'])


# == reminders ==


def test_script_reminder_does_not_wait_on_the_task_lock():
    import reminders

    feature = reminders.RemindersFeature.__new__(reminders.RemindersFeature)
    feature.lock = asyncio.Lock()
    feature.script_lock = asyncio.Lock()
    assert feature._khoa('script') is feature.script_lock
    assert feature._khoa('task') is feature.lock


# == the usage page ==


def test_resume_marker_matches_compaction():
    import compaction
    import usage_index

    prompt = compaction.bootstrap_prompt([{'role': 'user', 'content': 'chào'}], 'hỏi tiếp')
    assert prompt.startswith(usage_index.CHAT_RESUME_MARKER)


def test_rotated_chat_threads_count_as_chat(tmp_path, monkeypatch):
    import usage_index

    db_path = tmp_path / 'conversations.db'
    connection = sqlite3.connect(db_path)
    for statement in (
        'CREATE TABLE sessions(id TEXT, cli_session_id TEXT)',
        'CREATE TABLE cli_session_history(cli_session_id TEXT PRIMARY KEY, session_id TEXT, bound_at REAL)',
        "INSERT INTO sessions VALUES('conv', 'thread-3')",
        "INSERT INTO cli_session_history VALUES('thread-1', 'conv', 1)",
    ):
        connection.execute(statement)
    connection.commit()
    connection.close()
    monkeypatch.setattr(usage_index, '_conversations_db', lambda: db_path)
    assert usage_index._chat_sessions() == {'thread-3', 'thread-1'}

    resumed_turn = {
        'type': 'user',
        'sessionId': 'thread-2',
        'message': {'content': usage_index.CHAT_RESUME_MARKER + '\nlịch sử...'},
    }
    assert usage_index._mo_dau_khoi_phuc(resumed_turn)
    assert not usage_index._mo_dau_khoi_phuc({'type': 'user', 'message': {'content': 'chào'}})


def test_sessions_store_keeps_every_thread(tmp_path):
    import sessions

    store = sessions.SessionStore(tmp_path / 'c.db')
    session_id = store.create_session(title='t', brain='brain')
    for thread in ('a', 'b', 'a'):
        store.set_cli_session_id(session_id, thread)
    rows = (
        sqlite3.connect(tmp_path / 'c.db')
        .execute('SELECT cli_session_id FROM cli_session_history ORDER BY bound_at')
        .fetchall()
    )
    assert [row[0] for row in rows] == ['a', 'b']


if __name__ == '__main__':
    import sys

    sys.exit(pytest.main([__file__, '-q']))
