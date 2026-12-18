"""The self-learning log reads deep enough for paging to have something to page through.

    python tests/run.py nhat_ky_hoc_sau

The dashboard now pages the "Nhật ký học" panel, but paging only matters if the endpoint
returns more than one page. The old endpoint stopped at the 3 newest FILES, and the log is
written one file per day, so however often the user pressed "Sau" they only ever saw three
days. Fixing the dashboard without fixing this would look done while doing nothing.

There still has to be a CAP: a brain running for years holds hundreds of log files, and a
large `limit` from a caller must not pull a whole year into one response.

Offline; the vault lives in a temp folder.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-hoclog-'))

failures = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note) + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


import main  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

DAYS = 30
ENTRIES_PER_DAY = 2  # 60 entries in total; the old 3-file limit could only show 6


def write_learn_log(vault):
    log_dir = vault / 'Naota' / 'learn-log'
    log_dir.mkdir(parents=True)
    for day in range(1, DAYS + 1):
        stamp = f'2026-07-{day:02d}'
        (log_dir / f'{stamp}.md').write_text(
            f'## [{stamp} 08:00] học buổi sáng\nnội dung\n\n'
            f'## [{stamp} 20:00] học buổi tối\nnội dung\n',
            encoding='utf-8',
        )


def use_vault(path):
    # The endpoint reads the vault through deps.brain_root (bound once at register time),
    # not main._brain_root, so patch the place it really asks.
    main.learn_feature.deps.brain_root = lambda brain='brain': str(path)


vault = Path(tempfile.mkdtemp(prefix='naota-hocvault-')) / 'brain'
write_learn_log(vault)

main.cfgmod.gate_active = lambda: False  # keep real auth out of the test
use_vault(vault)
# base_url must be an IP: with the login gate off, web_security restricts Host against DNS
# rebinding, and TestClient's default "testserver" is not on the allowlist.
client = TestClient(main.app, base_url='http://127.0.0.1')


def fetch_log(limit):
    response = client.get(f'/learn/log?brain=brain&limit={limit}')
    return response.status_code, (response.json() or {}).get('entries', [])


status, ten = fetch_log(10)
expect('endpoint trả 200', status == 200, status)
expect('limit nhỏ vẫn tôn trọng đúng limit', len(ten) == 10, len(ten))
expect('mới nhất đứng trước', ten and '2026-07-30' in ten[0], ten[0][:30] if ten else '')

status, many = fetch_log(200)
# The key point: stopping at 3 files would cap this at 6 entries and make paging pointless.
expect(
    'CANARY: limit lớn đọc quá 3 file cũ (nếu không thì không có gì để lật trang)',
    len(many) > 6,
    len(many),
)
expect('đọc được tới hết 30 ngày đã ghi', len(many) == DAYS * ENTRIES_PER_DAY, len(many))

status, huge = fetch_log(5000)
expect('có TRẦN, không đọc vô hạn theo limit người gọi', len(huge) <= 500, len(huge))

status, clamped = fetch_log(0)
expect(
    'limit 0 hay âm thì kẹp về mức tối thiểu, không trả rỗng khó hiểu',
    len(clamped) >= 1,
    len(clamped),
)

# A brain that has never learned anything must not crash the endpoint.
use_vault(Path(tempfile.mkdtemp(prefix='naota-hocrong-')))
status, entries = fetch_log(50)
expect('brain chưa có nhật ký thì trả rỗng êm', status == 200 and entries == [], (status, entries))

if failures:
    print('\nFAIL - test_nhat_ky_hoc_sau: ' + str(len(failures)) + ' lỗi: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_nhat_ky_hoc_sau: tất cả pass')
