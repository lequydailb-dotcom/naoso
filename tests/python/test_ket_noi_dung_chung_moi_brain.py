"""Every MCP connection belongs to the whole of Naota and serves every brain alike,
and the model has to be told so.

    python tests/run.py ket_noi_dung_chung_moi_brain      (no network)

What went wrong once: in a second brain Naota could not see the POS tools of the
sample restaurant and decided the source "is in the shared store but not attached
to this brain". It then sent the user to the Connections page to look for an
"attach an existing source to this brain" entry that has never existed, and saved
that wrong conclusion into long-term memory, so it believed it more next time.

How the code really works: the hub builds its tools from mcp_store.resolved() for
every vault the same way, with no per-brain filter. A missing tool has only two
causes: the source is switched off, or it failed while being probed. This file
guards both halves: (1) the design still has no per-brain filter, and (2)
naota_connections states those two causes so the model never invents a third.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-mcpchung-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402

failed_checks = []
TEST_LABEL = 'POS Thử'


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  [{detail}]'
    print(line)
    if not passed:
        failed_checks.append(label)


def section_between(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


def find_test_entry(**listing_options):
    """The naota_connections entry for the test source, plus the full listing."""
    listing = json.loads(mcp_hub._connections_json(**listing_options))
    entry = next(item for item in listing if item.get('label') == TEST_LABEL)
    return listing, entry


# ---- 1. The design: nothing filters connections by brain ----
hub_source = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
discover_body = section_between(hub_source, 'async def discover_all(', '\ndef registry_inventory(')
connections_line = discover_body.split('connections = ')[1].split('\n')[0]
check(
    'CANARY: hub lấy MỌI kết nối đang bật cho mọi vault (không lọc theo brain)',
    # The call may go through asyncio.to_thread so the loop is not blocked; accept both forms.
    (
        'mcp_store.resolved(enabled_only=True)' in discover_body
        or 'asyncio.to_thread(mcp_store.resolved, enabled_only=True)' in discover_body
    )
    and 'brain' not in connections_line,
)
store_source = (SERVER / 'mcp_store.py').read_text(encoding='utf-8')
check(
    'CANARY: kho kết nối không có cột brain',
    'brain' not in section_between(store_source, 'def add_connection', 'def update_connection'),
)
console_source = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    "CANARY: trang Kết nối không có mục 'gắn nguồn cho brain' (mục đó không tồn tại)",
    'gắn nguồn' not in console_source,
)

# ---- 2. naota_connections names the real cause ----
connection_id, add_error = mcp_store.add_connection(
    'custom', {'label': TEST_LABEL, 'url': 'http://127.0.0.1:1/mcp'}
)
check('dựng được một kết nối thử', bool(connection_id), add_error)

listing, entry = find_test_entry()
model_note = listing[0]
check('phần tử đầu là ghi chú cho model', 'ghi_chu' in model_note)
check('ghi chú nói kết nối dùng chung cho MỌI brain', 'MỌI brain' in model_note['ghi_chu'])
check("và cấm nói 'gắn nguồn vào brain'", 'gắn nguồn vào brain' in model_note['ghi_chu'])
check(
    'kết nối đang bật, chưa có lỗi thì không bị dán trạng thái xấu',
    entry.get('trang_thai') in (None, 'ổn'),
    entry.get('trang_thai'),
)

# A source the probe missed must be called broken outright, with what to do about it.
_, missed_entry = find_test_entry(bo_qua={connection_id})
missed_status = missed_entry.get('trang_thai', '')
check(
    'CANARY: nguồn dò hụt thì trạng thái nói nguồn đang hỏng, không phải chưa gắn brain',
    'KHÔNG DÒ ĐƯỢC' in missed_status and 'Kết nối' in missed_status,
    missed_entry.get('trang_thai'),
)

mcp_store.toggle_connection(connection_id)
_, disabled_entry = find_test_entry()
disabled_status = disabled_entry.get('trang_thai', '')
check(
    'nguồn đang tắt thì nói đang tắt và bật lại là mọi brain dùng được',
    'ĐANG TẮT' in disabled_status and 'mọi brain' in disabled_status,
)
check(
    'mô tả tool naota_connections cũng nói dùng chung cho mọi brain',
    'DÙNG CHUNG cho mọi brain' in hub_source,
)
check(
    'danh sách nguồn dò hụt được đưa vào naota_connections',
    '_connections_json(include_ambient, hidden, bo_qua,' in hub_source,
)

print()
if failed_checks:
    print(f'ĐỎ {len(failed_checks)} mục: ' + '; '.join(failed_checks))
    raise SystemExit(1)
print('Tất cả xanh.')
