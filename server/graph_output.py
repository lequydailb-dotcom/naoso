"""Strip Meta Graph credentials from anything about to be shown or returned.

The input is never modified: dicts, lists and strings come back as fresh copies with secret
keys dropped, secret query parameters removed from URLs and inline tokens masked."""

import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

# Names that may appear inline as `name=value` / `name: value` in error text.
_INLINE_NAMES = (
    'access_token',
    'input_token',
    'appsecret_proof',
    'app_secret',
    'client_secret',
    'refresh_token',
    'fb_exchange_token',
    'client_token',
)
# Dict keys and URL parameters to drop; a header dump may also carry `Authorization`.
_HIDDEN = frozenset(_INLINE_NAMES) | {'authorization'}

MASK = '[REDACTED]'
_LINK_PATTERN = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
_INLINE_PATTERN = re.compile(
    '((?:' + '|'.join(_INLINE_NAMES) + r')\s*[=:]\s*)([^\s&,;"\'<>]+)',
    re.IGNORECASE,
)
_BEARER_PATTERN = re.compile(r'\bBearer\s+[^\s,;"\'<>]+', re.IGNORECASE)


def _is_hidden(name) -> bool:
    normalized = unquote(str(name)).casefold().replace('-', '_')
    return normalized in _HIDDEN


def _keep_public(pairs: list) -> list:
    return [pair for pair in pairs if not _is_hidden(pair[0])]


def _clean_link(found: re.Match) -> str:
    link = found.group(0)
    try:
        pieces = urlsplit(link)
        query = parse_qsl(pieces.query, keep_blank_values=True)
        anchor = parse_qsl(pieces.fragment, keep_blank_values=True)
        public_query, public_anchor = _keep_public(query), _keep_public(anchor)
        if (public_query, public_anchor) == (query, anchor):
            return link
        rebuilt = pieces._replace(query=urlencode(public_query), fragment=urlencode(public_anchor))
        return urlunsplit(rebuilt)
    except ValueError:
        return '[invalid Graph URL removed]'


def _clean_text(text: str) -> str:
    text = _LINK_PATTERN.sub(_clean_link, text)
    text = _INLINE_PATTERN.sub(lambda found: found.group(1) + MASK, text)
    return _BEARER_PATTERN.sub('Bearer ' + MASK, text)


def sanitize_graph_output(value: object) -> object:
    """Return `value` with credentials removed at any depth; cursors and public fields stay."""
    match value:
        case str():
            return _clean_text(value)
        case dict():
            return {
                name: sanitize_graph_output(item)
                for name, item in value.items()
                if not _is_hidden(name)
            }
        case list() | tuple():
            return list(map(sanitize_graph_output, value))
        case _:
            return value
