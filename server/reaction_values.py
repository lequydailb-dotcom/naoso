"""The six reactions' values and input checks, shared by private chat and team chat (T2).

Contract: team-chat-t2-contract sections 1-3. Emoji codes keep the ones team chat already used
(`love`, not `heart`) so older data still reads. Standard library only, so the stdlib-only
`sessions.py` can import it."""

REACTIONS = ('like', 'love', 'haha', 'wow', 'sad', 'angry')
REACTION_EMOJI = dict(zip(REACTIONS, ('👍', '❤️', '😂', '😮', '😢', '😡')))
# Feedback labels for the agent's prompt (sent to the model, so not translated).
REASON_LABEL = {
    'on_point': 'Đúng ý',
    'wrong_facts': 'Sai dữ kiện',
    'missing': 'Thiếu ý',
    'too_long': 'Quá dài',
    'unclear': 'Khó hiểu',
    'off_topic': 'Lạc đề',
}
REASONS = tuple(REASON_LABEL)
AXIS_LABEL = {'should_speak': 'Đáng lẽ nên nói', 'should_silent': 'Nên im (chen ngang)'}
AXES = ('', *AXIS_LABEL)
SOURCE_KINDS = ('owner', 'leader', 'member')
_FIRST_STATUS = 'received'
STATUSES = (
    _FIRST_STATUS,
    'pending_review',
    'reviewing',
    'adjusted',
    'no_change',
    'waiting_quota',
    'stored_only',
)
COMMENT_MAX = 500
NONCE_MAX = 100

# Fallbacks for the `R` shape returned to the UI (contract section 3). A field missing here is
# passed through as stored.
_PUBLIC_DEFAULTS = {
    'reasons': lambda raw: list(raw or []),
    'axis': lambda raw: raw or '',
    'comment': lambda raw: raw or '',
    'stale': bool,
    'status': lambda raw: raw or _FIRST_STATUS,
    'status_reason': lambda raw: raw or '',
    'source_kind': lambda raw: raw or 'owner',
    'revision': lambda raw: int(raw or 0),
}
PUBLIC_FIELDS = ('value', *_PUBLIC_DEFAULTS, 'updated_at')


class ReactionInputError(ValueError):
    """A malformed request body (unknown value, too long, empty or oversized nonce): the route
    answers 400. `en` is the English wording of the message, which the route shows according to
    the UI language (through localefmt)."""

    def __init__(self, vi: str, en: str = ''):
        super().__init__(vi)
        self.vi = vi
        self.en = en if en else vi


def _clean(raw) -> str:
    return str(raw or '').strip()


def _pick_value(value):
    if value in (None, '', 'none'):
        return None  # clearing the emoji
    picked = str(value)
    if picked not in REACTIONS:
        raise ReactionInputError('reaction không hợp lệ', 'invalid reaction')
    return picked


def _pick_reasons(reasons) -> list:
    if not (reasons is None or isinstance(reasons, (list, tuple))):
        raise ReactionInputError('lý do phải là danh sách', 'reasons must be a list')
    unique = list(dict.fromkeys(map(str, reasons or [])))
    if not set(unique) <= set(REASONS):
        raise ReactionInputError('lý do không hợp lệ', 'invalid reason')
    return unique


def normalize(value, reasons, axis, comment, nonce) -> dict:
    """Check and normalize one reaction action, raising `ReactionInputError` on bad input. A
    `value` of None, "" or "none" removes the emoji."""
    picked = _pick_value(value)
    unique = _pick_reasons(reasons)
    side = _clean(axis)
    if side not in AXES:
        raise ReactionInputError('trục nói/im không hợp lệ', 'invalid speak/silent axis')
    note = _clean(comment)
    if len(note) > COMMENT_MAX:
        vi = f'góp ý tối đa {COMMENT_MAX} ký tự'
        raise ReactionInputError(vi, f'comment is at most {COMMENT_MAX} characters')
    token = _clean(nonce)
    if not 0 < len(token) <= NONCE_MAX:
        raise ReactionInputError('nonce không hợp lệ', 'invalid nonce')
    return {'value': picked, 'reasons': unique, 'axis': side, 'comment': note, 'nonce': token}


def is_empty(state: dict) -> bool:
    """The owner cleared everything (no emoji, reason, axis or comment): the reaction is `null`."""
    return not any(state.get(key) for key in ('value', 'reasons', 'axis', 'comment'))


def public(state):
    """The contract's `R` shape (section 3) for a stored reaction row; None when there is none."""
    if not state:
        return None
    shaped = {}
    for field in PUBLIC_FIELDS:
        raw = state.get(field)
        fill = _PUBLIC_DEFAULTS.get(field)
        shaped[field] = fill(raw) if fill else raw
    return shaped
