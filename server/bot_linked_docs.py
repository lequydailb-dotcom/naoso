"""Google Docs and Google Sheets linked from a dedicated bot's Agent, read as bot documents.

The problem: an owner attaches "Bảng giá" to the Agent as a Google Sheets link (or pastes the link
into the Agent text) and expects the bot to answer from it. The bot used to search only `.md` and
`.txt` files on disk (`chatbot_grounding`), so the link was invisible, and a bot told to "answer
only from the documents" said "chưa có thông tin" about every product in the sheet.

How it is read, and why not through an MCP connector:

1. **Only links the OWNER wrote.** URLs come from the Agent file (`assets.links` and links in its
   text), never from a customer message, so a customer pasting a link gets nothing fetched.
2. **Only Google's public export endpoint, rebuilt from the document id.** NAOSO pulls the document
   id out of the owner's URL and requests `docs.google.com/<kind>/d/<id>/export?...` itself, so the
   URL cannot point the request anywhere else. The document has to be shared as "Anyone with the
   link can view"; a private one comes back as a Google sign-in page, and the owner is told exactly
   that, so the fix is one click in Google rather than guesswork.
3. **No connector, no extra permission level.** The fetch runs in NAOSO's own code before the turn,
   like the keyword search, so it works at every bot level (the default read-only one included), on
   every engine and every fork. A hub connector would give a turn steered by a stranger a live data
   source, which is what the "read_docs" level exists to prevent.
4. **Cached, stale-while-revalidate.** A fresh copy is reused for `FRESH_S`. After that the old copy
   keeps answering while one background thread refreshes it, so a busy bot is not held up by Google
   every few minutes. Only the very first read of a link makes a turn wait.

The text joins the same keyword index as the brain's files (`extra` in
`chatbot_grounding.thu_thap`): Docs are cut by heading, Sheets by tab, and each sheet row becomes one
line that repeats its column names so every chunk makes sense alone.
"""

from __future__ import annotations

import concurrent.futures
import io
import re
import sys
import threading
import time
import zipfile
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

import agent_assets
from localefmt import chu

FRESH_S = 300  # how long a fetched copy is reused before Google is asked again
RETRY_ERR_S = 60  # how often a failed link may be retried
KEEP_STALE_S = 24 * 3600  # how long an old copy keeps answering while Google is unreachable
TIMEOUT_S = 12.0
MAX_LINKS = 10  # per Agent, so one Agent cannot make every turn fetch dozens of files
MAX_DOWNLOAD = 8_000_000  # bytes in one export
MAX_XML = 40_000_000  # bytes of an ODS content.xml after unzipping (zip bomb guard)
# Characters kept per document. Brain files stop at 120,000, but a price-list sheet of about 700 rows
# is about 270,000 once every row repeats its column names, and half of it used to vanish without a
# word. Only the keyword index holds this text (indexing 500,000 characters takes about 0.1 s); the
# part that goes into a prompt is still capped by chatbot_grounding.NGAN_SACH.
MAX_TEXT = 500_000
MAX_ROWS = 3_000  # rows read from each sheet tab
MAX_CELL = 2_000  # characters kept from each sheet cell

_DOC_ID = r'([A-Za-z0-9_-]{20,})'
_DOC_URL_RE = re.compile(r'^https?://docs\.google\.com/document/(?:u/\d+/)?d/' + _DOC_ID, re.I)
_SHEET_URL_RE = re.compile(
    r'^https?://docs\.google\.com/spreadsheets/(?:u/\d+/)?d/' + _DOC_ID, re.I
)
_TAB_ID_RE = re.compile(r'[#?&]gid=(\d+)')
_GOOGLE_HOST_RE = re.compile(r'^https?://(?:docs|drive)\.google\.com/', re.I)
_GOOGLE_URL_IN_TEXT_RE = re.compile(r"https?://(?:docs|drive)\.google\.com/[^\s<>\"')\]]+", re.I)

_ODF = {
    'table': 'urn:oasis:names:tc:opendocument:xmlns:table:1.0',
    'text': 'urn:oasis:names:tc:opendocument:xmlns:text:1.0',
    'office': 'urn:oasis:names:tc:opendocument:xmlns:office:1.0',
    'dc': 'http://purl.org/dc/elements/1.1/',
}
_TABLE = '{' + _ODF['table'] + '}'
_TEXT = '{' + _ODF['text'] + '}'
_CELL_TAGS = (_TABLE + 'table-cell', _TABLE + 'covered-table-cell')
_BOM = '\ufeff'

_TRANSPORT = None  # tests put an httpx.MockTransport here; None means the real network


class LinkError(Exception):
    """A link that could not be read, with a message the owner can act on."""


def _log(message: str) -> None:
    print(f'[bot linked docs] {message}', file=sys.stderr)


def _squash(text: str) -> str:
    return re.sub(r'\s+', ' ', text).strip()


# ---------------------------------------------------------------- which links


def parse(url: str) -> Optional[dict]:
    """{"kind": "doc"|"sheet", "id", "gid"} for a Google Docs/Sheets URL, else None.

    Published-to-web links (`/d/e/2PACX.../pub`) are deliberately not parsed: their id is not the
    document id, so they are reported as unsupported instead of being fetched wrongly.
    """
    text = str(url or '').strip()
    if '/d/e/' in text:
        return None
    doc = _DOC_URL_RE.match(text)
    if doc:
        return {'kind': 'doc', 'id': doc.group(1), 'gid': ''}
    sheet = _SHEET_URL_RE.match(text)
    if not sheet:
        return None
    tab = _TAB_ID_RE.search(text)
    return {'kind': 'sheet', 'id': sheet.group(1), 'gid': tab.group(1) if tab else ''}


def is_google(url: str) -> bool:
    return bool(_GOOGLE_HOST_RE.match(str(url or '').strip()))


def links_of_agent(meta: Optional[dict], body: str = '') -> List[dict]:
    """Google links attached to the Agent first, then Google links written in its text.

    Returns [{"url", "label"}], one per document, at most `MAX_LINKS`. Other links are skipped:
    they are web pages, not documents this module can read.
    """
    found: List[dict] = []
    documents = set()

    def take(url: Any, label: Any) -> None:
        clean = str(url or '').strip().rstrip('.,;:')
        if not is_google(clean):
            return
        info = parse(clean)
        identity = (info['kind'], info['id'], info['gid']) if info else clean
        if identity in documents:
            return
        documents.add(identity)
        found.append({'url': clean, 'label': str(label or '').strip()})

    try:
        for link in agent_assets.doc(meta or {}).get('links') or []:
            take(link.get('url'), link.get('label'))
    except Exception as err:  # noqa: BLE001 - a hand-edited, broken frontmatter must not stop the bot
        _log(f'reading Agent links failed: {type(err).__name__}: {err}')
    for written in _GOOGLE_URL_IN_TEXT_RE.finditer(str(body or '')):
        take(written.group(0), '')
    return found[:MAX_LINKS]


# ---------------------------------------------------------------- download


def _export_url(p: dict, fmt: str) -> str:
    section = 'spreadsheets' if p['kind'] == 'sheet' else 'document'
    url = f'https://docs.google.com/{section}/d/{p["id"]}/export?format={fmt}'
    if fmt == 'csv' and p.get('gid'):
        url += f'&gid={p["gid"]}'
    return url


def _refusal(status: int, host: str, ctype: str) -> Optional[LinkError]:
    """Why Google's answer is not the document, or None when it is."""
    # A private file either redirects to the sign-in page (200 HTML on accounts.google.com) or
    # answers 401/403; to the owner both mean the same thing: share it publicly.
    if host.startswith('accounts.google.') or (status == 200 and 'text/html' in ctype):
        return LinkError(
            chu(
                'chưa chia sẻ công khai: mở file trên Google, bấm Chia sẻ, '
                "chọn 'Bất kỳ ai có đường liên kết' ở quyền Người xem",
                'is not shared publicly: open it on Google, click Share, '
                "choose 'Anyone with the link' as Viewer",
            )
        )
    # Shared, but with "viewers can download, print and copy" switched off: export is refused.
    if status in (401, 403):
        return LinkError(
            chu(
                'bị Google từ chối cho tải: kiểm tra file đã chia sẻ '
                "'Bất kỳ ai có đường liên kết' và chưa tắt quyền tải xuống, "
                'in, sao chép của Người xem',
                'was refused by Google: check it is shared with '
                "'Anyone with the link' and that downloading, printing "
                'and copying are not turned off for viewers',
            )
        )
    if status == 404:
        return LinkError(
            chu(
                'không có trên Google (link sai hoặc file đã bị xoá)',
                'was not found on Google (wrong link or deleted file)',
            )
        )
    if status != 200:
        return LinkError(chu('lỗi: Google trả mã {n}', 'failed: Google returned {n}', n=status))
    return None


def _read_capped(response) -> bytes:
    received = bytearray()
    for chunk in response.iter_bytes():
        received += chunk
        if len(received) > MAX_DOWNLOAD:
            raise LinkError(
                chu(
                    'quá lớn (hơn {n} MB)',
                    'is too large (over {n} MB)',
                    n=MAX_DOWNLOAD // 1_000_000,
                )
            )
    return bytes(received)


def _download(url: str) -> Tuple[bytes, str]:
    """(content, content type) of a public export, or LinkError explaining why not."""
    import httpx

    try:
        with httpx.Client(follow_redirects=True, timeout=TIMEOUT_S, transport=_TRANSPORT) as client:
            with client.stream('GET', url) as response:
                ctype = (response.headers.get('content-type') or '').lower()
                host = (response.url.host or '').lower()
                problem = _refusal(response.status_code, host, ctype)
                if problem is not None:
                    raise problem
                return _read_capped(response), ctype
    except LinkError:
        raise
    except Exception as err:  # noqa: BLE001 - every kind of network failure is one owner message
        message = chu('không tải được ({n})', 'could not be downloaded ({n})', n=type(err).__name__)
        raise LinkError(message) from err


# ---------------------------------------------------------------- convert


def _clean_markdown(text: str) -> str:
    """Drop the base64 images Google's Markdown export appends at the bottom.

    They are megabytes of noise for a keyword index, so the image definitions, their references
    and any data URI go.
    """
    cleaned = text.lstrip(_BOM)
    cleaned = re.sub(r'^\[[^\]]+\]:\s*<?data:[^\n]*$', '', cleaned, flags=re.M)
    cleaned = re.sub(r'!\[[^\]]*\]\[[^\]]*\]', '', cleaned)
    cleaned = re.sub(r'data:[a-z]+/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]+', '', cleaned, flags=re.I)
    return re.sub(r'\n{3,}', '\n\n', cleaned).strip()


def _cell_text(cell: ET.Element) -> str:
    paragraphs = [''.join(par.itertext()) for par in cell.iter(_TEXT + 'p')]
    return _squash(' '.join(paragraphs))[:MAX_CELL]


def _open_ods(data: bytes):
    """The ODS archive, after the size guard on its content.xml."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        content = archive.getinfo('content.xml')
    except (zipfile.BadZipFile, KeyError) as err:
        raise LinkError(
            chu(
                'bị Google trả về bản bảng tính hỏng',
                'came back from Google as a broken spreadsheet',
            )
        ) from err
    if content.file_size > MAX_XML:
        raise LinkError(chu('là bảng tính quá lớn để đọc', 'is a spreadsheet too large to read'))
    return archive


def _ods_title(archive) -> str:
    try:
        node = ET.fromstring(archive.read('meta.xml')).find('.//dc:title', _ODF)
    except Exception:  # noqa: BLE001 - the title is only a nicety
        return ''
    return (node.text or '').strip() if node is not None else ''


def _row_cells(row: ET.Element) -> List[str]:
    cells: List[str] = []
    for cell in row:
        if cell.tag not in _CELL_TAGS:
            continue
        text = _cell_text(cell)
        repeat = int(cell.get(_TABLE + 'number-columns-repeated') or 1)
        # Trailing empty cells arrive as one cell repeated a thousand times: never expand those.
        cells.extend([text] * min(repeat, 50 if text else 200))
    while cells and not cells[-1]:
        cells.pop()
    return cells


def _tab_rows(table: ET.Element) -> Tuple[List[List[str]], bool]:
    """(non-empty rows of one tab, whether rows with text past MAX_ROWS were dropped)."""
    rows: List[List[str]] = []
    for row in table.iter(_TABLE + 'table-row'):
        if len(rows) >= MAX_ROWS:
            # Google pads every tab with empty rows; only a row with words past the cap is a cut.
            if any(_cell_text(cell) for cell in row):
                return rows, True
            continue
        cells = _row_cells(row)
        if not any(cells):
            continue
        repeat = int(row.get(_TABLE + 'number-rows-repeated') or 1)
        rows.extend([cells] * min(repeat, 50))
    return rows, False


def _ods_tables(data: bytes) -> Tuple[str, List[Tuple[str, List[List[str]]]], bool]:
    """(spreadsheet title, [(tab name, rows)], whether rows past MAX_ROWS were dropped).

    Every tab of an ODS export, with empty rows left out.
    """
    archive = _open_ods(data)
    title = _ods_title(archive)
    root = ET.fromstring(archive.read('content.xml'))
    tabs = []
    dropped = False
    for table in root.iter(_TABLE + 'table'):
        rows, tab_cut = _tab_rows(table)
        dropped = dropped or tab_cut
        if rows:
            tabs.append((table.get(_TABLE + 'name') or '', rows))
    return title, tabs, dropped


def _csv_rows(data: bytes) -> Tuple[List[List[str]], bool]:
    """(rows, whether rows past MAX_ROWS were dropped)."""
    import csv

    text = data.decode('utf-8', errors='replace').lstrip(_BOM)
    rows = []
    for record in csv.reader(io.StringIO(text)):
        cells = [_squash(value)[:MAX_CELL] for value in record]
        while cells and not cells[-1]:
            cells.pop()
        if not any(cells):
            continue
        if len(rows) >= MAX_ROWS:
            return rows, True
        rows.append(cells)
    return rows, False


def _labelled_row(header: List[str], row: List[str]) -> str:
    pieces = []
    for index, value in enumerate(row):
        if not value:
            continue
        column = header[index] if index < len(header) else ''
        pieces.append(f'{column}: {value}' if column else value)
    return '; '.join(pieces)


def rows_to_markdown(tab: str, rows: List[List[str]]) -> str:
    """One heading per tab, then one line per row with its column names ("Giá: 120.000").

    The column names repeat on every row because the index cuts long tabs into chunks, and a chunk
    starting at row 200 must still say which number is the price.
    """
    if not rows:
        return ''
    header = rows[0]
    lines = [f'## {tab}' if tab else '## Bảng']
    if len(rows) == 1:
        lines.append('- ' + ' | '.join(name for name in header if name))
        return '\n'.join(lines)
    for row in rows[1:]:
        line = _labelled_row(header, row)
        if line:
            lines.append('- ' + line)
    return '\n'.join(lines)


def _as_cached(kind: str, title: str, text: str, cut: bool = False) -> dict:
    """The document as kept in the cache; `truncated` means part of it was dropped, so the owner is told."""
    return {
        'kind': kind,
        'title': title[:120],
        'text': text[:MAX_TEXT],
        'truncated': cut or len(text) > MAX_TEXT,
    }


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip('# ').strip()
    return ''


def _kept(kind: str, title: str, text: str, cut: bool = False) -> dict:
    """The document as cached. `truncated`: part of it was dropped (past MAX_TEXT or MAX_ROWS), so the owner is told."""
    return {"kind": kind, "title": title[:120], "text": text[:MAX_TEXT], "truncated": cut or len(text) > MAX_TEXT}


def fetch(url: str) -> dict:
    """{"title", "text", "kind", "truncated"} of one link, or LinkError. Blocking: run it in a thread."""
    info = parse(url)
    if not info:
        raise LinkError(
            chu(
                'chưa đọc được: NAOSO mới đọc link Google Docs và Google Sheets dạng '
                'docs.google.com/.../d/...',
                'cannot be read: NAOSO reads Google Docs and Google Sheets links of the form '
                'docs.google.com/.../d/...',
            )
        )
    if info['kind'] == 'doc':
        data, _ = _download(_export_url(info, 'md'))
        text = _clean_markdown(data.decode('utf-8', errors='replace'))
        return _as_cached('doc', _first_line(text), text)
    # A link to one tab (#gid=...) means just that tab; otherwise every tab is read.
    if info['gid']:
        data, _ = _download(_export_url(info, 'csv'))
        rows, cut = _csv_rows(data)
        return _as_cached('sheet', '', rows_to_markdown('', rows), cut)
    data, _ = _download(_export_url(info, 'ods'))
    title, tabs, cut = _ods_tables(data)
    text = '\n\n'.join(rows_to_markdown(name, rows) for name, rows in tabs)
    return _as_cached('sheet', title, text, cut)


# ---------------------------------------------------------------- cache

_lock = threading.Lock()
_CACHE: Dict[str, dict] = {}  # url -> {"doc", "ok_at", "err", "err_at"}
_REFRESHING: set = set()


def _record(url: str, doc: Optional[dict], err: str) -> None:
    now = time.time()
    with _lock:
        entry = _CACHE.setdefault(url, {'doc': None, 'ok_at': 0.0, 'err': '', 'err_at': 0.0})
        if doc is None:
            entry.update(err=err, err_at=now)
        else:
            entry.update(doc=doc, ok_at=now, err='', err_at=0.0)
        _REFRESHING.discard(url)


def _refresh(url: str) -> None:
    try:
        doc = fetch(url)
    except LinkError as err:
        _record(url, None, str(err))
    except Exception as err:  # noqa: BLE001 - a parser bug becomes a warning, not a crash
        _log(f'{url}: {type(err).__name__}: {err}')
        _record(url, None, chu('đọc lỗi ({n})', 'failed to read ({n})', n=type(err).__name__))
    else:
        _record(url, doc, '')


def _due(entry: Optional[dict], now: float) -> str:
    """'now' when nothing usable is cached, 'later' when a background refresh is due, else ''."""
    if not entry:
        return 'now'
    if entry['doc'] is None:
        if now - entry['err_at'] >= RETRY_ERR_S:
            return 'now'
    elif now - entry['ok_at'] >= KEEP_STALE_S:
        return 'now'
    # A copy whose last refresh failed is retried on the error clock, so the owner's warning clears
    # a minute after Google recovers rather than FRESH_S later.
    if entry['err']:
        stale = now - entry['err_at'] >= RETRY_ERR_S
    else:
        stale = now - entry['ok_at'] >= FRESH_S
    return 'later' if stale else ''


def _plan(urls: List[str]) -> Tuple[List[str], List[str]]:
    """(urls to fetch right now because nothing usable is cached, urls to refresh in the background)."""
    now = time.time()
    blocking, background = [], []
    with _lock:
        for url in urls:
            if url in _REFRESHING:
                continue
            when = _due(_CACHE.get(url), now)
            if not when:
                continue
            (blocking if when == 'now' else background).append(url)
            _REFRESHING.add(url)
    return blocking, background


def _fetch_due(urls: List[str]) -> None:
    blocking, background = _plan(urls)
    if blocking:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(blocking))) as pool:
            list(pool.map(_refresh, blocking))
    for url in background:
        worker = threading.Thread(
            target=_refresh, args=(url,), daemon=True, name='bot-linked-doc-refresh'
        )
        worker.start()


def _error_warning(label: str, url: str, entry: dict) -> str:
    doc = entry.get('doc')
    name = label or (doc or {}).get('title') or url
    warning = chu(
        "Link Google '{name}' {err}",
        "Google link '{name}' {err}",
        name=name[:80],
        err=entry['err'],
    )
    if doc:
        warning += chu(
            ' (bot đang dùng bản đọc được lần trước)', ' (the bot uses the last copy it read)'
        )
    return warning


def _length_warning(title: str, length: int) -> str:
    return chu(
        "Link Google '{name}' dài quá, bot chỉ đọc {n} ký tự đầu. "
        'Chia thành nhiều link nhỏ hơn (mỗi trang tính một link) để bot đọc hết.',
        "Google link '{name}' is too long, the bot reads only its first {m} "
        'characters. Split it into smaller links (one per sheet tab) so the bot reads all of it.',
        name=title[:80],
        n=f'{length:,}'.replace(',', '.'),
        m=f'{length:,}',
    )


def collect(links: List[dict]) -> dict:
    """Documents and owner warnings for a bot's linked Google files.

    Returns {"docs": [{"path", "title", "text"}], "warnings": [str]}. `path` is a display name for
    the source line ("Google Sheets: Bảng giá"), not a file; the document tools never open it.
    """
    urls = [link['url'] for link in links if link.get('url')]
    _fetch_due(urls)
    with _lock:
        snapshot = {url: dict(_CACHE.get(url) or {}) for url in urls}

    docs, warnings = [], []
    for link in links:
        url = link.get('url') or ''
        entry = snapshot.get(url) or {}
        label = link.get('label') or ''
        if entry.get('err'):
            warnings.append(_error_warning(label, url, entry))
        doc = entry.get('doc')
        if not doc or not (doc.get('text') or '').strip():
            continue
        kind = 'Google Sheets' if doc.get('kind') == 'sheet' else 'Google Docs'
        title = label or doc.get('title') or kind
        if doc.get('truncated'):
            warnings.append(_length_warning(title, len(doc['text'])))
        docs.append({'path': f'{kind}: {title}', 'title': title, 'text': doc['text']})
    return {'docs': docs, 'warnings': warnings}


def clear_cache() -> None:
    with _lock:
        _CACHE.clear()
        _REFRESHING.clear()
