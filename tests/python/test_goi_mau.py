"""One sample pack followed from start to end: inspect, install, call its tool, uninstall, and
uninstall again after the owner edited what it put in the brain.

Run with `python tests/run.py goi_mau`. Plain script: no pytest, no network, no real brain.

`test_goi_chay_ma.py` installs a pack too, so why this file? This pack ships BOTH kinds of
capability, and the two are created and removed in different ways, which is where bugs like to sit:

  - the plugin stays INSIDE the pack folder, so removing it is one `rmtree` and costs nobody work;
  - the skill is written into the owner's BRAIN, where they keep editing. Wiping their edits on
    uninstall is the worst an installer can do: the pack comes back in three seconds, their
    writing does not.

The pack is assembled in memory. It once came from `examples/packs/`, but real packs now live in
their own store repo (`vuongtex/naota-store`); a NAOTA test must not lean on another repo's
content, and even less on the network.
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
PLUGIN_SLUG = 'tinh-gia'

MANIFEST = """format: naota-pack
spec: 1
id: naota.tinh-gia
version: 1.0.2
name:
  vi: Tính giá bán
description:
  vi: Từ giá vốn ra giá niêm yết.
compat:
  app: '>=0.55.25'
provides:
  plugins:
    - plugins/tinh-gia
  skills:
    - skills/dat-gia-ban
"""

PLUGIN_YAML = """slug: tinh-gia
name: Tính giá bán
version: 1.0.2
min_mode: readonly
enabled: true
hooks: []
tools: [naota_tinh_gia_ban]
"""

# Same pricing rule as the store pack: price = cost grossed up for the margin and VAT, rounded UP
# to the step, then the margin that rounding really produced is reported. The expected numbers
# further down come from this rule.
PLUGIN_PY = """import json
import math

SCHEMA = {
    "type": "object",
    "properties": {"gia_von": {"type": "number"}},
    "required": ["gia_von"],
}


def _number(args, key, default=None):
    value = args.get(key, default)
    return float(value)


def _price(args, ctx):
    args = dict(args or {})
    try:
        cost = _number(args, "gia_von")
    except (TypeError, ValueError):
        return "ERROR: gia_von must be a number."
    if cost <= 0:
        return "ERROR: gia_von must be above zero."
    margin = _number(args, "bien_loi_nhuan", 30)
    if margin >= 100:
        return "ERROR: bien_loi_nhuan must stay below 100."
    vat_factor = 1 + _number(args, "vat", 0) / 100.0
    step = _number(args, "lam_tron", 1000)
    target = cost / (1 - margin / 100.0) * vat_factor
    listed = target if step <= 0 else math.ceil(target / step) * step
    net = listed / vat_factor
    result = {
        "gia_niem_yet": round(listed, 2),
        "bien_loi_nhuan_thuc": round((net - cost) / net * 100.0, 2),
    }
    return json.dumps(result, ensure_ascii=False)


def register(ctx):
    ctx.register_tool(
        name="naota_tinh_gia_ban",
        description="Tinh gia ban tu gia von",
        handler=_price,
        min_mode="readonly",
        schema=SCHEMA,
    )
"""

SKILL_MD = """---
name: Cách đặt giá bán
group: Bán hàng
description: Biên lợi nhuận và markup khác nhau thế nào khi đặt giá.
---

# Cách đặt giá bán

Markup chia trên giá VỐN, biên lợi nhuận chia trên giá BÁN. Chưa rõ thì hỏi lại rồi mới tính.
"""

PACK_FILES = {
    'naota-pack.yaml': MANIFEST,
    f'plugins/{PLUGIN_SLUG}/plugin.yaml': PLUGIN_YAML,
    f'plugins/{PLUGIN_SLUG}/plugin.py': PLUGIN_PY,
    f'skills/{SKILL_SLUG}/SKILL.md': SKILL_MD,
}

# Module level paths the installer writes to, each pointed into the scratch folder for the run.
REDIRECTED_PATHS = (
    (packs, 'PACKS_DIR', 'packs'),
    (packs, 'LEDGER', 'packs.json'),
    (pack_install, 'LEDGER', 'packs.json'),
    (pack_install, 'STAGING', 'packs-staging'),
    (plugins_host, '_STATE_PATH', 'plugins.json'),
    (pack_vault, 'HIEU_UNG_DIR', 'packs-state'),
)

_red = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _red.append(label)


def zipped_pack() -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for member, body in PACK_FILES.items():
            bundle.writestr(member, body)
    return raw.getvalue()


def routed_tools(rebuild=True):
    """Tool routing table a full access engine sees; by default the plugin cache is rebuilt."""
    if rebuild:
        plugins_host.invalidate()
    return plugins_host.plugin_tools('full', None)[1]


def tool_is_routed(name):
    return name in routed_tools()


def installed_vault_items(result, key, field):
    return [item[field] for item in (result.get('vault') or {}).get(key) or []]


@contextmanager
def scratch_install_dirs(scratch):
    originals = {(module, attr): getattr(module, attr) for module, attr, _ in REDIRECTED_PATHS}
    for module, attr, relative in REDIRECTED_PATHS:
        setattr(module, attr, scratch / relative)
    try:
        yield
    finally:
        for (module, attr), value in originals.items():
            setattr(module, attr, value)


def step_inspect(pack_zip):
    """Inspection alone has to describe the whole pack while nothing is installed yet."""
    report = pack_install.soi(pack_zip, ZIP_NAME)
    expect('this Naota build can read the pack', report.get('ok') is True)
    expect('the id matches the manifest', report.get('id') == PACK_ID)
    expect('a .py file puts it in the code tier', report.get('tier') == 'code')
    expect('the plugin is listed', report.get('plugins') == [PLUGIN_SLUG])
    expect(
        'the skill that will go into the brain is listed',
        (report.get('vault') or {}).get('skills') == [SKILL_SLUG],
    )
    expect('no part of the pack was dropped for an error', not report.get('error'))
    expect('inspecting does not create the tool', not tool_is_routed(TOOL))
    return report


def step_install(report, brain, skill_file):
    """After install the tool is on the hub and the skill file sits in the brain."""
    result = pack_install.cai(
        report['staging_id'], report['sha256'], enable=True, brain_root=str(brain)
    )
    expect('install succeeds', result.get('ok') is True)
    expect(
        'the skill is added to the open brain',
        installed_vault_items(result, 'them', 'khoa') == [f'skills/{SKILL_SLUG}'],
    )
    expect('and the file really exists', skill_file.is_file())

    cards = {plugin['slug']: plugin for plugin in plugins_host.describe()}
    card = cards.get(PLUGIN_SLUG, {})
    expect("the plugin card names 'pack' as its source", card.get('source') == 'pack')
    expect("and it is truly loaded, not 'on (not loaded)'", card.get('loaded') is True)
    expect('the tool reaches the hub for every engine', tool_is_routed(TOOL))


def step_call_tool():
    """Showing up is not enough: the tool must return the right numbers."""
    call = routed_tools(rebuild=False)[TOOL]['call']
    price = json.loads(asyncio.run(call({'gia_von': 120000, 'vat': 8})))
    expect('the listed price is rounded and includes VAT', price['gia_niem_yet'] == 186000.0)
    margin_after_rounding = price['bien_loi_nhuan_thuc']
    expect(
        'it reports the REAL margin after rounding, not the margin it was given',
        margin_after_rounding != 30.0 and 30.0 < margin_after_rounding < 31.0,
    )
    refused = asyncio.run(call({'gia_von': 100, 'bien_loi_nhuan': 120}))
    expect(
        'bad input gives a readable ERROR line instead of raising',
        isinstance(refused, str) and refused.startswith('ERROR:'),
    )


def step_uninstall_after_owner_edit(skill_file):
    """Once edited the skill belongs to the owner: uninstall must say so first and keep it."""
    edited = skill_file.read_text(encoding='utf-8') + '\n\nGhi chú riêng của tôi.\n'
    skill_file.write_bytes(edited.encode('utf-8'))
    plan = pack_install.ke_hoach_go(PACK_ID)
    expect(
        'the uninstall dialog warns AHEAD that the edited item stays',
        installed_vault_items(plan, 'giu', 'slug') == [SKILL_SLUG],
    )

    result = asyncio.run(pack_install.go(PACK_ID))
    expect('uninstall succeeds', result.get('ok') is True)
    expect('the tool is gone from every engine', not tool_is_routed(TOOL))
    expect('the pack folder is gone', not (packs.PACKS_DIR / PACK_ID).exists())
    expect('the edited skill is KEPT', skill_file.is_file())


def step_reinstall_and_clean_uninstall(pack_zip, brain, skill_file):
    """A skill nobody touched since install is removed completely on uninstall."""
    skill_dir = skill_file.parent
    shutil.rmtree(skill_dir)
    report = pack_install.soi(pack_zip, ZIP_NAME)
    pack_install.cai(report['staging_id'], report['sha256'], enable=True, brain_root=str(brain))
    expect('a second install works', skill_file.is_file())
    asyncio.run(pack_install.go(PACK_ID))
    expect('an untouched skill is wiped on uninstall', not skill_dir.exists())
    expect(
        'the effects ledger is cleaned up as well',
        not (pack_vault.HIEU_UNG_DIR / f'{PACK_ID}.json').exists(),
    )


def run_lifecycle(scratch):
    packs.PACKS_DIR.mkdir()
    brain = scratch / 'brain'
    (brain / 'skills').mkdir(parents=True)
    skill_file = brain / 'skills' / SKILL_SLUG / 'SKILL.md'
    # Start from cold caches so nothing from module import leaks into the run.
    packs.invalidate()
    plugins_host.invalidate()
    plugins_host._STATE_CACHE.update(sig=None, data=None)
    pack_zip = zipped_pack()

    report = step_inspect(pack_zip)
    step_install(report, brain, skill_file)
    step_call_tool()
    step_uninstall_after_owner_edit(skill_file)
    step_reinstall_and_clean_uninstall(pack_zip, brain, skill_file)


with tempfile.TemporaryDirectory() as tempdir:
    with scratch_install_dirs(Path(tempdir)):
        run_lifecycle(Path(tempdir))

print()
if _red:
    print(f'{len(_red)} kiểm tra ĐỎ: ' + '; '.join(_red))
    sys.exit(1)
print('Gói mẫu: tất cả xanh.')
