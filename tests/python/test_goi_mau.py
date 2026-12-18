"""A real pack taken through its whole life: inspect, install, call its tool, uninstall, including
the case where the owner has edited what it installed.

    python tests/run.py goi_mau

No pytest, no network, no real brain.

Why this is separate from `test_goi_chay_ma.py` (which also installs a pack): this pack carries
BOTH kinds of capability, and they live and die differently, which is exactly where bugs hide.

  - The plugin lives INSIDE the pack folder. Uninstalling is an `rmtree`; nobody loses work.
  - The skill lives in the owner's BRAIN, where they make their own edits. Deleting their work
    on uninstall is the worst thing an installer can do: a pack reinstalls in three seconds,
    what they wrote does not come back.

The pack is built inside the test, not read from disk. It used to come from `examples/packs/`,
but real packs moved to their own store repo (`vuongtex/naota-store`), and a NAOTA test must not
depend on another repo's content, let alone on the network.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import io
import json
import shutil
import sys
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pack_install
import pack_vault
import packs
import plugins_host

PACK_ID = 'naota.tinh-gia'
TOOL = 'naota_tinh_gia_ban'
ZIP_NAME = 'naota-tinh-gia.zip'
SKILL_SLUG = 'dat-gia-ban'

MANIFEST = """format: naota-pack
spec: 1
id: naota.tinh-gia
version: 1.0.0
name: {vi: "Tính giá bán"}
description: {vi: "Từ giá vốn ra giá niêm yết."}
compat: {app: ">=0.55.25"}
provides:
  plugins: [plugins/tinh-gia]
  skills: [skills/dat-gia-ban]
"""

PLUGIN_YAML = """name: Tính giá bán
slug: tinh-gia
version: 1.0.0
enabled: true
min_mode: readonly
tools:
  - naota_tinh_gia_ban
hooks: []
"""

# The same core as the real pack in the store: cost plus margin, round the final price UP, then
# report the margin actually achieved after rounding. The expected numbers below follow from it.
PLUGIN_PY = """import json, math


def _tinh(args, ctx):
    args = args or {}
    try:
        von = float(args.get("gia_von"))
    except (TypeError, ValueError):
        return "ERROR: 'gia_von' phai la so."
    if von <= 0:
        return "ERROR: 'gia_von' phai lon hon 0."
    bien = float(args.get("bien_loi_nhuan", 30))
    if bien >= 100:
        return "ERROR: 'bien_loi_nhuan' phai nho hon 100."
    vat = float(args.get("vat", 0))
    buoc = float(args.get("lam_tron", 1000))
    can = von / (1 - bien / 100.0) * (1 + vat / 100.0)
    niem_yet = math.ceil(can / buoc) * buoc if buoc > 0 else can
    truoc_vat = niem_yet / (1 + vat / 100.0)
    lai = truoc_vat - von
    return json.dumps({"gia_niem_yet": round(niem_yet, 2),
                       "bien_loi_nhuan_thuc": round(lai / truoc_vat * 100.0, 2)},
                      ensure_ascii=False)


def register(ctx):
    ctx.register_tool(name="naota_tinh_gia_ban", description="Tinh gia ban tu gia von",
                      handler=_tinh, min_mode="readonly",
                      schema={"type": "object",
                              "properties": {"gia_von": {"type": "number"}},
                              "required": ["gia_von"]})
"""

SKILL_MD = """---
name: Đặt giá bán
description: Phân biệt biên lợi nhuận với markup khi đặt giá bán.
group: Bán hàng
---

# Đặt giá bán

Biên tính trên giá BÁN, markup tính trên giá VỐN. Hỏi lại trước khi tính.
"""

PACK_FILES = {
    'naota-pack.yaml': MANIFEST,
    'plugins/tinh-gia/plugin.yaml': PLUGIN_YAML,
    'plugins/tinh-gia/plugin.py': PLUGIN_PY,
    'skills/dat-gia-ban/SKILL.md': SKILL_MD,
}

# Every module-level path the installer touches, redirected into the scratch folder.
REDIRECTED_PATHS = (
    (packs, 'PACKS_DIR', 'packs'),
    (packs, 'LEDGER', 'packs.json'),
    (pack_install, 'LEDGER', 'packs.json'),
    (pack_install, 'STAGING', 'packs-staging'),
    (plugins_host, '_STATE_PATH', 'plugins.json'),
    (pack_vault, 'HIEU_UNG_DIR', 'packs-state'),
)

_failures = []


def expect(ten, cond):
    print(('ok   ' if cond else 'FAIL ') + ten)
    if not cond:
        _failures.append(ten)


def build_pack_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, text in PACK_FILES.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def tool_is_routed(name):
    """Is the tool visible to every engine right now? Rebuilds the plugin cache first."""
    plugins_host.invalidate()
    _, route = plugins_host.plugin_tools('full', None)
    return name in route


@contextmanager
def scratch_install_dirs(scratch):
    saved = [getattr(module, attr) for module, attr, _ in REDIRECTED_PATHS]
    for module, attr, relative in REDIRECTED_PATHS:
        setattr(module, attr, scratch / relative)
    try:
        yield
    finally:
        for (module, attr, _), value in zip(REDIRECTED_PATHS, saved):
            setattr(module, attr, value)


def step_inspect(pack_zip):
    """Inspecting must describe the pack fully BEFORE anything is installed."""
    report = pack_install.soi(pack_zip, ZIP_NAME)
    expect('gói đọc được bằng bản Naota hiện tại', report.get('ok') is True)
    expect('id khớp tên khai trong manifest', report.get('id') == PACK_ID)
    expect('xếp đúng bậc code vì có tệp .py', report.get('tier') == 'code')
    expect('liệt kê plugin trong gói', report.get('plugins') == ['tinh-gia'])
    expect(
        'liệt kê kỹ năng sẽ ghi vào brain',
        (report.get('vault') or {}).get('skills') == [SKILL_SLUG],
    )
    expect('không phần nào của gói bị bỏ qua vì lỗi', not report.get('error'))
    expect('tool chưa tồn tại khi mới chỉ soi', not tool_is_routed(TOOL))
    return report


def step_install(report, brain, skill_file):
    """The tool must reach the hub and the skill must land in the brain."""
    result = pack_install.cai(
        report['staging_id'], report['sha256'], enable=True, brain_root=str(brain)
    )
    expect('cài xong', result.get('ok') is True)
    added = [item['khoa'] for item in (result.get('vault') or {}).get('them') or []]
    expect('kỹ năng được thêm vào brain đang mở', added == ['skills/dat-gia-ban'])
    expect('và tệp có thật trên đĩa', skill_file.is_file())

    card = {plugin['slug']: plugin for plugin in plugins_host.describe()}.get('tinh-gia', {})
    expect("thẻ plugin ghi nguồn là 'pack'", card.get('source') == 'pack')
    expect("và đang nạp thật, không phải 'bật (chưa nạp)'", card.get('loaded') is True)
    expect('tool ra tới hub cho mọi engine', tool_is_routed(TOOL))


def step_call_tool():
    """Being present is not enough: the numbers it returns must be right."""
    _, route = plugins_host.plugin_tools('full', None)
    call = route[TOOL]['call']
    price = json.loads(asyncio.run(call({'gia_von': 120000, 'vat': 8})))
    expect('gọi tool ra giá niêm yết đã tròn và đã gồm VAT', price['gia_niem_yet'] == 186000.0)
    real_margin = price['bien_loi_nhuan_thuc']
    expect(
        'và trả BIÊN THỰC sau khi tròn, không trả lại con số vừa nhập',
        real_margin != 30.0 and 30.0 < real_margin < 31.0,
    )
    bad_input = asyncio.run(call({'gia_von': 100, 'bien_loi_nhuan': 120}))
    expect(
        'đầu vào sai trả câu ERROR đọc được chứ không ném exception',
        isinstance(bad_input, str) and bad_input.startswith('ERROR:'),
    )


def step_uninstall_after_owner_edit(skill_file):
    """An edited skill is the owner's work now: the uninstaller must announce and keep it."""
    skill_file.write_bytes(skill_file.read_bytes() + '\n\nGhi chú riêng của tôi.\n'.encode('utf-8'))
    plan = pack_install.ke_hoach_go(PACK_ID)
    kept = [item['slug'] for item in (plan.get('vault') or {}).get('giu') or []]
    expect('hộp gỡ báo TRƯỚC là sẽ giữ mục đã sửa', kept == [SKILL_SLUG])

    result = asyncio.run(pack_install.go(PACK_ID))
    expect('gỡ xong', result.get('ok') is True)
    expect('tool biến khỏi mọi engine', not tool_is_routed(TOOL))
    expect('thư mục gói không còn', not (packs.PACKS_DIR / PACK_ID).exists())
    expect('kỹ năng đã sửa thì GIỮ LẠI', skill_file.is_file())


def step_reinstall_and_clean_uninstall(pack_zip, brain, skill_file):
    """Untouched since install, the skill must disappear completely on uninstall."""
    skill_dir = brain / 'skills' / SKILL_SLUG
    shutil.rmtree(skill_dir)
    report = pack_install.soi(pack_zip, ZIP_NAME)
    pack_install.cai(report['staging_id'], report['sha256'], enable=True, brain_root=str(brain))
    expect('cài lại lần hai được', skill_file.is_file())
    asyncio.run(pack_install.go(PACK_ID))
    expect('chưa sửa gì thì gỡ xoá sạch kỹ năng', not skill_dir.exists())
    expect(
        'sổ hiệu ứng dọn theo, không để lại vết',
        not (pack_vault.HIEU_UNG_DIR / f'{PACK_ID}.json').exists(),
    )


def run_lifecycle(scratch):
    packs.PACKS_DIR.mkdir()
    brain = scratch / 'brain'
    (brain / 'skills').mkdir(parents=True)
    skill_file = brain / 'skills' / SKILL_SLUG / 'SKILL.md'
    packs.invalidate()
    plugins_host.invalidate()
    plugins_host._STATE_CACHE.update(sig=None, data=None)
    pack_zip = build_pack_zip()

    report = step_inspect(pack_zip)
    step_install(report, brain, skill_file)
    step_call_tool()
    step_uninstall_after_owner_edit(skill_file)
    step_reinstall_and_clean_uninstall(pack_zip, brain, skill_file)


with tempfile.TemporaryDirectory() as tempdir:
    scratch = Path(tempdir)
    with scratch_install_dirs(scratch):
        run_lifecycle(scratch)

print()
if _failures:
    print(f'{len(_failures)} kiểm tra ĐỎ: ' + '; '.join(_failures))
    sys.exit(1)
print('Gói mẫu: tất cả xanh.')
