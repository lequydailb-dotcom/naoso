"""Pull the TEXT out of PDF, Word (.docx) and Excel files for the hub's `naota_read_file` tool.

Why it exists. The CLI engines (Claude Code, Codex) open a PDF by themselves, but the six API
engines and a home Ollama only have `naota_read_file`, which read every file with `read_text`:
a PDF or Word file came out as binary noise and the model reported it could not read it (a real
case with a local Ollama on a Mac; a trial with pypdf summarised a 17-page PDF correctly).

Two guards for files a stranger may send: a cap on PDF pages and a cap on the size of a .docx's
XML (a zip of a few KB can expand to gigabytes). Failures always come back as a SENTENCE a person
understands and are never raised: a file reader must not break the whole chat turn.

Excel (seen with a Team "Giao việc" job holding a 3-sheet Excel and a scanned PDF): with no
reader for it, Team members wrote shell commands to unzip workbook.xml, each one waited for an
owner approval, and the output was cut short or crashed on a Windows console code page.
`.xlsx`/`.xlsm` are now read here using only the standard library (no openpyxl): every sheet,
each formula's cached value beside the formula, and error cells such as #DIV/0! listed per
sheet. A PDF page with no text layer is flagged as image-only, so a member knows which pages
could not be read instead of hearing nothing about them."""

from __future__ import annotations

import datetime
import itertools
import re
from contextlib import suppress
from html import unescape
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

_MB = 1024 * 1024

SUFFIXES = ('.pdf', '.docx', '.xlsx', '.xlsm', '.xls')
XLSX_SUFFIXES = ('.xlsx', '.xlsm')
MAX_PDF_PAGES = 300  # pages read from one PDF
MAX_DOCX_XML_BYTES = 20 * _MB  # uncompressed word/document.xml
# Excel limits: one uncompressed sheet part, rows read per sheet, and the total text returned.
MAX_XLSX_XML_BYTES = 40 * _MB
MAX_XLSX_ROWS = 5000  # filled rows read per sheet
MAX_XLSX_CHARS = 400_000  # characters returned for the whole workbook
# A PDF page showing fewer characters than this counts as having no text layer (a scanned image).
PDF_PAGE_MIN_CHARS = 15  # visible characters, whitespace excluded

_PDF_MIN_TOTAL_CHARS = 50  # below this the whole PDF is treated as having no text
_LISTED_PAGES = 50
_LISTED_ERRORS = 100
_NO_TEXT_LAYER = (
    '[Trang này không có lớp chữ, có thể là ảnh scan: tool này không đọc được chữ trong ảnh]'
)
_PAGE_NOISE = re.compile(r'--- Trang \d+ ---|\[Trang này không có lớp chữ[^\]]*\]|\s')
_WHITESPACE = re.compile(r'\s')
_TAG = re.compile(r'<[^>]+>')
_TAB_OR_BREAK = re.compile(r'<w:(tab|br)\b[^>]*/>')


def extract(path: str | Path) -> str:
    """The file's text, or a sentence starting with "ERROR:" that says why it could not be read."""
    source = Path(path)
    try:
        kind = source.suffix.lower()
        if kind == '.xls':
            return (
                f"ERROR: '{source.name}' là file Excel đời cũ (.xls), Naota chỉ đọc được .xlsx. "
                'Mở file bằng Excel hoặc Google Sheets rồi lưu lại thành .xlsx.'
            )
        reader = _xlsx if kind in XLSX_SUFFIXES else _pdf if kind == '.pdf' else _docx
        return reader(source)
    except Exception as exc:  # noqa: BLE001 - a broken or odd file: say so, never sink the turn
        return f"ERROR: không bóc được chữ từ '{source.name}': {type(exc).__name__}: {exc}"


def _visible_chars(text: str, pattern=_WHITESPACE) -> int:
    return len(pattern.sub('', text))


def _pdf(source: Path) -> str:
    try:
        import pypdf
    except ImportError:
        return (
            'ERROR: máy chủ Naota thiếu thư viện pypdf nên chưa đọc được PDF. Cập nhật Naota '
            '(bản mới cài sẵn), hoặc chạy `pip install pypdf` trong môi trường của Naota.'
        )
    document = pypdf.PdfReader(str(source))
    page_count = len(document.pages)
    sections, scanned = [], []
    for number, page in enumerate(document.pages[:MAX_PDF_PAGES], 1):
        words = (page.extract_text() or '').strip()
        if _visible_chars(words) < PDF_PAGE_MIN_CHARS:
            scanned.append(number)
            words = f'{words}\n{_NO_TEXT_LAYER}' if words else _NO_TEXT_LAYER
        sections.append(f'--- Trang {number} ---\n{words}')
    body = '\n\n'.join(sections)
    if _visible_chars(body, _PAGE_NOISE) < _PDF_MIN_TOTAL_CHARS:
        return (
            f"'{source.name}' có {page_count} trang nhưng gần như không có chữ (có thể là PDF "
            'scan hoặc ảnh). Tool này không đọc được chữ nằm trong ảnh.'
        )
    if scanned:
        listed = ', '.join(map(str, scanned[:_LISTED_PAGES]))
        tail = ' ...' if len(scanned) > _LISTED_PAGES else ''
        read_pages = min(page_count, MAX_PDF_PAGES)
        notice = (
            f'[{len(scanned)}/{read_pages} trang không có lớp chữ (ảnh scan), chưa đọc được: '
            f'trang {listed}{tail}]'
        )
        body = f'{notice}\n\n{body}'
    clipped = page_count > MAX_PDF_PAGES
    footer = f'\n\n… [chỉ đọc {MAX_PDF_PAGES} trang đầu, file có {page_count} trang]'
    return body + footer if clipped else body


def _docx(source: Path) -> str:
    with ZipFile(source) as package:
        if 'word/document.xml' not in package.namelist():
            return (
                f"ERROR: '{source.name}' không phải file Word .docx hợp lệ "
                '(thiếu word/document.xml).'
            )
        member = package.getinfo('word/document.xml')
        if member.file_size > MAX_DOCX_XML_BYTES:
            return (
                f"ERROR: nội dung '{source.name}' quá lớn để đọc "
                f'({member.file_size // _MB} MB khi giải nén).'
            )
        markup = package.read(member).decode('utf-8', errors='replace')
    markup = markup.replace('</w:p>', '\n')
    markup = _TAB_OR_BREAK.sub(lambda hit: '\t' if hit.group(1) == 'tab' else '\n', markup)
    plain = unescape(_TAG.sub('', markup))
    return '\n'.join(line.rstrip() for line in plain.splitlines()).strip()


# ---- Excel (.xlsx / .xlsm) with the standard library only ----

_REL_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
# Built-in number formats that display a date or a time (ECMA-376 section 18.8.30).
_BUILTIN_DATE_FMTS = frozenset([*range(14, 23), *range(45, 48), 27, 30, 36, 50, 57])
_FORMAT_LITERALS = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
_NUMERIC_ONLY = re.compile(r'[#0.,%\s;e+\-]*')
_DATE_LETTERS = re.compile(r'[dmyhs]')
_PARENT_HOP = re.compile(r'[^/]+/\.\./')
_BOOLEANS = {'1': 'TRUE', '0': 'FALSE'}


def _bare_name(tag: str) -> str:
    """An element or attribute name without its {namespace} prefix."""
    return tag.rpartition('}')[2]


def _children(node, name: str):
    return (child for child in node if _bare_name(child.tag) == name)


def _descendants(node, name: str):
    return (item for item in node.iter() if _bare_name(item.tag) == name)


def _as_number(text, convert=int):
    """`convert(text)`, or None when the text is missing or no number."""
    with suppress(TypeError, ValueError):
        return convert(text)
    return None


def _xml_part(package: ZipFile, name: str):
    """Parse one part of the package, None when it is absent. A part that is too large once
    uncompressed is refused, and so is any DTD (entity expansion has no business in an Office
    file)."""
    member = package.getinfo(name) if name in package.namelist() else None
    if member is not None and member.file_size > MAX_XLSX_XML_BYTES:
        raise ValueError(f"phần '{name}' quá lớn ({member.file_size // _MB} MB khi giải nén)")
    raw = package.read(member) if member is not None else b''
    if b'<!DOCTYPE' in raw[:4096].upper() or b'<!ENTITY' in raw.upper():
        raise ValueError(f"phần '{name}' có khai báo DTD, không đọc")
    return ElementTree.fromstring(raw) if member is not None else None


def _text_of(node) -> str:
    """Visible text of a shared or inline string: every <t>, skipping phonetic runs (<rPh>)."""
    pieces: list[str] = []
    pending = list(node)[::-1]
    while pending:
        child = pending.pop()
        tag = _bare_name(child.tag)
        if tag == 't':
            pieces.append(child.text or '')
        elif tag != 'rPh':
            pending.extend(list(child)[::-1])
    return ''.join(pieces)


def _looks_like_date(code: str) -> bool:
    """Whether a custom number format shows a date or time once quoted text is removed."""
    bare = _FORMAT_LITERALS.sub('', code).lower()
    return bool(_DATE_LETTERS.search(bare)) and not _NUMERIC_ONLY.fullmatch(bare)


def _date_styles(package: ZipFile) -> set:
    """Indexes of cell styles (the `s` attribute) whose number format is a date or a time."""
    styles = _xml_part(package, 'xl/styles.xml')
    dated: set[int] = set()
    if styles is None:
        return dated
    custom: dict[int, str] = {}
    for fmt in _descendants(styles, 'numFmt'):
        format_id = _as_number(fmt.get('numFmtId'))
        if format_id is not None:
            custom[format_id] = fmt.get('formatCode') or ''
    for group in _children(styles, 'cellXfs'):
        for index, style in enumerate(_children(group, 'xf')):
            format_id = _as_number(style.get('numFmtId') or 0)
            code = custom.get(format_id)
            if format_id is None:
                is_date = False  # an unreadable id: the style is skipped
            elif code is None:
                is_date = format_id in _BUILTIN_DATE_FMTS
            else:
                is_date = _looks_like_date(code)
            if is_date:
                dated.add(index)
    return dated


def _excel_date(serial: str, use_1904: bool) -> str:
    """An Excel serial day number shown as a date, a time, or both; the input when not a number."""
    days = _as_number(serial, float)
    epoch = datetime.datetime(1904, 1, 1) if use_1904 else datetime.datetime(1899, 12, 30)
    moment = None
    if days is not None:
        # Too large for a date, or NaN: the cell keeps showing its raw number.
        with suppress(OverflowError, ValueError):
            moment = epoch + datetime.timedelta(days=days)
    if moment is None:
        return serial
    whole_day = days == int(days)
    layout = '%Y-%m-%d' if whole_day else '%H:%M:%S' if days < 1 else '%Y-%m-%d %H:%M:%S'
    return moment.strftime(layout)


def _relationship_targets(package: ZipFile) -> dict:
    links = _xml_part(package, 'xl/_rels/workbook.xml.rels')
    targets = {}
    for link in links if links is not None else ():
        target = link.get('Target') or ''
        absolute = target.lstrip('/') if target.startswith('/') else f'xl/{target}'
        targets[link.get('Id')] = _PARENT_HOP.sub('', absolute)
    return targets


def _sheet_targets(package: ZipFile) -> list:
    """Each sheet as (name, path of its part, hidden), in the order the workbook lists them."""
    workbook = _xml_part(package, 'xl/workbook.xml')
    if workbook is None:
        raise ValueError('thiếu xl/workbook.xml')
    targets = _relationship_targets(package)
    listed = []
    for sheet in _descendants(workbook, 'sheet'):
        rel_id = sheet.get(f'{{{_REL_NS}}}id')
        if not rel_id:
            rel_id = next((v for k, v in sheet.attrib.items() if _bare_name(k) == 'id'), None)
        part = targets.get(rel_id) or f"xl/worksheets/sheet{sheet.get('sheetId')}.xml"
        hidden = (sheet.get('state') or 'visible') != 'visible'
        listed.append((sheet.get('name') or part, part, hidden))
    return listed


def _shown_value(cell, kind: str, raw: str, inline, shared: list, date_styles, use_1904) -> str:
    if kind == 's':
        position = _as_number(raw)
        in_range = position is not None and -len(shared) <= position < len(shared)
        return shared[position] if in_range else raw
    if kind == 'inlineStr':
        return _text_of(inline) if inline is not None else ''
    if kind == 'b':
        return _BOOLEANS.get(raw, raw)
    if kind in ('e', 'str') or not raw:
        return raw
    style = _as_number(cell.get('s') or 0)
    return _excel_date(raw, use_1904) if style is not None and style in date_styles else raw


def _read_cell(cell, shared: list, date_styles: set, use_1904: bool) -> tuple[str, str]:
    """What one <c> element shows, and its formula ("" when it has none)."""
    kind = cell.get('t') or 'n'
    parts = {}
    for child in cell:
        tag = _bare_name(child.tag)
        if tag in ('v', 'f', 'is'):
            parts[tag] = child  # the last one of each kind wins
    cached, formula_node = parts.get('v'), parts.get('f')
    raw = (cached.text or '') if cached is not None else ''
    formula = ''
    if formula_node is not None and formula_node.text:
        formula = '=' + formula_node.text
    elif formula_node is not None and formula_node.get('t') == 'shared':
        formula = '(công thức dùng chung)'
    shown = _shown_value(cell, kind, raw, parts.get('is'), shared, date_styles, use_1904)
    if formula and (cached is None or (not raw and kind != 'str')):
        # No cached value: a tool that does not calculate wrote the file (openpyxl, a script),
        # or nobody ever opened it in Excel.
        shown = '(chưa có giá trị tính sẵn)'
    return shown, formula


def _filled_rows(root, shared: list, date_styles: set, use_1904: bool, errors: list):
    """Yield each row that has content as a tab-joined line; error cells go into `errors`."""
    for row in _descendants(root, 'row'):
        cells = []
        for cell in _children(row, 'c'):
            shown, formula = _read_cell(cell, shared, date_styles, use_1904)
            ref = cell.get('r') or '?'
            if cell.get('t') == 'e':
                errors.append(f'{ref} {shown}')
            if shown != '' or formula:
                cells.append(f'{ref}={shown} [{formula}]' if formula else f'{ref}={shown}')
        if cells:
            yield '\t'.join(cells)


def _sheet_block(head: str, root, shared: list, date_styles: set, use_1904: bool) -> str:
    """One sheet as text: header, a row count, its error cells, then one line per filled row."""
    errors: list[str] = []
    rows = _filled_rows(root, shared, date_styles, use_1904, errors)
    # One row past the cap is read only to learn that the sheet goes on.
    lines = list(itertools.islice(rows, MAX_XLSX_ROWS + 1))
    truncated = len(lines) > MAX_XLSX_ROWS
    lines = lines[:MAX_XLSX_ROWS]
    note = f', chỉ đọc {MAX_XLSX_ROWS} hàng đầu' if truncated else ''
    summary = [head, f'{len(lines)} hàng có dữ liệu{note}']
    more = ' ...' if len(errors) > _LISTED_ERRORS else ''
    error_line = f'Ô lỗi ({len(errors)}): {"; ".join(errors[:_LISTED_ERRORS])}{more}'
    summary += [error_line] if errors else []
    return '\n'.join([*summary, *(lines or ['(sheet trống)'])])


def _xlsx(source: Path) -> str:
    with ZipFile(source) as package:
        try:
            sheets = _sheet_targets(package)
        except ValueError as exc:
            return f"ERROR: '{source.name}' không phải file Excel .xlsx hợp lệ ({exc})."
        strings = _xml_part(package, 'xl/sharedStrings.xml')
        shared = [] if strings is None else [_text_of(item) for item in _children(strings, 'si')]
        date_styles = _date_styles(package)
        workbook = _xml_part(package, 'xl/workbook.xml')
        use_1904 = any(
            (props.get('date1904') or '').lower() in ('1', 'true')
            for props in _descendants(workbook, 'workbookPr')
        )
        blocks: list[str] = []
        used = 0
        cut = False
        for title, part, hidden in sheets:
            label = f'{title} (ẩn)' if hidden else title
            head = f'--- Sheet: {label} ---'
            sheet_root = _xml_part(package, part)
            missing = sheet_root is None
            if missing:
                # A missing part costs no budget and never ends the read.
                blocks.append(f'{head}\n(không tìm thấy dữ liệu của sheet này)')
            else:
                block = _sheet_block(head, sheet_root, shared, date_styles, use_1904)
                room = MAX_XLSX_CHARS - used
                cut = len(block) > room
                kept = block[: max(0, room)] if cut else block
                blocks.append(kept)
                used += len(kept)
            if cut:
                break
    if sheets:
        names = ', '.join(entry[0] for entry in sheets)
        intro = (
            f"File Excel '{source.name}': {len(sheets)} sheet ({names}). Mỗi dòng là một hàng, "
            'ô ghi dạng THAM CHIẾU=giá trị; ô có công thức ghi giá trị Excel đã tính sẵn rồi tới '
            '[=công thức].'
        )
        cut_note = f'\n\n… [đã cắt ở {MAX_XLSX_CHARS:,} ký tự, file còn dữ liệu]' if cut else ''
        return intro + '\n\n' + '\n\n'.join(blocks) + cut_note
    return f"ERROR: '{source.name}' không có sheet nào."
