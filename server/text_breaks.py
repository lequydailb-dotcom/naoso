"""Keep a model's text from running together across tool calls.

Every engine streams the words written before a tool call and the words written after it as
separate chunks, and the chat simply appends chunks. Codex already ended each message with a line
break, but Claude Code, Grok Build and Antigravity did not, so notes reached the owner glued
together (for example "... cần đăng nhập.Xong mục 3").

The shared rule lives in `lead`: a fresh stretch of text opens a new paragraph unless a blank
line is already there. Only the gap between chunks is ever touched, never the model's wording."""

PARAGRAPH = 2  # a blank line is two newlines
TAIL_KEEP = 4  # characters of history needed to judge the gap


def _edge_newlines(text: str, at_end: bool) -> int:
    """Newlines touching one edge of `text`, looking past spaces and tabs on that edge."""
    if at_end:
        trimmed = text.rstrip(' \t')
        return len(trimmed) - len(trimmed.rstrip('\n'))
    trimmed = text.lstrip(' \t')
    return len(trimmed) - len(trimmed.lstrip('\n'))


def lead(shown: str, piece: str) -> str:
    """Separator to place before `piece` given that `shown` is already on screen.

    Only the last few characters of `shown` matter, so callers may pass just its tail. The
    result is empty at the start of a turn, for an empty piece, or when a blank line already
    sits between the two."""
    if not (piece and shown.strip(' \t')):
        return ''
    present = _edge_newlines(shown, True) + _edge_newlines(piece, False)
    missing = PARAGRAPH - present
    return '\n' * missing if missing > 0 else ''


class Joiner:
    """Tracks one turn's streamed text: its last characters and whether a tool ran since."""

    def __init__(self):
        self._recent = ''
        self._after_tool = False

    def tool(self):
        """Record a non-text event (normally a tool call) between two stretches of text."""
        self._after_tool = self._after_tool or bool(self._recent)

    def text(self, chunk: str) -> str:
        """Return `chunk` ready to show, prefixed with a paragraph break after a tool call."""
        if not chunk:
            return chunk
        prefix = lead(self._recent, chunk) if self._after_tool else ''
        self._after_tool = False
        out = prefix + chunk
        self._recent = (self._recent + out)[-TAIL_KEEP:]
        return out


def break_after_tool(pieces: list[str], start: int) -> None:
    """List form of the rule for the Grok Build and Antigravity readers.

    When a tool call happened before the chunks appended from index `start`, insert the break
    into `pieces` itself just ahead of them, so the live preview and the final text match."""
    if 0 < start < len(pieces):
        upcoming = next(filter(None, pieces[start:]), '')
        history = ''.join(pieces[max(start - TAIL_KEEP, 0) : start])
        separator = lead(history[-TAIL_KEEP:], upcoming)
        if separator:
            pieces.insert(start, separator)
