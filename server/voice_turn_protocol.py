"""Voice turn receipts kept in the session database, written inside one transaction each.

A receipt ties a client utterance id to the user message it produced, so a retried send never
duplicates a turn. This module touches no audio, calls no model and never edits a transcript."""

from contextvars import ContextVar
import re
import time

# Utterance id of the voice reply being produced right now, stamped onto outgoing frames.
response_id = ContextVar('voice_response_id', default='')

# Short sign-offs that may close a turn without a spoken reply.
CLOSINGS = frozenset(
    (
        'vâng anh hiểu rồi',
        'anh hiểu rồi',
        'cảm ơn',
        'được rồi cảm ơn',
        'vâng cảm ơn',
    )
)

# Anything that asks, offers or needs a decision rules out "the answer is complete".
_INVITES_REPLY = re.compile(
    '|'.join(
        [
            r'[?？]',
            'naota_ask',
            'xác nhận',
            'đồng ý',
            'muốn',
            'cần',
            'không',
            'em có thể',
            'cho phép',
            'hãy',
            'vui lòng',
            'nhé',
            'chọn',
            'confirm',
            'would you',
            'do you',
        ]
    )
)

# There is no general intent classifier yet, so only these reviewed, whole explanations count.
# A known opening followed by free model prose does not.
_COMPLETE_ANSWERS = frozenset(
    (
        'thời gian chờ là khoảng nghỉ trước khi gửi câu nói',
        'thời gian chờ là một khoảng nghỉ',
        'điều này có nghĩa là naota đợi bạn nói hết câu trước khi trả lời',
        'response timing is the pause before sending your utterance',
    )
)

_UTTERANCE_ID = re.compile(r'[a-zA-Z0-9_-]{1,100}')

_RECEIPT_WITH_TEXT = (
    'SELECT r.*, m.content FROM voice_receipts r JOIN messages m ON m.id = r.message_id '
    'WHERE r.session_id = ? AND utterance_id = ?'
)


_PUNCTUATION = re.compile(r'[^\w\s]')


def normalize(text):
    """Lowercase, punctuation turned into spaces, ends trimmed."""
    lowered = str(text).lower()
    return _PUNCTUATION.sub(' ', lowered).strip()


def _squashed(text):
    return ' '.join(normalize(text).split())


# The server works this out itself; neither the client nor the model can claim it. A tool call
# or any wording that invites a reply rules it out, punctuation or not.
def answer_complete(message):
    """True only for an assistant message that is one of the known complete explanations."""
    plain_reply = bool(message) and message['role'] == 'assistant' and not message.get('tool_calls')
    if plain_reply:
        body = message.get('content') or ''
        text = str(body).lower().strip()
        plain_reply = not _INVITES_REPLY.search(text) and _squashed(text) in _COMPLETE_ANSWERS
    return plain_reply


def _ensure_tables(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS voice_answer_intents (
        message_id INTEGER PRIMARY KEY
            REFERENCES messages(id) ON DELETE CASCADE,
        intent TEXT NOT NULL)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS voice_receipts (
        session_id TEXT NOT NULL
            REFERENCES sessions(id) ON DELETE CASCADE,
        utterance_id TEXT NOT NULL,
        message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        response_policy TEXT NOT NULL,
        continuation_of TEXT NOT NULL DEFAULT '',
        answer_requested INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'committed',
        PRIMARY KEY(session_id, utterance_id))"""
    )


def _transact(store, work):
    """Run work(conn) in one write transaction, creating the tables first if needed."""

    def with_schema(conn):
        _ensure_tables(conn)
        return work(conn)

    return store._write(with_schema)


def _existing(conn, sid, uid):
    return conn.execute(_RECEIPT_WITH_TEXT, (sid, uid)).fetchone()


def _previous_reply_complete(conn, sid):
    """Whether the newest message of the session was noted as a complete answer."""
    newest = conn.execute(
        'SELECT id FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 1', (sid,)
    ).fetchone()
    noted = None
    if newest is not None:
        noted = conn.execute(
            'SELECT intent FROM voice_answer_intents WHERE message_id = ?', (newest['id'],)
        ).fetchone()
    return noted is not None and noted['intent'] == 'answer_complete'


def commit(store, sid, uid, text, requested='auto', continuation_of=''):
    """Store the utterance as a user message once; a repeat with the same id returns the first.

    The turn is acknowledged without a reply (policy ack_only) only when the client asked for
    that, the words are a sign-off, and the previous reply was a known complete answer."""
    if not _UTTERANCE_ID.fullmatch(uid or ''):
        raise ValueError('Invalid utterance ID')

    def record(conn):
        seen = _existing(conn, sid, uid)
        if seen:
            if seen['content'] != text:
                raise ValueError('An utterance ID cannot change its transcript')
            return {**dict(seen), 'created': False}

        quiet = (
            requested == 'ack_only'
            and _squashed(text) in CLOSINGS
            and _previous_reply_complete(conn, sid)
        )
        policy = 'ack_only' if quiet else 'auto'
        state = 'acknowledged' if quiet else 'committed'
        stamp = time.time()
        message_id = conn.execute(
            'INSERT INTO messages(session_id, role, content, ts) VALUES (?, ?, ?, ?)',
            (sid, 'user', text, stamp),
        ).lastrowid
        conn.execute(
            'UPDATE sessions SET msg_count = msg_count + 1, updated_at = ? WHERE id = ?',
            (stamp, sid),
        )
        conn.execute(
            'INSERT INTO voice_receipts'
            '(session_id, utterance_id, message_id, response_policy, continuation_of, state) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (sid, uid, message_id, policy, str(continuation_of or '')[:100], state),
        )
        receipt = {'session_id': sid, 'utterance_id': uid, 'message_id': message_id}
        receipt.update(response_policy=policy, created=True, state=state)
        return receipt

    return _transact(store, record)


def note_answer(store, mid, raw_answer):
    """Record whether an assistant reply was a complete answer.

    Call it with the raw text, before control blocks are removed: a plain statement followed by
    a NAOTA_ASK block is still a question even if the saved readable text looks finished."""
    verdict = answer_complete({'role': 'assistant', 'content': raw_answer})
    intent = 'answer_complete' if verdict else 'unknown'

    _transact(
        store,
        lambda conn: conn.execute(
            'INSERT OR REPLACE INTO voice_answer_intents(message_id, intent) VALUES (?, ?)',
            (mid, intent),
        ),
    )


def lookup(store, sid, uid):
    """The receipt for this utterance (with its text), or None if it was never committed."""

    def fetch(conn):
        seen = _existing(conn, sid, uid)
        return None if seen is None else {**dict(seen), 'created': False}

    return _transact(store, fetch)


def request_answer(store, sid, mid):
    """Turn a quietly acknowledged utterance back into one that wants a reply (only once)."""

    def reopen(conn):
        pending = conn.execute(
            'SELECT r.*, m.content FROM voice_receipts r JOIN messages m ON m.id = r.message_id '
            'WHERE r.session_id = ? AND r.message_id = ? '
            "AND response_policy = 'ack_only' AND answer_requested = 0",
            (sid, mid),
        ).fetchone()
        if pending is None:
            return None
        conn.execute(
            "UPDATE voice_receipts SET answer_requested = 1, state = 'committed' "
            'WHERE session_id = ? AND message_id = ?',
            (sid, mid),
        )
        return dict(pending)

    return _transact(store, reopen)


def finish(store, sid, uid, state):
    _transact(
        store,
        lambda conn: conn.execute(
            'UPDATE voice_receipts SET state = ? WHERE session_id = ? AND utterance_id = ?',
            (state, sid, uid),
        ),
    )


async def run(coro, store, sid, uid):
    """Await the reply with response_id set, then mark the receipt finished or interrupted."""
    token = response_id.set(uid)
    outcome = 'interrupted'
    try:
        result = await coro
        outcome = 'finished'
        return result
    finally:
        finish(store, sid, uid, outcome)
        response_id.reset(token)


def frame(obj):
    """Tag an outgoing frame with the current utterance id, if a voice reply is running."""
    uid = response_id.get()
    if not uid:
        return obj
    return {**obj, 'utterance_id': uid}
