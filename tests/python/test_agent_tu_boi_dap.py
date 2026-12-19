"""An agent grows its own memory while it works: the prompt carries the rule and the file path,
and every run path keeps a log.

    python tests/run.py agent_tu_boi_dap     (KHÔNG mạng)

Found on production (0 of 15 agents had any memory): an agent's MEMORY.md was only ever read.
Nothing wrote to it, and the prompt never told the agent where the file lives. Worse, the memory
block was only added once the file had content, so a fresh agent could never record its first
memory. The runs/ log was written by the old workflow runner alone, so switching on the graph
canary silently stopped all logging.

Design choice: improve at use time, with no background job sweeping agents. Pinned here:
1. _agent_sysprompt always inserts the memory block, with the file path and the append rule.
2. _workflow_agent_helpers hands back a log_run closure, and graph, resume and legacy all pass it.
3. _log_agent_run truncates the task as well (so retries do not bloat the log).
4. The brain .gitignore excludes memory/agents/*/runs/ (raw logs stay out of git).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

_fails = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


import main  # noqa: E402

AGENT = 'chuyen-vien-test'
AGENT_FILE = '---\ntype: agent\nname: Chuyên viên test\nrole: Kiểm thử\n---\nThân agent.\n'
OWNER_NOTES = '# Ghi chú của chủ\n- Khách quen tên Ba.\n'


def self_learnt_part(memory_text):
    """Everything after the self-learnt section header of a MEMORY.md."""
    return memory_text.split(main._BAI_HOC_HEADER, 1)[1]


def bullet_lines(text):
    return [line for line in text.splitlines() if line.startswith('- ')]


with tempfile.TemporaryDirectory() as tmp:
    brain = str(Path(tmp) / 'brain-test')
    Path(brain, 'agents').mkdir(parents=True)
    Path(brain, 'agents', f'{AGENT}.md').write_text(AGENT_FILE, encoding='utf-8')

    # --- 1. The agent prompt: memory block plus the self-learning rule ---
    _make, build_prompt, log_run, learn = main._workflow_agent_helpers(brain, tools=None)
    check('helpers trả 4 giá trị (log_run + learn)', callable(log_run) and callable(learn))

    # The prompt builder also returns the model's provider, because an agent may run on any
    # provider (see tests/python/test_agent_model_da_nha.py).
    _name, prompt, _model, _provider = build_prompt(AGENT)
    check(
        'CANARY: agent CHƯA có ký ức vẫn thấy khối bộ nhớ (hết con gà - quả trứng)',
        '# Bộ nhớ của bạn' in prompt and 'chưa có ký ức' in prompt,
    )
    check('prompt chỉ rõ ĐƯỜNG DẪN file MEMORY.md', 'MEMORY.md' in prompt)
    check(
        'prompt có luật tự bồi đắp qua marker (model đề xuất, code ghi)',
        '# Learning while you work' in prompt and 'NAOTA_LESSON' in prompt,
    )
    lesson_format = (
        '`NAOTA_LESSON: when: <',
        '| do: <',
        '| evidence: <',
        'without real evidence from this run is discarded',
    )
    check(
        'the rule asks for situation, action and evidence, and says a guess is discarded',
        all(piece in prompt for piece in lesson_format),
    )
    check('luật CẤM agent tự sửa file bộ nhớ', 'Do NOT edit the memory file yourself' in prompt)
    check(
        'luật có phanh chống ghi vụn vặt và chống lặp',
        'write no NAOTA_LESSON' in prompt and 'never repeat a lesson already in memory' in prompt,
    )
    check(
        'the cap in the rule is the real cap',
        f'only the newest {main._BAI_HOC_TRAN} are kept' in prompt,
    )

    # Once memory exists, its content must reach the prompt as before.
    memory_dir = Path(brain, 'memory', 'agents', AGENT)
    memory_dir.mkdir(parents=True)
    memory_file = memory_dir / 'MEMORY.md'
    memory_file.write_text(OWNER_NOTES, encoding='utf-8')
    prompt_with_memory = build_prompt(AGENT)[1]
    check('có ký ức thì ký ức vào prompt', 'Khách quen tên Ba' in prompt_with_memory)

    def read_memory():
        return memory_file.read_text(encoding='utf-8')

    # --- The model proposes, the code writes: exercised for real through `learn` ---
    raw_output = (
        'Đã xong việc.\nNAOTA_LESSON: khi: gửi báo cáo cho chủ | làm: trình bày dạng bảng | '
        'bằng chứng: chủ sửa bản gạch đầu dòng thành bảng\n'
        'NAOTA_LESSON: Kho A thường trễ 2 ngày.\n'
    )
    cleaned = learn(AGENT, raw_output)
    check(
        'CANARY: marker bị BÓC khỏi output (không chảy vào {{prev}}/UI)',
        'NAOTA_LESSON' not in cleaned and 'Đã xong việc.' in cleaned,
    )
    memory = read_memory()
    stored_lesson = (
        '- when: gửi báo cáo cho chủ | do: trình bày dạng bảng | evidence: '
        'chủ sửa bản gạch đầu dòng thành bảng'
    )
    check(
        'CANARY: bài học vào đúng mục tự học',
        main._BAI_HOC_HEADER in memory and stored_lesson in memory,
    )
    check(
        'a lesson with no evidence is stripped from the output and never stored',
        'Kho A thường trễ' not in memory and 'Kho A thường trễ' not in cleaned,
    )
    check(
        'phần chủ viết tay còn NGUYÊN',
        '# Ghi chú của chủ' in memory and '- Khách quen tên Ba.' in memory,
    )

    # The same lesson again (other casing, trailing dot, fresh evidence) must not be duplicated.
    main._ghi_bai_hoc(brain, AGENT, ['Một bài học khác.'])
    learn(
        AGENT,
        'ok\nNAOTA_LESSON: When: Gửi báo cáo cho chủ. | Do: trình bày dạng bảng | '
        'Evidence: chủ khen bản dạng bảng hôm nay\n',
    )
    memory = read_memory()
    check(
        'bài học trùng (khác hoa thường) không nhân đôi',
        memory.count('dạng bảng | evidence') == 1,
    )
    learnt_bullets = bullet_lines(self_learnt_part(memory))
    check(
        'the same lesson confirmed again moves to the newest place and keeps the new evidence',
        learnt_bullets[-1].endswith('chủ khen bản dạng bảng hôm nay')
        and 'chủ sửa bản gạch đầu dòng' not in memory,
    )

    # Hard cap: after 30 more lessons only the newest N stay in the self-learnt section.
    for number in range(30):
        main._ghi_bai_hoc(brain, AGENT, [f'Bài học số {number}'])
    memory = read_memory()
    kept = sum(1 for line in self_learnt_part(memory).splitlines() if line.strip().startswith('- '))
    check(
        f'CANARY: mục tự học không vượt trần {main._BAI_HOC_TRAN} dòng (bộ nhớ đặc '
        'dần, không dài dần)',
        kept == main._BAI_HOC_TRAN,
    )
    check(
        'giữ dòng MỚI nhất, bỏ dòng cũ',
        'Bài học số 29' in memory and 'Bài học số 0' not in memory,
    )
    check('phần chủ viết vẫn nguyên sau 30 vòng', '- Khách quen tên Ba.' in memory)

    # Output without any marker is passed through untouched.
    check(
        'output không marker thì trả nguyên xi',
        learn(AGENT, 'chỉ là kết quả') == 'chỉ là kết quả',
    )

    # --- 3. _log_agent_run truncates both the task and the output ---
    main._log_agent_run(brain, AGENT, 'T' * 9000, 'O' * 9000)
    run_logs = list((memory_dir / 'runs').glob('*.md'))
    check('log_run ghi được file runs/<ngày>.md', len(run_logs) == 1)
    log_text = run_logs[0].read_text(encoding='utf-8')
    check('task bị cắt (chống phình sau retry)', log_text.count('T') <= 2100)
    check('kết quả bị cắt như cũ', log_text.count('O') <= 1600)

# --- 2. Logging and learning reach every run path (read from the server source) ---
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'CANARY: _run_workflow_step nhận log_run (đường graph + resume hết mù)',
    'log_run=None' in main_source
    and 'log_run=log_run, learn=learn' in main_source
    and main_source.count('= _graph_node_runner(helpers, sink,') >= 2,
)
check(
    'runner cũ cũng bóc bài học trước khi out thành {{prev}}',
    'output = learn(agent_slug, output)' in main_source,
)
check(
    'agent kiểm chứng cũng được ghi nhật ký (cả 2 đường)',
    main_source.count('[kiểm chứng bước của') >= 2,
)
check(
    'runner cũ vẫn ghi nhật ký qua cùng closure',
    'log_run(agent_slug, task_text, output)' in main_source,
)

# --- 4. Raw run logs stay out of the brain's git ---
import git_brain  # noqa: E402

ignore_rules = git_brain._GITIGNORE
check(
    'gitignore brain chặn memory/agents/*/runs/',
    'memory/agents/*/runs/' in ignore_rules and 'Memory/agents/*/runs/' in ignore_rules,
)

if _fails:
    print(f'\nFAIL {len(_fails)} muc: ' + ', '.join(_fails))
    sys.exit(1)
print('\nOK - test_agent_tu_boi_dap: tat ca pass')
