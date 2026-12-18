"""Shared .html pages no longer die because of localStorage.

    python tests/run.py chia_se_kho_luu_tru

The problem seen: an .html app shared at `/s/<token>/` opened as a BLANK page,
even though the Network tab was all green and the `data.json` next to it had
loaded.

The cause is the feature's own safety lock. `CSP_HTML` deliberately leaves out
`allow-same-origin`, so the page gets the "null" origin, and by the standard a
null-origin document has NO storage: touching `window.localStorage` makes the
browser throw a SecurityError. The error is thrown on the FIRST line that touches
storage, so it kills the whole script, not just a remember-the-theme feature. And
saving a filter or a colour theme is something almost every AI-written dashboard
page does.

Three things deserve a guard, because each has a wrong fix that looks sensible:

1. WHERE IT GOES. The patch must run BEFORE every script on the page. Putting it
   in front of `<!doctype>` drops the browser into quirks mode and breaks the
   page's layout, trading one bug for another.

2. ONLY WHEN NEEDED. Where the page has real storage, the real storage must stay,
   or data the user had saved would vanish after an update.

3. NO LOOSER ISOLATION. The "easy" fix is adding `allow-same-origin` to the CSP,
   which removes exactly the lock that lets Naota serve user-written HTML on the
   same domain as the dashboard. This test keeps that shut.
"""

import _paths  # noqa: F401
import os
import tempfile

_STATE = tempfile.mkdtemp(prefix='naota-cskl-')
_BRAINS = tempfile.mkdtemp(prefix='naota-cskl-brains-')
os.environ['NAOTA_STATE_DIR'] = _STATE
os.environ['BRAINS_DIR'] = _BRAINS

BRAIN = os.path.join(_BRAINS, 'brain')
os.makedirs(os.path.join(BRAIN, 'apps'), exist_ok=True)


def write_brain_file(relative_path, text):
    with open(os.path.join(BRAIN, relative_path), 'w', encoding='utf-8') as out:
        out.write(text)


write_brain_file(
    os.path.join('apps', 'bang.html'),
    '<!doctype html><html><head><meta charset="utf-8"><title>Bảng</title></head>'
    "<body><h1>Bảng giá</h1><script>localStorage.setItem('tong','toi')</script>"
    '</body></html>',
)
write_brain_file('ghi-chu.md', '# Ghi chú\n\nChữ thường.\n')

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
import share_render  # noqa: E402

fails = []
MARKER = '__naota_thu__'
POLYFILL = share_render.POLYFILL_LUU_TRU


def check(name, cond, detail='') -> None:
    note = ('  [' + str(detail) + ']') if not cond and detail else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


# Part 1: where the patch is inserted (before every script, after the doctype).
inject = share_render.chen_polyfill_luu_tru

with_head = inject(
    '<!doctype html><html><head><title>x</title></head><body><script>a()</script></body></html>'
)
check(
    'with a <head>, it goes right after <head>',
    with_head.index('<head>') < with_head.index(MARKER) < with_head.index('<title>'),
    with_head[:120],
)
check('and still before the page script', with_head.index(MARKER) < with_head.index('a()'))

no_head = inject('<!doctype html><h1>App</h1><script>a()</script>')
check(
    'with no <head>, it goes after the doctype',
    no_head.lower().startswith('<!doctype html>'),
    no_head[:60],
)
check('and still before the page script', no_head.index(MARKER) < no_head.index('a()'))

no_doctype = inject('<html><body>x</body></html>')
check(
    'no doctype but an <html>: it goes after <html>',
    no_doctype.index(MARKER) > no_doctype.index('<html>'),
    no_doctype[:80],
)

fragment = inject('<div>manh vun</div>')
check(
    'a bare HTML fragment is patched too',
    MARKER in fragment and fragment.endswith('<div>manh vun</div>'),
)

for original in ('<!doctype html><html><head></head></html>', '<!DOCTYPE HTML><html></html>'):
    patched = inject(original)
    check(
        'the doctype still leads the file after patching (no quirks mode)',
        patched.lstrip().lower().startswith('<!doctype'),
        patched[:40],
    )

check(
    'the patch is an inline script that loads nothing from outside',
    '<script>' in POLYFILL and 'src=' not in POLYFILL,
)

# Part 2: for real, through the /s/<token>/ route.
main.cfgmod.gate_active = lambda: False
client = TestClient(main.app, base_url='http://127.0.0.1')


def share(path):
    return client.post('/share/create', json={'brain': BRAIN, 'path': path})


html_share = share('apps/bang.html')
html_token = (html_share.json() or {}).get('token', '')
check('the .html page can be shared', bool(html_token), html_share.text[:160])

page = client.get('/s/' + html_token + '/')
check('the page opens', page.status_code == 200, page.status_code)
check("the user's content is kept WORD FOR WORD", '<h1>Bảng giá</h1>' in page.text)
check('the storage patch is inserted', MARKER in page.text)
check(
    'and sits before the page script',
    page.text.index(MARKER) < page.text.index('localStorage.setItem'),
)

# The main lock of the whole sharing feature. Adding allow-same-origin to "fix"
# localStorage would hand the owner's sign-in cookie to an AI-written .html file.
csp = page.headers.get('content-security-policy') or ''
check(
    'CSP is NOT loosened: still sandboxed, still no allow-same-origin',
    'sandbox' in csp and 'allow-same-origin' not in csp,
    csp,
)

# .md/.txt pages are rendered by the server, carry no script and are isolated
# even more tightly (CSP_TINH). Adding a <script> there would break that.
note_share = share('ghi-chu.md')
note_page = client.get('/s/' + (note_share.json() or {}).get('token', ''))
check(
    'a .md page gets NO script inserted',
    '<script' not in note_page.text.lower(),
    note_page.text[:120],
)
check(
    'and keeps the strictest isolation',
    (note_page.headers.get('content-security-policy') or '') == share_render.CSP_TINH,
)

# Part 3: what the script itself does is run for REAL in node (replace a broken
# store, keep a working one, leave no probe behind): see
# tests/js/test_kho_luu_tru_trang_chia_se.js. Only the two server-side
# properties are guarded here.
check(
    'the patch probes with a real write-then-remove, not just by checking the name exists',
    'setItem(' in POLYFILL and 'removeItem(' in POLYFILL,
)
check(
    'it patches sessionStorage as well as localStorage',
    'sessionStorage' in POLYFILL and 'localStorage' in POLYFILL,
)

if fails:
    print(f'\nFAIL {len(fails)} muc: ' + ', '.join(fails))
    raise SystemExit(1)
print('\nOK - test_chia_se_kho_luu_tru: tat ca pass')
