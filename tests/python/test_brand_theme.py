"""Operator theme at STATE_DIR/branding/theme.css. Run:

    python tests/run.py brand_theme

No network. Covers: no file means the page is unchanged; a file present means a <link> after the
bundled stylesheets with a content hash; the default-mode marker seeds localStorage before the
inline theme script; the route serves the file and is public (the login screen is themed too)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile


# Always a fresh temp dir: this test deletes branding/theme.css, and with an inherited
# NAOTA_STATE_DIR it would delete a real operator theme.
os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-themetest-')

import main  # noqa: E402
import config as cfg_mod  # noqa: E402

_failures = []


def record(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


def fetch_page():
    return asyncio.run(main.root()).body.decode('utf-8')


theme_file = cfg_mod.BRANDING_DIR / 'theme.css'
if theme_file.exists():
    theme_file.unlink()

page_html = fetch_page()
record('no theme file -> no theme link', '/brand-theme.css' not in page_html)

cfg_mod.BRANDING_DIR.mkdir(parents=True, exist_ok=True)
theme_file.write_text(':root{--accent:#33B560}', encoding='utf-8')
page_html = fetch_page()
link_idx = page_html.find('href="/brand-theme.css?v=')
record('theme link injected', link_idx > 0)
record('theme loads after bundled css', link_idx > page_html.find('/static/console.css'))
record('no default-mode seed without marker', "localStorage.setItem('naota.theme'" not in page_html)

link_ver = page_html[link_idx : link_idx + 40]
theme_file.write_text(':root{--accent:#1D3F4F}', encoding='utf-8')
record('hash changes with content', fetch_page()[link_idx : link_idx + 40] != link_ver)

theme_file.write_text('/* naota-default-mode: light */\n:root{}', encoding='utf-8')
page_html = fetch_page()
seed_idx = page_html.find("localStorage.setItem('naota.theme','light')")
inline_idx = page_html.find("localStorage.getItem('naota.theme')", seed_idx + 1)
record('default-mode seed injected', seed_idx > 0)
record('seed runs before inline theme script', 0 < seed_idx < inline_idx)

response = asyncio.run(main.brand_theme_css())
record('route serves css', getattr(response, 'media_type', '') == 'text/css')
record('route is public', '/brand-theme.css' in main._AUTH_PUBLIC_EXACT)

theme_file.write_bytes(b'x' * (main._BRAND_THEME_MAX_BYTES + 1))
record('oversized file ignored', '/brand-theme.css' not in fetch_page())
theme_file.unlink()

if _failures:
    raise SystemExit(f'{len(_failures)} failed')
print('all ok')
