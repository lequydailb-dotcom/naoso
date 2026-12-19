#!/usr/bin/env python3
"""Build dashboard/vendor/lucide-icons.js (and the CSS variables file) from icons.manifest.json.

Run it again whenever an icon is added to or removed from the manifest:

    python tools/gen_icons.py

Each icon SVG is downloaded (Tabler for names mapped in the manifest, lucide-static otherwise,
with the lucide-static npm .tgz as a fallback when the CDN is blocked), and only its inner markup
is kept, because icons.js draws the outer <svg> itself. The generated files are COMMITTED, so the
app never needs the network at run time and works offline.

The script itself needs internet. An icon name that does not exist stops it with that name,
instead of writing a file with a missing icon (a missing icon is invisible and easy to overlook).
"""

from __future__ import annotations

import io
import json
import re
import sys
import tarfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_DASHBOARD = ROOT / 'dashboard'
MANIFEST = _DASHBOARD / 'icons.manifest.json'
OUT = _DASHBOARD / 'vendor' / 'lucide-icons.js'
OUT_CSS = _DASHBOARD / 'vendor' / 'lucide-icons.css'

LUCIDE_VERSION = '1.27.0'
# NAOTA's own look uses Tabler Icons (MIT). The manifest's "tabler" map says, for each key the
# app passes to ic(), which Tabler outline icon to draw; keys left out stay Lucide.
TABLER_VERSION = '3.31.0'
TABLER_CDN = 'https://cdn.jsdelivr.net/npm/@tabler/icons@{ver}/icons/outline/{name}.svg'
# Every Tabler icon starts with an invisible 24x24 hit-box path; the wrapper already sets the size.
TABLER_BOX = re.compile(r'<path stroke="none" d="M0 0h24v24H0z" fill="none"\s*/>')
_TABLER_MAP: dict[str, str] = {}
LUCIDE_CDN = 'https://cdn.jsdelivr.net/npm/lucide-static@{ver}/icons/{name}.svg'
# Fallback for networks that block jsdelivr and unpkg (company firewalls, agent proxies): the npm
# .tgz of the SAME version, which is exactly what the CDN serves, so the icons are identical.
#
# Do NOT switch to the lucide GitHub repo: its "1.27.0" tag is an early Lucide 1.x, a different
# icon set that lacks many names lucide-static@1.27.0 has (circle-help, for one).
LUCIDE_TGZ = 'https://registry.npmjs.org/lucide-static/-/lucide-static-{ver}.tgz'
FILE_TIMEOUT = 20
PACKAGE_TIMEOUT = 120  # the whole package takes longer than one file

# icons.js builds the outer <svg> tag, so only what sits inside it is kept.
_SVG_BODY = re.compile(r'^.*?<svg\b[^>]*>(.*)</svg>\s*$', re.DOTALL)
_XML_COMMENT = re.compile(r'<!--.*?-->', re.DOTALL)
_WHITESPACE = re.compile(r'\s+')

# Characters that would break CSS url(...) syntax, with their escapes. Everything else is left
# as is: easier to read and lighter than base64.
_URI_ESCAPES = (('%', '%25'), ('#', '%23'), ('<', '%3C'), ('>', '%3E'))
_MASK_SVG_OPEN = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' "
    "stroke='black' stroke-width='2' stroke-linecap='round' "
    "stroke-linejoin='round'>"
)

_JS_HEADER = (
    '// FILE TỰ SINH - ĐỪNG SỬA TAY.',
    f'// Nguồn: @tabler/icons@{TABLER_VERSION} (giấy phép MIT) - https://tabler.io/icons;',
    f'// tên nào chưa có trong bảng tabler của manifest thì lấy lucide-static@{LUCIDE_VERSION} (ISC).',
    '// Sinh lại: sửa dashboard/icons.manifest.json rồi chạy python tools/gen_icons.py',
)
_CSS_HEADER = (
    '/* FILE TỰ SINH - ĐỪNG SỬA TAY. */',
    f'/* Nguồn: lucide-static@{LUCIDE_VERSION} (giấy phép ISC) - https://lucide.dev */',
    '/* Sinh lại: sửa css_vars trong dashboard/icons.manifest.json rồi chạy',
    '   python tools/gen_icons.py */',
    '',
    '/* Icon dạng data URI cho những chỗ CHỈ CSS với tới được: content của',
    '   ::before/::after, background... Thẻ SVG không nhét vào content: được.',
    '   Dùng kèm lớp .ic-mask trong style.css để icon vẫn ăn currentColor. */',
)


def _manifest_names(groups: dict) -> list[str]:
    collected: list[str] = []
    for group, members in groups.items():
        if not isinstance(members, list):
            sys.exit(f"Nhóm '{group}' trong manifest phải là một danh sách.")
        collected += members
    repeated = sorted({name for name in collected if collected.count(name) > 1})
    if repeated:
        sys.exit('Tên icon bị lặp trong manifest: ' + ', '.join(repeated))
    return collected


def load_manifest() -> tuple[list[str], list[str]]:
    """Icon names and CSS-variable names from the manifest, sorted; fills the Tabler map too."""
    manifest = json.loads(MANIFEST.read_text(encoding='utf-8'))
    names = _manifest_names(manifest.get('groups', {}))
    css_names = manifest.get('css_vars', []) or []
    outside = sorted(set(css_names).difference(names))
    if outside:
        sys.exit(
            'css_vars có tên chưa nằm trong groups: '
            + ', '.join(outside)
            + '\nThêm chúng vào một nhóm trước đã.'
        )
    _TABLER_MAP.update(manifest.get('tabler', {}) or {})
    return sorted(set(names)), sorted(set(css_names))


def data_uri(body: str) -> str:
    """Wrap an icon body in a data URI usable by CSS mask/background."""
    svg = _MASK_SVG_OPEN + body.replace('"', "'") + '</svg>'
    for raw, escaped in _URI_ESCAPES:
        svg = svg.replace(raw, escaped)
    return f'url("data:image/svg+xml,{svg}")'


def _unknown_icon(name: str) -> None:
    sys.exit(
        f"Không có icon '{name}' trong lucide-static@{LUCIDE_VERSION}.\n"
        f'Tra lại tên đúng ở https://lucide.dev/icons/ rồi sửa manifest.'
    )


_package: tarfile.TarFile | None = None


def npm_package() -> tarfile.TarFile:
    """The lucide-static .tgz, downloaded once and kept in memory."""
    global _package
    if _package is not None:
        return _package
    url = LUCIDE_TGZ.format(ver=LUCIDE_VERSION)
    print(f'  (CDN không vào được, tải gói npm: {url})')
    try:
        with urllib.request.urlopen(url, timeout=PACKAGE_TIMEOUT) as resp:
            _package = tarfile.open(fileobj=io.BytesIO(resp.read()), mode='r:gz')
    except (urllib.error.URLError, OSError) as exc:
        sys.exit(f'Không tải được gói npm ({exc}). Script này cần internet.')
    return _package


def _read_text(url: str) -> str:
    with urllib.request.urlopen(url, timeout=FILE_TIMEOUT) as resp:
        return resp.read().decode('utf-8')


def fetch_tabler(name: str) -> str:
    url = TABLER_CDN.format(ver=TABLER_VERSION, name=name)
    try:
        markup = _read_text(url)
    except urllib.error.HTTPError as exc:
        sys.exit(
            f"Không có icon Tabler '{name}' ({exc.code}). Tra tên đúng ở https://tabler.io/icons rồi sửa manifest."
        )
    except urllib.error.URLError as exc:
        sys.exit(f"Không tải được icon Tabler '{name}' ({exc}). Script này cần internet.")
    return TABLER_BOX.sub('', markup)


def _from_package(name: str) -> str:
    try:
        member = npm_package().extractfile(f'package/icons/{name}.svg')
    except KeyError:
        member = None
    if member is None:
        _unknown_icon(name)
    return member.read().decode('utf-8')


def download_raw(name: str) -> str:
    """Raw SVG of one icon: Tabler when mapped, else the CDN, else the npm package.

    A CDN 404 stops at once: package and CDN hold the same version, so 404 means a wrong name,
    not a broken source, and trying further would only blur the error."""
    if name in _TABLER_MAP:
        return fetch_tabler(_TABLER_MAP[name])
    try:
        return _read_text(LUCIDE_CDN.format(ver=LUCIDE_VERSION, name=name))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            _unknown_icon(name)
        print(f"  (CDN trả HTTP {exc.code} cho '{name}', thử gói npm)")
    except urllib.error.URLError:
        pass
    return _from_package(name)


def fetch(name: str) -> str:
    """Inner markup of one icon, whitespace collapsed."""
    cleaned = _XML_COMMENT.sub('', download_raw(name))
    found = _SVG_BODY.match(cleaned)
    if found is None:
        sys.exit(f"SVG của '{name}' không đúng khuôn mong đợi, không rút được ruột.")
    body = _WHITESPACE.sub(' ', found.group(1)).strip()
    if body == '':
        sys.exit(f"Icon '{name}' rút ra rỗng.")
    return body


def _write(path: Path, lines: list[str]) -> None:
    # newline='\n' keeps LF (the repo's style); Windows text mode would write \r\n and make every
    # regeneration look like a whole-file change, hiding the real edits.
    path.write_text('\n'.join(lines), encoding='utf-8', newline='\n')


def _kilobytes(path: Path) -> str:
    return f'{path.stat().st_size / 1024:.1f}KB'


def main() -> None:
    names, css_vars = load_manifest()
    total = len(names)
    print(f'Manifest có {total} icon. Đang tải từ lucide-static@{LUCIDE_VERSION}...')

    bodies: dict[str, str] = {}
    for position, name in enumerate(names, start=1):
        bodies[name] = fetch(name)
        print(f'  [{position:3d}/{total}] {name}')

    script = list(_JS_HEADER) + ['window.LucideIcons = {']
    script += [f'  {json.dumps(name)}: {json.dumps(bodies[name])},' for name in names]
    script += ['};', f'window.LucideIconsVersion = "{LUCIDE_VERSION}";', '']
    OUT.parent.mkdir(parents=True, exist_ok=True)
    _write(OUT, script)
    print(f'\nĐã ghi {OUT.relative_to(ROOT)} - {total} icon, {_kilobytes(OUT)}.')

    sheet = list(_CSS_HEADER) + [':root {']
    sheet += [f'  --ic-{name}: {data_uri(bodies[name])};' for name in css_vars]
    sheet += ['}', '']
    _write(OUT_CSS, sheet)
    print(f'Đã ghi {OUT_CSS.relative_to(ROOT)} - {len(css_vars)} biến CSS, {_kilobytes(OUT_CSS)}.')


if __name__ == '__main__':
    main()
