"""Reading Excel files and scanned PDFs for Team attachments and `naota_read_file`.

    python tests/python/test_doc_text_xlsx_0271.py      (no network, no model)

The bug: a Team "Giao việc" job came with a 3-sheet Excel file and a 3-page scanned PDF. There
was no Excel reader, so members wrote shell commands to unzip workbook.xml; each one waited for
approval, and the output was cut at 1,500 characters or died with UnicodeEncodeError on a
Windows console. A partner using the CLI read the very same files without trouble. The server
now extracts .xlsx with the standard library: every sheet, formulas next to their cached values,
and a list of error cells. A PDF page without a text layer is named as image-only.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-doc-xlsx-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import doc_text  # noqa: E402
import team_docs  # noqa: E402

failures = []


def expect(name, cond, extra=''):
    detail = '  [' + str(extra)[:400] + ']' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


SCRATCH = Path(tempfile.mkdtemp(prefix='naota-doc-xlsx-files-'))
XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>'
NS = (
    'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
)

# Sheet 1: shared strings, a styled number, an error formula, and a formula with a cached value.
SUMMARY_SHEET = (
    '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
    '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2" s="2"><v>1250000</v></c></row>'
    '<row r="3"><c r="A3" t="s"><v>3</v></c><c r="B3" t="e"><f>B2/0</f><v>#DIV/0!</v>'
    '</c></row>'
    '<row r="4"><c r="A4" t="inlineStr"><is><t>Tổng</t></is></c><c r="B4"><f>B2*2</f>'
    '<v>2500000</v></c></row>'
)
# Sheet 2: a date serial, a boolean, a string formula, an error cell and an uncomputed formula.
DETAIL_SHEET = (
    '<row r="1"><c r="A1" s="1"><v>45580</v></c><c r="B1" t="b"><v>1</v></c>'
    '<c r="C1" t="str"><f>"x"&amp;"y"</f><v>xy</v></c>'
    '<c r="D1" t="e"><v>#REF!</v></c><c r="E1"><f>A1+1</f></c></row>'
)
HIDDEN_SHEET = '<row r="1"><c r="A1"><v>7</v></c></row>'


def worksheet(rows):
    return f'<worksheet {NS}><sheetData>{rows}</sheetData></worksheet>'


def write_xlsx(path: Path, *, absolute_targets: bool = False, extra: dict = None) -> None:
    """Write a workbook shaped like one Excel saves: shared strings, styles, three sheets with the
    third hidden."""
    prefix = '/xl/worksheets' if absolute_targets else 'worksheets'
    relationships = ''.join(
        f'<Relationship Id="rId{n}" Type="ws" Target="{prefix}/sheet{n}.xml"/>' for n in (1, 2, 3)
    )
    parts = {
        '[Content_Types].xml': XML_HEAD
        + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        'xl/workbook.xml': XML_HEAD + f'<workbook {NS}><workbookPr/><sheets>'
        '<sheet name="Tổng hợp" sheetId="1" r:id="rId1"/>'
        '<sheet name="Chi tiết" sheetId="2" r:id="rId2"/>'
        '<sheet name="Ẩn" sheetId="3" state="hidden" r:id="rId3"/></sheets></workbook>',
        'xl/_rels/workbook.xml.rels': XML_HEAD
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + relationships
        + '</Relationships>',
        # Third string is rich text plus a phonetic run (rPh) that must not leak into the value.
        'xl/sharedStrings.xml': f'<sst {NS}><si><t>Khoản mục</t></si><si><t>Giá trị</t></si>'
        '<si><r><t>Doanh </t></r><r><rPr><b/></rPr><t>thu</t></r>'
        '<rPh sb="0" eb="1"><t>XX</t></rPh></si><si><t>Tỷ lệ</t></si></sst>',
        # Style 1 is a custom date format, style 2 a built-in number format.
        'xl/styles.xml': f'<styleSheet {NS}><numFmts count="1">'
        '<numFmt numFmtId="164" formatCode="dd/mm/yyyy"/></numFmts>'
        '<cellXfs count="3"><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="4"/></cellXfs>'
        '</styleSheet>',
        'xl/worksheets/sheet1.xml': worksheet(SUMMARY_SHEET),
        'xl/worksheets/sheet2.xml': worksheet(DETAIL_SHEET),
        'xl/worksheets/sheet3.xml': worksheet(HIDDEN_SHEET),
    }
    parts.update(extra or {})
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, body in parts.items():
            archive.writestr(name, body)


def extract(name):
    return doc_text.extract(SCRATCH / name)


# -- 1. Excel --
write_xlsx(SCRATCH / 'tham-dinh.xlsx')
text = extract('tham-dinh.xlsx')
EXCEL_CASES = (
    (
        'xlsx: every sheet is read, hidden one marked',
        '--- Sheet: Tổng hợp ---' in text
        and '--- Sheet: Chi tiết ---' in text
        and '--- Sheet: Ẩn (ẩn) ---' in text,
    ),
    (
        'xlsx: shared strings, rich text joined, phonetic run skipped',
        'A2=Doanh thu' in text and 'XX' not in text,
    ),
    ('xlsx: plain number kept', 'B2=1250000' in text),
    ("xlsx: formula shows Excel's cached value and the formula", 'B4=2500000 [=B2*2]' in text),
    ('xlsx: error cell shown with its formula', 'B3=#DIV/0! [=B2/0]' in text),
    (
        'xlsx: error cells listed per sheet',
        'Ô lỗi (1): B3 #DIV/0!' in text and 'Ô lỗi (1): D1 #REF!' in text,
    ),
    ('xlsx: date style turns the serial into a date', 'A1=2024-10-15' in text),
    ('xlsx: boolean and string formula', 'B1=TRUE' in text and 'C1=xy [="x"&"y"]' in text),
    (
        'xlsx: formula without a cached value says so',
        'E1=(chưa có giá trị tính sẵn) [=A1+1]' in text,
    ),
    ('xlsx: inline string', 'A4=Tổng' in text),
)
for label, passed in EXCEL_CASES:
    expect(label, passed, text)
expect(
    'xlsx: suffix is routed through doc_text (hub read and team attach use SUFFIXES)',
    '.xlsx' in doc_text.SUFFIXES and '.xlsm' in doc_text.SUFFIXES,
)

write_xlsx(SCRATCH / 'abs.xlsx', absolute_targets=True)
expect('xlsx: absolute relationship targets resolve', 'B4=2500000' in extract('abs.xlsx'))

# An entity declaration is the start of a billion-laughs bomb: refuse instead of expanding it.
write_xlsx(
    SCRATCH / 'bomb.xlsx',
    extra={
        'xl/sharedStrings.xml': '<!DOCTYPE x [<!ENTITY a "aaaa">]><sst><si><t>&a;</t></si></sst>'
    },
)
expect(
    'xlsx: a part with a DTD is refused, never expanded',
    extract('bomb.xlsx').startswith('ERROR:'),
)

size_limit = doc_text.MAX_XLSX_XML_BYTES
doc_text.MAX_XLSX_XML_BYTES = 50
try:
    expect(
        'xlsx: a part too large once uncompressed is refused',
        'quá lớn' in extract('tham-dinh.xlsx'),
    )
finally:
    doc_text.MAX_XLSX_XML_BYTES = size_limit

with zipfile.ZipFile(SCRATCH / 'not-excel.xlsx', 'w') as archive:
    archive.writestr('hello.txt', 'hi')
expect(
    'xlsx: a zip without a workbook is a clear error',
    extract('not-excel.xlsx').startswith('ERROR:'),
)
# The old binary format starts with the OLE2 signature.
(SCRATCH / 'old.xls').write_bytes(b'\xd0\xcf\x11\xe0' + b'\x00' * 100)
text = extract('old.xls')
expect(
    'xls (old binary format): says to save as .xlsx instead of returning binary noise',
    text.startswith('ERROR:') and '.xlsx' in text,
    text,
)

# -- 2. PDF with a scanned page --
try:
    import pypdf
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    LETTER = (612, 792)

    def add_text_page(writer, line):
        page = writer.add_blank_page(*LETTER)
        helvetica = DictionaryObject(
            {
                NameObject('/Type'): NameObject('/Font'),
                NameObject('/Subtype'): NameObject('/Type1'),
                NameObject('/BaseFont'): NameObject('/Helvetica'),
            }
        )
        fonts = DictionaryObject({NameObject('/F1'): writer._add_object(helvetica)})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): fonts})
        content = DecodedStreamObject()
        content.set_data(f'BT /F1 12 Tf 72 720 Td ({line}) Tj ET'.encode())
        page[NameObject('/Contents')] = writer._add_object(content)

    def save_pdf(writer, name):
        buffer = io.BytesIO()
        writer.write(buffer)
        (SCRATCH / name).write_bytes(buffer.getvalue())

    mixed = pypdf.PdfWriter()
    add_text_page(mixed, 'Bien ban tham dinh tai san so 12 ngay 15 thang 10 nam 2026 tai Ha Noi')
    mixed.add_blank_page(*LETTER)  # page 2 stands in for a scanned image
    add_text_page(mixed, 'Ket luan: gia tri tai san uoc tinh mot ty hai tram trieu dong chan')
    save_pdf(mixed, 'mixed.pdf')
    text = extract('mixed.pdf')
    expect(
        'pdf: text pages are read', 'Bien ban tham dinh' in text and 'Ket luan' in text, text[:300]
    )
    expect(
        'pdf: the page with no text layer is named as image-only',
        '[1/3 trang không có lớp chữ (ảnh scan), chưa đọc được: trang 2]' in text
        and '--- Trang 2 ---\n[Trang này không có lớp chữ' in text,
        text[:400],
    )

    all_scanned = pypdf.PdfWriter()
    for _ in range(3):
        all_scanned.add_blank_page(*LETTER)
    save_pdf(all_scanned, 'scan.pdf')
    expect(
        'pdf: a fully scanned file still says so plainly',
        'gần như không có chữ' in extract('scan.pdf'),
    )
except ImportError:
    print('skip pdf checks: pypdf missing')

# -- 3. A Team attachment gets a pinned text copy of the Excel file --
staging = Path(tempfile.mkdtemp(prefix='naota-stg-'))
brain = Path(tempfile.mkdtemp(prefix='naota-br-'))
write_xlsx(staging / 'bang-tinh.xlsx')
registered = {}  # file id -> (relative path, display name)
pinned_ids = []


def register(rel, name):
    file_id = f'f{len(registered) + 1}'
    registered[file_id] = (rel, name)
    return file_id


kept = team_docs.save(
    [{'path': str(staging / 'bang-tinh.xlsx'), 'name': 'bang-tinh.xlsx'}],
    staging=staging,
    brain_root=brain,
    dest_dir=brain / 'attachments' / 'teams' / 't1',
    to_rel=lambda p: str(Path(p).relative_to(brain)),
    add=register,
    pin=pinned_ids.append,
    readable={'.md', '.txt'},
    extract=doc_text.extract,
    extract_suffixes=doc_text.SUFFIXES,
)
pinned_text_copies = [
    rel
    for file_id, (rel, _name) in registered.items()
    if file_id in pinned_ids and rel.endswith('.txt')
]
expect(
    'team attach: the Excel gets a pinned text copy members read',
    len(kept) == 1 and len(pinned_text_copies) == 1,
    registered,
)
if pinned_text_copies:
    copy_text = (brain / pinned_text_copies[0]).read_text(encoding='utf-8')
    expect(
        'team attach: the copy holds every sheet and the error cell',
        'Sheet: Ẩn' in copy_text and '#DIV/0!' in copy_text,
    )
tool_block = team_docs.block(['- [file] bang-tinh.xlsx - x'], [], '', tools=True)
expect(
    'tool turn: members are told to read PDF/Word/Excel with naota_read_file, not shell commands',
    'naota_read_file' in tool_block and 'Excel' in tool_block,
    tool_block,
)

print()
if failures:
    print(f'FAIL - {len(failures)} check(s)')
    raise SystemExit(1)
print('OK - test_doc_text_xlsx_0271: all pass')
