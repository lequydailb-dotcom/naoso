"""Opening a file from the Files page: the editor is docked in the page, and a link that misses
never leaves the owner at a dead end.

Three reports, one root cause:

  1. "Some attached .md files cannot be read." The chat link spelled the name WITH Vietnamese
     marks ("Kế hoạch SaaS...md") while the file on disk had none ("Ke Hoach SaaS...md"), so the
     path pointed at nothing.
  2. "Clicking a .md in the chat sometimes opens Files, empty, saying it is not a folder." Same
     root: /files/list got a path that was not a folder (a FILE, or nothing at all), answered 400
     with that very sentence, and the Files page printed it on a blank screen.
  3. The Files page opened .md/.txt/.html in a bare textarea POPUP, far poorer than the chat
     editor (no WYSIWYG, no toolbar, no rename/delete/zoom).

Run:
    python tests/python/test_mo_file_trong_trang_tep_tin.py
"""

import asyncio
import os
import re
import tempfile
from pathlib import Path

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path)

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-motep-'))

import main  # noqa: E402


def dashboard_file(name):
    return (ROOT / 'dashboard' / name).read_text(encoding='utf-8')


CONSOLE = dashboard_file('console.js')
STYLE = dashboard_file('style.css')
WORKSPACE = dashboard_file('workspace.js')
CODING = dashboard_file('coding.js')

failures = []


def check(label: str, passed: bool) -> None:
    print(f'{"ok   " if passed else "FAIL "}{label}')
    if not passed:
        failures.append(label)


def console_has(*snippets):
    return all(snippet in CONSOLE for snippet in snippets)


def console_matches(pattern):
    return re.search(pattern, CONSOLE) is not None


# Part 1, server side: /files/list must never strand the owner.
SOURCES = '06 - Sources'
ON_DISK = 'Ke Hoach SaaS Quan Ly Tai Chinh.md'

scratch = Path(tempfile.mkdtemp(prefix='naota-motep-brain-')).resolve()
brain_dir = scratch / 'brains' / 'Bo Nao'
(brain_dir / SOURCES).mkdir(parents=True)
(brain_dir / SOURCES / ON_DISK).write_text('# Kế hoạch', encoding='utf-8')
(brain_dir / 'ghi-chu.md').write_text('hi', encoding='utf-8')

main._brain_root = lambda brain: str(brain_dir)
main.BRAINS_DIR = str(scratch / 'brains')
# A public host makes the brain root the ceiling, so the test does not depend on the drive it runs on.
os.environ['NAOTA_HOST'] = '0.0.0.0'
for leftover in ('NAOTA_FILES_ROOT', 'NAOTA_REQUIRE_LOGIN'):
    os.environ.pop(leftover, None)


def listing(path):
    """files_list is a plain def (it runs in the thread pool); {} stands in for a non-dict answer."""
    answer = main.files_list(brain='brain', path=path)
    return answer if isinstance(answer, dict) else {}


at_file = listing(f'{SOURCES}/{ON_DISK}')
check(
    "a path to a FILE opens its PARENT folder instead of 'Không phải thư mục'",
    at_file.get('path') == SOURCES,
)
check('a path to a FILE names that file so the client can open it', at_file.get('focus') == ON_DISK)

# The marked spelling below does not exist on disk.
missed = listing(f'{SOURCES}/Kế hoạch SaaS Quản Lý Tài Chính.md')
check(
    'a path that MISSES still opens the nearest folder that exists',
    missed.get('path') == SOURCES
    and any(item['name'].endswith('.md') for item in missed.get('items', [])),
)
check(
    'a path that MISSES echoes the requested path (the client searches by name)',
    'Kế hoạch SaaS' in (missed.get('missing') or ''),
)

deep = listing('khong-he-co/tang-nua/x.md')
check(
    'a DEEP miss climbs to a real folder instead of failing',
    deep.get('path') == '' and bool(deep.get('missing')),
)

real_folder = listing(SOURCES)
check(
    'a real folder: focus and missing stay empty (no false alarm)',
    bool(real_folder) and not real_folder.get('focus') and not real_folder.get('missing'),
)

check('the default entry point is still the brain', listing(None).get('path') == '')

# A differently marked name is still found: the rescue path for both the Files page and the editor.
found = asyncio.run(
    main.files_search(brain='brain', q='Kế hoạch SaaS Quản Lý Tài Chính.md', limit=8, mode='name')
)['items']
check(
    'searching by name ignores marks and finds the file on disk',
    len(found) == 1 and found[0]['name'].startswith('Ke Hoach SaaS'),
)

# Part 2, the Files page: the editor is docked in the page, the popup is gone.
check(
    'CANARY: the Files page popup .fm-modal is gone (markup, CSS and handlers)',
    not any(
        old in CONSOLE for old in ('class="fm-modal"', '.fm-modal{', 'fmModalCard', 'closeModal')
    ),
)
check('the Files page has its own frame for the editor', console_has('id="fmEdit"'))
BORROW_FROM_FILES = (
    r'const (\w+) = el\.querySelector\(\'#fmEdit\'\);'
    r'[\s\S]{0,600}_borrowNoteEditor\(\1\);\s*'
    r'openNote\(relPath, \{ name: label'
)
check(
    "opening a file BORROWS the chat's own #noteEditor instead of building a second editor",
    console_has('function moTrongTrang(') and console_matches(BORROW_FROM_FILES),
)
check(
    'clicking the name, Sửa or Xem all go into the docked editor',
    CONSOLE.count('moTrongTrang(relPath, entry)') >= 2
    and console_has('moTrongTrang(entry.path, fileInfo)'),
)
# The default frame is no longer looked up from a hard-coded id list. That list bit twice in the
# same way (the Partners page, then Coding): a new page had a frame with another id, so a click on
# a file silently opened nothing. Any frame that takes the editor now declares `data-ne-host`. The
# canary keeps the old intent (the function still takes `into`, with a default frame for callers
# that pass nothing), follows the new mechanism, and makes sure the hard-coded list stays gone.
DEFAULT_FRAME = (
    r'function _borrowNoteEditor\((\w+)\) \{[^}]*'
    r'\1 = \1 \|\| document\.querySelector\('
    r"['\"]\[data-ne-host\]['\"]\)"
)
HARD_CODED_FRAMES = (
    r"document\.getElementById\(['\"]chatPageEdit['\"]\) \|\| "
    r"document\.getElementById\(['\"]wsEdit['\"]\)"
)
check(
    '_borrowNoteEditor takes the frame to borrow into (chat and Files share one function)',
    console_matches(DEFAULT_FRAME) and not console_matches(HARD_CODED_FRAMES),
)
check(
    'CANARY: every page that borrows the chat editor declares its own frame',
    'id="chatPageEdit" data-ne-host' in CONSOLE
    and 'id="wsEdit" data-ne-host' in WORKSPACE
    and 'id="cdEdit" data-ne-host' in CODING,
)
return_body = CONSOLE.split('function _returnNoteEditor(', 1)[-1][:600]
check(
    'the editor goes back to its CURRENT parent, not a hard-coded Chat frame',
    re.search(r'const \w+ = (\w+)\.node\.parentNode;', return_body) is not None,
)
check(
    'leaving the Files page RETURNS the editor to the brain pane (or the node is lost)',
    console_has('function _fmRoiTrang()', '_pageLeave = _fmRoiTrang'),
)
check(
    'entering the Files page again also returns the node before the DOM is replaced',
    console_matches(r"if \(document\.getElementById\(['\"]fmEdit['\"]\)\) _fmRoiTrang\(\);"),
)
close_body = CONSOLE.split('function closeNote()', 1)[-1].split('\n\t}', 1)[0]
check(
    'closing the editor reloads the file list (rename/delete happen inside it)',
    console_has('_fmSauKhiDong', 'function closeNote()') and '_fmSauKhiDong' in close_body,
)
check(
    'CSS: the editor takes the place of the list instead of floating like a popup',
    console_has(
        '.fm-page.edit-on>.fm-edit{display:flex',
        '.fm-page.edit-on>.fm-browse{display:none}',
        '.fm-edit>.note-editor:not(.ne-full)',
    ),
)
check(
    'the Files page shares the editable extension list with the editor',
    console_has('const TEXT_EDIT_EXTS = VT_TEXT_EXTS;'),
)
check(
    '.pdf is still viewed in place (the old popup had it, dropping the popup must not lose it)',
    console_has('VT_FRAME_EXTS', 'class="ne-frame"') and '.ne-frame' in STYLE,
)

# Part 3: a link that misses suggests files with a close name instead of a dead end.
check(
    'the editor searches by name when the file is not there',
    console_has('async function _neTimFileGan(', '_neTimFileGan(String(relPath).split'),
)
check(
    'the Files page also offers clickable suggestions for a missed link',
    console_has(
        'async function khongThayFile(', 'if (data.missing) khongThayFile(data.missing, data.home)'
    ),
)
check(
    'suggestions use the mark-insensitive search (mode=name)',
    CONSOLE.count('&mode=name&limit=8') >= 2,
)
check(
    'a path that turns out to be a FILE is OPENED, not just highlighted',
    console_has('if (data && data.focus)', 'moTrongTrang(cur ? cur'),
)
check(
    'an older server answering 400 still sends the client back to the parent folder',
    console_matches(r'(\w+)\.status === 400 && (\w+)\.includes'),
)

print()
if failures:
    print(f'FAIL - test_mo_file_trong_trang_tep_tin: {len(failures)} lỗi: ' + ', '.join(failures))
    raise SystemExit(1)
print('OK - test_mo_file_trong_trang_tep_tin: tất cả pass')
