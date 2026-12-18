"""plugins_host caches manifest and state reads: fast, yet never stale and never polluted.

    python tests/run.py plugins_cache     (offline)

describe() sits on the system-prompt hot path (every chat turn, Kanban task, fired reminder
and loop tick), and it used to read and parse every plugin's plugin.yaml and re-read
plugins.json once per bundled plugin. Reads are now cached by (mtime_ns, size).

That kind of cache has two real failure modes, both covered here:
- STALE: a file changes but the cache does not notice, so a plugin the user switched on
  still looks off to Naota.
- POLLUTED: callers of _read_state and _read_manifest edit the result in place and write it
  back (the plugins_host toggle), so handing out the cached object itself would quietly
  corrupt data.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see _paths.py)
import json
import os
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-plgcache-')
os.environ.setdefault('NAOTA_STATE_DIR', STATE_DIR)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import plugins_host  # noqa: E402

_failures = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


SLUG = 'thu-nghiem'
VAULT = Path(tempfile.mkdtemp(prefix='naota-plgcache-vault-'))
PLUGIN_DIR = VAULT / 'plugins' / SLUG
PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
MANIFEST = PLUGIN_DIR / 'plugin.yaml'
WATCHED_FILES = ('plugin.yaml', 'plugin.yml', 'plugins.json')


def write_manifest(enabled: bool, description: str):
    MANIFEST.write_text(
        f'name: Thử nghiệm\ndescription: {description}\nversion: 1.0\n'
        f'enabled: {str(enabled).lower()}\n'
        f'min_mode: readonly\ntools: [thu_nghiem_tool]\n',
        encoding='utf-8',
    )


def describe_plugin():
    """This test plugin's entry from describe(), or None."""
    return next(
        (entry for entry in plugins_host.describe(str(VAULT)) if entry['slug'] == SLUG),
        None,
    )


def count_file_reads(action):
    """Run `action` and return how many times it read a manifest or the state file."""
    real_read_text = Path.read_text
    reads = 0

    def counting_read_text(self, *args, **kwargs):
        nonlocal reads
        if self.name in WATCHED_FILES:
            reads += 1
        return real_read_text(self, *args, **kwargs)

    Path.read_text = counting_read_text
    try:
        action()
    finally:
        Path.read_text = real_read_text
    return reads


write_manifest(False, 'bản đầu')
(PLUGIN_DIR / 'plugin.py').write_text('def register(ctx):\n    pass\n', encoding='utf-8')

# ---- 1. The cache works: a second call reads nothing from disk ----
plugins_host.invalidate()
first_reads = count_file_reads(lambda: plugins_host.describe(str(VAULT)))
second_reads = count_file_reads(lambda: plugins_host.describe(str(VAULT)))
expect(f'lần gọi đầu có đọc file thật ({first_reads} lần đọc)', first_reads > 0)
expect(f'lần gọi thứ hai KHÔNG đọc lại file nào ({second_reads} lần đọc)', second_reads == 0)

# ---- 2. Never stale: an edited manifest shows up immediately ----
initial = describe_plugin() or {}
expect(
    "trước khi sửa: plugin đang TẮT, mô tả 'bản đầu'",
    initial.get('enabled') is False and initial.get('description') == 'bản đầu',
)

time.sleep(0.01)
write_manifest(True, 'bản sửa')
edited = describe_plugin()
expect(
    'sửa manifest xong describe thấy NGAY trạng thái mới (không thiu)',
    edited is not None and edited['enabled'] is True and edited['description'] == 'bản sửa',
)

# ---- 3. Never polluted: mutating a returned dict leaves the cache intact ----
returned_manifest, _ = plugins_host._read_manifest(PLUGIN_DIR)
returned_manifest['enabled'] = 'GIA TRI RAC'
returned_manifest['tools'].append('tool_chen_bay')
fresh_manifest, _ = plugins_host._read_manifest(PLUGIN_DIR)
expect('sửa manifest trả về không làm bẩn cache (enabled)', fresh_manifest['enabled'] is True)
expect(
    'sửa list lồng bên trong cũng không làm bẩn cache (tools)',
    fresh_manifest['tools'] == ['thu_nghiem_tool'],
)

STATE_FILE = Path(STATE_DIR) / 'plugins.json'
STATE_FILE.write_text(json.dumps({'disabled': ['mot-plugin']}), encoding='utf-8')
returned_state = plugins_host._read_state()
returned_state['disabled'].append('chen-bay')
returned_state['khoa_la'] = 1
expect(
    'sửa state trả về không làm bẩn cache',
    plugins_host._read_state() == {'disabled': ['mot-plugin']},
)

# ---- 4. invalidate() empties both read caches ----
plugins_host.describe(str(VAULT))  # warm the cache first
plugins_host.invalidate()
expect('invalidate() xoá cache manifest', not plugins_host._MANIFEST_CACHE)
expect('invalidate() xoá cache state', plugins_host._STATE_CACHE['sig'] is None)

# ---- 5. Off, on, off again within one second still reads right ----
# Coarse filesystems store mtime to the second, which is exactly why invalidate() has to
# clear the cache instead of trusting mtime alone.
for wanted in (False, True, False):
    plugins_host.set_enabled(SLUG, wanted, str(VAULT))
    seen = (describe_plugin() or {}).get('enabled')
    expect(f'toggle -> {wanted} phản ánh ngay (đọc lại thấy {seen})', seen is wanted)

# ---- 6. A broken manifest keeps reporting its error through the cache ----
time.sleep(0.01)
MANIFEST.write_text('name: [chua dong ngoac\n  : : :\n', encoding='utf-8')
broken = describe_plugin()
expect(
    'manifest hỏng: describe vẫn trả plugin kèm error',
    broken is not None and bool(broken.get('error')),
)
broken_again = describe_plugin()
expect(
    'manifest hỏng: lần đọc thứ hai (từ cache) vẫn giữ nguyên error',
    broken_again is not None and broken_again.get('error') == broken.get('error'),
)

print()
if _failures:
    print(f'FAIL {len(_failures)} test: ' + ', '.join(_failures))
    sys.exit(1)
print('TẤT CẢ PASS')
