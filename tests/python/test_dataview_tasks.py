"""Dataview lite and task ticking in notes (mdindex / taskcheck / taskadd).

    python tests/run.py dataview_tasks

NO network. Covered: _md_task_fields reads obsidian-tasks style dates and priorities;
_scan_note_md returns frontmatter, tags and tasks, skips code fences and reports line numbers of the
original file; /files/mdindex serves the index; /files/taskcheck flips the right checkbox, guards
with `expect` (409 when the file changed) and adds or removes the "✅ date" on obsidian-tasks items;
/files/taskadd appends a new task.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-dvtest-'))

import main  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-dvbrain-')).resolve()
BRAIN = WORK_DIR / 'brains' / 'vault'
TASK_DIR = '05 - Việc'
PROJECT_NOTE = f'{TASK_DIR}/du-an.md'
(BRAIN / TASK_DIR).mkdir(parents=True)
main._brain_root = lambda brain: str(BRAIN)
os.environ['NAOTA_HOST'] = '127.0.0.1'
os.environ.pop('NAOTA_REQUIRE_LOGIN', None)

NOTE = """---
type: project
tags: [duan, "quan-trong"]
status: doing
---

# Kế hoạch #q3

- [ ] Gọi khách A 📅 2026-07-30 ⏫
- [x] Chốt báo giá ✅ 2026-07-20
- [ ] Việc thường không ngày

```bash
- [ ] task giả trong code fence, không được nhặt
# than-phien-gia
```

Ghi chú #ban-hang cuối trang.
"""
(BRAIN / PROJECT_NOTE).write_text(NOTE, encoding='utf-8')
(BRAIN / 'note-khac.md').write_text('- [ ] việc lẻ ngoài thư mục', encoding='utf-8')


def project_line(number):
    return (BRAIN / PROJECT_NOTE).read_text(encoding='utf-8').split('\n')[number - 1]


def project_text():
    return (BRAIN / PROJECT_NOTE).read_text(encoding='utf-8')


def index(path=None, if_none_match=None):
    return asyncio.run(main.files_mdindex(brain='brain', path=path, if_none_match=if_none_match))


def index_body(path=None, if_none_match=None):
    return json.loads(index(path, if_none_match).body)


def indexed_paths(body):
    return [entry['path'] for entry in body['files']]


def tick(line, checked, expect, path=PROJECT_NOTE):
    return asyncio.run(
        main.files_taskcheck(brain='brain', path=path, line=line, checked=checked, expect=expect)
    )


def add_task(text, due='', path=''):
    return asyncio.run(main.files_taskadd(brain='brain', text=text, due=due, path=path))


def status_of(resp):
    return getattr(resp, 'status_code', 0)


# Part 1: _md_task_fields.
clean_text, fields = main._md_task_fields('Gọi khách A 📅 2026-07-30 ⏫')
check('fields: the due date is read', fields.get('due') == '2026-07-30')
check('fields: high priority', fields.get('priority') == 1)
check('fields: text without the emoji', clean_text == 'Gọi khách A')
_, plain_fields = main._md_task_fields('Việc thường')
check(
    'fields: default priority 3, no due date',
    plain_fields.get('priority') == 3 and 'due' not in plain_fields,
)

# Part 2: _scan_note_md.
frontmatter, tags, tasks = main._scan_note_md(NOTE)
check(
    'scan: frontmatter',
    frontmatter.get('type') == 'project' and frontmatter.get('status') == 'doing',
)
check(
    'scan: frontmatter and inline tags merged',
    '#duan' in tags and '#q3' in tags and '#ban-hang' in tags,
)
check('scan: no tag picked up inside a fence', '#than-phien-gia' not in tags)
check('scan: all 3 tasks (the fenced one skipped)', len(tasks) == 3)
check(
    'scan: a done task carries its done date',
    tasks[1]['checked'] and tasks[1].get('done') == '2026-07-20',
)
note_lines = NOTE.split('\n')
check(
    'scan: line numbers match the original file',
    all(main._MD_TASK_RE.match(note_lines[task['line'] - 1]) for task in tasks),
)

# Part 3: /files/mdindex. Index, mtime cache, ETag, several folders.
scan_calls = {'n': 0}
real_scan = main._scan_note_md


def counting_scan(text):
    scan_calls['n'] += 1
    return real_scan(text)


main._scan_note_md = counting_scan
try:
    first_resp = index()
    first = json.loads(first_resp.body)
    paths = indexed_paths(first)
    check(
        'mdindex: both notes are listed',
        f'{TASK_DIR}/du-an.md' in paths and 'note-khac.md' in paths,
    )
    check('mdindex: the first call parses both files', scan_calls['n'] == 2)
    etag = first.get('etag')
    check(
        'mdindex: an etag in body and header',
        bool(etag) and first_resp.headers.get('ETag') == etag,
    )

    scan_calls['n'] = 0
    check(
        'mdindex: the second call does NOT parse again (mtime cache)',
        index_body()['etag'] == etag and scan_calls['n'] == 0,
    )

    check(
        'mdindex: a matching If-None-Match -> empty 304',
        index(if_none_match=etag).status_code == 304,
    )

    scan_calls['n'] = 0
    other_note = BRAIN / 'note-khac.md'
    other_note.write_text('- [ ] việc lẻ ngoài thư mục\n- [ ] việc mới thêm', encoding='utf-8')
    later = time.time() + 5
    os.utime(other_note, (later, later))  # force a new mtime even on a filesystem that rounds
    changed_resp = index(if_none_match=etag)
    changed = json.loads(changed_resp.body)
    check(
        'mdindex: a changed file -> 200 and a new etag',
        changed_resp.status_code == 200 and changed['etag'] != etag,
    )
    check('mdindex: only the changed file is parsed again', scan_calls['n'] == 1)

    check(
        'mdindex: filtered by a list of folders',
        indexed_paths(index_body(path=[TASK_DIR])) == [f'{TASK_DIR}/du-an.md'],
    )
    check(
        'mdindex: a plain string path (older callers) still works',
        indexed_paths(index_body(path=TASK_DIR)) == [f'{TASK_DIR}/du-an.md'],
    )
    check('mdindex: a path outside the brain is refused', index_body(path=['../..'])['files'] == [])

    scratch_note = BRAIN / 'tam.md'
    scratch_note.write_text('- [ ] tạm', encoding='utf-8')
    check('mdindex: a newly created file appears', 'tam.md' in indexed_paths(index_body()))
    scratch_note.unlink()
    check(
        'mdindex: a deleted file leaves the index',
        'tam.md' not in indexed_paths(index_body()),
    )
finally:
    main._scan_note_md = real_scan

# Part 4: /files/taskcheck.
call_task = tasks[0]
resp = tick(call_task['line'], 1, call_task['raw'].strip())
check('taskcheck: tick succeeds', isinstance(resp, dict) and resp.get('ok'))
ticked_line = project_line(call_task['line'])
check('taskcheck: the line becomes [x]', '- [x] Gọi khách A' in ticked_line)
check(
    'taskcheck: an obsidian task ticked done gets ✅ and the date',
    '✅ ' + main._today() in ticked_line,
)

tick(call_task['line'], 0, ticked_line.strip())
unticked_line = project_line(call_task['line'])
check(
    'taskcheck: unticking removes the ✅ date',
    '- [ ] Gọi khách A' in unticked_line and '✅' not in unticked_line,
)

# The file changed underneath (expect does not match) -> 409 and nothing is written.
resp = tick(call_task['line'], 1, '- [ ] dòng không tồn tại')
check('taskcheck: a stale expect -> 409', status_of(resp) == 409)

# Right expect but the wrong line (lines were inserted) -> found by content anyway.
resp = tick(2, 1, '- [ ] Việc thường không ngày')
body = project_text()
check(
    'taskcheck: a shifted line still matches by expect',
    isinstance(resp, dict) and resp.get('ok') and '- [x] Việc thường không ngày' in body,
)
check('taskcheck: a plain checklist item gets NO ✅', 'Việc thường không ngày ✅' not in body)

# Climbing out of the brain -> 400.
resp = tick(1, 1, '', path='../../ngoai.md')
check('taskcheck: ../ is refused', status_of(resp) in (400, 404))

# Part 5: /files/taskadd (the "+ Việc" button).
first_add = add_task('Việc thêm nhanh', due='2026-08-01')
check(
    'taskadd: by default it lands in Task Inbox inside the Dashboard folder',
    isinstance(first_add, dict)
    and first_add.get('ok')
    and first_add['path'].endswith('Task Inbox.md')
    and 'Dashboard' in first_add['path'],
)
inbox = BRAIN / first_add['path']
body = inbox.read_text(encoding='utf-8')
# New brains no longer ship a seeded Task Inbox, so this is the ONLY place it gets created. The
# file it creates must have its heading, not be a bare list with one task.
check(
    'CANARY: taskadd creates the file with its heading (nothing seeds it any more)',
    body.startswith('# Task Inbox'),
)
check('taskadd: the right task line with 📅', '- [ ] Việc thêm nhanh 📅 2026-08-01' in body)
second_add = add_task('Việc 2', path=first_add['path'])
body = inbox.read_text(encoding='utf-8')
check(
    'taskadd: appended to the given file, no due date means no 📅',
    isinstance(second_add, dict)
    and second_add.get('ok')
    and body.rstrip().endswith('- [ ] Việc 2'),
)
check(
    'taskadd: the returned line points at the new task (tickable at once)',
    body.split('\n')[second_add['line'] - 1].strip() == '- [ ] Việc 2',
)
check('taskadd: ../ is refused', status_of(add_task('x', path='../../ngoai.md')) == 400)
check('taskadd: blank text -> 400', status_of(add_task('   ')) == 400)

print()
if failures:
    print(f'{len(failures)} test FAIL: {failures}')
    sys.exit(1)
print('Tất cả test dataview/tasks OK')
