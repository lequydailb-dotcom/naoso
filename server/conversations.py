"""Customer conversation store: the backbone of the chatbot inbox.

Every message a customer sends to a dedicated bot (Telegram, Zalo Bot, Messenger...) or to a
linked personal Zalo account is turned by its channel adapter into ONE common event, and lands
here as four linked records:

    channel account  ->  customer  ->  conversation  ->  message

It is a store of its own rather than a view over `sessions`:
  - sessions are organised around an engine's turns, where a customer is only part of a key
    (`bot:<id>:<chat>`); the inbox needs a customer that spans channels and knows who wrote
    each message (customer, bot or a real person), which that table has no columns for;
  - personal Zalo never goes through an engine (messages are read from MCP and saved as is),
    so there is no session to read in the first place;
  - CRM, automation and reporting build on it later, which is why `tags`, `note` and
    `metadata` exist from the start.

Rules the store keeps:
  1. Only messages from the moment a channel is linked are kept; old history is not synced.
     Text is the payload; files, images and voice keep a description and a temporary path
     (their files expire on their own schedule, see `media_gc`).
  2. Writing never breaks a reply to a customer: errors are printed to stderr and swallowed.
  3. A channel's own message id (`external_message_id`) is unique per conversation, so an
     adapter that reads the same message twice (a repeated poll, a restart) stores one row.

The file is deliberately not called `conversations.db`: that name belongs to `sessions.py`.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime as _datetime, timedelta as _timedelta
from pathlib import Path
from typing import Any

import sqlite_tune
from config import STATE_DIR

# The channel registry (server/channels) decides which channels the store accepts: a new
# channel is a new module there. Importing it is cheap (no httpx, no MCP at import time).
import channels as _channels  # noqa: E402

DB_PATH = STATE_DIR / 'customer_conversations.sqlite3'

# Registry snapshots taken at import, kept only for older callers. A Store pack can add a
# channel while Naota runs, so checks always ask the registry itself (`_channels.ids()`).
KENH = _channels.ids()
KENH_NHAN = _channels.nhan_theo_id()


def channel_label(channel: str):
    """Display name of a channel, looked up live (channels added by a pack included)."""
    key = str(channel or '')
    return _channels.nhan_theo_id().get(key, key)


NGUOI_GUI = ('customer', 'ai', 'human', 'system')
LOAI_TIN = ('text', 'image', 'file', 'audio', 'video', 'sticker', 'reaction', 'other')
# 'draft' means the bot writes its answer without sending it; the answer waits in the
# conversation's `metadata.draft` until the owner sends, edits or drops it (`save_draft`).
CHE_DO = ('ai', 'human', 'waiting', 'closed', 'draft')
CHE_DO_DEFAULT = 'ai'

MAX_CHU = 8_000  # longest message text kept
GIU_TIN_NHOM = 1000  # a GROUP keeps only this many recent messages; private chats keep all
NGAY_GIU_SAO_LUU = 14  # days a pre-trim backup lives (keeping it forever would undo the trim)
MAX_TEN = 120
MAX_DANH_SACH = 200  # one page of the conversation list
MAX_TIN_MOT_LAN = 500  # one page of messages
# How the messages of one conversation are ordered on screen. Live messages have no `seq` and
# follow their row id, the order they were written. A message imported from the Zalo history
# into a chat that already has messages gets a `seq` below the chat's first one (`first_order`)
# so it shows above them although its row is newer. Only compared within one conversation.
ORDER_KEY = 'COALESCE(seq, id)'

_SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_accounts(
  id TEXT PRIMARY KEY, channel TEXT NOT NULL, external_account_id TEXT NOT NULL,
  display_name TEXT NOT NULL DEFAULT '', bot_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active', created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS customers(
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel_account_id TEXT NOT NULL,
  external_user_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
  avatar_url TEXT NOT NULL DEFAULT '', tags_json TEXT NOT NULL DEFAULT '[]',
  note TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  UNIQUE(channel_account_id, external_user_id));
CREATE TABLE IF NOT EXISTS conversations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, channel_account_id TEXT NOT NULL, customer_id INTEGER,
  bot_id TEXT NOT NULL DEFAULT '', external_chat_id TEXT NOT NULL,
  chat_type TEXT NOT NULL DEFAULT 'private', title TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'open', mode TEXT NOT NULL DEFAULT 'ai',
  last_message TEXT NOT NULL DEFAULT '', last_message_at REAL,
  last_sender_type TEXT NOT NULL DEFAULT '', unread_count INTEGER NOT NULL DEFAULT 0,
  message_count INTEGER NOT NULL DEFAULT 0, metadata_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  UNIQUE(channel_account_id, external_chat_id));
CREATE INDEX IF NOT EXISTS ix_conv_last ON conversations(last_message_at);
CREATE INDEX IF NOT EXISTS ix_conv_bot ON conversations(bot_id, last_message_at);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL,
  external_message_id TEXT NOT NULL DEFAULT '', sender_type TEXT NOT NULL,
  sender_id TEXT NOT NULL DEFAULT '', sender_name TEXT NOT NULL DEFAULT '',
  message_type TEXT NOT NULL DEFAULT 'text', text TEXT NOT NULL DEFAULT '',
  metadata_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_msg_conv ON messages(conversation_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_msg_ext ON messages(conversation_id, external_message_id)
  WHERE external_message_id != '';
CREATE TABLE IF NOT EXISTS sync_state(
  key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inbox_tags(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, color TEXT NOT NULL DEFAULT 'gray',
  position INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS conversation_tags(
  conversation_id INTEGER NOT NULL, tag_id INTEGER NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY(conversation_id, tag_id));
CREATE INDEX IF NOT EXISTS ix_conv_tag ON conversation_tags(tag_id, conversation_id);
CREATE TABLE IF NOT EXISTS deleted_chats(
  channel_account_id TEXT NOT NULL, external_chat_id TEXT NOT NULL, deleted_at REAL NOT NULL,
  PRIMARY KEY(channel_account_id, external_chat_id));
"""

_lock = threading.RLock()
_db: sqlite3.Connection | None = None
_open_path: Path | None = None


# ---- connection ----
def _conn():
    """The shared connection, opened on first use. The path is read on every call so a test
    can point STATE_DIR somewhere else."""
    global _db, _open_path
    with _lock:
        target = Path(DB_PATH)
        if _db is None or _open_path != target:
            _forget_connection()
            target.parent.mkdir(parents=True, exist_ok=True)
            fresh = sqlite3.connect(str(target), timeout=10, check_same_thread=False)
            fresh.row_factory = sqlite3.Row
            for pragma in ('journal_mode=WAL',):
                fresh.execute(f'PRAGMA {pragma}')
            sqlite_tune.normal_if_wal(fresh)  # no fsync per commit, see sqlite_tune.py
            fresh.execute('PRAGMA busy_timeout=5000')
            fresh.executescript(_SCHEMA)
            _nang_cap(fresh)
            fresh.commit()
            _db, _open_path = fresh, target
        return _db


@contextlib.contextmanager
def _session():
    """The shared connection, with the store lock held for the whole `with` block."""
    with _lock:
        yield _conn()


def _forget_connection() -> None:
    """Close the current connection if there is one; a failing close is ignored."""
    global _db, _open_path
    if _db is not None:
        try:
            _db.close()
        except Exception:  # noqa: BLE001
            pass
    _db, _open_path = None, None


def _columns(db: sqlite3.Connection, table: str) -> set:
    return {info[1] for info in db.execute(f'PRAGMA table_info({table})')}


def _nang_cap(db: sqlite3.Connection):
    """Bring an older store up to date. `CREATE TABLE IF NOT EXISTS` leaves existing tables
    alone, so every column added later needs its own ALTER here."""
    customer_cols = _columns(db, 'customers')
    if 'phone' not in customer_cols:
        # the customer's phone (0xxxxxxxxx form) so the inbox search finds people by number
        db.execute("ALTER TABLE customers ADD COLUMN phone TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS ix_khach_sdt ON customers(phone) WHERE phone != ''")
    # Counts by time (messages today, on the inbox and every bot card every few seconds, and
    # the Stats tab) used to scan the whole table, which a busy group grows by a thousand rows.
    db.execute('CREATE INDEX IF NOT EXISTS ix_msg_time ON messages(created_at)')
    db.execute(
        'CREATE INDEX IF NOT EXISTS ix_msg_conv_time ON messages(conversation_id, created_at)'
    )
    if 'seq' not in _columns(db, 'messages'):
        db.execute('ALTER TABLE messages ADD COLUMN seq REAL')  # see ORDER_KEY
    db.execute(
        'CREATE INDEX IF NOT EXISTS ix_msg_conv_order ON messages(conversation_id, '
        + ORDER_KEY
        + ')'
    )
    chat_cols = _columns(db, 'conversations')
    if 'pinned' not in chat_cols:
        # the owner pins a chat to the top of the inbox
        db.execute('ALTER TABLE conversations ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0')
    if 'contact' not in chat_cols:
        # Phone or email the customer wrote in their own messages ("has phone/email" filter).
        # `ghi_su_kien` fills it on write; an old store is scanned once so older chats count.
        db.execute("ALTER TABLE conversations ADD COLUMN contact TEXT NOT NULL DEFAULT ''")
        _backfill_contact(db)
    if 'email' not in chat_cols:
        # The email apart from `contact` (which prefers the phone), so the Info panel can show
        # and edit both. Seeded from `contact` and the customer's own messages.
        db.execute("ALTER TABLE conversations ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        _backfill_email(db)
    if 'channel_title' not in chat_cols:
        # Two-way names: the name the CHANNEL last gave the chat, kept beside `title` (the name
        # Naota shows). A rename in Naota then survives the channel repeating the old name, and
        # a rename on the channel still arrives. Seeded with the title so nothing looks renamed.
        db.execute("ALTER TABLE conversations ADD COLUMN channel_title TEXT NOT NULL DEFAULT ''")
        db.execute('UPDATE conversations SET channel_title=title')
    if 'channel_name' not in customer_cols:
        # the same for people: the name their messages carry, beside the editable `name`
        db.execute("ALTER TABLE customers ADD COLUMN channel_name TEXT NOT NULL DEFAULT ''")
        db.execute('UPDATE customers SET channel_name=name')
    if 'hidden' not in chat_cols:
        # Row menu "Hide conversation": out of the normal list, back under the "Hidden"
        # filter. A NEW customer message clears it (`ghi_su_kien`), so nobody is missed.
        db.execute('ALTER TABLE conversations ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0')
    _install_change_log(db)


# ---- live inbox: a change log the server watches to tell open pages what changed ----
# Pages used to reload the list and the open chat every few seconds whether or not anything
# happened. Now each change the inbox can show leaves one row in `inbox_changes`, written by
# SQLite triggers so no writer can forget: channel adapters, bot replies, owner actions,
# plugins and even another process all pass through these tables. `inbox_live.py` reads the log
# about once a second. One row per conversation (only its newest change), so the table stays as
# small as the number of chats; conversation 0 means "something every chat shows".
#
# Update triggers ignore writes that change nothing visible: every poll that rereads a message
# touches `updated_at`, and reacting to that would push an event per poll.
#
# Bodies delete then insert rather than INSERT OR REPLACE, because a trigger inherits the
# conflict rule of the statement that fired it: an outer INSERT OR IGNORE would silently turn
# the REPLACE into IGNORE and the change would be lost.
_WATCHED = {
    'conversations': (
        'channel_account_id customer_id bot_id external_chat_id chat_type title status mode '
        'last_message last_message_at last_sender_type unread_count message_count '
        'metadata_json pinned contact channel_title hidden email'
    ).split(),
    'customers': 'name avatar_url tags_json note metadata_json phone channel_name'.split(),
    'messages': (
        'conversation_id external_message_id sender_type sender_id sender_name message_type '
        'text metadata_json created_at seq'
    ).split(),
    'channel_accounts': 'channel external_account_id display_name bot_id status'.split(),
}
LIVE_ALL = 0  # conversation id that stands for "every chat"


def _mark_sql(target: str) -> str:
    """Trigger statements recording that conversation(s) `target` changed; `target` is either
    one value or a SELECT returning ids."""
    if target.lstrip().upper().startswith('SELECT'):
        drop = f'DELETE FROM inbox_changes WHERE conversation_id IN ({target});'
        add = f'INSERT INTO inbox_changes(conversation_id) {target};'
    else:
        drop = f'DELETE FROM inbox_changes WHERE conversation_id=({target});'
        add = f'INSERT INTO inbox_changes(conversation_id) VALUES(({target}));'
    return f'{drop} {add}'


def _any_changed(table: str) -> str:
    return ' OR '.join(f'NEW.{col} IS NOT OLD.{col}' for col in _WATCHED[table])


def _trigger_statements() -> dict[str, str]:
    """Trigger name -> CREATE TRIGGER. Rebuilt at every start (`_install_change_log`), so a
    column the inbox starts showing only has to be added to `_WATCHED`."""
    everyone = str(LIVE_ALL)
    chats_of_customer = 'SELECT id FROM conversations WHERE customer_id=NEW.id'
    plan = [
        ('conv_ins', 'INSERT', 'conversations', None, 'NEW.id'),
        ('conv_upd', 'UPDATE', 'conversations', 'conversations', 'NEW.id'),
        ('conv_del', 'DELETE', 'conversations', None, 'OLD.id'),
        ('msg_ins', 'INSERT', 'messages', None, 'NEW.conversation_id'),
        ('msg_upd', 'UPDATE', 'messages', 'messages', 'NEW.conversation_id'),
        ('msg_del', 'DELETE', 'messages', None, 'OLD.conversation_id'),
        ('cus_upd', 'UPDATE', 'customers', 'customers', chats_of_customer),
        ('ctag_ins', 'INSERT', 'conversation_tags', None, 'NEW.conversation_id'),
        ('ctag_del', 'DELETE', 'conversation_tags', None, 'OLD.conversation_id'),
        ('tag_ins', 'INSERT', 'inbox_tags', None, everyone),
        ('tag_upd', 'UPDATE', 'inbox_tags', None, everyone),
        ('tag_del', 'DELETE', 'inbox_tags', None, everyone),
        ('acc_upd', 'UPDATE', 'channel_accounts', 'channel_accounts', everyone),
        ('acc_del', 'DELETE', 'channel_accounts', None, everyone),
    ]
    statements = {}
    for suffix, event, table, watched, target in plan:
        name = 'inbox_live_' + suffix
        when = f' WHEN {_any_changed(watched)}' if watched else ''
        statements[name] = (
            f'CREATE TRIGGER {name} AFTER {event} ON {table}{when} BEGIN {_mark_sql(target)} END'
        )
    return statements


def _install_change_log(db: sqlite3.Connection) -> None:
    """Create the change log and (re)create its triggers. Every `inbox_live_*` trigger is
    dropped first so the set always matches this file, even after columns leave the lists."""
    db.execute(
        'CREATE TABLE IF NOT EXISTS inbox_changes('
        'rev INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL)'
    )
    for index_sql in (
        'ix_inbox_changes_conv ON inbox_changes(conversation_id)',
        # lookups the triggers and `touch_chat` make on every change
        'ix_conv_customer ON conversations(customer_id)',
        'ix_conv_chat ON conversations(external_chat_id)',
    ):
        db.execute('CREATE INDEX IF NOT EXISTS ' + index_sql)
    old = db.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'inbox_live_%'"
    ).fetchall()
    for row in old:
        db.execute(f'DROP TRIGGER IF EXISTS "{row[0]}"')
    for statement in _trigger_statements().values():
        db.execute(statement)


def _top_rev(db) -> int:
    return int(db.execute('SELECT COALESCE(MAX(rev), 0) FROM inbox_changes').fetchone()[0] or 0)


def change_rev():
    """Number of the newest logged change (0 before any change)."""
    with _session() as db:
        return _top_rev(db)


def changes_since(rev: int, limit: int = 200) -> dict[str, Any]:
    """Changes logged after `rev`: {'rev': newest, 'ids': [conversation ids], 'all': bool}.

    `all` asks the caller to reload everything: a change every chat shows (id 0), more chats
    than `limit`, or a log behind `rev` (the store file was swapped), where `rev` restarts."""
    since = int(rev or 0)
    cap = int(limit)
    with _session() as db:
        newest = _top_rev(db)
        if newest <= since:
            return {'rev': newest if newest < since else since, 'ids': [], 'all': newest < since}
        found = db.execute(
            'SELECT conversation_id FROM inbox_changes WHERE rev>? ORDER BY rev LIMIT ?',
            (since, cap + 1),
        ).fetchall()
    changed = [int(row[0]) for row in found]
    reload_all = LIVE_ALL in changed or len(changed) > cap
    return {'rev': newest, 'ids': [] if reload_all else changed, 'all': reload_all}


def _mark_changed(db, chat_ids) -> None:
    for chat in chat_ids:
        db.execute('DELETE FROM inbox_changes WHERE conversation_id=?', (chat,))
        db.execute('INSERT INTO inbox_changes(conversation_id) VALUES(?)', (chat,))


def touch(conversation_id: int = LIVE_ALL):
    """Log a change the store itself does not hold (the bot's decision, its pending queue).
    `LIVE_ALL` means every chat. Never raises: a lost nudge only waits for the slow refresh."""
    try:
        chat = int(conversation_id or 0)
        with _session() as db:
            _mark_changed(db, [chat])
            db.commit()
    except Exception as exc:  # noqa: BLE001
        print(f'[conversations] touch: {type(exc).__name__}: {exc}', file=sys.stderr)


def touch_chat(bot_id: str, external_chat_id: str):
    """`touch` for a chat known by the bot and the channel's chat id. Never raises."""
    try:
        with _session() as db:
            found = db.execute(
                'SELECT id FROM conversations WHERE external_chat_id=? AND bot_id=?',
                (str(external_chat_id or ''), str(bot_id or '')),
            ).fetchall()
            chat_ids = [int(row[0]) for row in found]
            _mark_changed(db, chat_ids)
            if chat_ids:
                db.commit()
    except Exception as exc:  # noqa: BLE001
        print(f'[conversations] touch_chat: {type(exc).__name__}: {exc}', file=sys.stderr)


def close():
    with _lock:
        _forget_connection()


_last_stamp = 0.0


def _now():
    """Current time, but strictly increasing within the process. The Windows clock moves in
    steps of about 15 ms, so two quick writes could share one `updated_at` and the "most
    recently active first" order became luck. Adding a microsecond on a tie keeps write order."""
    global _last_stamp
    with _lock:
        clock = time.time()
        _last_stamp = clock if clock > _last_stamp else _last_stamp + 1e-6
        return _last_stamp


def _s(v: Any, tran: int = MAX_CHU):
    """`v` as text (None becomes ''), cut to `tran` characters."""
    return ('' if v is None else str(v))[:tran]


def _json(v: Any):
    """JSON text of `v` ({} for None); '{}' when it cannot be encoded."""
    try:
        encoded = json.dumps({} if v is None else v, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        encoded = '{}'
    return encoded


def _loads(s: Any, mac_dinh):
    """Decode stored JSON; `mac_dinh` for empty or broken text."""
    if not s:
        return mac_dinh
    try:
        return json.loads(s)
    except Exception:  # noqa: BLE001
        return mac_dinh


def _row(r) -> dict[str, Any]:
    return {} if r is None else dict(r)


# ---- the normalised event every channel adapter hands in ----
AVATAR_URL_MAX = 2_000


def avatar_url(v: Any):
    """A profile picture link the store may keep: https, no whitespace, at most AVATAR_URL_MAX
    characters, otherwise ''. Facebook and Zalo hand out https CDN links; nothing else would be
    fetched anyway (`image_vision.url_allowed`)."""
    link = str(v or '').strip()
    acceptable = (
        link.startswith('https://')
        and len(link) <= AVATAR_URL_MAX
        and not any(ch.isspace() for ch in link)
    )
    return link if acceptable else ''


def _clean_word(value, size: int, fallback: str) -> str:
    return _s(value, size).strip().lower() or fallback


def _dict_or_empty(value) -> dict:
    return value if isinstance(value, dict) else {}


def chuan_hoa(ev: dict) -> dict[str, Any]:
    """Bring an adapter's event into shape: fill defaults, clip lengths.

    Fields:
        channel              one of the registry's channels
        account_id           the channel account (the bot id for a dedicated bot, the link id
                             for personal Zalo)
        account_name         display name of that account (optional)
        bot_id               the bot on duty ('' when none)
        external_chat_id     the chat on the channel side (Telegram chat_id, Zalo threadId)
        chat_type            private | group
        chat_title           group name (optional)
        sender_type          customer | ai | human | system
        sender_id            the sender on the channel side (customers); '' for ai/human/system
        sender_name          sender's name
        sender_avatar        https link to the sender's picture when the channel gave one
                             (optional, see customer_avatar.py)
        message_type         text | image | file | audio | video | sticker | reaction | other
        text                 the words, or a description of the media
        external_message_id  the channel's message id, used against duplicates (optional)
        created_at           epoch seconds (default: now)
        metadata             free dict (temporary file path, file name...)
        conversation_metadata  dict merged into the CONVERSATION's metadata (optional; e.g. the
                             post a comment thread belongs to)

    Missing data is tolerated except `channel` and `external_chat_id`: without those there is
    nowhere to file the message, so the result is a dict carrying `loi`."""
    event = dict(ev or {})
    channel = _s(event.get('channel'), 32).strip().lower()
    chat = _s(event.get('external_chat_id'), 200).strip()
    if channel not in _channels.ids():
        return {'loi': f"kênh '{channel}' không nằm trong danh sách kho hiểu"}
    if not chat:
        return {'loi': 'thiếu external_chat_id'}
    sender = _clean_word(event.get('sender_type'), 16, 'customer')
    kind = _clean_word(event.get('message_type'), 16, 'text')
    shape = _clean_word(event.get('chat_type'), 16, 'private')
    try:
        stamp = float(event.get('created_at') or 0) or _now()
    except (TypeError, ValueError):
        stamp = _now()
    account = _s(event.get('account_id'), 120).strip() or 'default'
    return {
        'channel': channel,
        'account_id': account,
        'account_name': _s(event.get('account_name'), MAX_TEN).strip(),
        # A chat the channel logs by itself (Zalo "record chats") has no bot attached, yet it
        # belongs to the bot serving that account, otherwise the inbox would offer to create one.
        'bot_id': _s(event.get('bot_id'), 64).strip() or bot_of_account(account),
        'external_chat_id': chat,
        'chat_type': 'group' if shape.startswith('group') or shape == 'supergroup' else 'private',
        'chat_title': _s(event.get('chat_title'), MAX_TEN).strip(),
        'sender_type': sender if sender in NGUOI_GUI else 'system',
        'sender_id': _s(event.get('sender_id'), 200).strip(),
        'sender_name': _s(event.get('sender_name'), MAX_TEN).strip(),
        'sender_avatar': avatar_url(event.get('sender_avatar')),
        'message_type': kind if kind in LOAI_TIN else 'other',
        'text': _s(event.get('text')),
        'external_message_id': _s(event.get('external_message_id'), 200).strip(),
        'created_at': stamp,
        'metadata': _dict_or_empty(event.get('metadata')),
        'conversation_metadata': _dict_or_empty(event.get('conversation_metadata')),
    }


def _renamed(column: str, shown: str, given: str) -> str:
    """SQL (over an upsert's `excluded` row) telling whether the name an event carries replaces
    the stored one. Two-way names: only a name that is neither the one shown (it may be Naota's
    own echo) nor the one the channel gave last (the channel repeating itself after a rename in
    Naota) counts, so the latest rename wins wherever it was made."""
    new = f'excluded.{column}'
    return f"({new} != '' AND {new} != {shown} AND {new} != {given})"


def _tai_khoan_id(kenh: str, account_id: str):
    return f'{kenh}:{account_id}'


_UPSERT_ACCOUNT = """
INSERT INTO channel_accounts(id, channel, external_account_id, display_name, bot_id, status,
                             created_at, updated_at)
VALUES(?, ?, ?, ?, ?, 'active', ?, ?)
ON CONFLICT(id) DO UPDATE SET
  updated_at = excluded.updated_at,
  display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name
                      ELSE channel_accounts.display_name END,
  bot_id = CASE WHEN excluded.bot_id != '' THEN excluded.bot_id ELSE channel_accounts.bot_id END
"""

_PERSON_RENAMED = _renamed('name', 'customers.name', 'customers.channel_name')
_UPSERT_CUSTOMER = f"""
INSERT INTO customers(channel_account_id, external_user_id, name, channel_name, avatar_url,
                      created_at, updated_at)
VALUES(?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(channel_account_id, external_user_id) DO UPDATE SET
  updated_at = excluded.updated_at,
  avatar_url = CASE WHEN excluded.avatar_url != '' THEN excluded.avatar_url
                    ELSE customers.avatar_url END,
  name = CASE WHEN {_PERSON_RENAMED} THEN excluded.name ELSE customers.name END,
  channel_name = CASE WHEN {_PERSON_RENAMED} THEN excluded.name ELSE customers.channel_name END
"""

_CHAT_RENAMED = _renamed('title', 'conversations.title', 'conversations.channel_title')
_UPSERT_CHAT = f"""
INSERT INTO conversations(channel_account_id, customer_id, bot_id, external_chat_id, chat_type,
                          title, channel_title, created_at, updated_at)
VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(channel_account_id, external_chat_id) DO UPDATE SET
  updated_at = excluded.updated_at,
  customer_id = COALESCE(conversations.customer_id, excluded.customer_id),
  bot_id = CASE WHEN excluded.bot_id != '' THEN excluded.bot_id ELSE conversations.bot_id END,
  title = CASE WHEN {_CHAT_RENAMED} THEN excluded.title ELSE conversations.title END,
  channel_title = CASE WHEN {_CHAT_RENAMED} THEN excluded.title
                       ELSE conversations.channel_title END
"""

# A message written late (recovered from the Zalo history, `zalo_personal_channel.catch_up`)
# may be older than the stored last message and must not replace it. Live writes (flag 0)
# always become the last message, as before.
_IS_NEWEST = '(? = 0 OR last_message_at IS NULL OR ? >= last_message_at)'
_AFTER_MESSAGE = f"""
UPDATE conversations SET
  last_message = CASE WHEN {_IS_NEWEST} THEN ? ELSE last_message END,
  last_sender_type = CASE WHEN {_IS_NEWEST} THEN ? ELSE last_sender_type END,
  last_message_at = CASE WHEN {_IS_NEWEST} THEN ? ELSE last_message_at END,
  unread_count = unread_count + ?,
  message_count = message_count + 1,
  updated_at = ?,
  contact = CASE WHEN ? != '' THEN ?
                 WHEN ? != '' AND (contact = '' OR contact LIKE '%@%') THEN ?
                 ELSE contact END,
  email = CASE WHEN ? != '' THEN ? ELSE email END,
  hidden = CASE WHEN ? = 1 THEN 0 ELSE hidden END
WHERE id = ?
"""


def _store_event(db, e, account_key, count_unread, late_flag, seq) -> dict:
    """Body of `ghi_su_kien`, run inside its open transaction. Returns the result dict; the
    caller commits."""
    now = _now()
    stamp = e['created_at']
    chat_key = (account_key, e['external_chat_id'])
    from_customer = e['sender_type'] == 'customer'
    # A chat the owner deleted (or a group they left) must not be revived by its OLD messages,
    # which a channel can replay (the Zalo reader rereads its buffer after a restart). A message
    # sent after the delete is a new chat: the mark goes and the conversation opens again.
    gone = db.execute(
        'SELECT deleted_at FROM deleted_chats WHERE channel_account_id=? AND external_chat_id=?',
        chat_key,
    ).fetchone()
    if gone and float(stamp or 0) <= float(gone['deleted_at']):
        return {
            'ok': True,
            'trung': True,
            'deleted': True,
            'conversation_id': 0,
            'message_id': 0,
            'customer_id': None,
        }
    if gone:
        db.execute(
            'DELETE FROM deleted_chats WHERE channel_account_id=? AND external_chat_id=?',
            chat_key,
        )
    db.execute(
        _UPSERT_ACCOUNT,
        (account_key, e['channel'], e['account_id'], e['account_name'], e['bot_id'], now, now),
    )
    # A customer record only for customer messages. A private chat without a sender id uses
    # the chat id (on Telegram a private chat's id is the user's id).
    customer_id = None
    person = e['sender_id'] or (e['external_chat_id'] if e['chat_type'] == 'private' else '')
    if from_customer and person:
        name, picture = e['sender_name'], e['sender_avatar']
        db.execute(_UPSERT_CUSTOMER, (account_key, person, name, name, picture, now, now))
        customer_id = db.execute(
            'SELECT id FROM customers WHERE channel_account_id=? AND external_user_id=?',
            (account_key, person),
        ).fetchone()[0]
    title = e['chat_title']
    if not title and e['chat_type'] == 'private' and from_customer:
        title = e['sender_name']
    db.execute(
        _UPSERT_CHAT,
        (account_key, customer_id, e['bot_id'], e['external_chat_id'], e['chat_type'], title,
         title, now, now),
    )  # fmt: skip
    chat = db.execute(
        'SELECT id, metadata_json FROM conversations'
        ' WHERE channel_account_id=? AND external_chat_id=?',
        chat_key,
    ).fetchone()
    chat_id = int(chat['id'])
    # A chat the owner blocked still stores its messages, but they never count as unread and
    # never bring the chat back into view.
    chat_meta = _loads(chat['metadata_json'], {})
    blocked = isinstance(chat_meta, dict) and bool(chat_meta.get('blocked'))
    if e['conversation_metadata']:
        merged = {**(chat_meta if isinstance(chat_meta, dict) else {})}
        merged.update(e['conversation_metadata'])
        if merged != chat_meta:
            db.execute(
                'UPDATE conversations SET metadata_json=? WHERE id=?', (_json(merged), chat_id)
            )
    if e['external_message_id']:
        seen = db.execute(
            'SELECT id FROM messages WHERE conversation_id=? AND external_message_id=?',
            (chat_id, e['external_message_id']),
        ).fetchone()
        if seen:
            return {
                'ok': True,
                'trung': True,
                'conversation_id': chat_id,
                'message_id': int(seen['id']),
                'customer_id': customer_id,
            }
    inserted = db.execute(
        'INSERT INTO messages(conversation_id, external_message_id, sender_type, sender_id,'
        ' sender_name, message_type, text, metadata_json, created_at, seq)'
        ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (chat_id, e['external_message_id'], e['sender_type'], e['sender_id'], e['sender_name'],
         e['message_type'], e['text'], _json(e['metadata']), stamp,
         None if seq is None else float(seq)),
    )  # fmt: skip
    message_id = int(inserted.lastrowid)
    preview = e['text'].strip().replace('\n', ' ')[:200] or f'[{e["message_type"]}]'
    # Only a fresh customer message counts as unread and unhides the chat: history imports
    # (count_unread False), bot and owner messages leave both alone.
    fresh_customer = 1 if from_customer and count_unread and not blocked else 0
    # A phone or email in the customer's own words marks the chat for the contact filter. The
    # phone goes to `contact`; an email to `email`, and to `contact` only while no phone is there.
    phone = find_phone(e['text']) if from_customer else ''
    email = find_email(e['text']) if from_customer else ''
    db.execute(
        _AFTER_MESSAGE,
        (late_flag, stamp, preview, late_flag, stamp, e['sender_type'], late_flag, stamp, stamp,
         fresh_customer, now, phone, phone, email, email, email, email, fresh_customer, chat_id),
    )  # fmt: skip
    # Groups keep only GIU_TIN_NHOM recent messages, trimmed in the same transaction so the
    # store never holds extra rows. `message_count` still counts every message ever received.
    if e['chat_type'] == 'group':
        _cat_nhom_mot_cuoc(db, chat_id)
    return {
        'ok': True,
        'trung': False,
        'conversation_id': chat_id,
        'message_id': message_id,
        'customer_id': customer_id,
    }


def ghi_su_kien(
    ev: dict, dem_chua_doc: bool = True, late: bool = False, seq: float | None = None
) -> dict:
    """Store ONE normalised event: find or create the channel account, the customer and the
    conversation, then add the message.

    Returns {'ok': True, 'conversation_id', 'message_id', 'customer_id', 'trung': bool}; a
    message whose `external_message_id` the conversation already holds gives `trung=True` and
    writes nothing. Errors come back as {'ok': False, 'loi': ...}; this never raises, since the
    caller is usually answering a customer.

    `dem_chua_doc=False`: a message re-imported from history (personal Zalo) is not counted as
    unread; it was read on the phone long ago, and counting it would light up hundreds of chats.

    `late=True`: newer messages may already be stored (recovered from the Zalo history), so this
    one becomes the chat's last message only if it is not older than the current one.

    `seq`: the message's place in the chat when it is not its row id (see ORDER_KEY); only the
    history import passes it, always with `late=True`."""
    event = chuan_hoa(ev)
    if event.get('loi'):
        return {'ok': False, 'loi': event['loi']}
    account_key = _tai_khoan_id(event['channel'], event['account_id'])
    try:
        with _session() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                result = _store_event(db, event, account_key, dem_chua_doc, int(bool(late)), seq)
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                raise
        return result
    except Exception as exc:  # noqa: BLE001
        print(f'[conversations] ghi lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)
        return {'ok': False, 'loi': f'{type(exc).__name__}: {exc}'}


_CHAT_JOIN = 'FROM messages m JOIN conversations c ON c.id=m.conversation_id'
_IN_CHAT = 'c.channel_account_id=? AND c.external_chat_id=?'


def _chat_args(channel, account_id, external_chat_id) -> tuple:
    return _tai_khoan_id(channel, account_id), str(external_chat_id)


def co_tin(kenh: str, account_id: str, external_chat_id: str):
    """Whether this chat already holds a message (for `zalo_personal_channel.nhap_lich_su`)."""
    with _session() as db:
        hit = db.execute(
            f'SELECT 1 {_CHAT_JOIN} WHERE {_IN_CHAT} LIMIT 1',
            _chat_args(kenh, account_id, external_chat_id),
        ).fetchone()
    return hit is not None


def first_order(kenh: str, account_id: str, external_chat_id: str) -> dict | None:
    """The chat's first message in display order as {'key': its ORDER_KEY, 'at': the oldest
    created_at}, or None for an empty chat. `nhap_lich_su` places older messages above it."""
    with _session() as db:
        found = db.execute(
            f'SELECT MIN(COALESCE(m.seq, m.id)), MIN(m.created_at) {_CHAT_JOIN}'
            f' WHERE {_IN_CHAT}',
            _chat_args(kenh, account_id, external_chat_id),
        ).fetchone()
    if found is None or found[0] is None:
        return None
    return {'key': float(found[0]), 'at': float(found[1])}


def _cat_nhom_mot_cuoc(db, conv_id: int, giu: int = GIU_TIN_NHOM):
    """Delete the OLD messages of one chat so only the newest `giu` stay; returns how many went.
    Must run inside an open transaction.

    The cut-off is the ORDER_KEY of the `giu`-th newest message (found through
    `ix_msg_conv_order`, no table scan). With fewer messages it is NULL, which compares true
    with nothing, so nothing is deleted. History imports can carry a negative order, so 0 is not
    a usable "no cut-off" value. Pinned messages are always kept: the owner wants them found."""
    pinned = _pinned_ids(db, conv_id)
    keep_pins = ' AND id NOT IN (' + ','.join('?' * len(pinned)) + ')' if pinned else ''
    threshold = (
        f'SELECT {ORDER_KEY} FROM messages WHERE conversation_id=?'
        f' ORDER BY {ORDER_KEY} DESC LIMIT 1 OFFSET ?'
    )
    deleted = db.execute(
        f'DELETE FROM messages WHERE conversation_id=? AND {ORDER_KEY} < ({threshold}){keep_pins}',
        (int(conv_id), int(conv_id), int(giu) - 1, *pinned),
    )
    return int(deleted.rowcount or 0)


_GROUP_TRIM_MARK = 'cat_nhom_v1'


def _prune_trim_backups() -> int:
    """Delete backups from the old group trim older than NGAY_GIU_SAO_LUU days; returns how
    many. Never raises."""
    removed = 0
    try:
        store = Path(DB_PATH)
        max_age = NGAY_GIU_SAO_LUU * 86400
        for backup in store.parent.glob(store.name + '.bak-truoc-cat-nhom-*'):
            try:
                if _now() - backup.stat().st_mtime > max_age:
                    backup.unlink()
                    removed += 1
            except OSError:
                continue
    except Exception:  # noqa: BLE001
        pass
    return removed


def customer_wrote(*needles: str):
    """Whether any customer message, on any channel, holds one of `needles` (spellings of one
    link) in its text or metadata (a photo keeps its link there: `image_url`, `mediaUrl`, a link
    card). A dedicated bot never sends a web image a customer wrote or sent (bot_images.py),
    because a history read can hand those back as a tool result. The whole table is scanned on
    purpose, since the customer may have written in another chat; this runs only right before
    a bot sends a web image."""
    variants = [str(n) for n in dict.fromkeys(needles) if n]
    if not variants:
        return False
    test = 'instr(text, ?) > 0 OR instr(metadata_json, ?) > 0'
    clause = ' OR '.join([test] * len(variants))
    params = [part for variant in variants for part in (variant, variant)]
    with _session() as db:
        hit = db.execute(
            f"SELECT 1 FROM messages WHERE sender_type='customer' AND ({clause}) LIMIT 1",
            params,
        ).fetchone()
    return hit is not None


_E2EE_RELABEL_MARK = 'zalo_e2ee_relabel_v1'


def _done_before(db, mark: str) -> bool:
    return db.execute('SELECT 1 FROM sync_state WHERE key=?', (mark,)).fetchone() is not None


def _set_mark(db, mark: str, value) -> None:
    db.execute(
        'INSERT OR REPLACE INTO sync_state(key, value, updated_at) VALUES(?, ?, ?)',
        (mark, _json(value), _now()),
    )


def relabel_e2ee() -> dict[str, Any]:
    """ONE-TIME: personal Zalo messages stored before `zalo_e2ee` existed keep the raw
    ciphertext of end-to-end encrypted chats. Swap it for the sentence new messages get, in the
    messages and in the list's last-message line. Only text changes, so a rerun is harmless; the
    mark keeps it to one scan.

    Returns {'done_before', 'messages', 'chats'}. Never raises: it runs at start-up."""
    report = {'done_before': False, 'messages': 0, 'chats': 0}
    try:
        with _session() as db:
            if _done_before(db, _E2EE_RELABEL_MARK):
                report['done_before'] = True
                return report
            zalo_accounts = "SELECT id FROM channel_accounts WHERE channel='zalo_personal'"
            # all or nothing: a half-done run must not leave the shared connection mid-transaction
            db.execute('BEGIN IMMEDIATE')
            try:
                _relabel_ciphertext(db, zalo_accounts, report)
                counts = {'messages': report['messages'], 'chats': report['chats']}
                _set_mark(db, _E2EE_RELABEL_MARK, counts)
                db.execute('COMMIT')
            except Exception:
                db.execute('ROLLBACK')
                report['messages'] = report['chats'] = 0
                raise
    except Exception as exc:  # noqa: BLE001 - the inbox works without it; next start retries
        print(f'[conversations] relabel_e2ee: {type(exc).__name__}: {exc}', file=sys.stderr)
    return report


def _relabel_ciphertext(db: sqlite3.Connection, accounts: str, report: dict) -> None:
    """What `relabel_e2ee` does inside its transaction."""
    import zalo_e2ee

    sentence = zalo_e2ee.placeholder()
    shortest = (zalo_e2ee.MIN_LEN,)
    candidates = db.execute(
        "SELECT id, text, metadata_json FROM messages WHERE message_type='text'"
        " AND length(text) >= ? AND instr(text, ' ') = 0 AND conversation_id IN"
        f' (SELECT id FROM conversations WHERE channel_account_id IN ({accounts}))',
        shortest,
    ).fetchall()
    for message in candidates:
        if not zalo_e2ee.is_ciphertext(message['text']):
            continue
        meta = dict(_loads(message['metadata_json'], {}) or {}, e2ee=True)
        db.execute(
            'UPDATE messages SET text=?, metadata_json=? WHERE id=?',
            (sentence, _json(meta), message['id']),
        )
        report['messages'] += 1
    chats = db.execute(
        'SELECT id, last_message FROM conversations'
        f' WHERE channel_account_id IN ({accounts})'
        " AND length(last_message) >= ? AND instr(last_message, ' ') = 0",
        shortest,
    ).fetchall()
    for chat in chats:
        if zalo_e2ee.is_ciphertext(chat['last_message']):
            db.execute('UPDATE conversations SET last_message=? WHERE id=?', (sentence, chat['id']))
            report['chats'] += 1


def _backup_store(db) -> str:
    """Copy the whole store file (SQLite backup API: consistent even while WAL is written)."""
    stamp = _datetime.now().strftime('%Y%m%d-%H%M%S')
    target = Path(f'{DB_PATH}.bak-truoc-cat-nhom-{stamp}')
    copy_db = sqlite3.connect(str(target))
    try:
        db.backup(copy_db)
    finally:
        copy_db.close()
    return str(target)


def cat_nhom_cu(giu: int = GIU_TIN_NHOM) -> dict[str, Any]:
    """ONE-TIME migration: groups from before this version are cut to their newest `giu`
    messages.

    Deleting cannot be undone, so: (1) the whole store file is backed up once first, (2) it
    runs only when some group is over the limit, (3) a mark in `sync_state` stops it running
    again, written only AFTER the trim (an interrupted trim simply reruns, which is harmless).
    Then VACUUM shrinks the file; a failure there (disk full...) only leaves it large.

    Returns {'da_chay', 'nhom', 'da_xoa', 'sao_luu', 'loi'}. Never raises: runs at start-up."""
    report = {'da_chay': False, 'nhom': 0, 'da_xoa': 0, 'sao_luu': '', 'loi': ''}
    try:
        with _session() as db:
            if _done_before(db, _GROUP_TRIM_MARK):
                report['da_chay'] = True
                _prune_trim_backups()
                return report
            oversized = db.execute(
                f'SELECT m.conversation_id {_CHAT_JOIN}'
                " WHERE c.chat_type='group' GROUP BY m.conversation_id HAVING COUNT(*) > ?",
                (int(giu),),
            ).fetchall()
            chat_ids = [int(row[0]) for row in oversized]
            if chat_ids:
                report['sao_luu'] = _backup_store(db)
                db.execute('BEGIN IMMEDIATE')
                try:
                    for chat_id in chat_ids:
                        report['da_xoa'] += _cat_nhom_mot_cuoc(db, chat_id, giu)
                    db.execute('COMMIT')
                except Exception:
                    db.execute('ROLLBACK')
                    raise
                report['nhom'] = len(chat_ids)
            summary = {k: report[k] for k in ('nhom', 'da_xoa', 'sao_luu')}
            _set_mark(db, _GROUP_TRIM_MARK, summary)
            db.commit()
            if report['da_xoa']:
                try:
                    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    db.execute('VACUUM')
                except Exception as exc:  # noqa: BLE001
                    print(
                        f'[conversations] vacuum after group trim failed: {type(exc).__name__}: {exc}',
                        file=sys.stderr,
                    )
        report['da_chay'] = True
    except Exception as exc:  # noqa: BLE001
        report['loi'] = f'{type(exc).__name__}: {exc}'
        print(f"[conversations] group trim failed: {report['loi']}", file=sys.stderr)
    return report


def _page_size(limit, fallback: int) -> int:
    return max(1, min(int(limit or fallback), MAX_TIN_MOT_LAN))


def _newest_rows(db, channel, account_id, external_chat_id, count) -> list:
    """The `count` newest messages of a chat, oldest first, as plain dicts."""
    found = db.execute(
        f'SELECT m.* {_CHAT_JOIN} WHERE {_IN_CHAT} ORDER BY COALESCE(m.seq, m.id) DESC LIMIT ?',
        (*_chat_args(channel, account_id, external_chat_id), count),
    ).fetchall()
    return [dict(row) for row in reversed(found)]


def _quiet(label: str, exc: Exception) -> None:
    print(f'[conversations] {label} failed: {type(exc).__name__}: {exc}', file=sys.stderr)


def tin_gan_day(
    channel: str, account_id: str, external_chat_id: str, limit: int = 30
) -> list[dict]:
    """The `limit` NEWEST messages of a chat by its channel key, oldest first; [] when the chat
    is unknown. Context for a bot answering in a group. Never raises: a store error only means
    an answer without context."""
    count = _page_size(limit, 30)
    try:
        with _session() as db:
            return _newest_rows(db, channel, account_id, external_chat_id, count)
    except Exception as exc:  # noqa: BLE001
        _quiet('recent messages read', exc)
        return []


def history_window(channel: str, account_id: str, external_chat_id: str, limit: int = 30):
    """`(rows, newest_id)` read under one lock: the `limit` newest messages oldest first (as
    `tin_gan_day`) and the highest message row id of the chat. A bot rebuilds a private chat's
    history from the rows and keeps `newest_id`, so next time it asks only for what came after
    (`messages_after`). `([], 0)` for an unknown chat or a read error. Never raises."""
    count = _page_size(limit, 30)
    try:
        with _session() as db:
            rows = _newest_rows(db, channel, account_id, external_chat_id, count)
            top = db.execute(
                f'SELECT MAX(m.id) {_CHAT_JOIN} WHERE {_IN_CHAT}',
                _chat_args(channel, account_id, external_chat_id),
            ).fetchone()
        return rows, int(top[0] or 0) if top else 0
    except Exception as exc:  # noqa: BLE001
        _quiet('history window read', exc)
        return [], 0


def messages_after(
    channel: str, account_id: str, external_chat_id: str, after_id: int, limit: int = 100
) -> list[dict]:
    """Messages of a chat written after row `after_id`, in write order (row id), at most `limit`
    (oldest first). A late history import keeps its `seq` (ORDER_KEY), so the caller can tell
    it belongs higher up. [] on a read error. Never raises."""
    count = _page_size(limit, 100)
    try:
        with _session() as db:
            found = db.execute(
                f'SELECT m.* {_CHAT_JOIN} WHERE {_IN_CHAT} AND m.id>? ORDER BY m.id ASC LIMIT ?',
                (
                    *_chat_args(channel, account_id, external_chat_id),
                    int(after_id or 0),
                    count,
                ),
            ).fetchall()
        return [dict(row) for row in found]
    except Exception as exc:  # noqa: BLE001
        _quiet('messages after read', exc)
        return []


def tin_theo_id(
    channel: str, account_id: str, external_chat_id: str, external_message_id: str
) -> dict:
    """ONE stored message of a chat found by the channel's message id, with `metadata` parsed;
    {} when absent. Used to find the message a reply quotes (Zalo `replyTo.msgId`). Limited to
    the same chat on purpose: a quote never crosses chats, and an id from elsewhere must not
    reveal another chat's words. Never raises."""
    wanted = str(external_message_id or '').strip()
    if not wanted:
        return {}
    try:
        with _session() as db:
            found = db.execute(
                f'SELECT m.* {_CHAT_JOIN} WHERE {_IN_CHAT} AND m.external_message_id=? LIMIT 1',
                (*_chat_args(channel, account_id, external_chat_id), wanted),
            ).fetchone()
    except Exception as exc:  # noqa: BLE001
        _quiet('message by id read', exc)
        return {}
    if found is None:
        return {}
    message = dict(found)
    message['metadata'] = _loads(message.pop('metadata_json', '{}'), {})
    return message


_OWN = "m.sender_type IN ('ai', 'human')"


def own_messages_without_id(
    channel: str, account_id: str, external_chat_id: str, since: float, n: int = 10
) -> list:
    """Messages this account sent in a chat (bot, or owner from the inbox) since `since` that
    still lack a channel message id, newest first: [{id, text}]. Never raises.

    Naota stores them before Zalo assigns the id, which returns with the message's echo in the
    read loop (`zalo_personal_channel.attach_echo_id`). A customer's reaction names its target by
    that id; without it a heart on the bot's quote could not be told from any other heart."""
    try:
        with _session() as db:
            found = db.execute(
                f'SELECT m.id, m.text {_CHAT_JOIN} WHERE {_IN_CHAT} AND {_OWN}'
                " AND (m.external_message_id IS NULL OR m.external_message_id='')"
                ' AND m.created_at>=? ORDER BY m.id DESC LIMIT ?',
                (*_chat_args(channel, account_id, external_chat_id), float(since), int(n)),
            ).fetchall()
        return [dict(row) for row in found]
    except Exception as exc:  # noqa: BLE001
        _quiet('messages without id read', exc)
        return []


def known_message_ids(channel: str, account_id: str, external_chat_id: str, ids) -> set | None:
    """Which of `ids` this chat already stores; None when the chat has no conversation yet.
    Never raises: on a read error every id counts as known, so nothing gets written twice."""
    wanted = [str(i) for i in (ids or []) if str(i or '')]
    try:
        with _session() as db:
            chat = db.execute(
                'SELECT id FROM conversations WHERE channel_account_id=? AND external_chat_id=?',
                _chat_args(channel, account_id, external_chat_id),
            ).fetchone()
            if chat is None:
                return None
            known: set = set()
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                marks = ','.join('?' * len(chunk))
                known.update(
                    str(row[0])
                    for row in db.execute(
                        'SELECT external_message_id FROM messages'
                        f' WHERE conversation_id=? AND external_message_id IN ({marks})',
                        [int(chat['id']), *chunk],
                    )
                )
            return known
    except Exception as exc:  # noqa: BLE001
        _quiet('known ids read', exc)
        return set(wanted)


def _single_time(label: str, sql: str, params) -> float | None:
    """One timestamp from `sql` (None when NULL or on a read error). Never raises."""
    try:
        with _session() as db:
            found = db.execute(sql, params).fetchone()
        return None if found is None or found[0] is None else float(found[0])
    except Exception as exc:  # noqa: BLE001
        _quiet(label, exc)
        return None


def first_message_at(channel: str, account_id: str, external_chat_id: str) -> float | None:
    """Time of the chat's oldest stored message, None when there is none. Never raises."""
    return _single_time(
        'first message read',
        f'SELECT MIN(m.created_at) {_CHAT_JOIN} WHERE {_IN_CHAT}',
        _chat_args(channel, account_id, external_chat_id),
    )


def last_customer_message_at(channel: str, account_id: str, external_chat_id: str) -> float | None:
    """Time of the chat's newest CUSTOMER message, None if the customer never wrote."""
    return _single_time(
        'last customer message read',
        f"SELECT MAX(m.created_at) {_CHAT_JOIN} WHERE {_IN_CHAT} AND m.sender_type='customer'",
        _chat_args(channel, account_id, external_chat_id),
    )


def inbound_mark_at(channel: str, account_id: str, external_chat_id: str) -> float | None:
    """How far the inbox holds this customer's messages: the newest customer message, or the
    moment the owner deleted the chat (earlier ones are gone on purpose), whichever is later.
    None when neither exists or on a read error. Never raises."""
    params = _chat_args(channel, account_id, external_chat_id)
    try:
        with _session() as db:
            wrote = db.execute(
                f'SELECT MAX(m.created_at) {_CHAT_JOIN}'
                f" WHERE {_IN_CHAT} AND m.sender_type='customer'",
                params,
            ).fetchone()
            deleted = db.execute(
                'SELECT deleted_at FROM deleted_chats'
                ' WHERE channel_account_id=? AND external_chat_id=?',
                params,
            ).fetchone()
        stamps = [float(r[0]) for r in (wrote, deleted) if r is not None and r[0] is not None]
        return max(stamps, default=None)
    except Exception as exc:  # noqa: BLE001
        _quiet('inbound mark read', exc)
        return None


def last_customer_message_on_account(channel: str, account_id: str) -> float | None:
    """Time of the newest customer message on this channel account, any chat. Never raises."""
    return _single_time(
        'account last customer message read',
        f'SELECT MAX(m.created_at) {_CHAT_JOIN}'
        " WHERE c.channel_account_id=? AND m.sender_type='customer'",
        (_tai_khoan_id(channel, account_id),),
    )


def own_messages_between(
    channel: str, account_id: str, external_chat_id: str, start: float, end: float, n: int = 50
) -> list:
    """Messages this account sent in a chat (bot, owner from the inbox or the phone) with
    `start <= created_at <= end`: [{id, text, external_message_id}], newest first. Never raises."""
    try:
        with _session() as db:
            found = db.execute(
                f'SELECT m.id, m.text, m.external_message_id {_CHAT_JOIN}'
                f' WHERE {_IN_CHAT} AND {_OWN}'
                ' AND m.created_at BETWEEN ? AND ? ORDER BY m.id DESC LIMIT ?',
                (
                    *_chat_args(channel, account_id, external_chat_id),
                    float(start),
                    float(end),
                    int(n),
                ),
            ).fetchall()
        return [dict(row) for row in found]
    except Exception as exc:  # noqa: BLE001
        _quiet('own messages read', exc)
        return []


def set_message_id(row_id: int, external_message_id: str):
    """Attach the channel's id to a stored message (see `own_messages_without_id`). False when
    the id is empty, already taken in the same chat, or the row already has one. Never raises."""
    wanted = str(external_message_id or '').strip()
    if not wanted:
        return False
    try:
        with _session() as db:
            row = db.execute(
                'SELECT conversation_id, external_message_id FROM messages WHERE id=?',
                (int(row_id),),
            ).fetchone()
            if row is None or str(row['external_message_id'] or ''):
                return False
            taken = db.execute(
                'SELECT 1 FROM messages WHERE conversation_id=? AND external_message_id=?',
                (row['conversation_id'], wanted),
            ).fetchone()
            if taken:
                return False
            db.execute(
                'UPDATE messages SET external_message_id=? WHERE id=?', (wanted, int(row_id))
            )
            db.commit()
    except Exception as exc:  # noqa: BLE001
        _quiet('message id update', exc)
        return False
    return True


# Why a reply does not show as sent: short codes the inbox translates (no sentences, the
# screen speaks two languages). 'stale' is never stored; `_delivery_for_display` derives it.
ZALO_DELIVERY_REASONS = ('superseded', 'silent', 'image_unconfirmed', 'bot_stopped', 'interrupted')
# Sending takes seconds; a reply still 'sending' after this long was never settled (server
# stopped mid-send, transport never ran), so the inbox calls the outcome unknown.
ZALO_SENDING_STALE = 300.0  # seconds


def _delivery_for_display(md, created_at, now: float) -> None:
    """Show a 'sending' receipt older than ZALO_SENDING_STALE as unknown. Only the copy being
    displayed changes; a transport that settles late still wins on the next read."""
    receipt = md.get('zalo_delivery') if isinstance(md, dict) else None
    if not isinstance(receipt, dict) or receipt.get('state') != 'sending':
        return
    try:
        age = float(now) - float(created_at or 0)
    except (TypeError, ValueError):
        return
    if age > ZALO_SENDING_STALE:
        md['zalo_delivery'] = {'state': 'unknown', 'error': '', 'reason': 'stale'}


def set_zalo_delivery(message_id: int, state: str, error: str = '', reason: str = '') -> bool:
    """Settle the send outcome of exactly one pending Zalo AI reply.

    The inbox records a bot answer BEFORE it goes out, which is not a delivery. Only the
    transport moves it from 'sending' to 'accepted', 'failed', 'unknown' (e.g. a CLI timeout)
    or 'cancelled'. 'accepted' means the channel reported success, not that anyone read it. A
    settled receipt is never overwritten.

    `error` is the gateway's own words; `reason` is one of ZALO_DELIVERY_REASONS for an outcome
    Naota decided itself, anything else is dropped."""
    if state not in ('accepted', 'failed', 'unknown', 'cancelled'):
        return False
    accepted = state == 'accepted'
    try:
        with _session() as db:
            row = db.execute(
                f"SELECT m.metadata_json {_CHAT_JOIN} WHERE m.id=? AND m.sender_type='ai'"
                " AND c.channel_account_id LIKE 'zalo_personal:%'",
                (int(message_id),),
            ).fetchone()
            if row is None:
                return False
            meta = _loads(row['metadata_json'], {})
            receipt = meta.get('zalo_delivery') if isinstance(meta, dict) else None
            if not isinstance(receipt, dict) or receipt.get('state') != 'sending':
                return False
            meta['zalo_delivery'] = {
                'state': state,
                'error': '' if accepted else str(error or '')[:300],
                'reason': '' if accepted or reason not in ZALO_DELIVERY_REASONS else reason,
            }
            db.execute(
                'UPDATE messages SET metadata_json=? WHERE id=?', (_json(meta), int(message_id))
            )
            db.commit()
    except Exception as exc:  # noqa: BLE001 - a lost receipt never stops sending
        _quiet('set_zalo_delivery', exc)
        return False
    return True


# ---- reading ----
def _conv_public(r: dict) -> dict[str, Any]:
    """A conversation row as the inbox shows it: parsed metadata, channel label, display title."""
    chat = dict(r)
    meta = _loads(chat.pop('metadata_json', '{}'), {})
    chat['metadata'] = meta
    # Pin snapshots stay out of the list and the poll; only their ids travel (`pins_of` has more).
    if isinstance(meta, dict) and 'pins' in meta:
        chat['pin_ids'] = [int(pin['id']) for pin in _pin_list({'pins': meta.pop('pins')})]
    channel = chat.get('channel') or ''
    chat['channel_label'] = (
        _channels.nhan_giao_dien(channel) if _channels.spec(channel) else channel
    )
    # How an inbox rename reaches the platform: 'title', 'alias' or '' (Naota only).
    chat['rename_remote'] = _channels.rename_kind(channel, chat.get('chat_type') or '')
    _comment_title(chat)
    if chat.get('title'):
        return chat
    if chat.get('chat_type') != 'group':
        chat['title'] = chat.get('customer_name') or chat.get('external_chat_id') or ''
        return chat
    # A group never borrows the customer's name: that customer is just the first person who
    # wrote, so an unnamed group would look like one member. The id tail tells groups apart.
    import localefmt

    tail = str(chat.get('external_chat_id') or '')[-6:]
    if str(chat.get('external_chat_id') or ''):
        chat['title'] = localefmt.chu(f'Nhóm …{tail}', f'Group …{tail}')
    else:
        chat['title'] = localefmt.chu('Nhóm chưa rõ tên', 'Unnamed group')
    return chat


# Inbox status filters. 'human': a person took the chat over and the bot is quiet.
# 'need_reply': the customer wrote last, nobody answered, no person took over (bot on duty or
# waiting), AND it is a private chat or a group where the bot considered speaking and kept
# quiet (`hesitant`, from the reply judge). Groups need that second condition: a bot that only
# answers when called leaves the customer as last writer all the time, which would flood the filter.
_LOC_TINH_TRANG = {'unread': 'c.unread_count>0', 'human': "c.mode='human'"}
_UNANSWERED = "c.last_sender_type='customer' AND c.mode IN ('ai','waiting','draft')"


def _need_reply_sql(hesitant) -> tuple:
    """(SQL condition, params) for 'need_reply'. `hesitant`: (bot_id, chat_id) pairs of groups
    where the bot thought about answering and stayed quiet."""
    pairs = [(str(bot), str(chat)) for bot, chat in (hesitant or [])][:200]
    if not pairs:
        return f"({_UNANSWERED} AND c.chat_type='private')", []
    rows = ','.join(['(?,?)'] * len(pairs))
    sql = (
        f"({_UNANSWERED} AND (c.chat_type='private'"
        f' OR (c.bot_id, c.external_chat_id) IN (VALUES {rows})))'
    )
    return sql, [value for pair in pairs for value in pair]


def can_tra_loi(item: dict, hesitant=None):
    """The SQL rule above applied to one list row (the "Needs reply" badge)."""
    waiting_mode = str(item.get('mode') or 'ai') in ('ai', 'waiting', 'draft')
    if item.get('last_sender_type') != 'customer' or not waiting_mode:
        return False
    if item.get('chat_type') == 'group':
        quiet = {(str(bot), str(chat)) for bot, chat in (hesitant or [])}
        key = (str(item.get('bot_id') or ''), str(item.get('external_chat_id') or ''))
        return key in quiet
    return True


# Zalo posts "X đã đồng ý kết bạn" / "Bạn vừa kết bạn với X" into the chat as though the other
# side typed it. Nobody waits for an answer, so such a line never puts a chat under "Needs you".
_FRIEND_NOTICE = re.compile(
    '(đã đồng ý kết bạn|vừa kết bạn với|đã trở thành bạn'
    '|accepted your friend request|are now friends)',
    re.IGNORECASE,
)


def la_tin_ket_ban(text: Any):
    """Whether the message only reports an accepted friend request (no question in it)."""
    return _FRIEND_NOTICE.search(str(text or '')) is not None


def khach_dang_cho(item: dict, hesitant=None):
    """A customer is waiting for the OWNER right now ("Needs you"): the customer wrote last and
    nobody answered (`can_tra_loi`), the owner has not opened the chat since (it is unread; a
    visit or a reply removes it until the customer writes again), and it is more than a
    friend-request notice."""
    return (
        can_tra_loi(item, hesitant)
        and int(item.get('unread_count') or 0) > 0
        and not la_tin_ket_ban(item.get('last_message'))
    )


BOT_KHONG_CO = '-'  # `bot_id` filter value selecting chats with no bot on duty

# A Facebook post id typed into the search box (the ad card's "Comments" button).
_POST_ID_RE = re.compile(r'\d{5,25}_\d{5,25}')


def is_comment_chat(conv: dict):
    """Whether a conversation row (`channel_account_id`, `external_chat_id`) is a public
    comment thread."""
    row = conv or {}
    channel = str(row.get('channel_account_id') or '').partition(':')[0]
    if channel == 'threads':
        return True
    chat = str(row.get('external_chat_id') or '')
    return channel == 'messenger' and chat.startswith(('cmt:', 'igc:'))


def _comment_title(d: dict):
    """Name a comment thread after the customer of its top-level comment. The channel names it
    after the post ("Bình luận: <post>"); that moves to `thread_title`. A name the owner chose
    (differing from the channel's) is kept, and with no customer name the post name stays."""
    if not is_comment_chat(d):
        return
    shown = str(d.get('title') or '')
    person = str(d.get('customer_name') or '').strip()
    channel_named = not shown or shown == str(d.get('channel_title') or shown)
    if channel_named and person and person != shown:
        d['thread_title'], d['title'] = shown, person


def _meta_dict(raw) -> dict:
    value = _loads(raw, {})
    return value if isinstance(value, dict) else {}


def set_message_meta(message_id: int, patch: dict):
    """Merge `patch` into one message's metadata (a None value removes the key). False when the
    message does not exist."""
    if not isinstance(patch, dict) or not patch:
        return False
    with _session() as db:
        row = db.execute(
            'SELECT metadata_json FROM messages WHERE id=?', (int(message_id),)
        ).fetchone()
        if row is None:
            return False
        meta = _meta_dict(row['metadata_json'])
        for key, value in patch.items():
            if value is None:
                meta.pop(key, None)
            else:
                meta[key] = value
        db.execute('UPDATE messages SET metadata_json=? WHERE id=?', (_json(meta), int(message_id)))
        db.commit()
    return True


def private_chat_of_comment(account_key: str, comment_id: str):
    """The private chat (Messenger or Instagram DM) a private reply to comment `comment_id`
    opened, or 0. Newer replies mark the comment (`metadata.private_dm`); older ones only left
    `from_comment` on the first message of the private chat."""
    comment = str(comment_id or '').strip()
    if not comment:
        return 0
    account = str(account_key)
    with _session() as db:
        marked = db.execute(
            f'SELECT m.metadata_json {_CHAT_JOIN} WHERE c.channel_account_id=?'
            " AND m.external_message_id=? AND m.sender_type='customer'",
            (account, comment),
        ).fetchall()
        for row in marked:
            meta = _loads(row['metadata_json'], {})
            target = int((meta or {}).get('private_dm') or 0) if isinstance(meta, dict) else 0
            exists = (
                target
                and db.execute('SELECT 1 FROM conversations WHERE id=?', (target,)).fetchone()
            )
            if exists:
                return target
        legacy = db.execute(
            f'SELECT m.conversation_id {_CHAT_JOIN} WHERE c.channel_account_id=?'
            ' AND m.metadata_json LIKE ? ORDER BY m.id DESC LIMIT 1',
            (account, f'%"from_comment": {_json(comment)}%'),
        ).fetchone()
    return int(legacy[0]) if legacy else 0


# Rules the owner taught for ONE chat (inbox "Bàn với Agent", "Chỉ khách này"). Separate from the
# customer profile, which the model writes and the bot must never take orders from (and which a
# group or comment thread does not have). These are the owner's words, read on every bot turn.
TAUGHT_RULES_MAX, TAUGHT_RULE_CHARS = 20, 300  # rules per chat, characters per rule


def taught_rules(conv: dict) -> list[dict]:
    """[{key, text, at}] of a conversation row (`metadata.taught_rules`), oldest first."""
    stored = ((conv or {}).get('metadata') or {}).get('taught_rules')
    if not isinstance(stored, list):
        return []
    return [
        rule for rule in stored if isinstance(rule, dict) and str(rule.get('text') or '').strip()
    ]


def add_taught_rule(conversation_id: int, key: str, text: str):
    """Keep one owner rule on a chat (one per key). False when the chat does not exist or
    already holds TAUGHT_RULES_MAX rules."""
    chat = chi_tiet(int(conversation_id))
    if not chat:
        return False
    kept = [rule for rule in taught_rules(chat) if rule.get('key') != key]
    if len(kept) >= TAUGHT_RULES_MAX:
        return False
    words = ' '.join(str(text or '').split())[:TAUGHT_RULE_CHARS]
    kept.append({'key': str(key), 'text': words, 'at': _now()})
    return _set_meta_key(int(conversation_id), 'taught_rules', kept)


def remove_taught_rule(conversation_id: int, key: str):
    """Drop one owner rule from a chat. True when it was there."""
    chat = chi_tiet(int(conversation_id))
    before = taught_rules(chat or {})
    after = [rule for rule in before if rule.get('key') != key]
    if chat and len(after) != len(before):
        return _set_meta_key(int(conversation_id), 'taught_rules', after or None)
    return False


def _chat_meta_by_key(channel, account_id, external_chat_id) -> dict:
    """Metadata of a chat by its channel key ({} when the chat is unknown)."""
    with _session() as db:
        row = db.execute(
            'SELECT metadata_json FROM conversations'
            ' WHERE channel_account_id=? AND external_chat_id=?',
            _chat_args(channel, account_id, external_chat_id),
        ).fetchone()
    return _loads(row['metadata_json'], {}) if row else {}


def taught_rules_of_chat(channel: str, account_id: str, external_chat_id: str) -> list[str]:
    """The owner's rules for one chat by channel key, for the bot's prompt; [] on any miss.
    Never raises."""
    try:
        meta = _chat_meta_by_key(channel, account_id, external_chat_id)
        holder = {'metadata': meta if isinstance(meta, dict) else {}}
        return [str(rule['text']) for rule in taught_rules(holder)]
    except Exception as exc:  # noqa: BLE001
        _quiet('taught rules read', exc)
        return []


def _equals(column: str, value, where: list, params: list) -> None:
    where.append(f'{column}=?')
    params.append(value)


def danh_sach(
    channel: str = '',
    bot_id: str = '',
    account_id: str = '',
    q: str = '',
    mode: str = '',
    limit: int = 50,
    offset: int = 0,
    status: str = '',
    chat_type: str = '',
    hesitant=None,
    tag: int = 0,
    has_contact: bool = False,
    sort: str = '',
    hidden: str = '',
    account_ids=None,
    ids=None,
    tags_any=None,
    tags_none=None,
    since: float = 0,
    until: float = 0,
    last_by: str = '',
    pinned: bool = False,
    _light: bool = False,
    exclude_account_ids=None,
) -> list[dict]:
    """Conversations, PINNED first and then NEWEST first, with customer and channel names.

    `q` searches customer name, title, chat id and last message (LIKE, case-insensitive).
    Unknown `status` (unread | need_reply | human) or `chat_type` (group | private) values are
    IGNORED, so a stale value saved in a browser never empties the inbox. `bot_id='-'`: only
    chats without a bot.

    `tag` (an inbox tag id): only chats carrying it. `has_contact`: only chats where the
    customer left a phone or email. `sort='waiting'`: unanswered customer messages first, the
    longest waiting on top, then the rest newest first. Every row carries `tags`.

    `hidden` (row menu "Hide conversation"): 'exclude' drops hidden chats (the inbox list),
    'only' returns just them (the "Hidden" filter), '' ignores the flag (other callers such as
    the bot form's chat picker see every chat).

    `account_ids` (account keys "<channel>:<id>") keeps those accounts, the channel picker's
    ticks; `ids` keeps just these conversation ids in the usual order (the inbox filters by who
    handles a chat in Python, then asks for one page of the ids it kept); `tags_any` /
    `tags_none` keep chats with at least one, or none, of those tag ids."""
    ceiling = MAX_STATE_ROWS if _light else MAX_DANH_SACH
    page = max(1, min(int(limit or 50), ceiling))
    skip = max(0, int(offset or 0))
    where, params = _base_where(
        account_ids, ids, tags_any, tags_none, since, until, last_by, pinned, exclude_account_ids
    )
    if channel:
        _equals('a.channel', str(channel), where, params)
    if bot_id == BOT_KHONG_CO:
        where.append("c.bot_id=''")
    elif bot_id:
        _equals('c.bot_id', str(bot_id), where, params)
    if status == 'need_reply':
        clause, extra = _need_reply_sql(hesitant)
        where.append(clause)
        params.extend(extra)
    elif status in _LOC_TINH_TRANG:
        where.append(f'({_LOC_TINH_TRANG[status]})')
    if chat_type in ('group', 'private'):
        _equals('c.chat_type', chat_type, where, params)
    if account_id:
        _equals('c.channel_account_id', str(account_id), where, params)
    if mode:
        _equals('c.mode', str(mode), where, params)
    if tag and int(tag) > 0:
        where.append('c.id IN (SELECT conversation_id FROM conversation_tags WHERE tag_id=?)')
        params.append(int(tag))
    if has_contact:
        where.append("c.contact!=''")
    hidden_filter = {'exclude': 'c.hidden=0', 'only': 'c.hidden=1'}.get(hidden)
    if hidden_filter:
        where.append(hidden_filter)
    if q:
        needle = str(q).strip()
        pattern = f'%{needle}%'
        tests = ['k.name', 'c.title', 'c.external_chat_id', 'c.last_message']
        params.extend([pattern] * len(tests))
        tests = [f'{column} LIKE ?' for column in tests]
        # A typed phone number matches the stored customer number as 0912... or 84912..., and
        # the chat id of channels that use the number itself (WhatsApp keeps 84912...). Spaced
        # input ("0912 345 678") matches too.
        for variant in bien_the_sdt(q):
            tests += ['k.phone LIKE ?', 'c.external_chat_id LIKE ?']
            params += [f'%{variant}%'] * 2
        if _POST_ID_RE.fullmatch(needle):
            # A Facebook post id (the ad card's "Comments" button): threads under that post
            # (`metadata.post.id`) and chats opened from an ad on it (`metadata.ad.id`).
            tests.append('c.metadata_json LIKE ?')
            params.append(f'%"{needle}"%')
        where.append('(' + ' OR '.join(tests) + ')')
    if _light:
        columns = (
            'c.id, c.bot_id, c.chat_type, c.external_chat_id, c.channel_account_id, c.mode,'
            ' c.last_sender_type, c.unread_count, c.last_message, c.metadata_json,'
            ' a.channel AS channel'
        )
    else:
        columns = (
            'c.*, a.channel AS channel, a.display_name AS account_name, k.name AS customer_name,'
            ' k.external_user_id AS customer_external_id, k.phone AS customer_phone'
        )
    if sort == 'waiting':
        order = _SORT_WAITING
    else:
        order = 'c.pinned DESC, COALESCE(c.last_message_at, c.updated_at) DESC, c.id DESC'
    filters = f' WHERE {" AND ".join(where)}' if where else ''
    query = (
        f'SELECT {columns} FROM conversations c'
        ' JOIN channel_accounts a ON a.id=c.channel_account_id'
        ' LEFT JOIN customers k ON k.id=c.customer_id'
        f'{filters} ORDER BY {order} LIMIT ? OFFSET ?'
    )
    params += [page, skip]
    with _session() as db:
        found = db.execute(query, params).fetchall()
    if _light:
        light_rows = []
        for row in found:
            item = _row(row)
            item['metadata'] = _loads(item.pop('metadata_json', '{}'), {})
            light_rows.append(item)
        return light_rows
    chats = [_conv_public(_row(row)) for row in found]
    tag_map = conversation_tags([chat['id'] for chat in chats])
    for chat in chats:
        chat['tags'] = tag_map.get(int(chat['id']), [])
    return chats


# "Waiting longest" (Pancake's oldest-unanswered order): unanswered customer messages first,
# the oldest of them on top, then everything else newest first.
_SORT_WAITING = (
    f'CASE WHEN {_UNANSWERED} THEN 0 ELSE 1 END,'
    f' CASE WHEN {_UNANSWERED} THEN COALESCE(c.last_message_at, c.updated_at) END ASC,'
    ' COALESCE(c.last_message_at, c.updated_at) DESC, c.id DESC'
)


def dem_bo_loc(hesitant=None, exclude_account_ids=None) -> dict[str, Any]:
    """How many conversations each inbox filter option holds, counted over the WHOLE inbox and
    independent of the current filter, so the dropdown numbers stay put and show which bot has
    work without opening it.

    {'tong', 'bots': {bot_id: {tong, unread, need_reply, human}}, 'status': {...},
    'type': {group, private}, 'has_contact'}; chats with no bot sit under key ''.

    Hidden chats are left out of every count, as they are left out of the list, so "All bots
    (N)" matches the list. They are counted once, in `status.hidden`, for the "Hidden" option."""
    need_sql, need_params = _need_reply_sql(hesitant)
    skip_sql, skip_params = _exclude_accounts_sql(exclude_account_ids)
    narrowing = ''.join(f' AND {part}' for part in skip_sql)
    totals = (
        'SELECT c.bot_id AS bot_id, COUNT(*) AS tong,'
        ' SUM(CASE WHEN c.unread_count>0 THEN 1 ELSE 0 END) AS unread,'
        f' SUM(CASE WHEN {need_sql} THEN 1 ELSE 0 END) AS need_reply,'
        " SUM(CASE WHEN c.mode='human' THEN 1 ELSE 0 END) AS human,"
        " SUM(CASE WHEN c.chat_type='group' THEN 1 ELSE 0 END) AS grp,"
        " SUM(CASE WHEN c.contact!='' THEN 1 ELSE 0 END) AS contact"
        f' FROM conversations c WHERE c.hidden=0{narrowing} GROUP BY c.bot_id'
    )
    with _session() as db:
        per_bot = db.execute(totals, need_params + skip_params).fetchall()
        hidden_count = db.execute(
            f'SELECT COUNT(*) FROM conversations c WHERE c.hidden=1{narrowing}', skip_params
        ).fetchone()[0]
    status = {'unread': 0, 'need_reply': 0, 'human': 0, 'hidden': int(hidden_count or 0)}
    counts = {
        'tong': 0,
        'bots': {},
        'status': status,
        'type': {'group': 0, 'private': 0},
        'has_contact': 0,
    }
    for row in per_bot:
        figures = {key: int(row[key] or 0) for key in ('tong', 'unread', 'need_reply', 'human')}
        groups = int(row['grp'] or 0)
        counts['tong'] += figures['tong']
        counts['bots'][str(row['bot_id'] or '')] = figures
        for key in ('unread', 'need_reply', 'human'):
            status[key] += figures[key]
        counts['type']['group'] += groups
        counts['type']['private'] += figures['tong'] - groups
        counts['has_contact'] += int(row['contact'] or 0)
    return counts


LAST_BY = ('customer', 'ai', 'human')


def _placeholders(values) -> str:
    return ','.join('?' * len(values))


def _exclude_accounts_sql(exclude_account_ids):
    """WHERE part leaving out these account keys (accounts that belong to other brains)."""
    keys = [str(key) for key in (exclude_account_ids or []) if str(key).strip()][:500]
    if keys:
        return [f'c.channel_account_id NOT IN ({_placeholders(keys)})'], keys
    return [], []


def _base_where(
    account_ids=None,
    ids=None,
    tags_any=None,
    tags_none=None,
    since: float = 0,
    until: float = 0,
    last_by: str = '',
    pinned: bool = False,
    exclude_account_ids=None,
) -> tuple:
    """WHERE parts shared by `danh_sach` and `state_rows`: picked accounts, ids, tags any/none,
    last message between `since` and `until` (0 = open), who wrote last (customer | ai | human,
    anything else ignored) and pinned only."""
    where: list = []
    params: list = []
    if since:
        where.append('c.last_message_at>=?')
        params.append(float(since))
    if until:
        where.append('c.last_message_at<?')
        params.append(float(until))
    if last_by in LAST_BY:
        _equals('c.last_sender_type', last_by, where, params)
    if pinned:
        where.append('c.pinned=1')
    picked = [str(key) for key in (account_ids or []) if str(key).strip()][:200]
    if picked:
        where.append(f'c.channel_account_id IN ({_placeholders(picked)})')
        params.extend(picked)
    skip_sql, skip_params = _exclude_accounts_sql(exclude_account_ids)
    where.extend(skip_sql)
    params.extend(skip_params)
    if ids is not None:
        chosen = [int(i) for i in ids][:MAX_STATE_ROWS]
        where.append(f'c.id IN ({_placeholders(chosen)})' if chosen else '0')
        params.extend(chosen)
    tagged = 'c.id {} (SELECT conversation_id FROM conversation_tags WHERE tag_id IN ({}))'
    for operator, wanted in (('IN', tags_any), ('NOT IN', tags_none)):
        tag_ids = [int(t) for t in (wanted or []) if str(t).isdigit()][:50]
        if tag_ids:
            where.append(tagged.format(operator, _placeholders(tag_ids)))
            params.extend(tag_ids)
    return where, params


MAX_STATE_ROWS = 5000  # most conversations the "who is handling it" filter reads in one request


def state_rows(
    channel: str = '',
    bot_id: str = '',
    q: str = '',
    status: str = '',
    chat_type: str = '',
    hesitant=None,
    tag: int = 0,
    has_contact: bool = False,
    hidden: str = '',
    account_ids=None,
    tags_any=None,
    tags_none=None,
    sort: str = '',
    since: float = 0,
    until: float = 0,
    last_by: str = '',
    pinned: bool = False,
    exclude_account_ids=None,
) -> list[dict]:
    """Every conversation matching the inbox filters (newest first, at most MAX_STATE_ROWS),
    with only what the "who is handling it" state needs: id, bot_id, chat_type,
    external_chat_id, channel_account_id, channel, mode, last_sender_type, unread_count,
    last_message, metadata. Same filters as `danh_sach`, without paging."""
    filters = dict(
        channel=channel, bot_id=bot_id, q=q, status=status, chat_type=chat_type,
        hesitant=hesitant, tag=tag, has_contact=has_contact, hidden=hidden,
        account_ids=account_ids, tags_any=tags_any, tags_none=tags_none, sort=sort,
        since=since, until=until, last_by=last_by, pinned=pinned,
        exclude_account_ids=exclude_account_ids,
    )  # fmt: skip
    return danh_sach(limit=MAX_STATE_ROWS, _light=True, **filters)


def cuoc_chat_cua_tai_khoan(
    channel: str, account_id: str, q: str = '', limit: int = 80, *, chat_type: str = ''
) -> list[dict]:
    """Known chats of one channel account; the chat type filter applies before the limit."""
    key = _tai_khoan_id(channel, account_id)
    return danh_sach(account_id=key, q=q, limit=limit, chat_type=chat_type)


def ten_theo_chat_id(account_keys: list[str], chat_ids: list[str]) -> dict[str, dict]:
    """Display name of each given chat id, looked up directly whatever the search box or page
    size of `cuoc_chat_cua_tai_khoan`: {chat_id: {ten, loai, luc, tk}} (`tk` = account key).
    Chats the inbox never saw are left out. Names follow `_conv_public`, so an unnamed group
    reads "Nhóm …<id tail>", never a member's name (the bot form's picker used to show ticked
    groups as bare ids when they fell outside the search or the 80 latest chats)."""
    keys = [str(key) for key in (account_keys or []) if str(key or '').strip()]
    wanted = [str(chat).strip() for chat in (chat_ids or []) if str(chat or '').strip()]
    wanted = list(dict.fromkeys(wanted))[:500]
    names: dict[str, dict] = {}
    if not keys or not wanted:
        return names
    with _session() as db:
        for start in range(0, len(wanted), 200):
            chunk = wanted[start : start + 200]
            found = db.execute(
                'SELECT c.external_chat_id, c.chat_type, c.title, c.channel_account_id,'
                ' c.last_message_at, c.updated_at, k.name AS customer_name'
                ' FROM conversations c LEFT JOIN customers k ON k.id=c.customer_id'
                f' WHERE c.channel_account_id IN ({_placeholders(keys)})'
                f' AND c.external_chat_id IN ({_placeholders(chunk)})'
                ' ORDER BY c.last_message_at DESC',
                (*keys, *chunk),
            ).fetchall()
            for row in found:
                item = _row(row)
                chat = str(item.get('external_chat_id') or '')
                if chat in names:
                    continue  # one chat seen through two accounts: the newest wins
                item['metadata_json'] = '{}'
                shown = _conv_public(item)
                names[chat] = {
                    'ten': str(shown.get('title') or chat),
                    'loai': 'group' if item.get('chat_type') == 'group' else 'private',
                    'luc': float(item.get('last_message_at') or item.get('updated_at') or 0),
                    'tk': str(item.get('channel_account_id') or ''),
                }
    return names


def nameless_customers(
    channel: str,
    account_id: str,
    limit: int = 300,
    *,
    private_only: bool = False,
    exclude: tuple = (),
) -> list[str]:
    """User ids of this account's people that the inbox shows as a bare id, latest first:
    customers stored without a name, and private chats with no title and no named customer (a
    chat the Page or OA opened before the customer wrote). Only all-digit ids (Messenger PSIDs,
    Zalo user ids), never comment threads; the Zalo OA and Messenger bots name them at start.
    `private_only` skips people without such a private chat; `exclude` skips ids whose lookup
    is due to retry later."""
    key = _tai_khoan_id(channel, account_id)
    count = max(1, int(limit))
    sources = (
        'SELECT c.external_chat_id AS uid, c.updated_at AS ts FROM conversations c'
        ' LEFT JOIN customers k ON k.id=c.customer_id'
        " WHERE c.channel_account_id=? AND c.chat_type='private' AND c.title=''"
        " AND COALESCE(k.name,'')=''"
    )
    params: tuple = (key,)
    if not private_only:
        sources += (
            ' UNION ALL SELECT external_user_id AS uid, updated_at AS ts FROM customers'
            " WHERE channel_account_id=? AND name=''"
        )
        params += (key,)
    skipped = f' AND uid NOT IN ({_placeholders(exclude)})' if exclude else ''
    with _session() as db:
        found = db.execute(
            f"SELECT uid FROM ({sources}) WHERE uid != '' AND uid NOT GLOB '*[^0-9]*'"
            f'{skipped} ORDER BY ts DESC LIMIT ?',
            (*params, *exclude, count * 2),
        ).fetchall()
    return list(dict.fromkeys(str(row[0]) for row in found))[:count]


def set_customer_name(channel: str, account_id: str, external_user_id: str, name: str):
    """Name a person the inbox holds as a bare id: their customer row, and the title of their
    private chat when it has none (found by its customer, or by the chat id, which is the
    person's id on Messenger and Zalo OA). An existing name is never replaced (the owner may
    have renamed them). True when a row changed."""
    clean = _s(name, 200).strip()
    person = str(external_user_id or '')
    if not clean or not person:
        return False
    key = _tai_khoan_id(channel, account_id)
    with _session() as db:
        changed = db.execute(
            'UPDATE customers SET name=?, channel_name=?'
            " WHERE channel_account_id=? AND external_user_id=? AND name=''",
            (clean, clean, key, person),
        ).rowcount
        changed += db.execute(
            'UPDATE conversations SET title=?, channel_title=?'
            " WHERE channel_account_id=? AND chat_type='private' AND title=''"
            ' AND (external_chat_id=? OR customer_id IN'
            ' (SELECT id FROM customers WHERE channel_account_id=? AND external_user_id=?))',
            (clean, clean, key, person, key, person),
        ).rowcount
        db.commit()
    return changed > 0


def rename_conversation(
    conversation_id: int,
    name: str,
    *,
    channel_title: str | None = None,
    alias: str | None = None,
) -> bool:
    """The owner renames a chat from the inbox.

    `title` becomes `name`; in a one-person chat (`is_profile_chat`) the customer's name follows
    so the inbox, the Info panel and the bot agree. What the platform was told decides the rest:
      - `channel_title`: the platform now uses this name too (a group renamed on Zalo or
        Telegram), so the next message carrying it is not mistaken for a rename over there;
      - `alias`: the nickname set on the platform for this person (Zalo friend alias), see
        `sync_aliases`.
    With neither (a channel whose API cannot rename), Naota keeps the name until the platform
    reports a NEW one. False when the chat does not exist or the name is empty."""
    new_name = _s(str(name or '').strip(), MAX_TEN).strip()
    if not new_name:
        return False
    chat_id = int(conversation_id)
    with _session() as db:
        row = db.execute(
            'SELECT customer_id, chat_type, channel_account_id, external_chat_id, metadata_json'
            ' FROM conversations WHERE id=?',
            (chat_id,),
        ).fetchone()
        if row is None:
            return False
        meta = _meta_dict(row['metadata_json'])
        if alias is not None:
            nickname = str(alias).strip()
            if nickname:
                meta['channel_alias'] = _s(nickname, MAX_TEN)
            else:
                meta.pop('channel_alias', None)
        platform_name = None if channel_title is None else _s(str(channel_title).strip(), MAX_TEN)
        db.execute(
            'UPDATE conversations SET title=?, channel_title=COALESCE(?, channel_title),'
            ' metadata_json=?, updated_at=? WHERE id=?',
            (new_name, platform_name, _json(meta), _now(), chat_id),
        )
        if row['customer_id'] and is_profile_chat(dict(row)):
            db.execute(
                'UPDATE customers SET name=?, updated_at=? WHERE id=?',
                (new_name, _now(), int(row['customer_id'])),
            )
        db.commit()
    return True


def sync_group_titles(channel: str, account_id: str, titles: dict[str, str]) -> list[int]:
    """Group names a channel reported in bulk (the Zalo thread list), for groups renamed on the
    platform while nobody wrote. Same rule as messages (`_renamed`): only a name that is neither
    shown nor the last one reported replaces the title. Returns the renamed conversation ids."""
    key = _tai_khoan_id(channel, account_id)
    reported = []
    for chat, title in (titles or {}).items():
        clean = _s(str(title or '').strip(), MAX_TEN)
        if str(chat) and clean and clean != '?':
            reported.append((str(chat), clean))
    renamed: list[int] = []
    if not reported:
        return renamed
    with _session() as db:
        for start in range(0, len(reported), 200):
            batch = dict(reported[start : start + 200])
            found = db.execute(
                'SELECT id, external_chat_id, title, channel_title FROM conversations'
                " WHERE channel_account_id=? AND chat_type='group'"
                f' AND external_chat_id IN ({_placeholders(batch)})',
                (key, *batch.keys()),
            ).fetchall()
            for row in found:
                title = batch.get(str(row['external_chat_id']))
                if not title or title in (row['title'], row['channel_title']):
                    continue
                db.execute(
                    'UPDATE conversations SET title=?, channel_title=?, updated_at=? WHERE id=?',
                    (title, title, _now(), int(row['id'])),
                )
                renamed.append(int(row['id']))
        if renamed:
            db.commit()
    return renamed


def sync_aliases(channel: str, account_id: str, aliases: dict[str, str]) -> list[int]:
    """Nicknames the owner gave people ON THE PLATFORM (Zalo friend aliases), {user id: alias},
    always the WHOLE list.

    A person's messages carry their own display name, so an alias never arrives with a message:
    it is read as a list, and each private chat remembers the alias it last applied
    (`metadata.channel_alias`). A changed alias renames the chat and its customer; a removed one
    restores the name the person's messages carry (`channel_title`). An alias equal to the
    remembered one changes nothing, so a rename made in Naota meanwhile stays. Returns the
    renamed conversation ids."""
    key = _tai_khoan_id(channel, account_id)
    nicknames = {
        str(user): _s(str(alias or '').strip(), MAX_TEN)
        for user, alias in (aliases or {}).items()
        if str(user or '').strip()
    }
    renamed: list[int] = []
    with _session() as db:
        found = db.execute(
            'SELECT c.id, c.external_chat_id, c.title, c.channel_title, c.metadata_json,'
            ' c.customer_id, k.external_user_id AS uid, k.channel_name AS k_channel'
            ' FROM conversations c LEFT JOIN customers k ON k.id=c.customer_id'
            " WHERE c.channel_account_id=? AND c.chat_type='private'",
            (key,),
        ).fetchall()
        for row in found:
            person = str(row['uid'] or row['external_chat_id'] or '')
            meta = _meta_dict(row['metadata_json'])
            applied = str(meta.get('channel_alias') or '')
            current = nicknames.get(person, '')
            if current == applied:
                continue
            if current:
                meta['channel_alias'] = current
            else:
                meta.pop('channel_alias', None)
            fallback = row['channel_title'] or row['k_channel'] or row['title'] or ''
            shown = current or str(fallback)
            db.execute(
                'UPDATE conversations SET title=?, metadata_json=?, updated_at=? WHERE id=?',
                (shown, _json(meta), _now(), int(row['id'])),
            )
            if row['customer_id'] and shown:
                db.execute(
                    'UPDATE customers SET name=? WHERE id=?', (shown, int(row['customer_id']))
                )
            renamed.append(int(row['id']))
        if renamed:
            db.commit()
    return renamed


def group_speakers(account_key: str, chat_id: str, limit: int = 300) -> list[dict]:
    """People who have WRITTEN in a chat: [{uid, name, ts}], newest first, each with the name
    of their latest message.

    Turns "@vuong" into a real Zalo id when tagging someone in a group (plugin `zalo-group`):
    instant and free, no network call. `account_key` is the store's account key
    ("<channel>:<id>", e.g. `zalo_personal:zalo-1`). People who never wrote are not here (the
    Zalo member list covers them), nor is the owner, whose own messages carry no id."""
    count = max(1, min(int(limit or 300), 1000))
    with _session() as db:
        found = db.execute(
            'SELECT m.sender_id AS uid, m.sender_name AS name, MAX(m.created_at) AS ts'
            f" {_CHAT_JOIN} WHERE {_IN_CHAT} AND m.sender_type='customer'"
            " AND m.sender_id != '' AND m.sender_name != ''"
            ' GROUP BY m.sender_id ORDER BY ts DESC LIMIT ?',
            (str(account_key), str(chat_id), count),
        ).fetchall()
    return [
        {'uid': str(row['uid']), 'name': str(row['name']), 'ts': float(row['ts'] or 0)}
        for row in found
    ]


def chi_tiet(conversation_id: int) -> dict | None:
    """One conversation with everything the open chat and its Info panel show, or None."""
    with _session() as db:
        row = db.execute(
            'SELECT c.*, a.channel AS channel, a.display_name AS account_name,'
            ' k.name AS customer_name, k.external_user_id AS customer_external_id,'
            ' k.tags_json AS customer_tags_json, k.note AS customer_note'
            ' FROM conversations c JOIN channel_accounts a ON a.id=c.channel_account_id'
            ' LEFT JOIN customers k ON k.id=c.customer_id WHERE c.id=?',
            (int(conversation_id),),
        ).fetchone()
    if not row:
        return None
    chat = _conv_public(_row(row))
    chat['customer_tags'] = _loads(chat.pop('customer_tags_json', '[]'), [])
    chat['tags'] = conversation_tags([chat['id']]).get(int(chat['id']), [])
    meta = chat['metadata'] if isinstance(chat.get('metadata'), dict) else {}
    # The note is the customer's own (their profile) only in a one-customer chat. A group or a
    # comment thread is linked to whoever wrote first, whose profile is not the whole chat's
    # note, so those keep a note on the conversation itself.
    one_person = is_profile_chat(chat)
    chat['profile_chat'] = one_person
    if one_person and chat.get('customer_id'):
        chat['note'] = str(chat.get('customer_note') or '')
    else:
        chat['note'] = str(meta.get('note') or '')
    # When the model last rewrote the customer profile (0 = never), shown in the Info panel.
    chat['profile_at'] = float(_profile_mark(meta).get('at') or 0) if one_person else 0.0
    return chat


# Display position (ORDER_KEY) of the message a cursor names. A message gone meanwhile (group
# trim) falls back to its id, its position unless it was imported. Takes the id twice.
_CURSOR_POSITION = f'COALESCE((SELECT {ORDER_KEY} FROM messages WHERE id=?), ?)'


def tin_nhan(
    conversation_id: int, limit: int = 100, before_id: int = 0, after_id: int = 0
) -> list[dict]:
    """Messages of a conversation, OLDEST FIRST within the returned window (the window is taken
    from the end).

    `before_id` > 0: messages OLDER than that one (scrolling back).
    `after_id` > 0: messages NEWER than that one, oldest first; the open chat's refresh only
    asks for these instead of reloading a hundred messages each time.

    Order is ORDER_KEY, not id: a history import into a chat with messages has newer ids but
    sits at the top. Cursors are still message ids (that is all the page knows): `before_id`
    returns what stands BEFORE that message, `after_id` what was written after it (higher id)
    AND stands after it, so a freshly imported old message is not appended to the open view."""
    count = max(1, min(int(limit or 100), MAX_TIN_MOT_LAN))
    chat = int(conversation_id)
    newer = bool(after_id) and int(after_id) > 0
    if newer:
        cursor = int(after_id)
        query = (
            'SELECT * FROM messages WHERE conversation_id=?'
            f' AND id>? AND {ORDER_KEY} > {_CURSOR_POSITION} ORDER BY {ORDER_KEY} ASC LIMIT ?'
        )
        params: list = [chat, cursor, cursor, cursor, count]
    elif before_id and int(before_id) > 0:
        cursor = int(before_id)
        query = (
            'SELECT * FROM messages WHERE conversation_id=?'
            f' AND {ORDER_KEY} < {_CURSOR_POSITION} ORDER BY {ORDER_KEY} DESC LIMIT ?'
        )
        params = [chat, cursor, cursor, count]
    else:
        query = f'SELECT * FROM messages WHERE conversation_id=? ORDER BY {ORDER_KEY} DESC LIMIT ?'
        params = [chat, count]
    with _session() as db:
        found = db.execute(query, params).fetchall()
    clock = time.time()
    ordered = found if newer else found[::-1]
    window = []
    for row in ordered:
        message = _row(row)
        message['metadata'] = _loads(message.pop('metadata_json', '{}'), {})
        _delivery_for_display(message['metadata'], message.get('created_at'), clock)
        window.append(message)
    return window


def co_tin_cu(conversation_id: int, tin_id: int):
    """Whether anything stands BEFORE message `tin_id` in the conversation (so the chat view
    knows whether to offer or load older messages)."""
    with _session() as db:
        hit = db.execute(
            'SELECT 1 FROM messages WHERE conversation_id=?'
            f' AND {ORDER_KEY} < {_CURSOR_POSITION} LIMIT 1',
            (int(conversation_id), int(tin_id), int(tin_id)),
        ).fetchone()
    return hit is not None


def _update_chat(sql: str, params) -> bool:
    """Run one UPDATE/DELETE on the store, commit, and say whether it touched a row."""
    with _session() as db:
        changed = db.execute(sql, params).rowcount
        db.commit()
    return changed > 0


def danh_dau_da_doc(conversation_id: int):
    """Mark a conversation read."""
    return _update_chat(
        'UPDATE conversations SET unread_count=0, updated_at=? WHERE id=?',
        (_now(), int(conversation_id)),
    )


def mark_unread(conversation_id: int):
    """Mark a conversation unread again (row menu): the red badge and the "Unread" filter come
    back. A real unread count is kept; a read chat gets 1. Opening the chat reads it as usual
    (`danh_dau_da_doc`). `updated_at` stays: nothing new arrived."""
    return _update_chat(
        'UPDATE conversations SET unread_count=MAX(unread_count, 1) WHERE id=?',
        (int(conversation_id),),
    )


def set_hidden(conversation_id: int, hidden: bool):
    """Hide a conversation from the inbox list or bring it back (row menu). A new customer
    message unhides it by itself (`ghi_su_kien`). `updated_at` stays."""
    return _update_chat(
        'UPDATE conversations SET hidden=? WHERE id=?', (int(bool(hidden)), int(conversation_id))
    )


def delete_conversation(conversation_id: int, quiet_s: float = 0.0):
    """Remove a conversation, its messages and its tags from the inbox for good (row menu
    "Delete"). The customer stays: they may have other chats, and a new message opens a new one.

    The chat is remembered in `deleted_chats` with the time of the delete, so a message from
    BEFORE it that the channel replays (see `ghi_su_kien`) does not revive it. `quiet_s` moves
    that time forward: leaving a group makes the platform post "X left the group" a moment
    later, which must not reopen it."""
    chat = int(conversation_id)
    with _session() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            where = db.execute(
                'SELECT channel_account_id, external_chat_id FROM conversations WHERE id=?',
                (chat,),
            ).fetchone()
            if where:
                until = _now() + max(0.0, float(quiet_s or 0))
                db.execute(
                    'INSERT OR REPLACE INTO deleted_chats'
                    '(channel_account_id, external_chat_id, deleted_at) VALUES(?, ?, ?)',
                    (where['channel_account_id'], where['external_chat_id'], until),
                )
            for table in ('messages', 'conversation_tags'):
                db.execute(f'DELETE FROM {table} WHERE conversation_id=?', (chat,))
            removed = db.execute('DELETE FROM conversations WHERE id=?', (chat,)).rowcount
            db.commit()
        except Exception:
            db.rollback()
            raise
    _insights_cache.clear()  # the Stats tab must stop counting a chat that is gone
    return removed > 0


def dat_ghim(conversation_id: int, pinned: bool):
    """Pin or unpin a chat. `updated_at` stays: a pin is not a new message."""
    return _update_chat(
        'UPDATE conversations SET pinned=? WHERE id=?', (int(bool(pinned)), int(conversation_id))
    )


# ---- pinned messages (as on Zalo: pin messages to the top to find them again) ----
# The owner pins messages INSIDE a chat; a bar above the messages shows the first, "+N" opens
# the list, a tap jumps to the message, "..." moves a pin to the top or removes it. Stored in the
# conversation's `metadata.pins` (first = the bar's), each with a snapshot so it still reads
# right after the message left the store. Pinned messages survive the group trim
# (`_cat_nhom_mot_cuoc`). Naota only: nothing is pinned on the channel. A pin is not a new
# message, so `updated_at` and the list order stay.
MAX_PINS, _PIN_TEXT = 20, 500  # pins per chat, characters of text a pin remembers
_PIN_META = ('image_url', 'attachment', 'sent_file')


def _pin_list(meta) -> list[dict]:
    """Valid pins of a metadata dict, first occurrence of each message id only."""
    stored = meta.get('pins') if isinstance(meta, dict) else None
    pins: list[dict] = []
    taken: set = set()
    for pin in stored if isinstance(stored, list) else ():
        try:
            message = int((pin or {}).get('id') or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if message > 0 and message not in taken:
            taken.add(message)
            pins.append(pin)
    return pins


def _pinned_ids(db, conversation_id: int) -> list[int]:
    row = db.execute(
        'SELECT metadata_json FROM conversations WHERE id=?', (int(conversation_id),)
    ).fetchone()
    meta = _loads(row['metadata_json'], {}) if row else {}
    return [int(pin['id']) for pin in _pin_list(meta)]


def _pin_snap(m: dict) -> dict[str, Any]:
    """What a pin remembers of its message."""
    meta = m['metadata'] if isinstance(m.get('metadata'), dict) else {}
    return {
        'sender_type': str(m.get('sender_type') or ''),
        'sender_name': str(m.get('sender_name') or ''),
        'message_type': str(m.get('message_type') or 'text'),
        'text': str(m.get('text') or '')[:_PIN_TEXT],
        'created_at': m.get('created_at'),
        'metadata': {key: meta[key] for key in _PIN_META if key in meta},
    }


def _message_with_meta(row) -> dict:
    message = _row(row)
    message['metadata'] = _loads(message.pop('metadata_json', '{}'), {})
    return message


def pins_of(conversation_id: int, meta: dict | None = None) -> list[dict]:
    """Pinned messages of a conversation, first = the one in the bar. Each carries `message_id`,
    `pinned_at`, the sender, type, text, time and media keys (live when the message is still
    stored, else the snapshot), and `gone` once the message left the store. `meta`: the
    conversation's metadata when the caller already has it."""
    chat = int(conversation_id)
    with _session() as db:
        if meta is None:
            row = db.execute(
                'SELECT metadata_json FROM conversations WHERE id=?', (chat,)
            ).fetchone()
            meta = _loads(row['metadata_json'], {}) if row else {}
        pins = _pin_list(meta)
        wanted = [int(pin['id']) for pin in pins]
        found = []
        if wanted:
            found = db.execute(
                'SELECT * FROM messages WHERE conversation_id=?'
                f' AND id IN ({_placeholders(wanted)})',
                (chat, *wanted),
            ).fetchall()
    live = {}
    for row in found:
        message = _message_with_meta(row)
        live[int(message['id'])] = _pin_snap(message)
    shown = []
    for pin in pins:
        message_id = int(pin['id'])
        saved = pin.get('snap') if isinstance(pin.get('snap'), dict) else {}
        snap = live.get(message_id) or saved
        entry = dict(snap)
        entry.update(
            message_id=message_id,
            pinned_at=float(pin.get('at') or 0),
            gone=message_id not in live,
            metadata=dict(snap.get('metadata') or {}),
        )
        shown.append(entry)
    return shown


def set_message_pin(conversation_id: int, message_id: int, action: str):
    """Pin (`pin`, goes to the top), unpin (`unpin`) or raise to the top (`top`) one message.
    Returns (pins, error): the new list as `pins_of` gives it, and '' or an error code:
    'not_found' (no such chat or message) or 'too_many' (MAX_PINS already)."""
    chat, target = int(conversation_id), int(message_id or 0)
    with _session() as db:
        row = db.execute('SELECT metadata_json FROM conversations WHERE id=?', (chat,)).fetchone()
        if row is None:
            return [], 'not_found'
        meta = _meta_dict(row['metadata_json'])
        pins = _pin_list(meta)
        this = [pin for pin in pins if int(pin['id']) == target]
        others = [pin for pin in pins if int(pin['id']) != target]
        if action == 'unpin':
            updated = others
        elif action == 'top':
            if not this:
                return [], 'not_found'
            updated = this + others
        else:
            message = db.execute(
                'SELECT * FROM messages WHERE id=? AND conversation_id=?', (target, chat)
            ).fetchone()
            if message is None:
                return [], 'not_found'
            if not this and len(pins) >= MAX_PINS:
                return [], 'too_many'
            fresh = {'id': target, 'at': _now(), 'snap': _pin_snap(_message_with_meta(message))}
            updated = [fresh, *others]
        if updated:
            meta['pins'] = updated
        else:
            meta.pop('pins', None)
        if updated != pins:
            db.execute('UPDATE conversations SET metadata_json=? WHERE id=?', (_json(meta), chat))
            db.commit()
    return pins_of(chat, meta), ''


# ---- inbox tags (coloured chips, as in Pancake) ----
# The owner keeps ONE list of tags (a name and a colour from a small palette) and puts them on
# CONVERSATIONS, so someone's private chat and a group they write in are tagged separately. Kept
# apart from `customers.tags_json`, the free-text CRM tags the Store pack naota.crm writes on a
# CUSTOMER: neither touches the other.
TAG_COLORS = ('gray', 'red', 'orange', 'yellow', 'green', 'teal', 'blue', 'purple', 'pink')
MAX_INBOX_TAGS, MAX_TAG_NAME = 60, 40


def _tag_name(name: Any):
    return ' '.join(str(name or '').split())[:MAX_TAG_NAME]


def _tag_color(color: Any):
    wanted = str(color or '').strip().lower()
    return wanted if wanted in TAG_COLORS else TAG_COLORS[0]


def list_tags() -> list[dict]:
    """Every inbox tag in the owner's order with how many conversations carry it:
    [{id, name, color, count}]."""
    with _session() as db:
        found = db.execute(
            'SELECT t.id, t.name, t.color,'
            ' (SELECT COUNT(*) FROM conversation_tags ct WHERE ct.tag_id=t.id) AS count'
            ' FROM inbox_tags t ORDER BY t.position, t.id'
        ).fetchall()
    return [
        {
            'id': int(row['id']),
            'name': row['name'],
            'color': _tag_color(row['color']),
            'count': int(row['count'] or 0),
        }
        for row in found
    ]


def _tag_clash(db, name: str, skip_id: int = 0):
    """Whether another tag has this name, ignoring case (casefold, so "Đã gửi" == "đã gửi")."""
    folded = name.casefold()
    for tag_id, existing in db.execute('SELECT id, name FROM inbox_tags').fetchall():
        if int(tag_id) != skip_id and str(existing).casefold() == folded:
            return True
    return False


def create_tag(name: Any, color: Any = '') -> tuple:
    """Add a tag: (tag, '') or (None, code) with code 'empty', 'duplicate' or 'limit'."""
    label = _tag_name(name)
    if not label:
        return None, 'empty'
    shade = _tag_color(color)
    with _session() as db:
        if _tag_clash(db, label):
            return None, 'duplicate'
        if db.execute('SELECT COUNT(*) FROM inbox_tags').fetchone()[0] >= MAX_INBOX_TAGS:
            return None, 'limit'
        position = db.execute('SELECT COALESCE(MAX(position), 0) + 1 FROM inbox_tags').fetchone()[0]
        new_id = db.execute(
            'INSERT INTO inbox_tags(name, color, position, created_at) VALUES(?, ?, ?, ?)',
            (label, shade, int(position), _now()),
        ).lastrowid
        db.commit()
    return {'id': int(new_id), 'name': label, 'color': shade, 'count': 0}, ''


def update_tag(tag_id: int, name: Any = None, color: Any = None):
    """Rename and/or recolour a tag: (True, '') or (False, code) with 'missing', 'empty' or
    'duplicate'."""
    target = int(tag_id)
    with _session() as db:
        if db.execute('SELECT 1 FROM inbox_tags WHERE id=?', (target,)).fetchone() is None:
            return False, 'missing'
        if name is not None:
            label = _tag_name(name)
            if not label:
                return False, 'empty'
            if _tag_clash(db, label, target):
                return False, 'duplicate'
            db.execute('UPDATE inbox_tags SET name=? WHERE id=?', (label, target))
        if color is not None:
            db.execute('UPDATE inbox_tags SET color=? WHERE id=?', (_tag_color(color), target))
        db.commit()
    return True, ''


def delete_tag(tag_id: int):
    """Remove a tag and take it off every conversation."""
    target = int(tag_id)
    with _session() as db:
        removed = db.execute('DELETE FROM inbox_tags WHERE id=?', (target,)).rowcount
        db.execute('DELETE FROM conversation_tags WHERE tag_id=?', (target,))
        db.commit()
    return removed > 0


def set_conversation_tag(conversation_id: int, tag_id: int, on: bool = True) -> list[dict] | None:
    """Put a tag on a conversation (`on`) or take it off. Returns the conversation's tags
    afterwards, or None when the conversation or the tag does not exist."""
    chat, tag = int(conversation_id), int(tag_id)
    with _session() as db:
        chat_ok = db.execute('SELECT 1 FROM conversations WHERE id=?', (chat,)).fetchone()
        tag_ok = chat_ok and db.execute('SELECT 1 FROM inbox_tags WHERE id=?', (tag,)).fetchone()
        if not tag_ok:
            return None
        if on:
            db.execute(
                'INSERT OR IGNORE INTO conversation_tags(conversation_id, tag_id, created_at)'
                ' VALUES(?, ?, ?)',
                (chat, tag, _now()),
            )
        else:
            db.execute(
                'DELETE FROM conversation_tags WHERE conversation_id=? AND tag_id=?', (chat, tag)
            )
        db.commit()
    return conversation_tags([chat]).get(chat, [])


def conversation_tags(conversation_ids) -> dict[int, list[dict]]:
    """{conversation_id: [{id, name, color}]} for the given conversations, in tag order."""
    wanted = [int(x) for x in (conversation_ids or [])][: MAX_DANH_SACH * 5]
    grouped: dict[int, list[dict]] = {}
    if not wanted:
        return grouped
    with _session() as db:
        found = db.execute(
            'SELECT ct.conversation_id AS cid, t.id, t.name, t.color'
            ' FROM conversation_tags ct JOIN inbox_tags t ON t.id=ct.tag_id'
            f' WHERE ct.conversation_id IN ({_placeholders(wanted)})'
            ' ORDER BY t.position, t.id',
            wanted,
        ).fetchall()
    for row in found:
        chip = {'id': int(row['id']), 'name': row['name'], 'color': _tag_color(row['color'])}
        grouped.setdefault(int(row['cid']), []).append(chip)
    return grouped


def dat_che_do(conversation_id: int, mode: str):
    """Set who answers a chat: ai | human | waiting | closed | draft."""
    import localefmt

    wanted = str(mode or '').strip().lower()
    if wanted not in CHE_DO:
        allowed = ', '.join(CHE_DO)
        return False, localefmt.chu(
            f"chế độ '{wanted}' không hợp lệ (một trong {allowed})",
            f"invalid mode '{wanted}' (one of {allowed})",
        )
    done = _update_chat(
        'UPDATE conversations SET mode=?, updated_at=? WHERE id=?',
        (wanted, _now(), int(conversation_id)),
    )
    if not done:
        return False, localefmt.chu('không có hội thoại nào id đó', 'no conversation with that id')
    if wanted == 'human':
        _report_takeover(conversation_id)
    return True, ''


def _report_takeover(conversation_id: int) -> None:
    """The owner just took a bot's chat over: tell the group reply judge, which then counts the
    bot's own uncalled interjections just before as mistakes. Only touches that store when it
    already exists, and swallows every error: a learning feature must never break a takeover."""
    try:
        chat = chi_tiet(conversation_id) or {}
        bot_id = str(chat.get('bot_id') or '')
        external = str(chat.get('external_chat_id') or '')
        if not bot_id or not external:
            return
        import chatbot_reply_policy as policy
        import chatbot_reply_policy_store as policy_store
        import chatbot_store

        config = chatbot_store.get_bot(bot_id)
        if config and policy_store.db_path().exists():
            policy.note_takeover(policy_store, policy.BotProfile.from_bot(config), external)
    except Exception:  # noqa: BLE001
        pass


def che_do(channel: str, account_id: str, external_chat_id: str):
    """Current mode of a chat by channel key; the default ('ai') when the chat is unknown.
    Adapters ask BEFORE calling the model: 'human' means a person took over and the bot waits."""
    try:
        with _session() as db:
            row = db.execute(
                'SELECT mode FROM conversations'
                ' WHERE channel_account_id=? AND external_chat_id=?',
                _chat_args(channel, account_id, external_chat_id),
            ).fetchone()
        return CHE_DO_DEFAULT if row is None else str(row['mode'])
    except Exception:  # noqa: BLE001
        return CHE_DO_DEFAULT


# ---- drafts the bot wrote in 'draft' mode, and other per-chat metadata ----
MAX_DRAFT = 4_000


def _set_meta_key(conversation_id: int, key: str, value):
    """Set (or with None remove) one key of a conversation's metadata. False when the
    conversation does not exist."""
    chat = int(conversation_id)
    with _session() as db:
        row = db.execute('SELECT metadata_json FROM conversations WHERE id=?', (chat,)).fetchone()
        if row is None:
            return False
        meta = _meta_dict(row['metadata_json'])
        if value is None:
            meta.pop(key, None)
        else:
            meta[key] = value
        db.execute(
            'UPDATE conversations SET metadata_json=?, updated_at=? WHERE id=?',
            (_json(meta), _now(), chat),
        )
        db.commit()
    return True


def set_order_auto_mark(conversation_id: int, upto: int, at: float) -> bool:
    """How far the automatic draft order has read this chat (`metadata.order_draft_auto`, see
    order_draft.py part C): the last message row it looked at, so the same messages never cost a
    second background model call."""
    mark = {'upto': int(upto or 0), 'at': float(at or 0)}
    return _set_meta_key(conversation_id, 'order_draft_auto', mark)


def order_auto_candidates(since: float, bot_ids, limit: int = 500) -> list[dict]:
    """Private chats (not groups, not comment threads) of the bots in `bot_ids` with a message
    since `since` and an answer from the bot: [{conversation_id, bot_id, last_message_at,
    last_id, mark, draft}], least recently active first. `mark` is the row the automatic draft
    order has read up to, `draft` the draft kept on the chat (or None)."""
    bots = [str(bot) for bot in (bot_ids or []) if str(bot or '').strip()]
    if not bots:
        return []
    count = max(1, min(int(limit or 500), 5000))
    with _session() as db:
        found = db.execute(
            'SELECT c.id, c.bot_id, c.last_message_at, c.metadata_json,'
            ' (SELECT MAX(m.id) FROM messages m WHERE m.conversation_id=c.id) AS last_id'
            f' FROM conversations c WHERE {_PROFILE_CHAT_SQL}'
            f' AND c.bot_id IN ({_placeholders(bots)}) AND c.last_message_at >= ?'
            ' AND EXISTS(SELECT 1 FROM messages a'
            " WHERE a.conversation_id=c.id AND a.sender_type='ai')"
            ' ORDER BY c.last_message_at ASC LIMIT ?',
            (*bots, float(since or 0), count),
        ).fetchall()
    picked = []
    for row in found:
        meta = _meta_dict(row['metadata_json'])
        mark = meta.get('order_draft_auto')
        draft = meta.get('order_draft')
        picked.append(
            {
                'conversation_id': int(row['id']),
                'bot_id': str(row['bot_id'] or ''),
                'last_message_at': float(row['last_message_at'] or 0),
                'last_id': int(row['last_id'] or 0),
                'mark': int((mark if isinstance(mark, dict) else {}).get('upto') or 0),
                'draft': draft if isinstance(draft, dict) else None,
            }
        )
    return picked


def order_draft_counts() -> dict:
    """Draft orders kept on chats (`metadata.order_draft`, order_draft.py) by stage, for the
    morning report: {'draft': waiting for approval, 'approved': approved, not yet in the POS}.
    Hidden chats are left out, as in the inbox list."""
    tally = {'draft': 0, 'approved': 0}
    try:
        with _session() as db:
            found = db.execute(
                "SELECT json_extract(metadata_json, '$.order_draft.status') AS st,"
                " json_extract(metadata_json, '$.order_draft.pos.order_id') AS oid"
                ' FROM conversations WHERE hidden=0 AND metadata_json LIKE \'%"order_draft"%\''
                ' AND json_valid(metadata_json)'
            ).fetchall()
    except Exception:  # noqa: BLE001 - a number in a report, never a reason to fail it
        return tally
    for row in found:
        stage = str(row['st'] or '')
        if stage == 'draft':
            tally['draft'] += 1
        elif stage == 'approved' and not row['oid']:
            tally['approved'] += 1
    return tally


def _keep_card(conversation_id: int, key: str, card: dict) -> bool:
    return isinstance(card, dict) and bool(card) and _set_meta_key(conversation_id, key, card)


def set_post_card(conversation_id: int, card: dict):
    """Keep the post a comment thread belongs to (`metadata.post`); an empty card changes nothing."""
    return _keep_card(conversation_id, 'post', card)


def set_ad_card(conversation_id: int, card: dict):
    """Keep the ad a customer tapped to open the chat (`metadata.ad`); an empty card changes nothing."""
    return _keep_card(conversation_id, 'ad', card)


def set_order_draft(conversation_id: int, draft: dict | None) -> bool:
    """Keep (or with None remove) the draft order filled from this chat (`metadata.order_draft`,
    see order_draft.py)."""
    keep = draft if isinstance(draft, dict) and draft else None
    return _set_meta_key(conversation_id, 'order_draft', keep)


def _meta_by_key_safe(label, channel, account_id, external_chat_id):
    """Chat metadata by channel key for per-turn reads: None (and a log line) on a store error."""
    try:
        return _chat_meta_by_key(channel, account_id, external_chat_id)
    except Exception as exc:  # noqa: BLE001
        _quiet(label, exc)
        return None


def ad_of_chat(channel: str, account_id: str, external_chat_id: str) -> dict[str, Any]:
    """The ad card kept on a conversation (`metadata.ad`, see `messenger_bot.ad_card_of`); {}
    when absent or on a store error. Read on every bot turn, so it never raises."""
    meta = _meta_by_key_safe('ad card read', channel, account_id, external_chat_id)
    card = meta.get('ad') if isinstance(meta, dict) else None
    return card if isinstance(card, dict) else {}


CHAT_PARTNER_KEY = 'partner'


def _picked_partner(value) -> dict:
    if isinstance(value, dict) and str(value.get('slug') or '').strip():
        return dict(value)
    return {}


def set_chat_partner(conversation_id: int, slug: str, bot_id: str):
    """Let one partner look after this chat instead of the bot's own (`metadata.partner`). The
    bot it was chosen under is stored with it, so the choice lapses when the chat moves to
    another bot. An empty slug hands the chat back to the bot's partner. False when the
    conversation does not exist."""
    chosen = str(slug or '').strip()
    if not chosen:
        return _set_meta_key(conversation_id, CHAT_PARTNER_KEY, None)
    value = {'slug': chosen, 'bot_id': str(bot_id or ''), 'at': _now()}
    return _set_meta_key(conversation_id, CHAT_PARTNER_KEY, value)


def chat_partner(conv: dict | None) -> dict:
    """The partner chosen for conversation `conv` (a `chi_tiet` row): {'slug', 'bot_id', 'at'},
    or {} when the chat follows its bot's own partner."""
    meta = (conv or {}).get('metadata')
    return _picked_partner(meta.get(CHAT_PARTNER_KEY) if isinstance(meta, dict) else None)


def chat_partner_of_chat(channel: str, account_id: str, external_chat_id: str) -> dict[str, Any]:
    """`chat_partner` by channel key; {} when absent or on a store error. Read on every bot
    turn: never raises."""
    meta = _meta_by_key_safe('chat partner read', channel, account_id, external_chat_id)
    return _picked_partner(meta.get(CHAT_PARTNER_KEY) if isinstance(meta, dict) else None)


# When the model speaks in ONE group (inbox Info panel): 'mention', 'auto' or 'always' for this
# group only, instead of the bot's `reply_when` that its other groups follow. Stored like the
# partner choice, with its bot, so a group whose account moves to another bot follows that bot.
CHAT_REPLY_WHEN_KEY = 'reply_when'
CHAT_REPLY_WHEN_VALUES = ('mention', 'auto', 'always')


def set_chat_reply_when(conversation_id: int, value: str, bot_id: str):
    """Keep this group's own "speak when" (`metadata.reply_when`). An empty or unknown value
    hands the group back to the bot's setting. False when the conversation does not exist."""
    choice = str(value or '').strip().lower()
    if choice not in CHAT_REPLY_WHEN_VALUES:
        return _set_meta_key(conversation_id, CHAT_REPLY_WHEN_KEY, None)
    stored = {'value': choice, 'bot_id': str(bot_id or ''), 'at': _now()}
    return _set_meta_key(conversation_id, CHAT_REPLY_WHEN_KEY, stored)


def _clean_reply_when(p) -> dict[str, Any]:
    valid = isinstance(p, dict) and str(p.get('value') or '') in CHAT_REPLY_WHEN_VALUES
    return dict(p) if valid else {}


def chat_reply_when(conv: dict | None) -> dict:
    """This group's own "speak when" (a `chi_tiet` or list row): {'value', 'bot_id', 'at'}, or {}
    when it follows its bot."""
    meta = (conv or {}).get('metadata')
    return _clean_reply_when(meta.get(CHAT_REPLY_WHEN_KEY)) if isinstance(meta, dict) else {}


def chat_reply_when_of_chat(channel: str, account_id: str, external_chat_id: str) -> dict[str, Any]:
    """`chat_reply_when` by channel key; {} when absent or on a store error. Read on group
    turns: never raises."""
    meta = _meta_by_key_safe('chat reply_when read', channel, account_id, external_chat_id)
    return _clean_reply_when(meta.get(CHAT_REPLY_WHEN_KEY)) if isinstance(meta, dict) else {}


def conversation_id_of(channel: str, account_id: str, external_chat_id: str):
    """Id of the conversation for a channel key; 0 when there is none yet."""
    try:
        with _session() as db:
            row = db.execute(
                'SELECT id FROM conversations WHERE channel_account_id=? AND external_chat_id=?',
                _chat_args(channel, account_id, external_chat_id),
            ).fetchone()
        return 0 if row is None else int(row['id'])
    except Exception:  # noqa: BLE001
        return 0


def save_draft(
    conversation_id: int, text: str, for_message_id: int = 0, instruction: str = ''
) -> bool:
    """Keep the bot's unsent answer on the conversation. A newer draft replaces the older one:
    the owner only ever reviews the answer to the latest customer message."""
    body = str(text or '').strip()[:MAX_DRAFT]
    if not body:
        return False
    draft = {
        'text': body,
        'ts': _now(),
        'for_message_id': int(for_message_id or 0),
        'instruction': str(instruction or '')[:500],
    }
    return _set_meta_key(conversation_id, 'draft', draft)


def clear_draft(conversation_id: int):
    return _set_meta_key(conversation_id, 'draft', None)


def set_note(conversation_id: int, note: str):
    """The owner's note on a chat (Info panel). In a private chat it is the customer's (their
    profile); otherwise it belongs to the conversation, since a group or a comment thread is many
    people and its `customer_id` is just whoever wrote first. False when the chat does not exist."""
    body = _s(str(note or '').strip(), MAX_GHI_CHU)
    with _session() as db:
        row = db.execute(
            'SELECT customer_id, chat_type, channel_account_id, external_chat_id'
            ' FROM conversations WHERE id=?',
            (int(conversation_id),),
        ).fetchone()
    if row is None:
        return False
    if row['customer_id'] and is_profile_chat(dict(row)):
        return dat_ghi_chu_khach(int(row['customer_id']), body)
    return _set_meta_key(conversation_id, 'note', body or None)


def draft_of(conv: dict) -> dict | None:
    """The waiting draft of a conversation row (`metadata.draft`), or None."""
    draft = ((conv or {}).get('metadata') or {}).get('draft')
    usable = isinstance(draft, dict) and str(draft.get('text') or '').strip()
    return draft if usable else None


def last_customer_message_id(conversation_id: int):
    """Id of the customer's last message in display order (an old message imported from the
    history can have a newer id)."""
    with _session() as db:
        row = db.execute(
            "SELECT id FROM messages WHERE conversation_id=? AND sender_type='customer'"
            f' ORDER BY {ORDER_KEY} DESC LIMIT 1',
            (int(conversation_id),),
        ).fetchone()
    return int(row[0] or 0) if row else 0


# ---- numbers and channel accounts ----
def _start_of_today() -> float:
    """Epoch of midnight today in the CONFIGURED time zone (not UTC)."""
    try:
        import localefmt

        moment = localefmt.now()
    except Exception:  # noqa: BLE001
        moment = _datetime.now().astimezone()
    elapsed = _timedelta(
        hours=moment.hour,
        minutes=moment.minute,
        seconds=moment.second,
        microseconds=moment.microsecond,
    )
    return (moment - elapsed).timestamp()


def thong_ke(
    bot_id: str = '', channel: str = '', account_id: str = '', exclude_account_ids=None
) -> dict:
    """A few numbers for the bot cards and the top of the inbox: total, today, unread, needs a
    person.

    `chua_doc` (the inbox tab badge) and `theo_kenh` (channel filter counts) leave hidden chats
    out, as the list does; `tong` still counts every chat the bot ever had."""
    where, params = ['1=1'], []
    for column, value in (
        ('c.bot_id', bot_id),
        ('a.channel', channel),
        ('c.channel_account_id', account_id),
    ):
        if value:
            _equals(column, str(value), where, params)
    skip_sql, skip_params = _exclude_accounts_sql(exclude_account_ids)
    where += skip_sql
    params += skip_params
    condition = ' AND '.join(where)
    joined = 'conversations c JOIN channel_accounts a ON a.id=c.channel_account_id'
    midnight = _start_of_today()
    with _session() as db:
        summary = db.execute(
            'SELECT COUNT(*) AS tong,'
            ' SUM(CASE WHEN COALESCE(c.last_message_at,0)>=? THEN 1 ELSE 0 END) AS hom_nay,'
            ' SUM(CASE WHEN c.unread_count>0 AND c.hidden=0 THEN 1 ELSE 0 END) AS chua_doc,'
            " SUM(CASE WHEN c.mode IN ('human','waiting') THEN 1 ELSE 0 END) AS can_nguoi,"
            f' SUM(c.message_count) AS tin FROM {joined} WHERE {condition}',
            [midnight, *params],
        ).fetchone()
        customer_today = db.execute(
            f'SELECT COUNT(*) {_CHAT_JOIN} JOIN channel_accounts a ON a.id=c.channel_account_id'
            f" WHERE m.created_at>=? AND m.sender_type='customer' AND {condition}",
            [midnight, *params],
        ).fetchone()[0]
        per_channel = db.execute(
            f'SELECT a.channel AS channel, COUNT(*) AS n FROM {joined}'
            f' WHERE {condition} AND c.hidden=0 GROUP BY a.channel',
            params,
        ).fetchall()
    figures = {
        key: int(summary[key] or 0) for key in ('tong', 'hom_nay', 'chua_doc', 'can_nguoi', 'tin')
    }
    figures['tin_khach_hom_nay'] = int(customer_today or 0)
    figures['theo_kenh'] = {str(row['channel']): int(row['n']) for row in per_channel}
    return figures


def tai_khoan() -> list[dict]:
    """Channel accounts that ever had a message, with their chat and unread counts."""
    with _session() as db:
        found = db.execute(
            'SELECT a.*, COUNT(c.id) AS so_hoi_thoai,'
            ' COALESCE(SUM(CASE WHEN c.unread_count>0 THEN 1 ELSE 0 END),0) AS chua_doc,'
            ' MAX(c.last_message_at) AS lan_cuoi'
            ' FROM channel_accounts a LEFT JOIN conversations c ON c.channel_account_id=a.id'
            ' GROUP BY a.id ORDER BY lan_cuoi DESC'
        ).fetchall()
    accounts = []
    for row in found:
        account = _row(row)
        account['channel_label'] = channel_label(account.get('channel'))
        accounts.append(account)
    return accounts


# ---- adapter sync state (Zalo cursors and the like) ----
def doc_trang_thai(key: str, mac_dinh: str = '') -> str:
    try:
        with _session() as db:
            row = db.execute('SELECT value FROM sync_state WHERE key=?', (str(key),)).fetchone()
        return mac_dinh if row is None else str(row['value'])
    except Exception:  # noqa: BLE001
        return mac_dinh


def ghi_trang_thai(key: str, value: str):
    try:
        with _session() as db:
            db.execute(
                'INSERT INTO sync_state(key, value, updated_at) VALUES(?, ?, ?)'
                ' ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at',
                (str(key), '' if value is None else str(value), _now()),
            )
            db.commit()
    except Exception as exc:  # noqa: BLE001
        print(f'[conversations] sync state write failed: {exc}', file=sys.stderr)


# "No bot needed" (Channels tab): the owner says a nick or Page is fine without a model, so its
# chats are only logged and it stops counting as a to-do. Kept per account key
# ("<channel>:<raw id>") in sync_state, which covers every kind of account (a personal Zalo nick
# has no entry in channel_accounts.json).
_NO_BOT_PREFIX = 'no_bot:'


def set_no_bot(account_key: str, on: bool):
    ghi_trang_thai(_NO_BOT_PREFIX + str(account_key), '1' if on else '')
    # stored outside the chat tables, so no trigger sees it: wake the open inbox by hand
    touch(LIVE_ALL)


def set_account_bot(account_key: str, bot_id: str):
    """The bot on duty for a channel account changed (Channels tab): its chats follow, so the
    inbox, the "who is handling it" state and the per-chat switch see the new bot (or none).
    Returns how many chats moved."""
    with _session() as db:
        moved = db.execute(
            'UPDATE conversations SET bot_id=? WHERE channel_account_id=?',
            (str(bot_id or ''), str(account_key)),
        ).rowcount
        db.commit()
    return moved


def bot_of_account(account_id: str):
    """The bot on duty for a raw channel account id ('' when none); one bot per account
    (`chatbot_store.owner_of`)."""
    if not account_id:
        return ''
    try:
        import chatbot_store

        serving = chatbot_store.bots_using_account(str(account_id))
    except Exception:  # noqa: BLE001
        return ''
    return str(serving[0].get('id') or '') if serving else ''


def fill_missing_bots():
    """Chats logged before the account's bot was attached to them have no bot although their
    nick or Page has one: give them that bot. Returns how many changed. Cheap and repeatable
    (only rows with an empty bot_id)."""
    try:
        import chatbot_store

        links = [
            (account, bot['id'])
            for bot in chatbot_store.list_bots()
            for account in chatbot_store.account_ids_of(bot)
        ]
    except Exception:  # noqa: BLE001
        return 0
    updated = 0
    with _session() as db:
        for account, bot in links:
            updated += int(
                db.execute(
                    "UPDATE conversations SET bot_id=? WHERE bot_id=''"
                    " AND substr(channel_account_id, instr(channel_account_id, ':') + 1)=?",
                    (str(bot), str(account)),
                ).rowcount
                or 0
            )
        db.commit()
    return updated


def no_bot_accounts() -> set[str]:
    try:
        with _session() as db:
            found = db.execute(
                "SELECT key FROM sync_state WHERE key LIKE ? AND value='1'",
                (_NO_BOT_PREFIX + '%',),
            ).fetchall()
        return {str(row['key'])[len(_NO_BOT_PREFIX) :] for row in found}
    except Exception:  # noqa: BLE001
        return set()


# Hours a customer counts as writing "while you rest" on the Stats tab: 21:00 to 07:00 local.
NGHI_TU, NGHI_DEN = 21, 7


def _median(values: list) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle, odd = divmod(len(ordered), 2)
    value = ordered[middle] if odd else (ordered[middle - 1] + ordered[middle]) / 2
    return round(value, 1)


# A `human` row Naota itself sent is machine work (a Zalo account nobody types on once showed 82
# "manual replies"). Such rows carry `metadata.tu_naota` plus a `via` naming the machine path:
# 'tool' when an engine sent it with `inbox_reply` (routes.conversations.owner_reply) or a Zalo
# tool (zalo_sent_ledger.MARK); 'agent_card' when the owner sent a message the inbox agent wrote
# (inbox_agent_chat.SENT_VIA). `tu_naota` WITHOUT `via` is the owner pressing Send in the inbox
# (maybe on a bot draft): a person, so still a manual reply. A new machine path adds its `via` here.
NAOTA_SENT_VIA = ('tool', 'agent_card')
# The sender as the Stats tab counts it: 'naota' for such a row, else the stored sender. The LIKE
# test spares every other row the JSON functions (the query may see hundreds of thousands), and
# `json_valid` stops one odd value from failing the whole query.
_STATS_SENDER = (
    "CASE WHEN m.sender_type='human' AND m.metadata_json LIKE '%\"via\"%' THEN"
    " (CASE WHEN json_valid(m.metadata_json) AND json_extract(m.metadata_json, '$.tu_naota')=1"
    " AND json_extract(m.metadata_json, '$.via') IN ("
    + ','.join(f"'{via}'" for via in NAOTA_SENT_VIA)
    + ") THEN 'naota' ELSE 'human' END) ELSE m.sender_type END"
)


def _bucket(table: dict, key) -> dict:
    found = table.get(key)
    if found is None:
        found = table[key] = {'customer': 0, 'ai': 0, 'human': 0}
    return found


def insights(since: float, until: float, account: str = '') -> dict:
    """Stats tab numbers between two timestamps: messages the model sent, messages the owner
    sent, customer messages, the average time a customer waited for the first answer (model or
    owner), and the same counts per channel and per bot. A wait starts at the first customer
    message after an answer; reactions do not count.

    It also shows what the chatbot gives the owner:
      - the typical (median) wait when the model answered first and when the owner did;
      - `ai_rest`: model answers sent while the owner rests (21:00 to 07:00, brain time zone);
      - `chats` / `new_chats`: chats where a customer wrote, and private chats whose very first
        message falls in the period;
      - `hours`: customer messages per hour of the day (24 numbers, brain time zone).

    `account` (an inbox account key "<channel>:<id>") keeps one account only, and `by_account`
    gives each account its own counts, so one account's hand replies no longer lower another's
    model share. A message Naota itself sent (a tool, a schedule, an admin chat turn) counts as
    model work, not a hand reply (`_STATS_SENDER`), but not for the chat's bot in `by_bot`."""
    import localefmt

    zone = localefmt.tz()
    one_account = (str(account),) if account else ()
    account_sql = ' AND c.channel_account_id=?' if account else ''
    start_s, end_s = float(since), float(until)
    with _session() as db:
        cursor = db.cursor()
        cursor.row_factory = None  # plain tuples: this can be hundreds of thousands of rows
        stream = cursor.execute(
            f'SELECT m.conversation_id, {_STATS_SENDER}, m.created_at, a.channel, c.bot_id, a.id'
            f' {_CHAT_JOIN} JOIN channel_accounts a ON a.id=c.channel_account_id'
            " WHERE m.created_at>=? AND m.created_at<? AND m.sender_type IN ('customer','ai','human')"
            f" AND m.message_type!='reaction'{account_sql}"
            ' ORDER BY m.conversation_id, m.created_at, m.id',
            (start_s, end_s, *one_account),
        ).fetchall()
        # New chat: a private chat with a message in the period and none before it, asked per
        # chat through ix_msg_conv_time instead of grouping every stored message.
        new_chats = db.execute(
            "SELECT COUNT(*) FROM conversations c WHERE c.chat_type='private'"
            f'{account_sql} AND EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id=c.id'
            ' AND m.created_at>=? AND m.created_at<?) AND NOT EXISTS (SELECT 1 FROM messages m'
            ' WHERE m.conversation_id=c.id AND m.created_at<?)',
            (*one_account, start_s, end_s, start_s),
        ).fetchone()[0]
    report = {
        'ai': 0, 'human': 0, 'customer': 0, 'wait_avg': None, 'waits': 0,
        'by_channel': {}, 'by_bot': {}, 'by_account': {},
        'wait_ai': None, 'wait_human': None, 'waits_ai': 0, 'waits_human': 0, 'ai_rest': 0,
        'chats': 0, 'new_chats': int(new_chats or 0), 'hours': [0] * 24,
    }  # fmt: skip
    per_bot, per_hour = report['by_bot'], report['hours']
    totals = {'customer': 0, 'ai': 0, 'human': 0}
    # Local hour per 15-minute slot: every UTC offset is a whole number of quarter hours, so a
    # slot never straddles two local hours, and the zone is consulted once per slot.
    hour_of_slot: dict = {}
    all_waits: list = []
    model_waits: list = []
    owner_waits: list = []
    writers: set = set()
    resting_answers = 0
    chat_now = None
    waiting_since = None
    for chat, sender, stamp, channel, bot_id, account_id in stream:
        stamp = float(stamp or 0)
        by_naota = sender == 'naota'
        if by_naota:
            sender = 'ai'  # machine work (see _STATS_SENDER), but not the chat bot's answer
        if chat != chat_now:
            chat_now, waiting_since = chat, None
        _bucket(report['by_channel'], channel or '')[sender] += 1
        _bucket(report['by_account'], account_id or '')[sender] += 1
        totals[sender] += 1
        slot = int(stamp // 900)
        hour = hour_of_slot.get(slot)
        if hour is None:
            hour = hour_of_slot[slot] = _datetime.fromtimestamp(slot * 900, zone).hour
        if sender == 'customer':
            writers.add(chat)
            per_hour[hour] += 1
            if waiting_since is None:
                waiting_since = stamp
            continue
        if sender == 'ai':
            if bot_id and not by_naota:
                per_bot[bot_id] = per_bot.get(bot_id, 0) + 1
            if hour >= NGHI_TU or hour < NGHI_DEN:
                resting_answers += 1
        if waiting_since is not None:
            waited = max(0.0, stamp - waiting_since)
            all_waits.append(waited)
            (model_waits if sender == 'ai' else owner_waits).append(waited)
            waiting_since = None
    report.update(totals)
    report['ai_rest'] = resting_answers
    report['chats'] = len(writers)
    if all_waits:
        report['wait_avg'] = round(sum(all_waits) / len(all_waits), 1)
        report['waits'] = len(all_waits)
    report['wait_ai'], report['waits_ai'] = _median(model_waits), len(model_waits)
    report['wait_human'], report['waits_human'] = _median(owner_waits), len(owner_waits)
    return report


# Stats tab cache (the tab was slow). A finished period no longer changes (deleting a chat
# clears the cache), so it is kept INSIGHTS_KEEP_CLOSED seconds; the running period, whose end
# is "now", INSIGHTS_KEEP_OPEN seconds, enough to switch tabs and come back without recounting.
INSIGHTS_KEEP_CLOSED, INSIGHTS_KEEP_OPEN = 600, 20  # seconds
INSIGHTS_CACHE_MAX = 32  # periods kept at once
_insights_cache: dict[tuple, tuple] = {}


def insights_cached(
    since: float, until: float, account: str = '', now: float | None = None
) -> dict:
    """`insights` behind a short-lived cache. A period ending at `now` or later is the running
    one, whose key leaves the end out because it moves with every call."""
    clock = time.time() if now is None else float(now)
    finished = float(until) < clock - 1
    end_key = round(float(until), 3) if finished else 'open'
    key = (str(_open_path or DB_PATH), round(float(since), 3), end_key, str(account or ''))
    cached = _insights_cache.get(key)
    if cached and cached[0] > clock:
        return copy.deepcopy(cached[1])
    fresh = insights(since, until, account)
    if len(_insights_cache) >= INSIGHTS_CACHE_MAX:
        expired = [k for k, (until_ts, _) in list(_insights_cache.items()) if until_ts <= clock]
        for k in expired or list(_insights_cache)[:1]:
            _insights_cache.pop(k, None)
    keep_for = INSIGHTS_KEEP_CLOSED if finished else INSIGHTS_KEEP_OPEN
    _insights_cache[key] = (clock + keep_for, fresh)
    return copy.deepcopy(fresh)


def stats_accounts() -> list[dict]:
    """Every channel account the inbox knows, for the Stats tab's picker: [{id, channel, name}]
    ordered by name."""
    with _session() as db:
        found = db.execute(
            'SELECT id, channel, display_name FROM channel_accounts ORDER BY display_name, id'
        ).fetchall()
    return [
        {'id': row['id'], 'channel': row['channel'], 'name': row['display_name'] or row['id']}
        for row in found
    ]


def xoa_trang_thai(tien_to: str):
    try:
        with _session() as db:
            db.execute('DELETE FROM sync_state WHERE key LIKE ?', (f'{tien_to}%',))
            db.commit()
    except Exception as exc:  # noqa: BLE001
        print(f'[conversations] sync state delete failed: {exc}', file=sys.stderr)


# ---- helpers for dedicated bot adapters ----
# The Telegram / Zalo Bot gateways put a sentence at the start of a message when a customer sends
# a file, photo or voice note. It tells the message type; the text stays as is, since what follows
# is a caption or the spoken words.
_MEDIA_WORDS = (
    ('ảnh', 'image'),
    ('hình', 'image'),
    ('tin thoại', 'audio'),
    ('voice', 'audio'),
    ('audio', 'audio'),
    ('video', 'video'),
    ('sticker', 'sticker'),
    # Zalo Bot's note for a photo it could not download is English and mentions the "file
    # server", so "photo" must come before "file" (and after the other media words).
    ('photo', 'image'),
    ('file', 'file'),
    ('tài liệu', 'file'),
    ('document', 'file'),
)

_PLAIN_IMAGE = re.compile(
    r'^(?:https?://\S+|\[(?:chat\.)?(?:photo|image)[^\]]*\]|\[[^\]]*khách gửi [a-z]+\])$',
    re.IGNORECASE,
)


def chu_thich_anh(text: str):
    """The real caption of an image message, or '' for a bare image.

    The naota-zalo MCP turns non-text messages into text with `extractMessageText`
    (src/utils/extract-message-text.js; the old 1.6.2 used `content.title || content.href ||
    "[<msgType>]"`). Both agree for images, whose `description` is empty: a captioned image
    gives the caption; a bare one gives the image link or "[chat.photo]". Naota also fills empty
    text with "[Zalo cá nhân: khách gửi image]". None of these fillers are the sender's words."""
    flat = ' '.join(str(text or '').split())
    return '' if not flat or _PLAIN_IMAGE.match(flat) else flat


def loai_tin_tu_chu(text: str):
    """Guess the message type from the gateway's opening line ("[Người dùng gửi ảnh qua
    Telegram...]")."""
    body = str(text or '').lstrip()
    head = body[:160].lower()
    if not body.startswith('[') or ('gửi' not in head and 'sent' not in head):
        return 'text'
    return next((kind for word, kind in _MEDIA_WORDS if word in head), 'other')


# ---- CRM: customers across channels ----
# The read/write layer the Store pack "Customer management" (naota.crm) plugs into. The pack calls
# THESE functions instead of writing SQL: the schema belongs to the store, so when it changes the
# functions change with it, while SQL copied into a pack would break quietly. The two writers (tags,
# note) touch only the customers table; nothing here sends a message or calls out.
MAX_TAG, MAX_TAG_CHU, MAX_GHI_CHU = 30, 40, 4_000  # tags, characters per tag, note length

# A customer's message count: messages whose sender_id is the customer on the same channel
# account, or private messages without a sender_id in a chat already linked to the customer
# (Telegram private chats).
_CUSTOMER_MESSAGE_COUNT = (
    '(SELECT COUNT(*) FROM messages m JOIN conversations c2 ON c2.id=m.conversation_id'
    " WHERE m.sender_type='customer' AND c2.channel_account_id=k.channel_account_id"
    " AND (m.sender_id=k.external_user_id OR (m.sender_id='' AND c2.customer_id=k.id)))"
)
_CUSTOMER_SELECT = (
    'SELECT k.*, a.channel AS channel, a.display_name AS account_name,'
    f' a.external_account_id AS account_external_id, {_CUSTOMER_MESSAGE_COUNT} AS so_tin'
    ' FROM customers k JOIN channel_accounts a ON a.id=k.channel_account_id'
)


def _customer_public(r: dict) -> dict:
    person = dict(r)
    person['tags'] = _loads(person.pop('tags_json', '[]'), [])
    person['metadata'] = _loads(person.pop('metadata_json', '{}'), {})
    person['channel_label'] = channel_label(person.get('channel'))
    person['first_seen_at'], person['last_seen_at'] = (
        person.get('created_at'),
        person.get('updated_at'),
    )
    return person


def danh_sach_khach(
    channel: str = '', tag: str = '', q: str = '', days: int = 0, limit: int = 100, offset: int = 0
) -> list[dict]:
    """Customers who wrote, MOST RECENTLY ACTIVE first, filtered by channel, tag (whole word),
    text (name, channel id, note) and recent days."""
    page = max(1, min(int(limit or 100), 1000))
    skip = max(0, int(offset or 0))
    where: list = []
    params: list = []
    if channel:
        _equals('a.channel', str(channel), where, params)
    if tag:
        # tags_json is a JSON array: match the quotes too, so "vip" does not match "vip2"
        where.append('k.tags_json LIKE ?')
        params.append('%"' + str(tag).replace('"', '') + '"%')
    if q:
        pattern = f'%{str(q).strip()}%'
        tests = ['k.name LIKE ?', 'k.external_user_id LIKE ?', 'k.note LIKE ?']
        params += [pattern] * 3
        for variant in bien_the_sdt(q):
            tests.append('k.phone LIKE ?')
            params.append(f'%{variant}%')
        where.append('(' + ' OR '.join(tests) + ')')
    if days and int(days) > 0:
        where.append('k.updated_at>=?')
        params.append(_now() - int(days) * 86400)
    filters = f' WHERE {" AND ".join(where)}' if where else ''
    query = f'{_CUSTOMER_SELECT}{filters} ORDER BY k.updated_at DESC, k.id DESC LIMIT ? OFFSET ?'
    with _session() as db:
        found = db.execute(query, [*params, page, skip]).fetchall()
    return [_customer_public(_row(row)) for row in found]


def khach(customer_id: int) -> dict | None:
    with _session() as db:
        row = db.execute(f'{_CUSTOMER_SELECT} WHERE k.id=?', (int(customer_id),)).fetchone()
    return None if row is None else _customer_public(_row(row))


def hoi_thoai_cua_khach(customer_id: int) -> list[dict]:
    """Every conversation this customer is in: their private chat and the groups they wrote in."""
    person = int(customer_id)
    with _session() as db:
        found = db.execute(
            'SELECT c.*, a.channel AS channel, a.display_name AS account_name,'
            ' k.name AS customer_name, k.external_user_id AS customer_external_id'
            ' FROM conversations c JOIN channel_accounts a ON a.id=c.channel_account_id'
            ' LEFT JOIN customers k ON k.id=c.customer_id'
            ' WHERE c.customer_id=? OR c.id IN (SELECT m.conversation_id FROM messages m'
            ' JOIN conversations c2 ON c2.id=m.conversation_id JOIN customers k2 ON k2.id=?'
            " WHERE m.sender_type='customer' AND c2.channel_account_id=k2.channel_account_id"
            ' AND m.sender_id=k2.external_user_id)'
            ' ORDER BY COALESCE(c.last_message_at, c.updated_at) DESC',
            (person, person),
        ).fetchall()
    return [_conv_public(_row(row)) for row in found]


def chuan_hoa_tag(tags) -> list[str]:
    """Drop duplicates, squeeze whitespace, cap count and length. Case is kept."""
    cleaned: list[str] = []
    for raw in tags or []:
        label = ' '.join(str(raw or '').split())[:MAX_TAG_CHU]
        if label and label not in cleaned:
            cleaned.append(label)
    return cleaned[:MAX_TAG]


def dat_tag_khach(customer_id: int, tags) -> list[str] | None:
    """Replace a customer's whole tag list. Returns the cleaned list, or None for no customer."""
    cleaned = chuan_hoa_tag(tags)
    changed = _update_chat(
        'UPDATE customers SET tags_json=?, updated_at=updated_at WHERE id=?',
        (_json(cleaned), int(customer_id)),
    )
    return cleaned if changed else None


# ---- customer phone numbers ----
_PHONE_SEPARATORS = re.compile(r'[\s.\-()]')
_MOBILE_PREFIXES = '35789'


def chuan_hoa_sdt(s: Any):
    """A COMPLETE Vietnamese mobile number as `0xxxxxxxxx`, or ''.

    Accepts "0912345678", "84912345678", "+84 912 345 678", "0912.345.678". Only numbers
    starting 0 or 84: a half-typed "849123456" is not read as 084..., or the search box would ask
    Zalo about a number the user has not finished typing."""
    compact = _PHONE_SEPARATORS.sub('', str(s or '').strip())
    if not re.fullmatch(r'\+?\d+', compact or 'x'):
        return ''
    digits = compact.lstrip('+')
    if len(digits) == 11 and digits.startswith('84') and digits[2] in _MOBILE_PREFIXES:
        return '0' + digits[2:]
    if len(digits) == 10 and digits.startswith('0') and digits[1] in _MOBILE_PREFIXES:
        return digits
    return ''


def sdt_84(phone: str):
    """`0912345678` -> `84912345678`, the form Zalo and WhatsApp use."""
    local = chuan_hoa_sdt(phone)
    return f'84{local[1:]}' if local else ''


def bien_the_sdt(q: Any) -> list[str]:
    """Spellings of a (partial) phone number for a LIKE search: the digits themselves and the
    matching 0 <-> 84 form.

    Only when `q` is all digits (spaces, dots, dashes, brackets and a leading + allowed) with at
    least 4 of them; otherwise [] so ordinary words never search the number columns."""
    compact = _PHONE_SEPARATORS.sub('', str(q or '').strip())
    if not re.fullmatch(r'\+?\d{4,15}', compact or 'x'):
        return []
    digits = compact.lstrip('+')
    variants = [digits]
    if len(digits) > 4:
        if digits.startswith('84'):
            variants.append('0' + digits[2:])
        elif digits.startswith('0'):
            variants.append('84' + digits[1:])
    return variants


# Contact details a customer leaves in a message: a Vietnamese mobile in any common spelling
# (0912345678, 0912 345 678, 0912.345.678, +84 912345678, 84912345678, (+84) 912...) or an email.
# Digits glued to more digits (order ids, timestamps, long Zalo ids) are not a phone.
_PHONE_IN_TEXT = re.compile(r'(?<![\d+])(?:\(?\+?84\)?|0)[ .\-]?[35789](?:[ .\-]?\d){8}(?!\d)')
_EMAIL_IN_TEXT = re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}')


def _without_brackets(text: str) -> str:
    return text.replace('(', '').replace(')', '')


def find_phone(text: Any):
    """The first Vietnamese mobile number in `text` as `0xxxxxxxxx`, else ''."""
    for match in _PHONE_IN_TEXT.finditer(str(text or '')):
        number = chuan_hoa_sdt(_without_brackets(match.group(0)))
        if number:
            return number
    return ''


def find_email(text: Any):
    """The first email address in `text`, lowercased, else ''."""
    match = _EMAIL_IN_TEXT.search(str(text or ''))
    return '' if match is None else match.group(0).lower()[:MAX_TEN]


def find_contact(text: Any):
    """The first phone (as `0xxxxxxxxx`), failing that the first email (lowercase), else ''."""
    return find_phone(text) or find_email(text)


def is_phone_contact(contact: Any):
    """Whether a stored contact (`conversations.contact`) is a phone rather than an email."""
    value = str(contact or '')
    return value != '' and '@' not in value


def phone_of(conv: dict):
    """The customer's phone on a conversation row: `contact` when it is a phone."""
    value = str((conv or {}).get('contact') or '')
    return value if is_phone_contact(value) else ''


def email_of(conv: dict):
    """The customer's email on a conversation row: `email`, or `contact` on rows from before
    that column was filled."""
    row = conv or {}
    stored = str(row.get('email') or '')
    if stored:
        return stored
    contact = str(row.get('contact') or '')
    return contact if '@' in contact else ''


_PHONE_ANY = re.compile(r'\+?\d{6,15}')


def clean_phone(value: Any) -> str | None:
    """A phone the owner typed: a Vietnamese mobile as `0xxxxxxxxx`, another number as digits
    (keeping a leading +), '' for an empty box, None when it is no phone number."""
    typed = str(value or '').strip()
    if not typed:
        return ''
    local = chuan_hoa_sdt(_without_brackets(typed))
    if local:
        return local
    digits = _without_brackets(_PHONE_SEPARATORS.sub('', typed))
    return digits if _PHONE_ANY.fullmatch(digits) else None


def clean_email(value: Any) -> str | None:
    """An email the owner typed, lowercased; '' for an empty box, None when it is no email."""
    typed = str(value or '').strip()
    if not typed:
        return ''
    valid = len(typed) <= MAX_TEN and _EMAIL_IN_TEXT.fullmatch(typed)
    return typed.lower() if valid else None


def set_contact(conversation_id: int, field: str, value: Any) -> dict[str, Any]:
    """The owner edits a chat's phone or email (Info panel). `field`: 'phone' | 'email'; an empty
    value clears it. `contact` keeps meaning "the phone, else the email", so the "has phone"
    filter and the list follow. Returns {'ok', 'phone', 'email'} or {'ok': False, 'code', 'error'}."""
    if field not in ('phone', 'email'):
        return {'ok': False, 'code': 'bad_field', 'error': 'field: phone | email'}
    import localefmt

    is_phone = field == 'phone'
    cleaned = clean_phone(value) if is_phone else clean_email(value)
    if cleaned is None:
        message = (
            localefmt.chu('Số điện thoại không hợp lệ', 'Not a valid phone number')
            if is_phone
            else localefmt.chu('Email không hợp lệ', 'Not a valid email address')
        )
        return {'ok': False, 'code': 'invalid', 'error': message}
    chat = chi_tiet(int(conversation_id))
    if not chat:
        missing = localefmt.chu('Không có hội thoại này', 'No such conversation')
        return {'ok': False, 'code': 'not_found', 'error': missing}
    phone = cleaned if is_phone else phone_of(chat)
    email = email_of(chat) if is_phone else cleaned
    _update_chat(
        'UPDATE conversations SET contact=?, email=?, updated_at=? WHERE id=?',
        (phone or email, email, _now(), int(conversation_id)),
    )
    return {'ok': True, 'phone': phone, 'email': email}


def _fill_column(db, column: str, sql: str, finder) -> int:
    """Set `column` of each conversation to what `finder` sees in the rows of `sql`
    (conversation id, text), the newest row winning. Returns how many conversations got one."""
    latest: dict[int, str] = {}
    for chat, text in db.execute(sql).fetchall():
        value = finder(text)
        if value:
            latest[int(chat)] = value
    for chat, value in latest.items():
        db.execute(f'UPDATE conversations SET {column}=? WHERE id=?', (value, chat))
    return len(latest)


def _backfill_email(db: sqlite3.Connection):
    """Fill `conversations.email` once, when the column appears: the contact when it is an
    email, else the newest email in the customer's own messages."""
    db.execute("UPDATE conversations SET email=contact WHERE contact LIKE '%@%'")
    return _fill_column(
        db,
        'email',
        f'SELECT m.conversation_id, m.text {_CHAT_JOIN}'
        " WHERE m.sender_type='customer' AND c.email='' AND m.text LIKE '%@%' ORDER BY m.id",
        find_email,
    )


def _backfill_contact(db: sqlite3.Connection):
    """Fill `conversations.contact` from stored customer messages (once, when the column
    appears). The newest message with a contact wins, as on write."""
    return _fill_column(
        db,
        'contact',
        "SELECT conversation_id, text FROM messages WHERE sender_type='customer'"
        " AND (text LIKE '%@%' OR text GLOB '*[0-9][0-9][0-9]*') ORDER BY id",
        find_contact,
    )


def gan_sdt_khach(
    channel: str, account_id: str, external_user_id: str, phone: str, name: str = ''
) -> int | None:
    """Attach a phone number to customer `external_user_id` of a channel account (`account_id` is
    the OUTSIDE id, as events carry it).

    A private chat with that person but no customer yet (only the owner wrote, no reply) gets a
    new customer linked to it, so the next search matches at once. Without customer or chat
    nothing is created: the inbox only shows chats. Returns the customer id or None."""
    number = chuan_hoa_sdt(phone)
    person = str(external_user_id or '').strip()
    if not number or not person:
        return None
    key = _tai_khoan_id(channel, account_id)
    stamp = _now()
    with _session() as db:
        existing = db.execute(
            'SELECT id FROM customers WHERE channel_account_id=? AND external_user_id=?',
            (key, person),
        ).fetchone()
        chat = db.execute(
            'SELECT id, customer_id FROM conversations'
            " WHERE channel_account_id=? AND external_chat_id=? AND chat_type='private'",
            (key, person),
        ).fetchone()
        if existing is not None:
            customer = int(existing[0])
            db.execute('UPDATE customers SET phone=? WHERE id=?', (number, customer))
        elif chat is not None:
            customer = int(
                db.execute(
                    'INSERT INTO customers(channel_account_id, external_user_id, name, phone,'
                    ' created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?)',
                    (key, person, _s(name, MAX_TEN), number, stamp, stamp),
                ).lastrowid
            )
        else:
            return None
        if chat is not None and not chat['customer_id']:
            db.execute(
                'UPDATE conversations SET customer_id=? WHERE id=?', (customer, int(chat['id']))
            )
        db.commit()
    return customer


def dat_ghi_chu_khach(customer_id: int, note: str):
    return _update_chat(
        'UPDATE customers SET note=?, updated_at=updated_at WHERE id=?',
        (_s(note, MAX_GHI_CHU), int(customer_id)),
    )


# ---- customer profile: what a bot remembers about one person ----
# The profile text IS the customer's note (`customers.note`): the owner wanted the Info panel's
# note box to become the profile, as nobody types notes by hand. `customer_profile.py` rewrites
# it in the background from messages it has not read yet; how far it read is kept on the
# conversation (`metadata.profile.upto`, a message row id), since messages belong to a chat and a
# private chat has exactly one.
#
# Only a private direct-message chat has ONE customer to profile. A group is many people, and so
# is a public comment thread (Facebook `cmt:`, Instagram `igc:`, all of Threads): nobody messages
# the shop there and the linked customer is just whoever wrote FIRST. Those never feed, show or
# hand a profile to the bot (a Zalo group once showed one member's profile).
_PROFILE_CHAT_SQL = (
    "c.chat_type='private' AND c.channel_account_id NOT LIKE 'threads:%'"
    " AND NOT (c.channel_account_id LIKE 'messenger:%'"
    " AND (c.external_chat_id LIKE 'cmt:%' OR c.external_chat_id LIKE 'igc:%'))"
)


def is_profile_chat(conv: dict):
    """Whether a conversation row (`chat_type`, `channel_account_id`, `external_chat_id`) is a
    private direct-message chat, the only kind with a customer profile (same rule as
    `_PROFILE_CHAT_SQL`)."""
    row = conv or {}
    if str(row.get('chat_type') or 'private') != 'private':
        return False
    channel = str(row.get('channel_account_id') or '').partition(':')[0]
    if channel == 'threads':
        return False
    thread = str(row.get('external_chat_id') or '').startswith(('cmt:', 'igc:'))
    return not (channel == 'messenger' and thread)


def _profile_mark(meta) -> dict[str, Any]:
    mark = meta.get('profile') if isinstance(meta, dict) else None
    return mark if isinstance(mark, dict) else {}


def _profile_row(columns: str, channel, account_id, external_chat_id):
    """One row joining a PRIVATE chat (by channel key) with its customer, or None."""
    with _session() as db:
        return db.execute(
            f'SELECT {columns} FROM conversations c JOIN customers k ON k.id=c.customer_id'
            f' WHERE {_IN_CHAT} AND {_PROFILE_CHAT_SQL}',
            _chat_args(channel, account_id, external_chat_id),
        ).fetchone()


def profile_of_chat(channel: str, account_id: str, external_chat_id: str):
    """The customer profile of a PRIVATE chat by channel key; '' when there is none (a group, a
    comment thread, an unknown chat, a store error). Read on every private bot turn, so it never
    raises."""
    try:
        row = _profile_row('k.note', channel, account_id, external_chat_id)
        return str(row['note'] or '').strip() if row else ''
    except Exception as exc:  # noqa: BLE001
        _quiet('profile read', exc)
        return ''


def customer_avatar(channel: str, account_id: str, external_chat_id: str) -> dict | None:
    """The customer of a PRIVATE chat with what is known of their picture (customer_avatar.py);
    None for a group, a comment thread, an unknown chat or one without a customer yet:
    {customer_id, name, url, look, conversation_id, channel, channel_account_id,
    external_chat_id, chat_type, customer_name}, `url` being the stored link ('' when none) and
    `look` the stored result of looking at it ({} when none)."""
    row = _profile_row(
        'c.id AS conversation_id, c.channel_account_id, c.external_chat_id, c.chat_type,'
        ' k.id AS customer_id, k.name, k.avatar_url, k.metadata_json',
        channel,
        account_id,
        external_chat_id,
    )
    if row is None:
        return None
    look = _loads(row['metadata_json'], {}).get('avatar_look')
    name = str(row['name'] or '')
    return {
        'customer_id': int(row['customer_id']),
        'name': name,
        'url': str(row['avatar_url'] or ''),
        'look': look if isinstance(look, dict) else {},
        'conversation_id': int(row['conversation_id']),
        'channel': channel,
        'channel_account_id': str(row['channel_account_id']),
        'external_chat_id': str(row['external_chat_id']),
        'chat_type': str(row['chat_type'] or 'private'),
        'customer_name': name,
    }


def set_customer_avatar(customer_id: int, url: str | None = None, look: dict | None = None) -> bool:
    """Store a picture link found on demand (`url`, ignored unless `avatar_url` accepts it)
    and/or what looking at it found (`look`, kept whole as the customer's `metadata.avatar_look`).
    True when the customer exists."""
    person = int(customer_id)
    with _session() as db:
        row = db.execute('SELECT metadata_json FROM customers WHERE id=?', (person,)).fetchone()
        if row is None:
            return False
        link = avatar_url(url) if url is not None else ''
        if link:
            db.execute('UPDATE customers SET avatar_url=? WHERE id=?', (link, person))
        if look is not None:
            meta = _meta_dict(row['metadata_json'])
            meta['avatar_look'] = dict(look)
            db.execute(
                'UPDATE customers SET metadata_json=? WHERE id=?',
                (json.dumps(meta, ensure_ascii=False), person),
            )
        db.commit()
    return True


def profile_read(conversation_id: int) -> dict | None:
    """What the profile writer needs about one conversation; None unless it is a private chat
    with a known customer: {conversation_id, customer_id, bot_id, name, note, upto, last_id,
    has_ai, phones}. `upto` is the last message row already read into the profile (0 = never),
    `last_id` the newest message, `has_ai` whether a bot ever answered in this chat."""
    chat = int(conversation_id)
    with _session() as db:
        row = db.execute(
            'SELECT c.id, c.customer_id, c.bot_id, c.metadata_json, c.contact, k.note, k.name,'
            ' k.phone FROM conversations c JOIN customers k ON k.id=c.customer_id'
            f' WHERE c.id=? AND {_PROFILE_CHAT_SQL}',
            (chat,),
        ).fetchone()
        if row is None:
            return None
        newest = db.execute(
            'SELECT MAX(id) FROM messages WHERE conversation_id=?', (chat,)
        ).fetchone()[0]
        answered = db.execute(
            "SELECT 1 FROM messages WHERE conversation_id=? AND sender_type='ai' LIMIT 1", (chat,)
        ).fetchone()
    mark = _profile_mark(_loads(row['metadata_json'], {}))
    phones = [phone_of({'contact': row['contact']}), str(row['phone'] or '')]
    return {
        'conversation_id': int(row['id']),
        'customer_id': int(row['customer_id']),
        'bot_id': str(row['bot_id'] or ''),
        'name': str(row['name'] or ''),
        'note': str(row['note'] or ''),
        'upto': int(mark.get('upto') or 0),
        'last_id': int(newest or 0),
        'has_ai': answered is not None,
        'phones': [phone for phone in phones if phone],
    }


def profile_candidates(since: float, limit: int = 5000) -> list[dict]:
    """Private chats (not groups or comment threads) a bot answered in, active since `since`,
    with messages the profile has not read yet, least recently active first:
    [{conversation_id, bot_id, last_message_at, upto, last_id}]. Chats where no bot ever spoke
    are skipped here already: a watched personal account has hundreds (family, friends)."""
    count = max(1, min(int(limit or 5000), 20000))
    with _session() as db:
        found = db.execute(
            'SELECT c.id, c.bot_id, c.last_message_at, c.metadata_json,'
            ' (SELECT MAX(m.id) FROM messages m WHERE m.conversation_id=c.id) AS last_id'
            f" FROM conversations c WHERE {_PROFILE_CHAT_SQL} AND c.bot_id != ''"
            ' AND c.customer_id IS NOT NULL AND c.last_message_at >= ?'
            ' AND EXISTS(SELECT 1 FROM messages a'
            " WHERE a.conversation_id=c.id AND a.sender_type='ai')"
            ' ORDER BY c.last_message_at ASC LIMIT ?',
            (float(since or 0), count),
        ).fetchall()
    pending = []
    for row in found:
        read_up_to = int(_profile_mark(_loads(row['metadata_json'], {})).get('upto') or 0)
        newest = int(row['last_id'] or 0)
        if newest <= read_up_to:
            continue
        pending.append(
            {
                'conversation_id': int(row['id']),
                'bot_id': str(row['bot_id'] or ''),
                'last_message_at': float(row['last_message_at'] or 0),
                'upto': read_up_to,
                'last_id': newest,
            }
        )
    return pending


def profile_pending(conversation_id: int, after_id: int):
    """How many messages of a conversation the profile has not read (row id above `after_id`)."""
    with _session() as db:
        found = db.execute(
            'SELECT COUNT(*) FROM messages WHERE conversation_id=? AND id>?',
            (int(conversation_id), int(after_id or 0)),
        ).fetchone()
    return int(found[0])


def profile_messages(
    conversation_id: int, after_id: int = 0, limit: int = 80, newest: bool = False
) -> list[dict]:
    """Messages of a conversation above row `after_id`, oldest first, at most `limit`:
    [{id, sender_type, message_type, text, created_at}]. `newest=True` takes the LAST `limit`
    instead of the first (a long chat's first profile starts from its recent end)."""
    count = max(1, min(int(limit or 80), MAX_TIN_MOT_LAN))
    direction = 'DESC' if newest else 'ASC'
    with _session() as db:
        found = db.execute(
            'SELECT id, sender_type, message_type, text, created_at FROM messages'
            f' WHERE conversation_id=? AND id>? ORDER BY id {direction} LIMIT ?',
            (int(conversation_id), int(after_id or 0), count),
        ).fetchall()
    rows = [dict(row) for row in found]
    return rows[::-1] if newest else rows


def profile_save(
    conversation_id: int, upto: int, text: str | None = None, expect_note: str | None = None
) -> bool:
    """Record that the profile read this conversation up to message `upto` and, with `text`,
    replace the profile.

    `expect_note`: the note the writer started from. If the note changed since (the owner edited
    it while the model wrote), nothing is saved and False comes back: the owner's words win and
    the writer retries later from them. `text=None` only moves the mark (nothing worth keeping).
    Neither write touches `updated_at`: a profile refresh is not activity and must not reorder
    the inbox or the customer list."""
    chat = int(conversation_id)
    with _session() as db:
        row = db.execute(
            'SELECT c.customer_id, c.metadata_json, k.note FROM conversations c'
            f' JOIN customers k ON k.id=c.customer_id WHERE c.id=? AND {_PROFILE_CHAT_SQL}',
            (chat,),
        ).fetchone()
        if row is None:
            return False
        if text is not None:
            if expect_note is not None and str(row['note'] or '') != str(expect_note):
                return False
            db.execute(
                'UPDATE customers SET note=? WHERE id=?',
                (_s(str(text).strip(), MAX_GHI_CHU), int(row['customer_id'])),
            )
        meta = _meta_dict(row['metadata_json'])
        mark = dict(_profile_mark(meta))
        mark['upto'] = max(int(mark.get('upto') or 0), int(upto or 0))
        if text is not None:
            mark['at'] = _now()
        meta['profile'] = mark
        db.execute('UPDATE conversations SET metadata_json=? WHERE id=?', (_json(meta), chat))
        db.commit()
    return True


def tim_tin(q: str, channel: str = '', limit: int = 50) -> list[dict]:
    """Search the text of EVERY message (customer and bot), newest first, with its conversation."""
    needle = str(q or '').strip()
    if not needle:
        return []
    count = max(1, min(int(limit or 50), MAX_TIN_MOT_LAN))
    params: list = [f'%{needle}%']
    channel_sql = ''
    if channel:
        channel_sql = ' AND a.channel=?'
        params.append(str(channel))
    with _session() as db:
        found = db.execute(
            'SELECT m.id, m.conversation_id, m.sender_type, m.sender_name, m.message_type,'
            ' m.text, m.created_at, a.channel AS channel, c.title AS title,'
            ' c.external_chat_id, k.name AS customer_name, c.customer_id'
            f' {_CHAT_JOIN} JOIN channel_accounts a ON a.id=c.channel_account_id'
            ' LEFT JOIN customers k ON k.id=c.customer_id'
            f' WHERE m.text LIKE ?{channel_sql} ORDER BY m.created_at DESC, m.id DESC LIMIT ?',
            [*params, count],
        ).fetchall()
    return [_row(row) for row in found]


def cho_tra_loi(hours: float = 2.0, limit: int = 100) -> list[dict]:
    """Conversations whose LAST message is the customer's and has waited more than `hours` hours
    without any answer (bot or person), oldest first. Closed conversations are skipped."""
    cutoff = _now() - max(0.0, float(hours or 0)) * 3600
    count = max(1, min(int(limit or 100), MAX_DANH_SACH))
    with _session() as db:
        found = db.execute(
            'SELECT c.*, a.channel AS channel, a.display_name AS account_name,'
            ' k.name AS customer_name, k.external_user_id AS customer_external_id'
            ' FROM conversations c JOIN channel_accounts a ON a.id=c.channel_account_id'
            ' LEFT JOIN customers k ON k.id=c.customer_id'
            " WHERE c.last_sender_type='customer' AND c.last_message_at<=?"
            " AND c.mode!='closed' ORDER BY c.last_message_at ASC LIMIT ?",
            (cutoff, count),
        ).fetchall()
    return [_conv_public(_row(row)) for row in found]


def thong_ke_khach(days: int = 7, channel: str = '') -> dict:
    """Customer count, new customers per day over N days (configured time zone), customers per
    tag, and how many conversations are waiting for an answer."""
    span = max(1, min(int(days or 7), 365))
    params: list = []
    channel_sql = ''
    if channel:
        channel_sql = ' WHERE a.channel=?'
        params.append(str(channel))
    with _session() as db:
        found = db.execute(
            'SELECT k.created_at, k.tags_json FROM customers k'
            f' JOIN channel_accounts a ON a.id=k.channel_account_id{channel_sql}',
            params,
        ).fetchall()
    try:
        import localefmt

        zone = localefmt.tz()
    except Exception:  # noqa: BLE001
        zone = None
    cutoff = _now() - span * 86400
    per_day: dict[str, int] = {}
    per_tag: dict[str, int] = {}
    for row in found:
        created = float(row['created_at'] or 0)
        if created >= cutoff:
            day = _datetime.fromtimestamp(created, zone).strftime('%Y-%m-%d')
            per_day[day] = per_day.get(day, 0) + 1
        for label in _loads(row['tags_json'], []):
            per_tag[str(label)] = per_tag.get(str(label), 0) + 1
    return {
        'khach': len(found),
        'so_ngay': span,
        'khach_moi_theo_ngay': dict(sorted(per_day.items())),
        'theo_tag': dict(sorted(per_tag.items(), key=lambda item: -item[1])),
        'cho_tra_loi': len(cho_tra_loi(0, MAX_DANH_SACH)),
    }
