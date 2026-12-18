"""Đổi trợ lý giữa lúc một lượt đang chạy không được làm dashboard đứng hình.

    python tests/run.py doi_tro_ly

Lỗi đã gặp: trợ lý chạy Gemini qua Antigravity CLI đang trả lời, bấm sang
trợ lý khác thì màn hình không đổi một lúc lâu. Trang Cộng sự đổi trợ lý
bằng ba request nối nhau (/sessions?channel=..., /sessions/new,
/sessions/{id}), nên hễ event loop của server bị chặn là cả ba xếp hàng chờ.
Test này khoá bốn chỗ từng chặn loop:

1. aux_engine.availability hỏi thẳng `agy models` (tới 80 giây) từ code
   async của việc nền (học sau lượt chat, Kanban, nhắc hẹn, loop).
2. Ba route phiên là `async def` làm sqlite đồng bộ ngay trên loop.
3. Hub dò MCP (giải mã kho kết nối, đọc mọi SKILL.md, nạp plugin) chạy đồng
   bộ trên loop, mà mỗi lượt agy là một tiến trình mới gọi lại hub.
4. Engine agy đọc hết stdout rồi mới đọc stderr: stderr đầy ống là lượt
   treo.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import inspect
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-doitroly-'))

import antigravity_cli  # noqa: E402
import aux_engine  # noqa: E402

failures = []


def expect(name, cond):
    print(('  OK   ' if cond else '  FAIL ') + name)
    if not cond:
        failures.append(name)


# == 1. availability không bao giờ gọi bản chặn ==
_original = (
    antigravity_cli.find_antigravity_cli,
    antigravity_cli.auth_status,
    antigravity_cli.auth_status_nen,
)
da_goi_chan = []


def _chan(*a, **k):
    da_goi_chan.append(1)
    return {'connected': True}


try:
    antigravity_cli.find_antigravity_cli = lambda: '/usr/bin/agy'
    antigravity_cli.auth_status = _chan
    antigravity_cli.auth_status_nen = lambda: {'connected': True}
    passed, _ = aux_engine.availability({'provider': aux_engine.ANTIGRAVITY}, {})
    expect('đã đăng nhập (theo cache) thì khả dụng', passed)
    expect('CANARY: không gọi auth_status() chặn loop', not da_goi_chan)

    antigravity_cli.auth_status_nen = lambda: {'connected': False, 'error': '', 'dang_kiem': True}
    passed, _ = aux_engine.availability({'provider': aux_engine.ANTIGRAVITY}, {})
    expect('mới khởi động, cache đang kiểm: cứ cho chạy', passed)

    antigravity_cli.auth_status_nen = lambda: {'connected': False, 'error': 'chưa đăng nhập'}
    passed, why = aux_engine.availability({'provider': aux_engine.ANTIGRAVITY}, {})
    expect('chưa đăng nhập thật thì vẫn báo không khả dụng', not passed and 'chưa đăng nhập' in why)
finally:
    (
        antigravity_cli.find_antigravity_cli,
        antigravity_cli.auth_status,
        antigravity_cli.auth_status_nen,
    ) = _original

# == 2. route phiên chạy ở threadpool ==
import main  # noqa: E402

for label in ('sessions_list', 'sessions_new', 'sessions_get'):
    expect(
        f'{label} là def thường (FastAPI chạy ở threadpool, không chặn loop)',
        not inspect.iscoroutinefunction(getattr(main, label)),
    )
# tab Cài đặt trợ lý báo "Không tải được trợ lý này" khi một lượt chat đang
# chạy, vì bốn route nó cần xếp hàng trên loop quá 12 giây.
for label in ('list_agents', 'agent_get', 'list_skills', 'settings_get'):
    expect(
        f'{label} là def thường (tab Cài đặt trợ lý không chờ loop)',
        not inspect.iscoroutinefunction(getattr(main, label)),
    )
_st = (ROOT / 'dashboard' / 'studio.js').read_text(encoding='utf-8')
expect(
    'trình sửa trợ lý thử lại một lần khi lượt đầu hết giờ, trước khi báo lỗi',
    "if (full && !full.error && typeof full.prompt !== 'string') full = await requestJson(url);"
    in _st,
)
expect(
    'và nói Đang tải thay vì để khung trống',
    'host.innerHTML = loadingHtml();' in _st.split('async function editAgent', 1)[1][:1500]
    and 'const loadingHtml = () => `<div class="empty pg-loading">${escHtml(t(\'common.loading\'))}</div>`;'
    in _st,
)
_vo = inspect.getsource(main.voice_options)
expect(
    '/voice/options hỏi `agy models` ở luồng phụ',
    'asyncio.to_thread(_agy_models, model_cfg)' in _vo
    and 'antigravity_cli.list_models' in inspect.getsource(main._agy_models),
)

# == 3. hub dò MCP: phần đồng bộ ra luồng phụ ==
import mcp_hub  # noqa: E402

# The dial lives in `_discover_all_cached`; `discover_all` only adds the
# tools of one turn.
_dis = inspect.getsource(mcp_hub._discover_all_cached)
expect('giải mã kho kết nối ở luồng phụ', 'asyncio.to_thread(mcp_store.resolved' in _dis)
expect(
    'dựng tool builtin (đọc mọi SKILL.md) ở luồng phụ',
    '_builtin_tools, mode' in _dis and 'asyncio.to_thread(\n        _builtin_tools' in _dis,
)
expect('nạp plugin ở luồng phụ', 'asyncio.to_thread(plugins_host.plugin_tools' in _dis)

# == 4. agy: stderr đọc song song ==
_ml = (
    inspect.getsource(antigravity_cli.AntigravityCLI._mot_luot)
    if hasattr(antigravity_cli, 'AntigravityCLI')
    else inspect.getsource(antigravity_cli)
)
expect(
    'stderr đọc ở luồng riêng, không chờ stdout đóng',
    'iter(proc.stderr.readline' in _ml and 'proc.stderr.read()' not in _ml,
)

if failures:
    raise SystemExit(f'\nFAIL - test_doi_tro_ly_khong_dung_hinh: {len(failures)} lỗi')
print('\nOK - test_doi_tro_ly_khong_dung_hinh: tất cả pass')
