"""Keep Zalo's tag markup out of chats, and turn Markdown replies into Zalo text styles.

A Zalo tag is written `<a_mention href="zm://Profile/100000001_mention">@Vương</a_mention>`. Zalo on
a computer hides that markup but Zalo on a phone prints it as code. Models copy it from the
messages they read, sometimes complete and sometimes mangled (seen on a phone:
`@Name href="zm://Profile/0000000000_mention">@Name Surname</a_mention>`). Only the "@Name" part
survives here; the real tag is attached by the send path (`--mention`).

No other imports, so the MCP pool can run this on every Zalo send without loading the channel."""

from __future__ import annotations

import re

_FLAGS = re.IGNORECASE
# A closing tag right before another opening one: the two names would run together ("@A@B").
_BACK_TO_BACK = re.compile(r'</a_mention\s*>\s*(?=<a_mention\b)', _FLAGS)
_OPENING_TAG = re.compile(r'<a_mention\b[^>]*>', _FLAGS)
_CLOSING_TAG = re.compile(r'</a_mention\s*>', _FLAGS)
# The leftover of an opening tag whose start went missing, `href="zm://Profile/..._mention">`,
# often stuck to the name before it. Requiring `zm://` limits it to Zalo's own links.
_LOOSE_HREF = re.compile(r"""\s*href\s*=\s*["']zm://[^"'>]*["']\s*>""", _FLAGS)
# A tag cut short before its ">" (the "@Name" after it is kept).
_HALF_TAG = re.compile(r'</?a_mention\b[^>@]*', _FLAGS)

# The MCP tools that put text into a Zalo chat, and the argument names holding that text.
SEND_TOOLS = ('zalo_send_message', 'zalo_send_link', 'zalo_send_mention')
TEXT_KEYS = ('text', 'message', 'content', 'caption')


def _gap(match: re.Match) -> str:
    """A single space when the removed piece sat between two non-space characters."""
    whole = match.string
    left = whole[match.start() - 1 : match.start()]
    right = whole[match.end() : match.end() + 1]
    return ' ' if left.strip() and right.strip() else ''


def strip_mention_markup(text: str) -> str:
    """`text` with Zalo's tag markup removed, whole or broken; the "@Name" inside stays."""
    cleaned = str(text or '')
    folded = cleaned.lower()
    if 'a_mention' in folded or 'zm://' in folded:
        cleaned = _BACK_TO_BACK.sub('</a_mention> ', cleaned)
        cleaned = _CLOSING_TAG.sub('', _OPENING_TAG.sub('', cleaned))
        cleaned = _HALF_TAG.sub('', _LOOSE_HREF.sub(_gap, cleaned))
    return cleaned


def clean_send_args(tool: str, args):
    """A Zalo send tool's arguments with the markup taken out of the text; anything else as is."""
    if isinstance(args, dict) and str(tool or '') in SEND_TOOLS:
        args = {
            key: strip_mention_markup(value)
            if key in TEXT_KEYS and isinstance(value, str)
            else value
            for key, value in args.items()
        }
    return args


# ---- Markdown to Zalo text styles ---------------------------------------------------------------
# A message that carries `styles` (`[{start, len, st}]`, zca-js TextStyle) can be bold, italic,
# underlined, struck through, in four colours and two sizes, yet Zalo prints Markdown symbols
# literally. Bot replies in Markdown ("**85.000đ**") reached customers with the stars showing, while
# other assistants sent neat coloured messages a customer could not tell from a person's.
# `to_zalo` gives the plain text Zalo should show plus the styles to send along. Positions are in
# UTF-16 units, as in JavaScript: an emoji counts 2.
#
# On top of Markdown, `{red:...}`, `{orange:...}`, `{yellow:...}`, `{green:...}`, `{big:...}` and
# `{small:...}` colour or resize a span, the syntax of `naota-zalo msg send --md`. The names match
# those of `naota-zalo msg send --style`.
STYLE_NAMES = (
    'bold',
    'italic',
    'underline',
    'strikethrough',
    'red',
    'orange',
    'yellow',
    'green',
    'big',
    'small',
)
MAX_STYLES = 60

_SPAN_PATTERNS = (
    r'\{(?P<cname>red|orange|yellow|green|big|small):(?P<cbody>[^{}\n]+?)\}',
    r'\*\*(?P<b1>(?!\s).+?(?<!\s))\*\*',
    r'__(?P<b2>(?!\s)[^_\n]+?(?<!\s))__',
    r'~~(?P<s>(?!\s).+?(?<!\s))~~',
    r'(?<![\w*])\*(?P<i1>(?!\s)[^*\n]+?(?<!\s))\*(?![\w*])',
    r'(?<![\w_])_(?P<i2>(?!\s)[^_\n]+?(?<!\s))_(?![\w_])',
    r'`(?P<code>[^`\n]+)`',
    r'\[(?P<ltext>[^\]\n]+)\]\((?P<lurl>https?://[^)\s]+)\)',
)
_SPAN = re.compile('|'.join(_SPAN_PATTERNS))
_TITLE_LINE = re.compile(r'^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$')
_LIST_ITEM = re.compile(r'^(\s*)[-*+]\s+(?=\S)')
_CODE_FENCE = re.compile(r'^\s*```')
_UNPAIRED = re.compile(r'\*\*|~~')
# Characters without which a reply cannot contain any markup handled here.
_MARKUP_CHARS = '*_~`#[{-+'


def _u16(text: str) -> int:
    return len(text.encode('utf-16-le')) // 2


class _Composer:
    """Collects the plain text and the styles, tracking the UTF-16 offset as it goes."""

    def __init__(self) -> None:
        self.pieces: list[str] = []
        self.styles: list[tuple] = []
        self.offset = 0

    def put(self, text: str) -> None:
        self.pieces.append(text)
        self.offset += _u16(text)

    def styled(self, name: str, write) -> None:
        """Run write(), then style whatever it added; spans nest, as in **{red:Giảm 50%}**."""
        begin = self.offset
        write()
        if self.offset > begin:
            self.styles.append((begin, self.offset - begin, name))

    def line(self, text: str) -> None:
        """One line of inline Markdown."""
        done = 0
        for found in _SPAN.finditer(text):
            self.put(text[done : found.start()])
            done = found.end()
            parts = found.groupdict()
            if parts['lurl']:
                self.put(f'{parts["ltext"]} ({parts["lurl"]})')
            elif parts['code'] is not None:
                self.put(parts['code'])
            else:
                name, inner = _span_style(parts)
                self.styled(name, lambda inner=inner: self.line(inner))
        self.put(text[done:])


def _span_style(parts: dict) -> tuple:
    if parts['cname']:
        return parts['cname'], parts['cbody']
    if parts['b1'] or parts['b2']:
        return 'bold', parts['b1'] or parts['b2']
    if parts['s']:
        return 'strikethrough', parts['s']
    return 'italic', parts['i1'] or parts['i2']


def to_zalo(text: str) -> tuple:
    """`(plain text, [(start, length, style name), ...])` for a Markdown reply.

    Text with no Markdown is returned unchanged with no styles. A heading turns into a bold line,
    `- item` into `• item`, a link into "text (url)"; code fences and backticks go away, and a
    `**` or `~~` with no partner (a long reply split in two) is removed."""
    source = str(text or '')
    if not any(ch in source for ch in _MARKUP_CHARS):
        return source, []
    composer = _Composer()
    for index, raw in enumerate(source.split('\n')):
        if index:
            composer.put('\n')
        current = '' if _CODE_FENCE.match(raw) else raw
        title = _TITLE_LINE.match(current)
        if title:
            composer.styled('bold', lambda title=title: composer.line(title.group(1)))
            continue
        item = _LIST_ITEM.match(current)
        if item:
            composer.put(item.group(1) + '• ')
            current = current[item.end() :]
        composer.line(current)
    plain, styles = ''.join(composer.pieces), composer.styles
    if _UNPAIRED.search(plain):
        plain, styles = _drop_stray(plain, styles)
    return plain, sorted(styles)[:MAX_STYLES]


def _drop_stray(plain: str, styles: list) -> tuple:
    """Delete unpaired `**` / `~~` from the converted text, shifting the styles at or past them."""
    # UTF-16 offset of each removed pair of characters within `plain`.
    removed_at = [_u16(plain[: found.start()]) for found in _UNPAIRED.finditer(plain)]

    def shifted(position: int) -> int:
        return position - 2 * sum(1 for at in removed_at if at < position)

    kept = []
    for begin, length, name in styles:
        new_begin, new_end = shifted(begin), shifted(begin + length)
        if new_end > new_begin:
            kept.append((new_begin, new_end - new_begin, name))
    return _UNPAIRED.sub('', plain), kept


def plain_text(text: str) -> str:
    """What Zalo displays for `text` after it went through `to_zalo`."""
    return to_zalo(text)[0]
