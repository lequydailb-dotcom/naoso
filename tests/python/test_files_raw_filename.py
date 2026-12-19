"""/files/raw must keep the real file name (accents included) and send proper Office types.

Run with: python tests/run.py files_raw_filename

Found on a Windows Server install. The route replied with a plain `Content-Disposition: inline`,
so a browser unable to display an .xlsx stored it as "raw" without any extension. On top of that,
without a system mime.types file, .xlsx/.docx/.pptx were sent as application/octet-stream. A
Vietnamese name such as "Báo cáo.xlsx" still has to produce a header that is pure ASCII.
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

failed_checks = []


def check(label, passed, detail=''):
    if passed:
        print('ok   ' + label)
        return
    print('FAIL ' + label + (f'  [{detail}]' if detail else ''))
    failed_checks.append(label)


SAMPLE_DIR = Path(tempfile.mkdtemp(prefix='naota-files-raw-brain-'))
XLSX_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def fetch(file_name, download=False):
    """Write a tiny zip-looking file and ask the /files/raw handler to serve it."""
    target = SAMPLE_DIR / file_name
    target.write_bytes(b'PK\x03\x04 test')
    with patch.object(main, '_safe_serve_path', lambda brain, path: target):
        return main.raw_file_response('brain', file_name, dl=download)


def disposition(response):
    return response.headers.get('content-disposition', '')


sheet = fetch('bang-tinh.xlsx')
header = disposition(sheet)
check(
    'an inline reply still names the file',
    header.startswith('inline') and 'filename="bang-tinh.xlsx"' in header,
    header,
)
check(
    'an .xlsx goes out with the spreadsheet type',
    sheet.headers.get('content-type') == XLSX_TYPE,
    sheet.headers.get('content-type'),
)
check('the nosniff header is kept', sheet.headers.get('x-content-type-options') == 'nosniff')

OFFICE_TYPES = {
    '.docx': 'wordprocessingml.document',
    '.pptx': 'presentationml.presentation',
}
for suffix, type_fragment in OFFICE_TYPES.items():
    served_type = fetch('tep' + suffix).headers.get('content-type', '')
    check(f'an {suffix} goes out with its Office type', type_fragment in served_type)

for accented in ('Báo cáo.xlsx', 'á.pdf'):
    header = disposition(fetch(accented))
    check('the header stays ASCII for the accented name ' + accented, header.isascii(), header)
    check(
        '... and carries the RFC 5987 UTF-8 name for ' + accented,
        header.startswith('inline') and "filename*=utf-8''" in header,
        header,
    )

header = disposition(fetch('bang-tinh.xlsx', download=True))
check('CANARY: asking for dl=1 still means a download', header.startswith('attachment'), header)

if failed_checks:
    print(f'\n{len(failed_checks)} FAIL')
    sys.exit(1)
print('\nOK - test_files_raw_filename: all passed')
