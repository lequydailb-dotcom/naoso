"""The server half of the dashboard error recorder: accept reports, group them, cap them, clear them.

    python tests/run.py loi_may_khach      (no network needed)

A JavaScript error in a customer's browser used to reach us only as a screenshot. Now
dashboard/loi-may-khach.js posts it to POST /client-errors, server/loi_may_khach.py keeps it
grouped, and the Health page reads it back from GET /client-errors.
"""

from _paths import ROOT  # noqa: E402
from _paths import SERVER  # noqa: E402
import os
import sys
import tempfile
from pathlib import Path

STATE_ROOT = tempfile.mkdtemp(prefix='naota-loi-')
os.environ['NAOTA_STATE_DIR'] = STATE_ROOT
sys.path.insert(0, str(SERVER))
import config as cfgmod  # noqa: E402

cfgmod.STATE_DIR = Path(STATE_ROOT)
import loi_may_khach as L  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


IPHONE_UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)'
SAMPLE_ERROR = {
    'msg': 'x is not defined',
    'src': '/static/app.js',
    'dong': 42,
    'cot': 7,
    'loai': 'error',
    'stack': 'at f',
    'trang': 'chat',
}


def report(*errors, version=None, user_agent=None):
    payload = {'errors': list(errors)}
    if version:
        payload['version'] = version
    if user_agent is None:
        return L.ghi(payload)
    return L.ghi(payload, user_agent)


# --- Recording and grouping ---
check('một lỗi được ghi', report(SAMPLE_ERROR, version='0.416.0', user_agent=IPHONE_UA) == 1)
report(SAMPLE_ERROR, dict(SAMPLE_ERROR), version='0.416.0', user_agent=IPHONE_UA)
groups = L.danh_sach()
check(
    'cùng thông điệp, file, dòng thì gom một nhóm và đếm số lần',
    len(groups) == 1 and groups[0]['count'] == 3,
    groups,
)
check(
    'nhóm mang phiên bản, máy, trang',
    groups[0]['version'] == '0.416.0'
    and 'iPhone' in groups[0]['ua']
    and groups[0]['trang'] == 'chat',
)
report(dict(SAMPLE_ERROR, dong=43))
check(
    'khác dòng là nhóm khác, mới nhất đứng đầu',
    len(L.danh_sach()) == 2 and L.danh_sach()[0]['dong'] == 43,
)

# --- Odd input and the limits ---
check(
    'dữ liệu lạ không làm hỏng gì',
    L.ghi(None) == 0 and L.ghi({'errors': 'x'}) == 0 and L.ghi({'errors': [1, {'msg': ''}]}) == 0,
)
fifty_errors = [{'msg': f'loi {i}', 'src': '/static/a.js', 'dong': i} for i in range(50)]
check('một lượt gửi tối đa 20 lỗi', report(*fifty_errors) == L.TOI_DA_MOI_LUOT == 20)
saved_long = report({'msg': 'a' * 5000, 'stack': 's' * 9000})
long_group = saved_long and [g for g in L.danh_sach() if g['msg'].startswith('aaa')][0]
check(
    'thông điệp và ngăn xếp bị cắt ngắn',
    len(long_group['msg']) == 500 and len(long_group['stack']) == 2000,
)
for batch in range(8):
    report(*[{'msg': f'k{batch}-{i}', 'dong': i} for i in range(20)])
check('giữ tối đa 100 nhóm', len(L.danh_sach()) == L.TOI_DA_NHOM == 100)
L.xoa_het()
check('xoá hết thì danh sách rỗng', L.danh_sach() == [])

# --- How it is wired into the server ---
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
CLIENT_ERROR_ROUTES = (
    '@app.post("/client-errors")',
    '@app.get("/client-errors")',
    '@app.post("/client-errors/clear")',
)
check(
    'có POST /client-errors, GET /client-errors, POST /client-errors/clear',
    all(route in main_source for route in CLIENT_ERROR_ROUTES),
)
check(
    'ghi file chạy ở luồng phụ, không chặn vòng sự kiện',
    'asyncio.to_thread(loi_may_khach.ghi' in main_source,
)
gitignore = (ROOT / '.gitignore').read_text(encoding='utf-8')
check(
    'file hộp đen nằm trong .gitignore (STATE_DIR mặc định là server/)',
    'server/client_errors.json' in gitignore,
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures[:4]))
    raise SystemExit(1)
print('Tất cả xanh.')
