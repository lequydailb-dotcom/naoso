"""A reminder must be ABLE to do the job the user scheduled.

    python tests/run.py nhac_hen_muc_quyen      (NO network, no engine is spawned)

Found while reviewing a batch of reminders: every date and time was right, yet
none of them could do its job when it fired, because the permission level was
hard-wired to read-only. The hub files outside actions (sending a message,
publishing a post, booking a slot) as dangerous, so at that level the agent could
not call those tools and could not even SEE them, and the prompt added "never
send anything outside" on top. So each reminder woke up on time, ran, and
reported it could not do the job, which stayed undone.

The decision: drop the blocking levels, a warning is enough. Later the safety
rule "never hand money/orders/posts/customer messages to automation" was dropped
across Naota as well: the warning returned on creation (`canh_bao`) and the red
warning box on the form were removed, and loops default to full permission just
like reminders.

Three things are locked here: full permission by default, the three levels really
build the engine differently, and the old warning is gone everywhere (no stray
copy left in the server, the plugin, CLAUDE.md or the dashboard)."""

import asyncio
import os
import re
import sys
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

state_dir = tempfile.mkdtemp(prefix='naota-nhachen-')
os.environ.setdefault('NAOTA_STATE_DIR', state_dir)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import reminders as R  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


# ---- 1. Default level and how stored values are read ----
expect('mặc định là toàn quyền', R.MUC_QUYEN_MAC_DINH == 'full')
expect('ba mức, cùng bộ từ với loop', R.VALID_MUC_QUYEN == {'suggest', 'auto', 'full'})
expect(
    'bản ghi CŨ (chưa có trường này) chạy theo mặc định, không rơi vào chỉ-đọc',
    R.muc_quyen_cua({'id': 'r_cu'}) == 'full',
)
expect(
    'mức lạ trong file cũng quy về mặc định chứ không nổ',
    R.muc_quyen_cua({'muc_quyen': 'linh tinh'}) == 'full',
)
expect(
    'mức hợp lệ thì giữ nguyên',
    all(R.muc_quyen_cua({'muc_quyen': level}) == level for level in ('suggest', 'auto')),
)

# ---- 2. The three levels really build different engines ----
# The part most worth guarding: if the card shows the right label while the engine is
# still built the old way, the bug is back, only quieter.
captured = {}


class RecordingCli:
    """Stands in for the Claude CLI engine; records the prompt it is given."""

    def __init__(self, **kwargs):
        self.kw = kwargs
        self.max_wall_s = None
        self.mcp_config = None
        self.mcp_strict = False
        self.disallowed_tools = None

    def is_available(self):
        return True

    async def query(self, prompt):
        captured['prompt'] = prompt
        yield {'type': 'final', 'content': 'xong'}


class FakeDeps:
    safe_tools = ['Read', 'Write', 'Edit']
    readonly_tools = ['Read', 'Glob', 'Grep']
    mcp_allow_patterns = staticmethod(lambda: ['mcp__naota__*'])
    aux_swap = None
    aux_model = staticmethod(lambda: None)

    @staticmethod
    def brain_root(brain):
        return state_dir

    @staticmethod
    def build_system_prompt(brain):
        return 'sysprompt'

    @staticmethod
    def apply_mcp(cli, mode='full', brain=None):
        captured['hub_mode'] = mode
        captured['hub_brain'] = brain


def build_engine_for(level):
    """Run one reminder task at `level` and return what the engine was built with."""
    captured.clear()

    def make_engine(**kwargs):
        captured['allowed_tools'] = kwargs.get('allowed_tools')
        return RecordingCli(**kwargs)

    real_engine = R.claude_engine
    R.claude_engine = make_engine
    try:
        feature = R.RemindersFeature.__new__(R.RemindersFeature)
        feature.deps = FakeDeps()
        asyncio.run(feature._run_task('brain', 'gửi link vào nhóm', level))
    finally:
        R.claude_engine = real_engine
    return dict(captured)


built = build_engine_for('full')
prompt = built['prompt']
expect(
    'toàn quyền: KHÔNG khoá allowlist (thấy được cả nhóm tool hành động ra ngoài)',
    built['allowed_tools'] is None,
)
expect('toàn quyền: hub chạy ở mức full', built['hub_mode'] == 'full')
expect(
    'toàn quyền: có truyền brain (plugin in-process cần biết vault nào)',
    built['hub_brain'] == 'brain',
)
expect(
    'toàn quyền: prompt KHÔNG còn câu cấm gửi tin ra ngoài',
    'do NOT create orders' not in prompt and 'send messages outside' not in prompt,
)
expect(
    'toàn quyền: prompt dặn đừng hỏi lại rồi ngồi đợi (không ai ngồi cạnh)',
    'Nobody is there to approve' in prompt and 'Never ask back and wait' in prompt,
)

built = build_engine_for('auto')
allowed = built['allowed_tools'] or []
expect('ghi file: allowlist là bộ tool ghi được', 'Write' in allowed)
expect('ghi file: vẫn kèm pattern MCP để gọi được tool đọc', 'mcp__naota__*' in allowed)
expect('ghi file: hub chạy ở mức auto', built['hub_mode'] == 'auto')
expect(
    'ghi file: prompt vẫn cấm hành động ra ngoài',
    'do NOT create orders' in built['prompt'] and 'send messages outside' in built['prompt'],
)

built = build_engine_for('suggest')
expect('chỉ đọc: allowlist KHÔNG có tool ghi', 'Write' not in (built['allowed_tools'] or []))
expect('chỉ đọc: hub chạy ở mức suggest', built['hub_mode'] == 'suggest')
expect('chỉ đọc: prompt nói rõ không ghi file', 'do NOT write files' in built['prompt'])

built = build_engine_for('')  # no level given: the default applies
expect(
    'không nói mức thì chạy theo mặc định (toàn quyền)',
    built['allowed_tools'] is None and built['hub_mode'] == 'full',
)

# ---- 3. The old warning is gone from every place ----
# A safety rule kept in two copies means the forgotten copy is wrong; a dropped rule
# with one copy left means users still read a warning the app no longer follows.
expect(
    'reminders.py không còn hằng cảnh báo toàn quyền',
    not hasattr(R, 'CANH_BAO_TOAN_QUYEN'),
)
reminders_src = (SERVER / 'reminders.py').read_text(encoding='utf-8')
expect('endpoint tạo không còn trả canh_bao', '"canh_bao"' not in reminders_src)

plugin_src = (ROOT / 'system' / 'plugins' / 'naota-schedule' / 'plugin.py').read_text(
    encoding='utf-8'
)
expect('tool naota_schedule không còn đọc lại cảnh báo', 'data.get("canh_bao")' not in plugin_src)
expect(
    'tool naota_schedule nói mức quyền của nhắc hẹn vừa tạo',
    'data.get("muc_quyen")' in plugin_src,
)
expect('tool nhận tham số muc_quyen', '"muc_quyen"' in plugin_src)

claude_md = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
for label, needle, present in (
    ('CLAUDE.md không còn bắt đọc lại nguyên văn cảnh báo', 'read it back VERBATIM', False),
    ('CLAUDE.md vẫn dạy tham số muc_quyen', 'muc_quyen', True),
    ('CLAUDE.md: loop tạo từ chat mặc định full', 'defaults to `mode: full`', True),
    ('CLAUDE.md không còn cấm tự đặt full', 'NEVER set `mode: full`', False),
):
    expect(label, (needle in claude_md) == present)

# ---- 4. Dashboard: the level is shown, the red box and confirm() are gone ----
# Reminders are created and edited on the Tasks page (dashboard/tasks.js); console.js
# keeps no old form.
tasks_js = (ROOT / 'dashboard' / 'tasks.js').read_text(encoding='utf-8')
expect(
    'chi tiết nhắc hẹn và loop hiện mức quyền',
    re.search(r"pairHtml\(\s*phrase\('nv\.lp\.mode'\),\s*\[\s*`<span class=\"nv-lvl", tasks_js)
    is not None
    and "(entry.raw || {}).muc_quyen || 'full'" in tasks_js,
)
expect('form có ô chọn mức quyền', 'data-k="mq"' in tasks_js)
expect(
    'không còn confirm() khi lưu toàn quyền',
    'si_full_confirm' not in tasks_js and 'si_toggle_confirm' not in tasks_js,
)
expect('lời nhắc mới mặc định toàn quyền trên form', "const lv = file.mq || 'full';" in tasks_js)
expect(
    'loop sửa trên form giữ mức của nó, thiếu thì toàn quyền',
    "lmode: loop.mode || 'full'" in tasks_js,
)
expect(
    'ô mức quyền chỉ hiện với kiểu tự-làm',
    re.search(
        r"file\.mode === 'do'\s*\? `<div class=\"nv-fld\"><span>\$\{escapeHtml\(phrase\('nv\.lp\.mode'\)\)\}",
        tasks_js,
    )
    is not None,
)
expect(
    'form gửi muc_quyen lên server khi tạo và khi sửa',
    re.search(r"muc_quyen: file\.mq \|\| 'full',\s*call: !!file\.call", tasks_js) is not None
    and "muc_quyen: file.mq || 'full',\n" in tasks_js,
)
expect(
    'mức toàn quyền nổi bật bằng dòng ghi chú đậm hơn',
    "lv === 'full' ? ' full' : ''" in tasks_js,
)

if failed_labels:
    raise SystemExit(f'\nFAIL - test_nhac_hen_muc_quyen: {len(failed_labels)} lỗi: {failed_labels}')
print('\nOK - test_nhac_hen_muc_quyen: tất cả pass')
