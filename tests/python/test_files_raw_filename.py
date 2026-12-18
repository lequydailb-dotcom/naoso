"""/files/raw sends the file name, accented names included, and knows the Office types.

    python tests/run.py files_raw_filename

Reported from a Windows Server install: /files/raw answered with a bare
`Content-Disposition: inline`, so a browser unable to display an .xlsx saved it as "raw" without
an extension; and on systems with no mime.types file, .xlsx/.docx/.pptx went out as
application/octet-stream. A name such as "Báo cáo.xlsx" must still yield a valid ASCII header.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-files-raw-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402

_failures = []


def expect(name, cond, extra=''):
    note = '  [' + str(extra) + ']' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _failures.append(name)


scratch = Path(tempfile.mkdtemp(prefix='naota-files-raw-brain-'))
OFFICE_PREFIX = 'application/vnd.openxmlformats-officedocument.'


def serve(name, dl=False):
    """Serve a small zip-looking file called `name` through the real response builder."""
    target = scratch / name
    target.write_bytes(b'PK\x03\x04 test')
    with patch.object(main, '_safe_serve_path', lambda brain, path: target):
        return main.raw_file_response('brain', name, dl=dl)


def disposition(name, dl=False):
    return serve(name, dl=dl).headers.get('content-disposition', '')


sheet = serve('bang-tinh.xlsx')
sheet_disposition = sheet.headers.get('content-disposition', '')
expect(
    'inline keeps the file name',
    sheet_disposition.startswith('inline') and 'filename="bang-tinh.xlsx"' in sheet_disposition,
    sheet_disposition,
)
expect(
    '.xlsx has its Office type',
    sheet.headers.get('content-type') == OFFICE_PREFIX + 'spreadsheetml.sheet',
    sheet.headers.get('content-type'),
)
expect('nosniff stays', sheet.headers.get('x-content-type-options') == 'nosniff')
for ext, subtype in (
    ('.docx', 'wordprocessingml.document'),
    ('.pptx', 'presentationml.presentation'),
):
    served_type = serve('tep' + ext).headers.get('content-type', '')
    expect(ext + ' has its Office type', subtype in served_type)

for name in ('Báo cáo.xlsx', 'á.pdf'):
    header = disposition(name)
    expect('accented name gives an ASCII header: ' + name, header.isascii(), header)
    expect(
        '... with the UTF-8 name (RFC 5987): ' + name,
        header.startswith('inline') and "filename*=utf-8''" in header,
        header,
    )

download_header = disposition('bang-tinh.xlsx', dl=True)
expect(
    'CANARY: dl=1 still forces a download',
    download_header.startswith('attachment'),
    download_header,
)

if _failures:
    print(f'\n{len(_failures)} FAIL')
    sys.exit(1)
print('\nOK - test_files_raw_filename: all passed')
