"""Reading Excel and scanned PDFs for Team attachments and `naota_read_file`.

Run with: python tests/python/test_doc_text_xlsx_0271.py      (no network, no model)

The bug: a Team "Giao việc" job came with a 3-sheet Excel and a 3-page scanned PDF. Nothing read
Excel, so members wrote shell commands to unzip workbook.xml (each paused for approval, and the
output was cut at 1,500 characters or crashed with UnicodeEncodeError on a Windows console). A
partner chatting through the CLI read the same files fine. The server now extracts .xlsx with the
standard library: every sheet, formulas with their cached values, a list of error cells; a PDF
page without a text layer is reported as image-only.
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


def check(label, passed, detail=''):
    note = '  [' + str(detail)[:400] + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


files_dir = Path(tempfile.mkdtemp(prefix='naota-doc-xlsx-files-'))
SPREADSHEET_NS = (
    'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
)
XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>'


def worksheet(rows):
    return f'<worksheet {SPREADSHEET_NS}><sheetData>{rows}</sheetData></worksheet>'


def build_workbook(path, *, absolute_targets=False, override=None):
    """A workbook shaped like Excel saves one: shared strings, styles, three sheets (one hidden)."""
    prefix = '/xl/worksheets' if absolute_targets else 'worksheets'
    relationships = ''.join(
        f'<Relationship Id="rId{n}" Type="ws" Target="{prefix}/sheet{n}.xml"/>' for n in (1, 2, 3)
    )
    content = {
        '[Content_Types].xml': XML_HEAD
        + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        'xl/workbook.xml': XML_HEAD
        + f'<workbook {SPREADSHEET_NS}><workbookPr/><sheets>'
        + '<sheet name="Tổng hợp" sheetId="1" r:id="rId1"/>'
        + '<sheet name="Chi tiết" sheetId="2" r:id="rId2"/>'
        + '<sheet name="Ẩn" sheetId="3" state="hidden" r:id="rId3"/></sheets></workbook>',
        'xl/_rels/workbook.xml.rels': XML_HEAD
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + relationships
        + '</Relationships>',
        'xl/sharedStrings.xml': f'<sst {SPREADSHEET_NS}>'
        + '<si><t>Khoản mục</t></si><si><t>Giá trị</t></si>'
        + '<si><r><t>Doanh </t></r><r><rPr><b/></rPr><t>thu</t></r><rPh sb="0" eb="1"><t>XX</t></rPh></si>'
        + '<si><t>Tỷ lệ</t></si></sst>',
        'xl/styles.xml': f'<styleSheet {SPREADSHEET_NS}>'
        + '<numFmts count="1"><numFmt numFmtId="164" formatCode="dd/mm/yyyy"/></numFmts>'
        + '<cellXfs count="3"><xf numFmtId="0"/><xf numFmtId="164"/><xf numFmtId="4"/></cellXfs></styleSheet>',
        'xl/worksheets/sheet1.xml': worksheet(
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
            '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2" s="2"><v>1250000</v></c></row>'
            '<row r="3"><c r="A3" t="s"><v>3</v></c><c r="B3" t="e"><f>B2/0</f><v>#DIV/0!</v></c></row>'
            '<row r="4"><c r="A4" t="inlineStr"><is><t>Tổng</t></is></c>'
            '<c r="B4"><f>B2*2</f><v>2500000</v></c></row>'
        ),
        'xl/worksheets/sheet2.xml': worksheet(
            '<row r="1"><c r="A1" s="1"><v>45580</v></c><c r="B1" t="b"><v>1</v></c>'
            '<c r="C1" t="str"><f>"x"&amp;"y"</f><v>xy</v></c>'
            '<c r="D1" t="e"><v>#REF!</v></c><c r="E1"><f>A1+1</f></c></row>'
        ),
        'xl/worksheets/sheet3.xml': worksheet('<row r="1"><c r="A1"><v>7</v></c></row>'),
    }
    content.update(override or {})
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for member, body in content.items():
            archive.writestr(member, body)


# Part 1: Excel.
workbook = files_dir / 'tham-dinh.xlsx'
build_workbook(workbook)
text = doc_text.extract(workbook)
check(
    'xlsx: every sheet is read and the hidden one is marked',
    '--- Sheet: Tổng hợp ---' in text
    and '--- Sheet: Chi tiết ---' in text
    and '--- Sheet: Ẩn (ẩn) ---' in text,
    text,
)
check(
    'xlsx: shared strings, rich text joined, the phonetic run skipped',
    'A2=Doanh thu' in text and 'XX' not in text,
    text,
)
check('xlsx: a plain number is kept', 'B2=1250000' in text, text)
check(
    "xlsx: a formula shows Excel's cached value and the formula", 'B4=2500000 [=B2*2]' in text, text
)
check('xlsx: an error cell is shown with its formula', 'B3=#DIV/0! [=B2/0]' in text, text)
check(
    'xlsx: error cells are listed per sheet',
    'Ô lỗi (1): B3 #DIV/0!' in text and 'Ô lỗi (1): D1 #REF!' in text,
    text,
)
check('xlsx: a date style turns the serial into a date', 'A1=2024-10-15' in text, text)
check('xlsx: booleans and string formulas', 'B1=TRUE' in text and 'C1=xy [="x"&"y"]' in text, text)
check(
    'xlsx: a formula with no cached value says so',
    'E1=(chưa có giá trị tính sẵn) [=A1+1]' in text,
    text,
)
check('xlsx: inline strings', 'A4=Tổng' in text, text)
check(
    'xlsx: the suffix goes through doc_text (hub reads and team attachments use SUFFIXES)',
    '.xlsx' in doc_text.SUFFIXES and '.xlsm' in doc_text.SUFFIXES,
)

absolute = files_dir / 'abs.xlsx'
build_workbook(absolute, absolute_targets=True)
check('xlsx: absolute relationship targets resolve', 'B4=2500000' in doc_text.extract(absolute))

entity_bomb = files_dir / 'bomb.xlsx'
build_workbook(
    entity_bomb,
    override={
        'xl/sharedStrings.xml': '<!DOCTYPE x [<!ENTITY a "aaaa">]><sst><si><t>&a;</t></si></sst>'
    },
)
check(
    'xlsx: a part with a DTD is refused, never expanded',
    doc_text.extract(entity_bomb).startswith('ERROR:'),
)

saved_limit = doc_text.MAX_XLSX_XML_BYTES
doc_text.MAX_XLSX_XML_BYTES = 50
try:
    check(
        'xlsx: a part too large once unzipped is refused', 'quá lớn' in doc_text.extract(workbook)
    )
finally:
    doc_text.MAX_XLSX_XML_BYTES = saved_limit

not_excel = files_dir / 'not-excel.xlsx'
with zipfile.ZipFile(not_excel, 'w') as archive:
    archive.writestr('hello.txt', 'hi')
check(
    'xlsx: a zip with no workbook gives a clear error',
    doc_text.extract(not_excel).startswith('ERROR:'),
)
legacy = files_dir / 'old.xls'
legacy.write_bytes(b'\xd0\xcf\x11\xe0' + b'\x00' * 100)
text = doc_text.extract(legacy)
check(
    'xls (the old binary format): asks for .xlsx instead of returning binary noise',
    text.startswith('ERROR:') and '.xlsx' in text,
    text,
)

# Part 2: a PDF with a scanned page.
try:
    import pypdf
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    def add_text_page(writer, line):
        page = writer.add_blank_page(612, 792)
        helvetica = DictionaryObject(
            {
                NameObject('/Type'): NameObject('/Font'),
                NameObject('/Subtype'): NameObject('/Type1'),
                NameObject('/BaseFont'): NameObject('/Helvetica'),
            }
        )
        fonts = DictionaryObject({NameObject('/F1'): writer._add_object(helvetica)})
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): fonts})
        stream = DecodedStreamObject()
        stream.set_data(f'BT /F1 12 Tf 72 720 Td ({line}) Tj ET'.encode())
        page[NameObject('/Contents')] = writer._add_object(stream)

    def save_pdf(writer, name):
        buffer = io.BytesIO()
        writer.write(buffer)
        target = files_dir / name
        target.write_bytes(buffer.getvalue())
        return target

    writer = pypdf.PdfWriter()
    add_text_page(writer, 'Bien ban tham dinh tai san so 12 ngay 15 thang 10 nam 2026 tai Ha Noi')
    writer.add_blank_page(612, 792)
    add_text_page(writer, 'Ket luan: gia tri tai san uoc tinh mot ty hai tram trieu dong chan')
    text = doc_text.extract(save_pdf(writer, 'mixed.pdf'))
    check(
        'pdf: pages with text are read',
        'Bien ban tham dinh' in text and 'Ket luan' in text,
        text[:300],
    )
    check(
        'pdf: the page without a text layer is reported as image-only',
        '[1/3 trang không có lớp chữ (ảnh scan), chưa đọc được: trang 2]' in text
        and '--- Trang 2 ---\n[Trang này không có lớp chữ' in text,
        text[:400],
    )
    writer = pypdf.PdfWriter()
    for _page in range(3):
        writer.add_blank_page(612, 792)
    check(
        'pdf: a fully scanned file still says so plainly',
        'gần như không có chữ' in doc_text.extract(save_pdf(writer, 'scan.pdf')),
    )
except ImportError:
    print('skip pdf checks: pypdf missing')

# Part 3: a Team attachment gets a pinned text copy of the Excel.
staging_dir = Path(tempfile.mkdtemp(prefix='naota-stg-'))
brain_dir = Path(tempfile.mkdtemp(prefix='naota-br-'))
build_workbook(staging_dir / 'bang-tinh.xlsx')
registered = {}
pinned_ids = []


def register_doc(relative, name):
    doc_id = f'f{len(registered) + 1}'
    registered[doc_id] = (relative, name)
    return doc_id


saved = team_docs.save(
    [{'path': str(staging_dir / 'bang-tinh.xlsx'), 'name': 'bang-tinh.xlsx'}],
    staging=staging_dir,
    brain_root=brain_dir,
    dest_dir=brain_dir / 'attachments' / 'teams' / 't1',
    to_rel=lambda path: str(Path(path).relative_to(brain_dir)),
    add=register_doc,
    pin=pinned_ids.append,
    readable={'.md', '.txt'},
    extract=doc_text.extract,
    extract_suffixes=doc_text.SUFFIXES,
)
text_copies = [
    relative
    for doc_id, (relative, _name) in registered.items()
    if doc_id in pinned_ids and relative.endswith('.txt')
]
check(
    'team attachment: the Excel gets a pinned text copy for members to read',
    len(saved) == 1 and len(text_copies) == 1,
    registered,
)
if text_copies:
    copy_body = (brain_dir / text_copies[0]).read_text(encoding='utf-8')
    check(
        'team attachment: the copy holds every sheet and the error cell',
        'Sheet: Ẩn' in copy_body and '#DIV/0!' in copy_body,
    )
instructions = team_docs.block(['- [file] bang-tinh.xlsx - x'], [], '', tools=True)
check(
    'tool turn: members are told to read PDF/Word/Excel with naota_read_file, not shell commands',
    'naota_read_file' in instructions and 'Excel' in instructions,
    instructions,
)

print()
if failures:
    print(f'FAIL - {len(failures)} check(s)')
    raise SystemExit(1)
print('OK - test_doc_text_xlsx_0271: all pass')
