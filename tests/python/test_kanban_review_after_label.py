"""Pin that the Kanban "needs approval" box means reviewing the result AFTER the job runs.

The flag `needs_approval` has always meant "check what the job produced": the form checkbox
read "Yêu cầu duyệt kết quả", and docs/21-viec-kanban.md describes a ticked job that runs and
then parks in `review` instead of closing. The older labels "Cần duyệt ngoại lệ" and
"Approve exception" led customers to expect a sign-off BEFORE the run. Nothing about the
behaviour changed. This file locks that behaviour in, and locks labels in both languages that
plainly say the result is what gets reviewed, with the longer explanation in an (i) block.

    python tests/python/test_kanban_review_after_label.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import tempfile
from pathlib import Path

import task_store

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


def load_locale(code):
    return json.loads((ROOT / 'dashboard' / 'i18n' / f'{code}.json').read_text(encoding='utf-8'))


vi_strings = load_locale('vi')
en_strings = load_locale('en')

# Every label tied to this box must mention the result, and the old "exception" wording is out.
REVIEW_LABEL_KEYS = (
    'kanban.need_approve',
    'kanban.act_approve',
    'kanban.st_review',
    'lenh.tk_review',
)
for key in REVIEW_LABEL_KEYS:
    vi_text = vi_strings.get(key, '')
    en_text = en_strings.get(key, '').lower()
    check(f'vi {key}: mentions the result being reviewed', 'kết quả' in vi_text)
    check(f'en {key}: mentions the result being reviewed', 'result' in en_text)
    check(f"vi {key}: no 'ngoại lệ' left", 'ngoại lệ' not in vi_text)
    check(f"en {key}: no 'exception' left", 'exception' not in en_text)

check(
    'vi info: says no approval is required before the run',
    'không bắt duyệt trước khi chạy' in vi_strings.get('kanban.need_approve_info', ''),
)
check(
    'en info: says no approval is required before the run',
    'does not ask for approval before' in en_strings.get('kanban.need_approve_info', ''),
)

# The add-job form is built in dashboard/tasks.js, between jobOptions and addFormHtml.
tasks_js = (ROOT / 'dashboard' / 'tasks.js').read_text(encoding='utf-8')
form_start = tasks_js.index('function jobOptions(file)')
form_end = tasks_js.index('function addFormHtml()')
form_code = tasks_js[form_start:form_end]
check(
    'form: the checkbox has its explanation in an (i) block',
    "phrase('kanban.need_approve')" in form_code
    and "J.body(escapeHtml(phrase('kanban.need_approve_info')))" in form_code,
)
check('form: the box value is sent with the job', "needs_approval: file.appr ? '1' : '0'" in tasks_js)

# Behaviour: a needs_approval job can be claimed at once, and finishing it parks it in review.
db_path = Path(tempfile.mkdtemp(prefix='naota-review-after-')) / 'tasks.sqlite3'
store = task_store.TaskStore(db_path)
brain_root = tempfile.mkdtemp(prefix='naota-review-after-brain-')
task_id = store.enqueue(
    brain_root, 'Đọc báo cáo', 'Đọc báo cáo', needs_approval=True, status='ready'
)
check('runtime: claimed with no approval beforehand', bool(store.claim(task_id, 'w1')))
finished = store.complete(task_id, 'w1', 'Kết quả', needs_approval=True)
check(
    'runtime: lands in review carrying its result',
    bool(finished) and finished.get('status') == 'review' and finished.get('result') == 'Kết quả',
)

if failed_checks:
    raise SystemExit(f'{len(failed_checks)} check(s) failed')
print('all ok')
