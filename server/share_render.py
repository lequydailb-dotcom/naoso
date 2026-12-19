"""Public share pages, rendered on the server.

Người mở link chia sẻ không đăng nhập, và trang được phục vụ trong hộp cách ly (xem `CSP_HTML`,
`CSP_TINH`). Bộ dựng của khung chat (`dashboard/chat-render.js`) không dùng được ở đây: nó cần
các thứ chỉ có trong app đã đăng nhập, và mọi link nó tạo ra đều đòi cookie. Vì thế trang .md
được dựng thành HTML tĩnh ngay trong Python: không có script nào, nên được khoá chặt nhất, vẫn
đọc được khi trình duyệt tắt JavaScript, và kiểm thử bằng hàm thuần.

Bộ dựng này cố ý gọn: không mermaid, không tô màu mã, không wikilink thông minh. Nó chỉ lo phần
người xem link cần.

Về an toàn: HTML thô viết trong file .md luôn bị escape, không bao giờ được chạy. Người lạ sẽ mở
trang, và nhiều ghi chú trong brain do AI viết, nên cho chạy HTML thô là phá chính lớp cách ly.
"""

import html as _html
import json
import re
from urllib.parse import quote

# Content-Security-Policy of the two kinds of page.
#
# `sandbox` without `allow-same-origin` gives the page an opaque origin: its scripts cannot read
# the Naota login cookie or call the app API as whoever opened the link. That is what makes it
# safe to serve user-written HTML on the dashboard's own domain; without it the owner clicking
# their own link while signed in would hand the file full control of the account.
CSP_HTML = 'sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads'
# Pages built by this module (.md, .txt, chats) carry no script at all, so scripts stay off.
CSP_TINH = 'sandbox'

DUOI_HTML = ('.html', '.htm')
DUOI_MD = ('.md', '.markdown')

# Data files a shared .html page may load from its own folder through `/s/<token>/<path>`
# (`_share_sibling` in main.py). Without this an app that fetches the data.json beside it opened
# blank once shared. It is an allow list of data and sub-pages, and main.py only opens it when the
# page sits in its own folder rather than the brain root (see DUOI_TAI_NGUYEN for why).
DUOI_DU_LIEU = (
    '.json',
    '.geojson',
    '.jsonl',
    '.ndjson',
    '.csv',
    '.tsv',
    '.txt',
    '.xml',
    '.yaml',
    '.yml',
    '.md',
    '.markdown',
    '.html',
    '.htm',
)

_UTF8 = '; charset=utf-8'
# Content types for those files. Python's mimetypes misses some (jsonl, geojson, yaml) or leaves
# out the charset; fetch().json() would not care, but CSV and XML libraries check.
KIEU_DU_LIEU = {
    extension: mime + _UTF8
    for extension, mime in (
        ('.json', 'application/json'),
        ('.geojson', 'application/geo+json'),
        ('.jsonl', 'application/x-ndjson'),
        ('.ndjson', 'application/x-ndjson'),
        ('.csv', 'text/csv'),
        ('.tsv', 'text/tab-separated-values'),
        ('.txt', 'text/plain'),
        ('.xml', 'application/xml'),
        ('.yaml', 'application/yaml'),
        ('.yml', 'application/yaml'),
        ('.md', 'text/markdown'),
        ('.markdown', 'text/markdown'),
        ('.html', 'text/html'),
        ('.htm', 'text/html'),
        ('.js', 'text/javascript'),
        ('.mjs', 'text/javascript'),
        ('.css', 'text/css'),
    )
}

DUOI_ANH = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.avif', '.bmp', '.ico')
_MEDIA = ('.mp4', '.webm', '.mp3', '.wav', '.ogg', '.m4a')
DUOI_XEM_THANG = DUOI_ANH + ('.pdf',) + _MEDIA

# What `/s/<token>/asset` may serve: an allow list of presentation files only (images, styles,
# page scripts, fonts, audio, video). Documents (.md, .txt, .html, .json, .csv...) are left out on
# purpose. The asset scope is the folder of the shared file, and when that file sits at the brain
# root the folder is the whole brain, so a single token could read every other note. Filtering
# by file type closes that while keeping the two real needs: images for a .md page, and the
# css/js of an .html page.
DUOI_TAI_NGUYEN = DUOI_ANH + ('.css', '.js', '.mjs', '.map')
DUOI_TAI_NGUYEN += ('.woff', '.woff2', '.ttf', '.otf', '.eot') + _MEDIA


def esc(value) -> str:
    """HTML-escape any value (None becomes ''). main.py uses it for the page footer."""
    if value is None:
        value = ''
    return _html.escape(str(value), quote=True)


# Link names.
#
# A new link is named after the title inside the file (editable on the Share page). Small apps
# each live in their own folder, so the file name is nearly always "index.html" and says nothing.
TEN_TOI_DA = 120
_DOC_DAU = 65536  # the title is always near the top; a big file is never read whole
_HTML_TITLE = re.compile(r'<title[^>]*>(.*?)</title\s*>', re.I | re.S)
_YAML_TITLE = re.compile(r'^title\s*:\s*(.+?)\s*$', re.M | re.I)
_FIRST_H1 = re.compile(r'^\s{0,3}#\s+(.+?)\s*#*\s*$', re.M)
_SPACES = re.compile(r'\s+')


def _tidy_name(value) -> str:
    return _SPACES.sub(' ', str(value or '')).strip()[:TEN_TOI_DA]


def _markdown_title(head: str) -> str:
    body = head
    if head.startswith('---'):
        closing = head.find('\n---', 3)
        if closing > 0:
            found = _YAML_TITLE.search(head[3:closing])
            if found:
                return _tidy_name(found.group(1).strip().strip('"\''))
            body = head[closing + 4 :]
    found = _FIRST_H1.search(body)
    return _tidy_name(found.group(1)) if found else ''


def tieu_de_file(file_path) -> str:
    """Title used to name a link: the <title> of an .html file, or for .md the frontmatter
    `title:` or else the first `# ` heading. Empty for other types, for no title, or when the
    file cannot be read. Never raises."""
    try:
        kind = file_path.suffix.lower()
        if kind not in DUOI_HTML + DUOI_MD:
            return ''
        with open(file_path, 'r', encoding='utf-8', errors='replace') as handle:
            head = handle.read(_DOC_DAU)
    except Exception:
        return ''
    if kind in DUOI_MD:
        return _markdown_title(head)
    found = _HTML_TITLE.search(head)
    if not found:
        return ''
    return _tidy_name(_html.unescape(found.group(1)))


def ten_du_phong(share_path: str) -> str:
    """Name for a file with no title: its file name, or the folder name for an index.html."""
    parts = [part for part in str(share_path or '').replace('\\', '/').split('/') if part]
    if not parts:
        return ''
    last = parts[-1]
    if len(parts) > 1 and last.lower() in ('index.html', 'index.htm'):
        return parts[-2]
    return last


_OUTSIDE_PREFIXES = ('http://', 'https://', 'mailto:', 'tel:', '#', 'data:image/')


def _la_lien_ket_ngoai(url: str) -> bool:
    return (url or '').strip().lower().startswith(_OUTSIDE_PREFIXES)


def _url_tai_nguyen(written: str, asset_base: str) -> str:
    """Turn a relative path written in the file into a public URL under the token being viewed.

    The viewer is not signed in and cannot reach /files/raw, so attached images go through
    `/s/<token>/asset`, which keeps every request inside the shared file's folder.
    """
    target = (written or '').strip()
    if target and not _la_lien_ket_ngoai(target):
        relative = target.replace('\\', '/').lstrip('/')
        return asset_base + '?p=' + quote(relative, safe='')
    return target


# Markdown to HTML.


class _Parking:
    """Finished HTML fragments kept aside behind a numbered marker until the text around them has
    been processed, then put back in the order they were parked."""

    def __init__(self, mark: str, pad: str = ''):
        self.mark = mark
        self.pad = pad
        self.fragments = []

    def _label(self, number: int) -> str:
        return f'{self.mark}{number}{self.mark}'

    def park(self, fragment: str) -> str:
        self.fragments.append(fragment)
        return self.pad + self._label(len(self.fragments) - 1) + self.pad

    def unpark(self, text: str) -> str:
        for number, fragment in enumerate(self.fragments):
            text = text.replace(self._label(number), fragment)
        return text


_INLINE_MARK = '\x00'
_BLOCK_MARK = '\x01'

_CODE_SPAN = re.compile(r'`([^`\n]+)`')
_WIKI_IMAGE = re.compile(r'!\[\[([^\]\|]+?)(?:\|[^\]]*)?\]\]')
_WIKI_LINK = re.compile(r'\[\[([^\]\|]+?)(?:\|([^\]]*))?\]\]')
_MD_IMAGE = re.compile(r'!\[([^\]]*)\]\(([^)\s]+)[^)]*\)')
_MD_LINK = re.compile(r'\[([^\]]*)\]\(([^)\s]+)[^)]*\)')
_ANY_SCHEME = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.-]*:')
_EMPHASIS = (
    (re.compile(r'\*\*\*(.+?)\*\*\*'), r'<strong><em>\1</em></strong>'),
    (re.compile(r'\*\*(.+?)\*\*'), r'<strong>\1</strong>'),
    (re.compile(r'__(.+?)__'), r'<strong>\1</strong>'),
    (re.compile(r'(?<![\w*])\*([^*\n]+?)\*(?![\w*])'), r'<em>\1</em>'),
    (re.compile(r'(?<![\w_])_([^_\n]+?)_(?![\w_])'), r'<em>\1</em>'),
    (re.compile(r'~~(.+?)~~'), r'<del>\1</del>'),
)


def _image_html(source: str, alt: str, asset_base: str) -> str:
    url = esc(_url_tai_nguyen(source, asset_base))
    return f'<img src="{url}" alt="{esc(alt)}" loading="lazy">'


def _link_html(found, parking: _Parking, asset_base: str) -> str:
    """One [text](target). Outside targets open in a new tab; an unknown scheme such as
    javascript: is dropped and only the text stays; anything else is a file beside the page."""
    label, target = found.group(1), found.group(2)
    if _la_lien_ket_ngoai(target):
        return parking.park(
            f'<a href="{esc(target)}" target="_blank" rel="noopener noreferrer nofollow">{label}</a>'
        )
    if _ANY_SCHEME.match(target):
        return label
    return parking.park(f'<a href="{esc(_url_tai_nguyen(target, asset_base))}">{label}</a>')


def _inline(source: str, asset_base: str) -> str:
    """Render the inside of one line: code, images, links, bold, italics, strike-through.

    Code spans are lifted out first, because a `*` inside backticks is not markup; then the rest
    is escaped, and only after that are tags generated. The NUL character is the parking marker
    here, so it is removed from the input: a note carrying it could otherwise slip a parked tag
    into the middle of an attribute (security fix, 2026-11-10).
    """
    parking = _Parking(_INLINE_MARK)
    text = source.replace(_INLINE_MARK, '')
    text = _CODE_SPAN.sub(lambda m: parking.park(f'<code>{esc(m.group(1))}</code>'), text)
    text = esc(text)
    # Vault wikilinks: ![[image.png]] and [[note|label]].
    text = _WIKI_IMAGE.sub(
        lambda m: parking.park(_image_html(m.group(1), m.group(1), asset_base)), text
    )
    text = _WIKI_LINK.sub(
        lambda m: parking.park(f'<span class="wk">{esc(m.group(2) or m.group(1))}</span>'), text
    )
    text = _MD_IMAGE.sub(
        lambda m: parking.park(_image_html(m.group(2), m.group(1), asset_base)), text
    )
    text = _MD_LINK.sub(lambda m: _link_html(m, parking, asset_base), text)
    for pattern, replacement in _EMPHASIS:
        text = pattern.sub(replacement, text)
    return parking.unpark(text)


def _table_cells(row: str) -> list:
    inner = row.strip()
    if inner.startswith('|'):
        inner = inner[1:]
    if inner.endswith('|'):
        inner = inner[:-1]
    return [cell.strip() for cell in inner.split('|')]


def _bang(rows: list, asset_base: str) -> str:
    """A markdown table from its lines; the second line is the separator and is skipped."""
    header = ''.join(f'<th>{_inline(cell, asset_base)}</th>' for cell in _table_cells(rows[0]))
    body = []
    for line in rows[2:]:
        cells = ''.join(f'<td>{_inline(cell, asset_base)}</td>' for cell in _table_cells(line))
        body.append(f'<tr>{cells}</tr>')
    return f'<table><thead><tr>{header}</tr></thead><tbody>{"".join(body)}</tbody></table>'


_FENCE = re.compile(r'^```([^\n]*)\n(.*?)(?:^```\s*$|\Z)', re.S | re.M)
_FRONTMATTER = re.compile(r'\A---\n.*?\n---\n', re.S)
_PARKED_BLOCK = re.compile(r'^\x01\d+\x01$')
_RULE = re.compile(r'^(-{3,}|\*{3,}|_{3,})$')
_HEADING = re.compile(r'^(#{1,6})\s+(.*)$')
_QUOTE_PREFIX = re.compile(r'^\s*>\s?')
_TABLE_SEPARATOR = re.compile(r'^\s*\|?[\s:\-|]+\|[\s:\-|]*$')
_BULLET = re.compile(r'^\s*[-*+]\s+(.*)$')
_NUMBERED = re.compile(r'^\s*\d+[.)]\s+(.*)$')
# A paragraph keeps taking lines until one of these starts a different block.
_PARAGRAPH_END = re.compile(r'^\s*(#{1,6}\s|[-*+]\s|\d+[.)]\s|>|\||\x01\d+\x01$|-{3,}$|\*{3,}$)')


class _Blocks:
    """Walks the lines of a document once and emits block-level HTML."""

    def __init__(self, text: str, asset_base: str):
        self.lines = text.split('\n')
        self.at = 0
        self.asset_base = asset_base
        self.out = []
        self.list_kind = None
        self.list_items = []

    def close_list(self) -> None:
        if self.list_kind is None:
            return
        items = ''.join(f'<li>{item}</li>' for item in self.list_items)
        self.out.append(f'<{self.list_kind}>{items}</{self.list_kind}>')
        self.list_kind = None
        self.list_items = []

    def add_list_item(self, kind: str, body: str) -> None:
        if self.list_kind != kind:
            self.close_list()
            self.list_kind = kind
        self.list_items.append(_inline(body, self.asset_base))

    def take_while(self, keep) -> list:
        taken = []
        while self.at < len(self.lines) and keep(self.lines[self.at]):
            taken.append(self.lines[self.at])
            self.at += 1
        return taken

    def _single_line_block(self, stripped: str):
        """HTML for a block that is exactly one line (parked code, rule, heading), else None."""
        if _PARKED_BLOCK.match(stripped):
            return stripped
        if _RULE.match(stripped):
            return '<hr>'
        heading = _HEADING.match(stripped)
        if heading:
            level = len(heading.group(1))
            return f'<h{level}>{_inline(heading.group(2), self.asset_base)}</h{level}>'
        return None

    def _try_table(self, stripped: str) -> bool:
        following = self.at + 1
        if not stripped.startswith('|') or following >= len(self.lines):
            return False
        if not _TABLE_SEPARATOR.match(self.lines[following]):
            return False
        self.close_list()
        rows = self.take_while(lambda line: line.strip().startswith('|'))
        if len(rows) >= 2:
            self.out.append(_bang(rows, self.asset_base))
            return True
        self.at -= len(rows)
        return False

    def _paragraph(self) -> None:
        self.close_list()
        # Always take the current line: one no other block claimed (a lone "| a" that is not a
        # table, a bare "# ") would otherwise leave `at` in place and loop forever.
        lines = [self.lines[self.at]]
        self.at += 1
        lines += self.take_while(lambda line: line.strip() and not _PARAGRAPH_END.match(line))
        joined = '\n'.join(line.strip() for line in lines)
        self.out.append('<p>' + _inline(joined, self.asset_base).replace('\n', '<br>') + '</p>')

    def _quote(self) -> None:
        self.close_list()
        quoted = self.take_while(lambda row: row.strip().startswith('>'))
        inner = '\n'.join(_QUOTE_PREFIX.sub('', row) for row in quoted)
        self.out.append(f'<blockquote>{md_to_html(inner, self.asset_base)}</blockquote>')

    def _list_line(self, line: str) -> bool:
        for kind, pattern in (('ul', _BULLET), ('ol', _NUMBERED)):
            item = pattern.match(line)
            if item:
                self.add_list_item(kind, item.group(1))
                self.at += 1
                return True
        return False

    def _step(self) -> None:
        """Consume one block starting at the current line."""
        line = self.lines[self.at]
        stripped = line.strip()
        if not stripped:
            self.close_list()
            self.at += 1
            return
        single = self._single_line_block(stripped)
        if single is not None:
            self.close_list()
            self.out.append(single)
            self.at += 1
        elif stripped.startswith('>'):
            self._quote()
        elif not self._try_table(stripped) and not self._list_line(line):
            self._paragraph()

    def run(self) -> str:
        while self.at < len(self.lines):
            self._step()
        self.close_list()
        return '\n'.join(self.out)


def md_to_html(src: str, goc_asset: str = '') -> str:
    """Markdown to HTML: the page body only, without the surrounding frame."""
    text = str(src or '').replace('\r\n', '\n').replace('\r', '\n')
    # Both parking markers are stripped so a note can never forge one.
    text = text.replace(_INLINE_MARK, '').replace(_BLOCK_MARK, '')
    # YAML frontmatter is admin data, not content: hide it.
    text = _FRONTMATTER.sub('', text)
    # Fenced code goes first and keeps every character.
    blocks = _Parking(_BLOCK_MARK, pad='\n')
    text = _FENCE.sub(
        lambda m: blocks.park(f'<pre class="code"><code>{esc(m.group(2))}</code></pre>'), text
    )
    return blocks.unpark(_Blocks(text, goc_asset).run())


# Page frame. Body text is 17px and the column at most 760px wide, since these links are mostly
# opened on a phone from a message. Light and dark follow the viewer's system setting.
_CSS_BASE = (
    '*{box-sizing:border-box}',
    ':root{--bg:#faf8f5;--fg:#221f1c;--mo:#6b625a;--vien:#e7e0d6;--ma:#f3efe8;--nhan:#c2610f}',
    '@media(prefers-color-scheme:dark){:root{--bg:#141210;--fg:#ece5dc;--mo:#9d948a;',
    ' --vien:#332c25;--ma:#1e1a17;--nhan:#e8973f}}',
    'html{-webkit-text-size-adjust:100%}',
    'body{margin:0;padding:28px 18px 64px;background:var(--bg);color:var(--fg);',
    ' font:17px/1.7 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",sans-serif;',
    ' overflow-wrap:break-word}',
    'main{max-width:760px;margin:0 auto}',
)
_CSS_TEXT = (
    'h1,h2,h3,h4,h5,h6{line-height:1.3;margin:1.6em 0 .5em;font-weight:700}',
    'h1{font-size:1.75em;margin-top:0}h2{font-size:1.4em}h3{font-size:1.18em}',
    'p,ul,ol,blockquote,table,pre{margin:0 0 1em}',
    'ul,ol{padding-left:1.4em}li{margin:.3em 0}',
    'a{color:var(--nhan)}',
    'img{max-width:100%;height:auto;border-radius:10px;display:block;margin:1em 0}',
    'code{background:var(--ma);padding:.15em .4em;border-radius:5px;font-size:.92em;',
    ' font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}',
    'pre.code{background:var(--ma);border:1px solid var(--vien);border-radius:12px;',
    ' padding:14px 16px;overflow:auto}',
    'pre.code code{background:none;padding:0;font-size:.88em;line-height:1.55}',
    'blockquote{border-left:3px solid var(--nhan);padding:.1em 0 .1em 14px;color:var(--mo)}',
    'hr{border:0;border-top:1px solid var(--vien);margin:2em 0}',
    'table{border-collapse:collapse;width:100%;display:block;overflow-x:auto}',
    'th,td{border:1px solid var(--vien);padding:8px 11px;text-align:left}',
    'th{background:var(--ma)}',
    '.wk{color:var(--nhan)}',
    'footer{max-width:760px;margin:40px auto 0;padding-top:16px;border-top:1px solid var(--vien);',
    ' color:var(--mo);font-size:14px}',
)
# Chat transcript pages (trang_hoi_thoai).
_CSS_CHAT = (
    '.ht-meta{color:var(--mo);font-size:15px;margin:-.4em 0 1.6em}',
    '.tin{margin:0 0 22px}',
    '.tin-ai{font-size:14px;font-weight:700;color:var(--mo);margin:0 0 6px;letter-spacing:.02em}',
    '.tin-nguoi .tin-than{background:var(--ma);border:1px solid var(--vien);border-radius:14px;',
    ' padding:12px 16px}',
    '.tin-naota .tin-ai{color:var(--nhan)}',
    '.tin-than>:last-child{margin-bottom:0}',
)
_CSS = ''.join(line + '\n' for line in _CSS_BASE + _CSS_TEXT + _CSS_CHAT)

_PAGE_HEAD = (
    '<!DOCTYPE html>\n'
    '<html lang="vi"><head><meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
    '<meta name="robots" content="noindex,nofollow">\n'
)


def trang(tieu_de: str, than: str, chan: str = '') -> str:
    """A complete, self-contained HTML page: no script, nothing loaded from outside."""
    footer = f'<footer>{chan}</footer>' if chan else ''
    page = (
        f'{_PAGE_HEAD}<title>{esc(tieu_de)}</title>\n<style>{_CSS}</style></head>\n'
        f'<body><main>{than}</main>{footer}</body></html>\n'
    )
    return page


def _titled(title: str, body: str) -> str:
    return f'<h1>{esc(title)}</h1>{body}'


def trang_van_ban(tieu_de: str, noi_dung: str, chan: str = '') -> str:
    """A .txt or source file: shown character for character in one block, never interpreted."""
    block = f'<pre class="code"><code>{esc(noi_dung)}</code></pre>'
    return trang(tieu_de, _titled(tieu_de, block), chan)


def trang_markdown(tieu_de: str, src: str, goc_asset: str, chan: str = '') -> str:
    return trang(tieu_de, md_to_html(src, goc_asset), chan)


def trang_loi(message: str) -> str:
    # Imported here: only the error page needs localised text, the rest is plain stdlib.
    import localefmt

    heading = localefmt.chu('Không mở được', 'Cannot open')
    return trang(heading, _titled(heading, f'<p>{esc(message)}</p>'))


# Storage shim for shared .html pages.
#
# Because CSP_HTML leaves out `allow-same-origin`, the page runs with a "null" origin, and such a
# document has no Web Storage: the first touch of `window.localStorage` throws SecurityError
# ("Access is denied for this document"). That throw kills the whole script, not just the bit
# that remembers a theme, so the viewer gets a blank or frozen page while the Network tab is all
# green (seen with an app that loaded its data.json fine and still showed nothing). Saving a
# filter or a theme is something almost every AI-written dashboard does.
#
# The shim is an in-memory store: enough for the script to run, gone when the tab closes, which
# is what a visitor of a shared link expects. It loosens nothing: no `allow-same-origin`, no
# access to the domain's real storage. It is only installed when real storage fails a write and
# delete probe, so a page opened somewhere storage works (a downloaded copy on file://, or a
# future change to the sandbox) keeps the data it already saved.
POLYFILL_LUU_TRU = """<script>/* naota: kho lưu trữ tạm cho trang chia sẻ (gốc null) */
(function(){function kho(){var m=Object.create(null);function ks(){return Object.keys(m);}
return{getItem:function(k){k=String(k);return k in m?m[k]:null;},
setItem:function(k,v){m[String(k)]=String(v);},removeItem:function(k){delete m[String(k)];},
clear:function(){m=Object.create(null);},
key:function(i){var a=ks();i=Number(i);return i>=0&&i<a.length?a[i]:null;},
get length(){return ks().length;}};}
["localStorage","sessionStorage"].forEach(function(ten){
try{var s=window[ten];s.setItem("__naota_thu__","1");s.removeItem("__naota_thu__");return;}catch(e){}
try{Object.defineProperty(window,ten,{value:kho(),configurable:true});}catch(e){}});})();
</script>
"""

# Where the shim goes, best first: right after <head>, else after <html>, else after the doctype.
# It has to run before any script of the page, and putting it ahead of the doctype would push
# the browser into quirks mode and break the page layout.
_SHIM_ANCHORS = (
    re.compile(r'<head\b[^>]*>', re.I),
    re.compile(r'<html\b[^>]*>', re.I),
    re.compile(r'<!doctype[^>]*>', re.I),
)


def chen_polyfill_luu_tru(page: str) -> str:
    """The page with the storage shim inserted (see POLYFILL_LUU_TRU for the reason)."""
    for anchor in _SHIM_ANCHORS:
        found = anchor.search(page)
        if found is not None:
            cut = found.end()
            return ''.join((page[:cut], '\n', POLYFILL_LUU_TRU, page[cut:]))
    return ''.join((POLYFILL_LUU_TRU, page))


def json_an_toan(value) -> str:
    """JSON text that keeps non-ASCII characters readable."""
    return json.dumps(value, ensure_ascii=False)


# Shared chat transcripts.
#
# Built here with no script, in the same frame as markdown pages, so they get CSP_TINH too. Only
# what the person typed and what Naota answered is shown. Tool calls, the context blocks the app
# puts at the head of a message (attachments, the pinned file, UI context, /plan) and Naota's
# hidden control blocks are removed: that is machine text, and the attachment block even holds
# server paths.

# Same list as `_KHOI_NGU_CANH` in dashboard/app.js (chuNguoiGo).
KHOI_NGU_CANH = (
    '[FILE ĐANG MỞ trong trình sửa của Naota:',
    '[File đính kèm',
    '[NGỮ CẢNH GIAO DIỆN:',
    '[SKILL: ',
    '[CHẾ ĐỘ KẾ HOẠCH:',
    '[MỤC TIÊU:',
    # Carried by a "Talk to the agent" turn (inbox_agent_chat.CONTEXT_PREFIX).
    '[CUSTOMER CHAT:',
    '[GỬI QUA NAOTA GATE:',
)
_HTML_COMMENT = re.compile(r'<!--[\s\S]*?-->')
_MAX_CONTEXT_BLOCKS = 6


def chu_nguoi_go(message: str) -> str:
    """What the person actually typed: the leading context blocks peeled off (the same rule as
    chuNguoiGo in the dashboard)."""
    rest = str(message or '')
    for _ in range(_MAX_CONTEXT_BLOCKS):
        head = rest.lstrip()
        if not head.startswith(KHOI_NGU_CANH):
            break
        block_end = head.find(']\n\n')
        if block_end == -1:
            break
        rest = head[block_end + 3 :]
    return rest.strip()


def chu_naota_hien(text: str) -> str:
    """What Naota visibly said: HTML comments removed (NAOTA_* control blocks are never shown)."""
    return _HTML_COMMENT.sub('', str(text or '')).strip()


def tin_cong_khai(messages: list) -> list:
    """Session messages reduced to [(role, text)] fit for a public page; empty ones dropped."""
    shown = []
    for message in messages or []:
        role = message.get('role')
        if role == 'user':
            words = chu_nguoi_go(message.get('content'))
        elif role == 'assistant':
            words = chu_naota_hien(message.get('content'))
        else:
            continue
        if words:
            shown.append((role, words))
    return shown


def trang_hoi_thoai(
    tieu_de: str,
    tin: list,
    goc_asset: str,
    meta: str = '',
    chan: str = '',
    nhan_nguoi: str = '',
    nhan_naota: str = 'Naota',
) -> str:
    """`tin` is the [(role, text)] list from tin_cong_khai. Both sides are markdown, so a quoted
    line (`> ...`) in the question shows as a quote block, as it does in the chat."""
    parts = [f'<h1>{esc(tieu_de)}</h1>']
    if meta:
        parts.append(f'<p class="ht-meta">{esc(meta)}</p>')
    for role, words in tin:
        if role == 'user':
            css_class, speaker = 'tin-nguoi', nhan_nguoi
        else:
            css_class, speaker = 'tin-naota', nhan_naota
        parts.append(
            f'<section class="tin {css_class}"><div class="tin-ai">{esc(speaker)}</div>'
            f'<div class="tin-than">{md_to_html(words, goc_asset)}</div></section>'
        )
    return trang(tieu_de, '\n'.join(parts), chan)
