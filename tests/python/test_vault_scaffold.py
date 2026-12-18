"""The standard vault layout with its bullet-journal logs.

    python tests/run.py vault_scaffold

No network. Covers: _check_structure accepts names with or without a number prefix
("01 - Daily Log" / "Daily Log" / "daily"), /vault/init creates all four log folders when they
are missing, a second run creates nothing new (idempotent), and a vault that already has a log
under another name does NOT get an extra "01 - ..." copy.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-scaftest-'))

import main  # noqa: E402

failures = []


def check(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


LOG_KEYS = ('daily', 'weekly', 'monthly', 'future')
LOG_DIRS = ('01 - Daily Log', '02 - Weekly Log', '03 - Monthly Log', '04 - Future Log')


def vault_with_folders(tag, folder_names):
    root = Path(tempfile.mkdtemp(prefix=f'naota-{tag}-'))
    for name in folder_names:
        (root / name).mkdir()
    return root


def detected_keys(root):
    return {item['key'] for item in main._check_structure(Path(root)) if item['present']}


def run_init_on(vault_path):
    """Point the brain root at `vault_path` and call /vault/init."""
    main._brain_root = lambda brain: str(vault_path)
    return asyncio.run(main.vault_init(brain='brain'))


def nested_vault(tag):
    return Path(tempfile.mkdtemp(prefix=f'naota-{tag}-')) / 'brains' / 'vault'


# 1. Name variants are all recognised.
numbered = vault_with_folders('scaf1', LOG_DIRS)
check("detect: tên chuẩn '01 - Daily Log'...", set(LOG_KEYS) <= detected_keys(numbered))

loose = vault_with_folders('scaf2', ('Daily Log', 'weekly', 'Monthly', 'future log'))
check('detect: tên không số / viết thường vẫn tính là có', set(LOG_KEYS) <= detected_keys(loose))

empty = vault_with_folders('scaf3', ())
check('detect: vault trống báo thiếu cả 4', not (set(LOG_KEYS) & detected_keys(empty)))
check(
    'detect: log là mục tuỳ chọn, không essential',
    all(not item['essential'] for item in main._check_structure(empty) if item['key'] in LOG_KEYS),
)

# 2. /vault/init fills in all four logs.
fresh = nested_vault('scaf4')
dashboard = fresh / '00 - Dashboard'
first_run = run_init_on(fresh)
check('init: chạy ok', isinstance(first_run, dict) and first_run.get('ok'))
check('init: tạo đủ 4 thư mục log đúng tên', all((fresh / d).is_dir() for d in LOG_DIRS))
check(
    'init: các mục cũ vẫn được tạo (sources/agents/wiki...)',
    all((fresh / name).is_dir() for name in ('sources', 'agents', 'wiki')),
)
check('init: có thư mục Dashboard + seed Dashboard.md', (dashboard / 'Dashboard.md').is_file())
# CANARY 03/09: Task Inbox is no longer pre-seeded. The "+ Việc" button creates it the first
# time a task is added (test_dataview_tasks guards that path), so seeding it only left an
# empty file in the Dashboard of owners who never use the feature and never opened it.
# Seeding it again would undo exactly that decision.
check('CANARY: init KHÔNG rải sẵn Task Inbox.md', not (dashboard / 'Task Inbox.md').exists())
check(
    'init: seed Dashboard.md dùng khối ```tasks chạy thật',
    '```tasks' in (dashboard / 'Dashboard.md').read_text(encoding='utf-8'),
)

second_run = run_init_on(fresh)
check(
    'init: idempotent - lần 2 không báo tạo lại log',
    isinstance(second_run, dict)
    and not any('log' in created for created in second_run.get('created', [])),
)

# 3. A log already present under another name is not duplicated.
partial = nested_vault('scaf5')
(partial / 'Daily Log').mkdir(parents=True)
run_init_on(partial)
check(
    "init: đã có 'Daily Log' thì KHÔNG tạo thêm '01 - Daily Log'",
    not (partial / '01 - Daily Log').exists() and (partial / '02 - Weekly Log').is_dir(),
)

print()
if failures:
    print(f'{len(failures)} test FAIL: {failures}')
    sys.exit(1)
print('Tất cả test scaffold OK')
