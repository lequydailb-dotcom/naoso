"""NAOTA's conversation store.

Every chat turn, whatever engine answered it (Claude Code, Codex, Grok, Antigravity or any API model), is kept
in one SQLite file so the dashboard can list, reopen, search, rename, archive and delete old conversations.
The same file also carries what hangs off a conversation: team chat authorship, reactions on private replies,
pinned messages, projects with their documents and notes, read marks and per-window preferences.

Only the standard library is used. Writes go through one connection under one lock (BEGIN IMMEDIATE, retried
with a random pause while the file is busy); in WAL mode every thread reads on its own connection.

Three kinds of id live side by side:
  - the conversation id (uuid hex), owned by the dashboard and the same whatever the engine;
  - `cli_session_id`, Claude Code's own session, used for `--resume`;
  - `codex_thread_id`, the Codex thread, used for `exec resume` (Grok and Antigravity have their own columns).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
import weakref
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import reaction_values as RV
import sqlite_tune
import subscription_context_store
import team_migration

# A conversation id (uuid hex) as the dashboard knows it; never an engine's own thread id.
ChatId = str
# One row handed out by the store, as a plain dict.
Record = dict[str, Any]


def _default_db_file() -> Path:
    # The store sits next to settings.json unless NAOTA_STATE_DIR moves the state folder.
    state_dir = Path(os.getenv('NAOTA_STATE_DIR', str(Path(__file__).parent)))
    return Path(os.getenv('NAOTA_SESSIONS_DB', str(state_dir / 'conversations.db')))


DB_PATH = _default_db_file()

# ---------------------------------------------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------------------------------------------
# Chats with one assistant or one workflow (Partners page) and Coding page chats (`coding:<repo id>`). They have
# their own columns elsewhere, so the Chat page history leaves them out: listing them there too would show one
# piece of work twice, and typing on the Chat page would land in a chat running inside a repo.
KENH_CONG_SU = ('agent:', 'workflow:', 'coding:')
# A customer-facing bot's chats (`bot:<name>`): the owner reads them in the history of the agent behind the bot.
KENH_BOT = ('bot:',)
# Team chats: the shared room (`team:<id>`) and each member's own engine thread (`teammate:<id>:<code>`).
KENH_TEAM = ('team:', 'teammate:')
# The owner talking to a bot's agent about one customer (`inbox@<slug>`): side panel of the Conversations page.
INBOX_AGENT_CHANNELS = ('inbox@',)

# Where an unread reply can show a red dot. Telegram, Zalo and bot chats were already read where they happened.
UNREAD_CHANNELS = ('web', 'dashboard', '')
UNREAD_PREFIXES = KENH_CONG_SU  # partner, workflow and coding chats


def _unread_expression() -> str:
    """SQL that is 1 when chat `s` has an assistant reply newer than its read mark, on a channel that shows dots."""
    on_dashboard = ', '.join(f"'{name}'" for name in UNREAD_CHANNELS)
    partner_chat = ' OR '.join(f"s.channel LIKE '{prefix}%'" for prefix in UNREAD_PREFIXES)
    read_mark = 'COALESCE((SELECT r.read_at FROM session_read r WHERE r.session_id = s.id), 0)'
    newer_reply = (
        'EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id '
        f"AND m.role = 'assistant' AND m.ts > {read_mark})"
    )
    return f'(CASE WHEN (s.channel IN ({on_dashboard}) OR {partner_chat}) AND {newer_reply} THEN 1 ELSE 0 END)'


UNREAD_SQL = _unread_expression()

# The dashboard names the chats still running and the one on screen: those keep no dot until they finish and are
# left. The list is capped so a hostile query string cannot grow the SQL without bound.
SKIP_UNREAD_MAX = 50  # ids at most


def _exclusion_clause(skip: Any) -> tuple[str, list[str]]:
    """(' AND s.id NOT IN (...)', ids) for the chat ids in `skip`; ('', []) when there is nothing to leave out."""
    chosen: list[str] = []
    for candidate in skip or ():
        cleaned = str(candidate or '').strip()
        if not cleaned or len(cleaned) > 128 or cleaned in chosen:
            continue
        chosen.append(cleaned)
        if len(chosen) == SKIP_UNREAD_MAX:
            break
    if not chosen:
        return '', []
    return f' AND s.id NOT IN ({_placeholders(len(chosen))})', chosen


def _placeholders(count: int) -> str:
    return ', '.join(['?'] * count)


# ---------------------------------------------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------------------------------------------
# Suffix of the copy of conversations.db taken once before the reaction tables first appear, for a downgrade.
DM_REACTION_SNAPSHOT_SUFFIX = '.pre-t2'
# A team message pinned as a decision: json.dumps writes the flag exactly like this in `meta_json`.
TEAM_DECISION_LIKE = '%"decision": true%'  # LIKE pattern, inlined into SQL

# Core tables. Kept as one literal: tests load it with ast.literal_eval. Columns added later are not here but in
# _ADDED_COLUMNS, in the order older databases received them, so a new and an upgraded file end up the same.
# `projects` and `project_files` declare no REFERENCES: their link columns reach old files through ALTER TABLE,
# which SQLite refuses with a foreign key, so the code keeps them consistent (delete_project does it in one
# transaction). Neither asset table has a `brain` column: the owner already belongs to exactly one brain, and a
# second copy would let a row point into another brain behind the path fence of main._safe_path.
_SCHEMA_SQL = """CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT,
  brain TEXT NOT NULL DEFAULT 'brain', engine TEXT, model TEXT, channel TEXT NOT NULL DEFAULT 'web', cli_session_id TEXT, codex_thread_id TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, msg_count INTEGER NOT NULL DEFAULT 0,
  parent_session_id TEXT, archived INTEGER NOT NULL DEFAULT 0,
  compact_summary TEXT, compact_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cli_session_history (cli_session_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL, bound_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL
  REFERENCES sessions(id) ON DELETE CASCADE, role TEXT NOT NULL, content TEXT, ts REAL NOT NULL,
  tool_calls_json TEXT);
CREATE TABLE IF NOT EXISTS voice_receipts (session_id TEXT NOT NULL
  REFERENCES sessions(id) ON DELETE CASCADE, utterance_id TEXT NOT NULL, message_id INTEGER NOT NULL
  REFERENCES messages(id) ON DELETE CASCADE, response_policy TEXT NOT NULL, continuation_of TEXT NOT NULL
  DEFAULT '', answer_requested INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'committed',
  PRIMARY KEY(session_id, utterance_id));
CREATE TABLE IF NOT EXISTS report_receipts (session_id TEXT NOT NULL
  REFERENCES sessions(id) ON DELETE CASCADE, report_key TEXT NOT NULL, goal_id TEXT NOT NULL, message_id
  INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE, PRIMARY KEY(session_id, report_key, goal_id));
CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, icon TEXT,
  brain TEXT NOT NULL DEFAULT 'brain', pinned INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS project_files (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, path TEXT NOT NULL,
  name TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, added_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS project_links (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, url TEXT NOT NULL,
  label TEXT, pinned INTEGER NOT NULL DEFAULT 0, added_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS session_files (id TEXT PRIMARY KEY, session_id TEXT NOT NULL
  REFERENCES sessions(id) ON DELETE CASCADE, path TEXT NOT NULL, name TEXT NOT NULL,
  pinned INTEGER NOT NULL DEFAULT 0, added_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS session_links (id TEXT PRIMARY KEY, session_id TEXT NOT NULL
  REFERENCES sessions(id) ON DELETE CASCADE, url TEXT NOT NULL, label TEXT,
  pinned INTEGER NOT NULL DEFAULT 0, added_at REAL NOT NULL);"""

# Tables that arrived after the core one. Every one is new as a whole, so the session and message tables may
# declare their foreign keys. Several hold data a new `sessions`/`projects` column could have held: they are
# separate because improvement_trial_sql_context accepts only an exact column list on those two tables.
#   dm_reactions / dm_reaction_log: reactions on private replies and their change history.
#   message_pins: answers pinned into a chat's table of contents.
#   pin_order / project_order: the owner's dragged order of pinned chats and of projects.
#   project_notes, *_asset_notes: what Naota learnt about a project; one line per attached file or link.
#   project_repos: GitHub repos whose worktree each chat of the project gets.
#   session_read: when the owner last had each chat on screen (no row means never read).
#   session_prefs: what one chat window chose for itself (effort level, whether the owner picked the model).
_SIDE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS dm_reactions (session_id TEXT NOT NULL
  REFERENCES sessions(id) ON DELETE CASCADE, message_id INTEGER NOT NULL, reactor TEXT NOT NULL,
  source_kind TEXT NOT NULL DEFAULT 'owner', agent_key TEXT NOT NULL DEFAULT '',
  agent_config_version INTEGER NOT NULL DEFAULT 0, value TEXT, reasons_json TEXT NOT NULL DEFAULT '[]',
  axis TEXT NOT NULL DEFAULT '', comment TEXT NOT NULL DEFAULT '', content_sha TEXT NOT NULL DEFAULT '',
  seen_sha TEXT, stale INTEGER NOT NULL DEFAULT 0, goal_id TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 0, log_id INTEGER, status TEXT NOT NULL DEFAULT 'received',
  status_reason TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY(session_id, message_id, reactor));
CREATE TABLE IF NOT EXISTS dm_reaction_log (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL
  REFERENCES sessions(id) ON DELETE CASCADE, message_id INTEGER NOT NULL, reactor TEXT NOT NULL,
  agent_key TEXT NOT NULL DEFAULT '', goal_id TEXT NOT NULL DEFAULT '', source_kind TEXT NOT NULL
  DEFAULT 'owner', prev_json TEXT, next_json TEXT, nonce TEXT NOT NULL UNIQUE, effect_state TEXT NOT NULL
  DEFAULT 'pending', effect_refs_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS message_pins (session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE, created_at REAL NOT NULL,
  PRIMARY KEY(session_id, message_id));
CREATE TABLE IF NOT EXISTS pin_order (session_id TEXT PRIMARY KEY, pos INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS project_order (project_id TEXT PRIMARY KEY, pos INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS project_notes (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, kind TEXT NOT NULL,
  text TEXT NOT NULL, text_norm TEXT NOT NULL, source TEXT NOT NULL, session_id TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS session_asset_notes (session_id TEXT NOT NULL
  REFERENCES sessions(id) ON DELETE CASCADE, kind TEXT NOT NULL, ref TEXT NOT NULL,
  description TEXT NOT NULL, source TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (session_id, kind, ref));
CREATE TABLE IF NOT EXISTS project_asset_notes (project_id TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL,
  description TEXT NOT NULL, source TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (project_id, kind, ref));
CREATE TABLE IF NOT EXISTS project_repos (project_id TEXT NOT NULL, full_name TEXT NOT NULL,
  added_at REAL NOT NULL, PRIMARY KEY (project_id, full_name));
CREATE TABLE IF NOT EXISTS session_prefs (session_id TEXT PRIMARY KEY, pinned_reasoning TEXT,
  pinned_by_owner INTEGER);"""
_READ_MARKS_SQL = (
    'CREATE TABLE IF NOT EXISTS session_read (session_id TEXT PRIMARY KEY, read_at REAL NOT NULL)'
)

# Columns added by ALTER TABLE, per table, in the order they were introduced.
_ADDED_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    'sessions': (
        ('codex_thread_id', 'TEXT'),
        ('compact_summary', 'TEXT'),
        ('compact_count', 'INTEGER NOT NULL DEFAULT 0'),
        ('channel', "TEXT NOT NULL DEFAULT 'web'"),
        # Input tokens of the last turn: the only sign of how far a subscription engine's own thread has grown.
        ('last_input_tokens', 'INTEGER NOT NULL DEFAULT 0'),
        # msg_count at the last thread rotation, so a turn made heavy by a tool loop does not rotate every turn.
        ('thread_rotated_msg', 'INTEGER NOT NULL DEFAULT 0'),
        ('pinned', 'INTEGER NOT NULL DEFAULT 0'),
        ('project_id', 'TEXT'),
        # Once Gemini CLI's thread; Antigravity's conversation since 0.50.0 (AGY_THREAD_COLUMN). A new column
        # would fail the improvement trials' pinned column list.
        ('gemini_session_id', 'TEXT'),
        # Grok Build's thread. One column per engine, so a brain switch never resumes another engine's id.
        ('grok_session_id', 'TEXT'),
        # The removed ChatGPT Web engine. Nobody reads it; dropping a SQLite column means rebuilding the table.
        ('web_thread_id', 'TEXT'),
        # The model this chat is pinned to (picked in the chat, or stamped on its first dashboard turn). NULL
        # means it follows the global default. engine/model above only log the last turn.
        ('pinned_provider', 'TEXT'),
        ('pinned_model', 'TEXT'),
    ),
    # Team chats: who wrote a message, its job and step, and a resend key unique within the chat.
    'messages': (
        ('author_kind', 'TEXT'),
        ('author_ref', 'TEXT'),
        ('client_msg_id', 'TEXT'),
        ('reply_to', 'INTEGER'),
        ('task_id', 'TEXT'),
        ('step_id', 'TEXT'),
        ('meta_json', 'TEXT'),
    ),
    # A project's own instructions, added to the system prompt of every turn in it.
    'projects': (
        ('instructions', 'TEXT'),
        ('pinned', 'INTEGER NOT NULL DEFAULT 0'),
    ),
}

# (name, table and columns, optional WHERE). Built after the ALTERs, since some use added columns. The partial
# team indexes keep plain chats out: decision log, "latest message of agent X" and a job's messages are seeks.
_INDEXES: tuple[tuple[str, str, str], ...] = (
    ('idx_sessions_brain', 'sessions(brain, updated_at DESC)', ''),
    ('idx_sessions_updated', 'sessions(updated_at DESC)', ''),
    ('idx_sessions_project', 'sessions(project_id, updated_at DESC)', ''),
    ('idx_messages_session', 'messages(session_id, ts)', ''),
    ('idx_messages_team_author', 'messages(session_id, author_ref, id)', 'author_ref IS NOT NULL'),
    (
        'idx_messages_team_decision',
        'messages(session_id, id)',
        f"meta_json LIKE '{TEAM_DECISION_LIKE}'",
    ),
    ('idx_messages_team_task', 'messages(session_id, task_id, id)', 'task_id IS NOT NULL'),
    ('idx_projects_brain', 'projects(brain, updated_at DESC)', ''),
    # Same order as the lists are read (pinned first, newest first), so no sort is needed.
    ('idx_pf_project', 'project_files(project_id, pinned DESC, added_at DESC)', ''),
    ('idx_pl_project', 'project_links(project_id, pinned DESC, added_at DESC)', ''),
    ('idx_sf_session', 'session_files(session_id, pinned DESC, added_at DESC)', ''),
    ('idx_sl_session', 'session_links(session_id, pinned DESC, added_at DESC)', ''),
    ('voice_receipts_message', 'voice_receipts(message_id)', ''),
    ('report_receipts_message', 'report_receipts(message_id)', ''),
    ('dm_reactions_agent', 'dm_reactions(agent_key, updated_at)', ''),
    ('dm_reaction_log_effect', 'dm_reaction_log(effect_state)', ''),
    ('dm_reaction_log_pair', 'dm_reaction_log(session_id, message_id, reactor, id)', ''),
    ('idx_pn_project', 'project_notes(project_id, created_at DESC)', ''),
)
_UNIQUE_INDEXES: tuple[tuple[str, str, str], ...] = (
    ('idx_messages_client', 'messages(session_id, client_msg_id)', 'client_msg_id IS NOT NULL'),
)


def _index_statement(name: str, target: str, where: str, unique: bool = False) -> str:
    kind = 'UNIQUE INDEX' if unique else 'INDEX'
    tail = f' WHERE {where}' if where else ''
    return f'CREATE {kind} IF NOT EXISTS {name} ON {target}{tail}'


# Full-text mirror of message text, kept in step by three triggers.
_FTS_PUT = "INSERT INTO messages_fts(rowid, content) VALUES (new.id, COALESCE(new.content, ''));"
_FTS_DROP = 'DELETE FROM messages_fts WHERE rowid = old.id;'
_FTS_SQL = '\n'.join(
    (
        'CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(content);',
        f'CREATE TRIGGER IF NOT EXISTS messages_fts_ins AFTER INSERT ON messages BEGIN {_FTS_PUT} END;',
        f'CREATE TRIGGER IF NOT EXISTS messages_fts_del AFTER DELETE ON messages BEGIN {_FTS_DROP} END;',
        'CREATE TRIGGER IF NOT EXISTS messages_fts_upd AFTER UPDATE ON messages '
        f'BEGIN {_FTS_DROP} {_FTS_PUT} END;',
    )
)


def content_sha(text: object) -> str:
    """SHA-256 of a message as stored (control blocks already removed); shared by private and team chats."""
    if isinstance(text, str):
        stored = text
    elif text is None:
        stored = ''
    else:
        stored = json.dumps(text, ensure_ascii=False)
    return hashlib.sha256(stored.encode('utf-8')).hexdigest()


class DmReactionError(Exception):
    """A refused private-chat reaction, with its HTTP status (400 bad body, 404 no message, 409 conflict).

    `vi` is the Vietnamese message, `en` the English one; the route answers in the dashboard's language."""

    def __init__(self, code: int, message: str, en: str = '') -> None:
        Exception.__init__(self, message)
        self.code, self.vi, self.en = int(code), message, (en or message)


def loc_brain(brain, cot: str = 's.brain'):
    """(WHERE condition, params) selecting one brain; ('', []) when `brain` is empty and nothing is filtered.

    `brain` may be a list of spellings of the same brain: the dashboard stores the short name "brain" for the
    default one while Telegram and loops store its absolute path. Matching a single spelling hid every Telegram
    chat from the sidebar and from search. main.py::_brain_keys builds the list; this only writes the SQL."""
    spellings = brain if isinstance(brain, (list, tuple, set)) else [brain]
    keys = list(dict.fromkeys(str(item) for item in spellings if item)) if brain else []
    if not keys:
        return '', []
    if len(keys) > 1:
        return f'{cot} IN ({",".join("?" for _ in keys)})', keys
    return f'{cot} = ?', keys


# ---------------------------------------------------------------------------------------------------------------
# Conversation titles
# ---------------------------------------------------------------------------------------------------------------
# The dashboard and a few server paths put machine text in FRONT of what the owner typed. A title built from the
# raw message would read "[File đính kèm để ĐỌC (đườn…" for every such chat, so these blocks are peeled first.
# Each pattern is anchored on its own marker: a message may legitimately open with brackets ("[gấp] ...").
#   attachments (app.js):          [File đính kèm để ĐỌC (đường dẫn): ...] or [File đính kèm (...), Sources=...]
#   file open in the editor:       [FILE ĐANG MỞ trong trình sửa của Naota: ...], resent on every turn
#   interface context (Voice V1):  [NGỮ CẢNH GIAO DIỆN: ...]
#   /plan and /goal instructions:  [CHẾ ĐỘ KẾ HOẠCH: ...] / [MỤC TIÊU: ...]
#   Naota Gate messages:           [GỬI QUA NAOTA GATE: ...]
_ATTACHMENT_BLOCK = re.compile(r'^\s*\[File đính kèm[^\]]*\]\s*')
_KHOI_GHIM = re.compile(r'^\s*\[FILE ĐANG MỞ[^\]]*\]\s*')
_KHOI_NGU_CANH_UI = re.compile(r'^\s*\[NGỮ CẢNH GIAO DIỆN:[^\]]*\]\s*')
_COMMAND_BLOCK = re.compile(r'^\s*\[(?:CHẾ ĐỘ KẾ HOẠCH|MỤC TIÊU):[^\]]*\]\s*')
_GATE_BLOCK = re.compile(r'^\s*\[GỬI QUA NAOTA GATE:[^\]]*\]\s*')
_PREFIX_BLOCKS = (_KHOI_GHIM, _KHOI_NGU_CANH_UI, _COMMAND_BLOCK, _GATE_BLOCK)
# What the dashboard fills in when files are attached and nothing is typed. It says nothing about the chat.
_AUTO_PROMPT = 'Hãy đọc (các) file trên và phản hồi / tóm tắt nội dung chính.'
# One attached file per line inside the attachment block ("- <path>"). Only that shape: the Sources=/Attachments=
# form also holds two config folders that would otherwise name every chat "My +4 file".
_ATTACHED_PATH = re.compile(r'^\s*-\s+(\S.*?)\s*$', re.M)
# A first sentence ends at a line break or at ? ! 。 followed by space; never at a period, which Vietnamese uses
# inside sentences ("Chào em. Doanh thu?").
_FIRST_SENTENCE_END = re.compile(r'\n+|(?<=[?!。])\s+')
TITLE_MAX = 48  # characters


def _trim_title(text: str, limit: int = TITLE_MAX) -> str:
    """Shorten to `limit` characters at a word boundary when one is close enough, with an ellipsis."""
    text = text.strip()
    if len(text) <= limit:
        return text
    window = text[: limit + 1]
    last_space = window.rfind(' ')
    window = window[:last_space] if last_space >= limit // 2 else window[:limit]
    return window.rstrip(' ,.;:-') + '…'


def _peel_prefix_blocks(raw: str) -> tuple[str, str]:
    """(what the owner typed, the last attachment block peeled) from a message with machine blocks in front.

    The blocks can nest (an editor block before an attachment block), so peeling repeats a few rounds. The
    attachment block is kept as it is removed: searching for it again in `raw` fails when another block came
    first, and a files-only chat would lose its file name."""
    rest, attachment = raw, ''
    for _round in range(4):
        start = rest
        for block in _PREFIX_BLOCKS:
            rest = block.sub('', rest, count=1)
        found = _ATTACHMENT_BLOCK.match(rest)
        if found:
            attachment, rest = found.group(0), rest[found.end() :]
        if rest == start:
            break
    return rest, attachment


def _attachment_title(block: str) -> str:
    names = []
    for listed in _ATTACHED_PATH.findall(block):
        # The Sources= form closes the block right after the last path ("- /tmp/a.png]").
        tail = re.split(r'[/\\]', listed.rstrip(']').rstrip('/\\'))[-1]
        if tail:
            names.append(tail)
    if not names:
        return 'File đính kèm'
    return names[0] if len(names) == 1 else f'{names[0]} +{len(names) - 1} file'


def title_from_message(msg: str | None, gioi_han: int = TITLE_MAX) -> str:
    """A short title for a chat, taken from its first message: the owner's own words first, else the attached
    file names, else ''."""
    typed, attachment = _peel_prefix_blocks(msg or '')
    body = typed.replace(_AUTO_PROMPT, ' ').strip()
    if body:
        first = ' '.join(_FIRST_SENTENCE_END.split(body, maxsplit=1)[0].split())
        # A first sentence under 8 characters says nothing about the topic: use the whole message.
        return _trim_title(first if len(first) >= 8 else ' '.join(body.split()), gioi_han)
    if not attachment:
        return ''
    named = _attachment_title(attachment)
    return named if named == 'File đính kèm' else _trim_title(named, gioi_han)


# ---------------------------------------------------------------------------------------------------------------
# Projects and chat documents
# ---------------------------------------------------------------------------------------------------------------
# A project's instructions ride on the system prompt of EVERY turn inside it, so the cap is a recurring price.
PROJECT_INSTRUCTIONS_MAX = 4000  # characters

# Notes Naota keeps about a project: one short line each, also sent on every turn of the project.
PROJECT_NOTE_KINDS = ('fact', 'decision', 'term')
PROJECT_NOTE_SOURCES = ('naota', 'owner')
PROJECT_NOTE_MAX = 300  # characters in one note
PROJECT_NOTES_CAP = (
    60  # notes per project; past it Naota's own oldest note gives way, the owner's never do
)
PROJECT_ASSET_NOTE_MAX = 200  # characters describing one file or link

PROJECT_REPOS_MAX = 10  # each chat of the project gets a worktree of every repo listed

# Documents and links the owner attaches by hand to one chat. Only names go into the prompt, so the cap is wider;
# it keeps a month-long chat from piling up hundreds of rows.
SESSION_ASSETS_MAX = 50  # files, and separately links, per chat

_ASSET_DESCRIBED_KINDS = ('file', 'link')


def project_note_norm(text: str | None) -> str:
    """The form two notes are compared in, so that case, accents and punctuation never tell them apart."""
    decomposed = unicodedata.normalize('NFD', str(text or '').lower()).replace('đ', 'd')
    bare = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    words_only = re.sub(r'[^\w\s]', ' ', bare)
    return re.sub(r'\s+', ' ', words_only).strip()


def _note_text(text: Any) -> tuple[str, str] | None:
    """(one-line note, its comparison form), or None when nothing meaningful is left."""
    single = _one_line(text, PROJECT_NOTE_MAX)
    folded = project_note_norm(single)
    return (single, folded) if single and folded else None


def _one_line(text: str | None, limit: int) -> str:
    flat = re.sub(r'\s+', ' ', str(text or '')).strip()
    return flat[:limit].rstrip()


# Lucide icon names (lowercase letters, digits, hyphens). Projects store the NAME, which themes and draws the same
# everywhere; chats carry no icon since every row there is the same kind of thing.
_ICON_NAME = re.compile(r'^[a-z0-9][a-z0-9-]{0,39}$')


def _clean_icon(icon: str | None) -> str | None:
    """A valid icon name, or None (which removes the icon). Unknown names are dropped by the dashboard itself;
    this only keeps junk such as long strings out of the column."""
    name = (icon or '').strip().lower()
    return name if _ICON_NAME.match(name) else None


# ---------------------------------------------------------------------------------------------------------------
# Search folding
# ---------------------------------------------------------------------------------------------------------------
# The column holding a chat's Antigravity conversation (agy --conversation): Gemini CLI's old column, reused.
AGY_THREAD_COLUMN = 'gemini_session_id'

# Combining marks of written Vietnamese: grave, acute, tilde, hook above, dot below, circumflex, breve, horn.
_VIETNAMESE_MARKS = ('\u0300', '\u0301', '\u0303', '\u0309', '\u0323', '\u0302', '\u0306', '\u031b')
_nonspacing_marks: re.Pattern | None = None


def _mark_pattern() -> re.Pattern:
    """Every non-spacing mark of the Basic Multilingual Plane as one character class, compiled on first use."""
    global _nonspacing_marks
    if _nonspacing_marks is None:
        marks = ''.join(
            chr(code) for code in range(0x10000) if unicodedata.category(chr(code)) == 'Mn'
        )
        _nonspacing_marks = re.compile(f'[{marks}]+')
    return _nonspacing_marks


def _drop_marks(text: str) -> str:
    decomposed = unicodedata.normalize('NFD', text)
    # Plain replaces handle Vietnamese about ten times faster than the pattern; most texts end here.
    for mark in _VIETNAMESE_MARKS:
        if mark in decomposed:
            decomposed = decomposed.replace(mark, '')
    decomposed = decomposed.replace('đ', 'd').replace('Đ', 'D')
    if decomposed.isascii():
        return decomposed
    decomposed = _mark_pattern().sub('', decomposed)
    if any(ord(ch) > 0xFFFF for ch in decomposed):
        # Past the BMP (emoji, rare scripts) the class above is blind: check each character.
        decomposed = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    return decomposed


def _is_contention(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return 'locked' in text or 'busy' in text


def _flag(value: Any) -> int:
    return 1 if value else 0


def _int_list(values: Iterable[Any] | None) -> list[int]:
    return [int(item) for item in values or []]


def _decoded(packed: Any, fallback: Any) -> Any:
    """JSON text decoded, or `fallback` when it is empty or not valid JSON."""
    if not packed:
        return fallback
    with contextlib.suppress(ValueError, TypeError):
        return json.loads(packed)
    return fallback


def _team_message_dict(row: sqlite3.Row) -> Record:
    message = dict(row)
    message['meta'] = _decoded(message.pop('meta_json', None), {})
    # Hash of the stored text: the dashboard sends it back as `seen_sha` with a reaction.
    message['content_sha'] = content_sha(message.get('content'))
    return message


def _newest_row(db: sqlite3.Connection, session_id: ChatId) -> sqlite3.Row | None:
    return db.execute(
        'SELECT id, role, content FROM messages WHERE session_id = ? ORDER BY ts DESC, id DESC LIMIT 1',
        [session_id],
    ).fetchone()


def _chat_message_dict(row: sqlite3.Row) -> Record:
    """A messages row as handed out: tool calls decoded, voice receipt decoded, and `content_sha` of the stored
    text, which the dashboard sends back as `seen_sha` with a reaction."""
    message = dict(row)
    if 'content' in message:
        message['content_sha'] = content_sha(message.get('content'))
    packed_calls = message.pop('tool_calls_json', None)
    if packed_calls:
        message['tool_calls'] = _decoded(packed_calls, None)
    voice = message.pop('voice_metadata', None)
    if voice:
        message['voice_metadata'] = json.loads(voice)
    return message


def _reaction_dict(row: sqlite3.Row) -> Record:
    reaction = dict(row)
    reaction['reasons'] = json.loads(reaction.pop('reasons_json', None) or '[]')
    reaction['stale'] = bool(reaction.get('stale'))
    reaction['message_id'] = int(reaction['message_id'])
    return reaction


def _reaction_state(row: sqlite3.Row | None) -> Record | None:
    if row is None:
        return None
    # Same key order as the `after` state written by _record_reaction_change.
    return {
        'value': row['value'],
        'reasons': json.loads(row['reasons_json'] or '[]'),
        'axis': row['axis'],
        'comment': row['comment'],
        'content_sha': row['content_sha'],
        'source_kind': row['source_kind'],
    }


def _log_dict(row: sqlite3.Row) -> Record:
    entry = dict(row)
    for column, name in (('prev_json', 'prev'), ('next_json', 'next')):
        packed = entry.get(column)
        entry[name] = json.loads(packed) if packed else None
    entry['effect_refs'] = json.loads(entry.get('effect_refs_json') or '{}')
    return entry


def _channel_exclusions(prefixes: Iterable[str]) -> tuple[list[str], list[str]]:
    prefixes = list(prefixes)
    return ['s.channel NOT LIKE ?'] * len(prefixes), [prefix + '%' for prefix in prefixes]


def _texts_with_tools(rows: Iterable[sqlite3.Row]) -> list[tuple]:
    return [(row[0], f'{row[1] or ""}\n{row[2] or ""}') for row in rows]


def _fold_for_search(text: str) -> str:
    """Text as search compares it: no Vietnamese accents (đ included), case ignored. "Việt" ~ "viet" ~ "VIỆT"."""
    plain = str(text or '')
    if not plain.isascii():
        plain = _drop_marks(plain)
    return plain.casefold()


def _fts_safe_query(query: str) -> str:
    """Remove what would make an FTS5 MATCH raise: an unpaired quote, and grouping or column characters."""
    cleaned = (query or '').strip()
    if not cleaned:
        return ''
    if cleaned.count('"') % 2:
        cleaned = cleaned.replace('"', '')
    return re.sub(r'[():^{}\[\]]', ' ', cleaned).strip()


class SessionStore:
    """Thread-safe SQLite conversation store: one writer connection behind a lock, one reader per thread."""

    # A write that finds the file busy is tried this many times in all, with a random pause between tries.
    _WRITE_ATTEMPTS = 12
    _BACKOFF_SECONDS = (0.020, 0.150)

    # Columns of a message as team chats read it (author, job, meta).
    _TEAM_FIELDS = 'id, role, content, ts, author_kind, author_ref, client_msg_id, reply_to, task_id, step_id, meta_json'
    # The voice receipt of a message as one JSON object, or NULL.
    _VOICE_FIELD = (
        "(SELECT json_object('utterance_id', utterance_id, 'message_id', message_id, "
        "'response_policy', response_policy, 'answer_requested', answer_requested, 'state', state) "
        'FROM voice_receipts WHERE message_id = messages.id) AS voice_metadata'
    )

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path: Path = Path(db_path)
        self._lock: threading.Lock = threading.Lock()
        self._fts_enabled: bool = False
        os.makedirs(self.db_path.parent, exist_ok=True)
        # An existing store is copied once before the author columns and before the reaction tables appear, so a
        # downgrade can restore it.
        team_migration.snapshot_once(self.db_path, 'messages', 'author_kind')
        team_migration.snapshot_before_table(
            self.db_path, 'messages', 'dm_reactions', DM_REACTION_SNAPSHOT_SUFFIX
        )
        # Shared with FastAPI's worker threads; a short busy timeout because _write retries by itself; and
        # autocommit mode, since transactions are opened explicitly.
        writer = sqlite3.connect(
            os.fspath(self.db_path), check_same_thread=False, timeout=1.0, isolation_level=None
        )
        writer.row_factory = sqlite3.Row
        self._conn: sqlite3.Connection = writer
        self._use_wal_journal()
        self._conn.execute('PRAGMA foreign_keys=ON')
        self._create_schema()
        # Per-thread readers exist only in WAL mode (_read_conn). They are held weakly: each belongs to its thread
        # and the GC closes it when the thread ends, where a plain list kept one open file per finished thread.
        self._wal: bool = self._journal_is_wal()
        self._rlocal: threading.local = threading.local()
        self._rconns: 'weakref.WeakSet[_ReaderConn]' = weakref.WeakSet()
        self._rconns_lock: threading.Lock = threading.Lock()
        self._closed: bool = False

    # ── setup ──

    def _use_wal_journal(self) -> None:
        # Some network disks refuse WAL: then the classic journal, if even that is allowed.
        for mode in ('WAL', 'DELETE'):
            with contextlib.suppress(sqlite3.OperationalError):
                self._conn.execute(f'PRAGMA journal_mode={mode}')
                if mode == 'WAL':
                    sqlite_tune.normal_if_wal(
                        self._conn
                    )  # no fsync per message, see sqlite_tune.py
                break

    def _install_search_index(self) -> bool:
        """Create the FTS5 mirror when this SQLite build has FTS5; False leaves search on LIKE."""
        probe = 'temp._fts5_probe'
        steps = (f'CREATE VIRTUAL TABLE {probe} USING fts5(x)', f'DROP TABLE {probe}')
        installed = False
        with contextlib.suppress(sqlite3.OperationalError):
            for step in steps:
                self._conn.execute(step)
            self._conn.executescript(_FTS_SQL)
            installed = True
        return installed

    def _table_columns(self, table: str) -> set:
        return {info[1] for info in self._conn.execute(f'PRAGMA table_info({table})').fetchall()}

    def _add_missing_columns(self) -> None:
        for table, wanted in _ADDED_COLUMNS.items():
            present = self._table_columns(table)
            for column, declaration in wanted:
                if column not in present:
                    self._conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {declaration}')
                    present.add(column)

    def _create_schema(self) -> None:
        db = self._conn
        with self._lock:
            db.executescript(_SCHEMA_SQL)
            subscription_context_store.migrate(db)
            # CREATE TABLE IF NOT EXISTS never adds a column to an older file.
            self._add_missing_columns()
            db.executescript(_SIDE_TABLES_SQL)
            for name, target, where in _INDEXES:
                db.execute(_index_statement(name, target, where))
            for name, target, where in _UNIQUE_INDEXES:
                db.execute(_index_statement(name, target, where, unique=True))
            fresh_read_marks = not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_read'"
            ).fetchone()
            db.execute(_READ_MARKS_SQL)
            if fresh_read_marks:
                # Chats from before read marks existed count as read, so the history does not light up at once.
                db.execute(
                    'INSERT OR IGNORE INTO session_read(session_id, read_at) '
                    'SELECT id, COALESCE(updated_at, 0) FROM sessions'
                )
            self._fts_enabled = self._install_search_index()

    # ── transactions and reads ──

    def _transaction(self, work: Callable[[sqlite3.Connection], Any]) -> Any:
        db = self._conn
        with self._lock:
            db.execute('BEGIN IMMEDIATE')
            committed = False
            try:
                outcome = work(db)
                db.commit()
                committed = True
            finally:
                if not committed:
                    with contextlib.suppress(Exception):
                        db.rollback()
            return outcome

    def _write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run `fn(connection)` in its own write transaction and return its result. A busy or locked file is
        retried after a short random pause; any other error, or the last failed attempt, is raised."""
        tries_left = self._WRITE_ATTEMPTS
        latest: Exception | None = None
        while tries_left > 0:
            tries_left -= 1
            try:
                return self._transaction(fn)
            except sqlite3.OperationalError as busy:
                if tries_left == 0 or not _is_contention(busy):
                    raise
                latest = busy
            pause = random.uniform(*self._BACKOFF_SECONDS)
            time.sleep(pause)
        raise latest or sqlite3.OperationalError('database is locked after retries')

    def _journal_is_wal(self) -> bool:
        mode = None
        if str(self.db_path) != ':memory:':
            with contextlib.suppress(sqlite3.Error):
                mode = self._conn.execute('PRAGMA journal_mode').fetchone()
        return bool(mode) and str(mode[0]).lower() == 'wal'

    def _read_conn(self) -> sqlite3.Connection | None:
        """This thread's own read-only connection, or None to read on the shared writer.

        Sharing the writer queued opening a chat behind every write in flight and every other read (measured: a
        30-message chat went from about 3 ms to 45 ms with two writers and a search running). WAL readers block
        nobody, so each thread gets one. Outside WAL (some network disks) a reader could collide with a writer's
        exclusive lock, so reads stay on the shared connection there."""
        if self._closed or not self._wal:
            return None
        reader = getattr(self._rlocal, 'conn', None)
        if reader is None:
            reader = self._open_reader()
            if reader is not None:
                self._rlocal.conn = reader
                with self._rconns_lock:
                    self._rconns.add(reader)
        return reader

    def _open_reader(self) -> _ReaderConn | None:
        opened = None
        with contextlib.suppress(sqlite3.Error):
            opened = sqlite3.connect(
                os.fspath(self.db_path),
                factory=_ReaderConn,
                isolation_level=None,
                timeout=5.0,
                check_same_thread=False,
            )
            opened.row_factory = sqlite3.Row
            opened.execute('PRAGMA query_only=ON')
        return opened

    def _read(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        reader = self._read_conn()
        if reader is not None:
            try:
                return reader.execute(sql, params).fetchall()
            except sqlite3.OperationalError as failure:
                # Contention, or a cached statement gone stale after a migration added a column: the shared
                # connection below always sees the current schema.
                if not _is_contention(failure) and 'no such' not in str(failure).lower():
                    raise
        with self._lock:
            cursor = self._conn.execute(sql, params)
            return cursor.fetchall()

    def _first(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        found = self._read(sql, params)
        return found[0] if found else None

    def _scalar(self, sql: str, params: Sequence[Any] = (), default: Any = 0) -> Any:
        row = self._first(sql, params)
        if row is None or row[0] is None:
            return default
        return row[0]

    @classmethod
    def _before_cursor(
        cls, where: str, params: Sequence[Any], cursor: tuple[float, int] | None
    ) -> tuple[str, list[Any]]:
        """Narrow `where` to the messages shown before the (ts, id) cursor. Display order is (ts, id), and a
        message logged late has a high id but a low ts, so the cursor must be the pair, never the id alone."""
        if not cursor:
            return where, list(params)
        edge = float(cursor[0])
        return f'{where} AND (ts < ? OR (ts = ? AND id < ?))', [*params, edge, edge, int(cursor[1])]

    def _changed(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run one write statement; how many rows it touched."""
        return self._write(lambda db: db.execute(sql, params).rowcount)

    # ── conversations ──

    def create_session(
        self,
        brain: str = 'brain',
        engine: str | None = None,
        model: str | None = None,
        title: str | None = None,
        session_id: ChatId | None = None,
        cli_session_id: str | None = None,
        codex_thread_id: str | None = None,
        channel: str = 'web',
    ) -> str:
        new_id = session_id or uuid.uuid4().hex
        stamp = time.time()
        row = (
            new_id,
            title,
            brain,
            engine,
            model,
            channel or 'web',
            cli_session_id,
            codex_thread_id,
            stamp,
            stamp,
        )
        self._write(
            lambda db: db.execute(
                'INSERT INTO sessions (id, title, brain, engine, model, channel, cli_session_id, '
                f'codex_thread_id, created_at, updated_at) VALUES ({_placeholders(len(row))}) '
                'ON CONFLICT(id) DO NOTHING',
                row,
            )
        )
        return new_id

    def get_or_create(
        self, session_id: ChatId | None, *, brain: str, engine: str, model: str | None
    ) -> str:
        """The conversation to use for a turn: `session_id` when it exists (its engine/model log updated),
        otherwise a new one (under `session_id` if one was given)."""
        if session_id and self.get_session(session_id):
            self._changed(
                'UPDATE sessions SET engine = ?, model = ?, updated_at = ? WHERE id = ?',
                (engine, model, time.time(), session_id),
            )
            return str(session_id)
        return self.create_session(brain=brain, engine=engine, model=model, session_id=session_id)

    def append_message(
        self,
        session_id: ChatId,
        role: str,
        content: str | None,
        tool_calls: Any = None,
        report: dict[str, str] | None = None,
        client_msg_id: str | None = None,
    ) -> int:
        """Store one message and return its id.

        `report` ({"key", "goal_id"}, Resonance M4): the message is a host report, and its receipt is written in
        the same transaction, so a stored report never lacks its receipt nor the other way round.
        `client_msg_id`: the dashboard's id for a typed message, so a resend after a dropped socket is recognised
        (message_by_client_id) instead of running the turn twice; unique per conversation."""
        if content is None or isinstance(content, str):
            body = content
        else:
            body = json.dumps(content, ensure_ascii=False)
        calls = json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None
        stamp = time.time()
        receipt = None
        if report and report.get('key') and report.get('goal_id'):
            receipt = (str(report['key']), str(report['goal_id']))

        def store(db):
            message_id = db.execute(
                'INSERT INTO messages (session_id, role, content, ts, tool_calls_json, client_msg_id) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (session_id, role, body, stamp, calls, client_msg_id or None),
            ).lastrowid
            # A person writing again brings an archived chat back, like a mail reply; Naota's own replies and
            # background reports leave it where it is.
            db.execute(
                'UPDATE sessions SET msg_count = msg_count + 1, updated_at = ?, '
                'archived = CASE WHEN ? THEN 0 ELSE archived END WHERE id = ?',
                (stamp, _flag(role == 'user'), session_id),
            )
            if receipt:
                db.execute(
                    'INSERT OR IGNORE INTO report_receipts (session_id, report_key, goal_id, message_id) '
                    'VALUES (?, ?, ?, ?)',
                    (session_id, receipt[0], receipt[1], message_id),
                )
            return message_id

        return self._write(store)

    # ── team chats ──

    def append_team_message(
        self,
        session_id: ChatId,
        role: str,
        content: str,
        *,
        author_kind: str,
        author_ref: str = '',
        client_msg_id: str | None = None,
        reply_to: int | None = None,
        task_id: str | None = None,
        step_id: str | None = None,
        meta: Record | None = None,
    ) -> tuple[int, bool]:
        """Store one team message with its author; returns (message id, created). The same `client_msg_id` in the
        same chat (a resend, a double click) returns the earlier message and adds nothing: no job, no turn."""
        if author_kind not in ('owner', 'agent', 'system'):
            raise ValueError('author_kind không hợp lệ')
        stamp = time.time()
        meta_text = json.dumps(meta, ensure_ascii=False) if meta else None

        def store(db):
            if client_msg_id:
                earlier = db.execute(
                    'SELECT id FROM messages WHERE session_id = ? AND client_msg_id = ?',
                    (session_id, client_msg_id),
                ).fetchone()
                if earlier is not None:
                    return int(earlier[0]), False
            values = (
                session_id,
                role,
                content,
                stamp,
                author_kind,
                author_ref or '',
                client_msg_id,
                reply_to,
                task_id,
                step_id,
                meta_text,
            )
            new_id = db.execute(
                'INSERT INTO messages (session_id, role, content, ts, author_kind, author_ref, client_msg_id, '
                f'reply_to, task_id, step_id, meta_json) VALUES ({_placeholders(len(values))})',
                values,
            ).lastrowid
            db.execute(
                'UPDATE sessions SET msg_count = msg_count + 1, updated_at = ? WHERE id = ?',
                (stamp, session_id),
            )
            return int(new_id), True

        return self._write(store)

    def _team_select(self, where: str, params: Sequence[Any], tail: str = '') -> list[sqlite3.Row]:
        return self._read(f'SELECT {self._TEAM_FIELDS} FROM messages WHERE {where}{tail}', params)

    def get_team_messages_page(
        self, session_id: ChatId, limit: int = 30, before: tuple[float, int] | None = None
    ) -> Record:
        """A page of a team chat counted back from the end, with authors; `before` is the (ts, id) cursor of
        get_messages_page."""
        size = max(1, min(int(limit), 200))
        where, params = self._before_cursor('session_id = ?', [session_id], before)
        rows = self._team_select(where, params + [size + 1], ' ORDER BY ts DESC, id DESC LIMIT ?')
        page = [_team_message_dict(row) for row in rows[:size]]
        page.reverse()
        return {'messages': page, 'has_more': len(rows) > size}

    def team_messages_after(
        self, session_id: ChatId, after_id: int, limit: int = 20
    ) -> list[Record]:
        """Team messages newer than `after_id` (what arrived since an agent's last turn): the `limit` most recent
        of them, oldest first."""
        rows = self._team_select(
            'session_id = ? AND id > ?',
            (session_id, int(after_id), max(1, int(limit))),
            ' ORDER BY id DESC LIMIT ?',
        )
        return [_team_message_dict(row) for row in reversed(rows)]

    def team_message(self, session_id: ChatId, message_id: int) -> Record | None:
        rows = self._team_select('session_id = ? AND id = ?', (session_id, int(message_id)))
        return _team_message_dict(rows[0]) if rows else None

    def team_unread(self, session_id: ChatId, since_ts: float, cap: int = 99) -> dict[str, int]:
        """Unread messages of a team chat: assistant and system messages after `since_ts` (at most `cap`), and
        `at`, how many of those call on the owner (meta.asks_owner), for the @ mark of the team list."""
        row = self._first(
            'SELECT COUNT(*), COALESCE(SUM(meta_json LIKE \'%"asks_owner": true%\'), 0) FROM ('
            'SELECT meta_json FROM messages WHERE session_id = ? AND ts > ? '
            "AND author_kind <> 'owner' ORDER BY ts DESC LIMIT ?)",
            (session_id, float(since_ts or 0), max(1, int(cap))),
        )
        if row is None:
            return {'n': 0, 'at': 0}
        return {'n': int(row[0] or 0), 'at': int(row[1] or 0)}

    def team_message_count(self, session_id: ChatId) -> int:
        """How many messages a team chat holds (for the summary of its older part)."""
        return int(
            self._scalar('SELECT COUNT(*) FROM messages WHERE session_id = ?', (session_id,))
        )

    fold_text = staticmethod(_fold_for_search)

    def _scan_newest_first(self, session_id: ChatId, budget: int, batch: int):
        """Yield (id, text) of a chat from newest to oldest in small batches, at most `budget` messages. Each read
        holds the shared lock only briefly, so a long search does not stall other chats, and the walk follows
        the (session_id, ts) index instead of sorting the whole chat per batch."""
        cursor: tuple[float, int] | None = None
        seen = 0
        while seen < budget:
            size = max(1, min(int(batch), int(budget) - seen))
            where, params = self._before_cursor('session_id = ?', [session_id], cursor)
            records = self._read(
                f'SELECT id, content, ts FROM messages WHERE {where} ORDER BY ts DESC, id DESC LIMIT ?',
                params + [size],
            )
            if not records:
                return
            for row in records:
                yield int(row[0]), row[1] or ''
            seen += len(records)
            cursor = (float(records[-1][2]), int(records[-1][0]))

    def team_search(
        self,
        session_id: ChatId,
        query: str,
        limit: int = 50,
        scan_max: int = 20000,
        batch: int = 2000,
    ) -> list[Record]:
        """Search one team chat: every word of `query` must appear, ignoring case and accents; newest first, at
        most `limit` hits. Filtered in Python because SQLite's LIKE ignores case for ASCII only; whole messages are
        loaded only for the hits."""
        terms = _fold_for_search(query).split()
        if not terms:
            return []
        wanted = max(1, min(int(limit), 200))
        found: list[int] = []
        for message_id, text in self._scan_newest_first(session_id, scan_max, batch):
            folded = _fold_for_search(text)
            if all(term in folded for term in terms):
                found.append(message_id)
                if len(found) >= wanted:
                    break
        hits = (self.team_message(session_id, message_id) for message_id in found)
        return [hit for hit in hits if hit]

    def last_message_id_by(self, session_id: ChatId, author_ref: str) -> int:
        """Id of the newest message `author_ref` (an agent key) wrote in a team chat, 0 if none: the team context
        block takes what came after it."""
        return int(
            self._scalar(
                'SELECT MAX(id) FROM messages WHERE session_id = ? AND author_ref = ?',
                (session_id, str(author_ref or '')),
            )
        )

    def team_messages_of_task(
        self, session_id: ChatId, task_id: str, limit: int = 200
    ) -> list[Record]:
        """Messages of one team job (the chat filtered to a job, the job's detail), oldest first."""
        rows = self._team_select(
            'session_id = ? AND task_id = ?',
            (session_id, str(task_id), max(1, min(int(limit), 500))),
            ' ORDER BY id DESC LIMIT ?',
        )
        return [_team_message_dict(row) for row in reversed(rows)]

    def team_decisions(self, session_id: ChatId, limit: int = 20) -> list[Record]:
        """Messages the owner pinned as decisions (the decision log), oldest first, the `limit` latest."""
        # The LIKE pattern is written inline, not bound, so SQLite can use the partial decision index.
        rows = self._team_select(
            f"session_id = ? AND meta_json LIKE '{TEAM_DECISION_LIKE}'",
            (session_id, max(1, int(limit))),
            ' ORDER BY id DESC LIMIT ?',
        )
        decisions = [_team_message_dict(row) for row in reversed(rows)]
        return [item for item in decisions if item['meta'].get('decision') is True]

    def update_team_message_meta(self, session_id: ChatId, message_id: int, patch: Record) -> bool:
        """Merge `patch` into one team message's meta (for example the "job result" label when a job ends)."""
        key = (session_id, int(message_id))

        def merge(db):
            row = db.execute(
                'SELECT meta_json FROM messages WHERE session_id = ? AND id = ?', key
            ).fetchone()
            if row is not None:
                merged = {**_decoded(row[0], {}), **(patch or {})}
                db.execute(
                    'UPDATE messages SET meta_json = ? WHERE session_id = ? AND id = ?',
                    (json.dumps(merged, ensure_ascii=False), *key),
                )
            return row is not None

        return self._write(merge)

    def set_message_reply(self, session_id: ChatId, message_id: int, reply_to: int | None) -> bool:
        """Point a message at the one it answers (a reviewed private reply answering the message reacted to)."""
        target = None if reply_to is None else int(reply_to)
        touched = self._changed(
            'UPDATE messages SET reply_to = ? WHERE session_id = ? AND id = ?',
            (target, session_id, int(message_id)),
        )
        return touched == 1

    def message_by_client_id(self, session_id: ChatId, client_msg_id: str) -> Record | None:
        rows = self._team_select(
            'session_id = ? AND client_msg_id = ?', (session_id, str(client_msg_id))
        )
        return _team_message_dict(rows[0]) if rows else None

    # ── report receipts (Resonance) ──

    def report_receipt(self, session_id: ChatId, report_key: str, goal_id: str) -> Record | None:
        """The host report stored for this key and goal (with its text, to compare the card block), or None.
        Looked up by primary key, however deep the conversation."""
        row = self._first(
            'SELECT m.id AS id, m.role AS role, m.content AS content '
            'FROM report_receipts r JOIN messages m ON m.id = r.message_id '
            'WHERE r.session_id = ? AND r.report_key = ? AND r.goal_id = ?',
            (session_id, str(report_key), str(goal_id)),
        )
        return dict(row) if row else None

    def report_receipt_by_message(self, session_id: ChatId, message_id: int) -> Record | None:
        """The receipt of one message (reactions are accepted only on host reports). A deleted message takes its
        receipt with it (ON DELETE CASCADE), and the answer is None."""
        row = self._first(
            'SELECT m.id AS id, m.role AS role, m.content AS content, r.report_key AS report_key, '
            'r.goal_id AS goal_id FROM report_receipts r JOIN messages m ON m.id = r.message_id '
            'WHERE r.session_id = ? AND r.message_id = ?',
            (session_id, int(message_id)),
        )
        return dict(row) if row else None

    def report_receipts_for(self, report_key: str, goal_id: str) -> list[Record]:
        """Every receipt of a report key and goal, for a page that does not know the conversation. An
        `outbox:<id>` key goes to one conversation, so there is normally exactly one."""
        listed = self._read(
            'SELECT r.session_id AS session_id, r.message_id AS message_id FROM report_receipts r '
            'WHERE r.report_key = ? AND r.goal_id = ?',
            (str(report_key), str(goal_id)),
        )
        return [dict(row) for row in listed]

    def get_session(self, session_id: ChatId) -> Record | None:
        row = self._first(
            'SELECT s.*, '
            'COALESCE(c.input_tokens, 0) AS last_context_input_tokens, '
            "COALESCE(c.provider, '') AS last_context_provider, "
            'p.pinned_reasoning AS pinned_reasoning, p.pinned_by_owner AS pinned_by_owner '
            'FROM sessions s '
            'LEFT JOIN subscription_request_context c ON c.session_id = s.id '
            'LEFT JOIN session_prefs p ON p.session_id = s.id '
            'WHERE s.id = ?',
            [session_id],
        )
        return dict(row) if row else None

    # ── editing the end of a conversation ──

    def pop_last_message(self, session_id: ChatId, role: str, content: str | None = None) -> bool:
        """Delete the conversation's last message when it has this role (and this text, when given).

        Used when a turn that hit a usage limit is run again: the "out of turns" notice was stored so a reload
        shows it, but left between the question and the real answer it makes an API engine see a conversation
        ending on the assistant, with nothing to answer. Checking the text avoids removing a real answer."""

        def drop(db):
            last = _newest_row(db, session_id)
            if last is None or last['role'] != role:
                return False
            if content is not None and (last['content'] or '') != content:
                return False
            db.execute('DELETE FROM messages WHERE id = ?', (last['id'],))
            db.execute(
                'UPDATE sessions SET msg_count = MAX(0, msg_count - 1) WHERE id = ?', (session_id,)
            )
            return True

        return bool(self._write(drop))

    def replace_last_message(
        self, session_id: ChatId, role: str, content: str, expected_content: str | None = None
    ) -> bool:
        """Replace the text of the conversation's last message when it has this role; True when replaced.

        A spoken turn is stored as heard, then the voice brain restates it (NAOTA_NGHE). The restated text is what
        Naota answered, what the chat shows after a reload and what self-learning reads, so it replaces the raw
        one. The FTS update trigger keeps search in step."""

        def swap(db):
            last = _newest_row(db, session_id)
            if last is None or last['role'] != role:
                return False
            if expected_content is not None and last['content'] != expected_content:
                return False
            db.execute('UPDATE messages SET content = ? WHERE id = ?', (content, last['id']))
            return True

        return bool(self._write(swap))

    def rewind_from(self, session_id: ChatId, message_id: int) -> int:
        """Delete user message `message_id` and everything shown after it (order ts, id); how many went. 0 when it
        is not a user message of this conversation. The chat's Rewind button; the caller also drops the engines'
        native threads, which still hold the removed turns."""
        target = int(message_id)

        def cut(db):
            anchor = db.execute(
                'SELECT ts, role FROM messages WHERE id = ? AND session_id = ?',
                (target, session_id),
            ).fetchone()
            if anchor is None or anchor['role'] != 'user':
                return 0
            when = float(anchor['ts'])
            removed = db.execute(
                'DELETE FROM messages WHERE session_id = ? AND (ts > ? OR (ts = ? AND id >= ?))',
                (session_id, when, when, target),
            ).rowcount
            db.execute(
                'UPDATE sessions SET updated_at = ?, '
                'msg_count = (SELECT COUNT(*) FROM messages WHERE session_id = ?) WHERE id = ?',
                (time.time(), session_id, session_id),
            )
            return int(removed or 0)

        return int(self._write(cut) or 0)

    # ── reactions on private replies ──

    def message_row(self, session_id: ChatId, message_id: int) -> Record | None:
        """(id, session_id, role, content, ts) of one message, None unless it belongs to this conversation."""
        row = self._first(
            'SELECT id, session_id, role, content, ts FROM messages WHERE id = ? AND session_id = ?',
            (int(message_id), session_id),
        )
        return dict(row) if row else None

    def messages_by_ids(self, ids: list[int]) -> dict[int, Record]:
        wanted = _int_list(ids)
        if not wanted:
            return {}
        matches = self._read(
            f'SELECT id, session_id, role, content, ts FROM messages WHERE id IN ({_placeholders(len(wanted))})',
            wanted,
        )
        return {int(row['id']): dict(row) for row in matches}

    # Columns written by set_dm_reaction; the first three are the key, created_at is kept on update.
    _REACTION_COLUMNS = (
        'session_id',
        'message_id',
        'reactor',
        'source_kind',
        'agent_key',
        'agent_config_version',
        'value',
        'reasons_json',
        'axis',
        'comment',
        'content_sha',
        'seen_sha',
        'stale',
        'goal_id',
        'revision',
        'log_id',
        'status',
        'status_reason',
        'created_at',
        'updated_at',
    )
    _REACTION_KEY = 'session_id = ? AND message_id = ? AND reactor = ?'

    @classmethod
    def _reaction_upsert_sql(cls) -> str:
        fixed = {'session_id', 'message_id', 'reactor', 'created_at'}
        changes = ', '.join(
            f'{col} = excluded.{col}' for col in cls._REACTION_COLUMNS if col not in fixed
        )
        return (
            f'INSERT INTO dm_reactions ({", ".join(cls._REACTION_COLUMNS)}) '
            f'VALUES ({_placeholders(len(cls._REACTION_COLUMNS))}) '
            f'ON CONFLICT(session_id, message_id, reactor) DO UPDATE SET {changes}'
        )

    def set_dm_reaction(
        self,
        session_id: ChatId,
        message_id: int,
        *,
        value: Any,
        reasons: Any = None,
        axis: Any = '',
        comment: Any = '',
        nonce: Any = '',
        seen_sha: str | None = None,
        agent_key: str = '',
        agent_config_version: int = 0,
        goal_id: str = '',
        reactor: str = 'owner',
        source_kind: str = 'owner',
        effect_state: str = 'pending',
        status: str = 'received',
        status_reason: str = '',
    ) -> Record:
        """Set the whole reaction of `reactor` on one message of a private chat. Returns {"state": the reaction
        row, or None once everything was taken back, "log_id", "replayed"}.

        Rules: the message must be in this conversation (404). The owner reacts to answers; the chat's assistant
        (`agent:<key>`) only to the owner's messages (409 otherwise). `content_sha` is computed on the stored
        text and a different `seen_sha` marks the reaction stale without refusing it. A `nonce` seen before on the
        same message and reactor changes nothing and returns the current state; on another message it is a 409.
        Each change adds a dm_reaction_log row (before, after, `effect_state`) for the feedback projector."""
        try:
            clean = RV.normalize(value, reasons, axis, comment, nonce)
        except RV.ReactionInputError as ex:
            raise DmReactionError(400, ex.vi, ex.en)
        if source_kind not in RV.SOURCE_KINDS:
            raise DmReactionError(400, 'nguồn phản hồi không hợp lệ')
        target = int(message_id)
        seen = str(seen_sha).strip()[:128] if seen_sha else None
        key = (session_id, target, reactor)
        reacts_to = 'user' if str(reactor).startswith('agent:') else 'assistant'

        def apply(db):
            message = db.execute(
                'SELECT role, content FROM messages WHERE id = ? AND session_id = ?',
                (target, session_id),
            ).fetchone()
            if message is None:
                raise DmReactionError(
                    404, 'không có tin này trong phiên', 'no such message in this session'
                )
            if message['role'] != reacts_to:
                raise DmReactionError(
                    409, 'chỉ câu trả lời mới nhận reaction', 'only replies take reactions'
                )
            digest = content_sha(message['content'])
            earlier = db.execute(
                'SELECT id, session_id, message_id, reactor FROM dm_reaction_log WHERE nonce = ?',
                (clean['nonce'],),
            ).fetchone()
            if earlier is not None:
                if (earlier['session_id'], int(earlier['message_id']), earlier['reactor']) != key:
                    raise DmReactionError(
                        409,
                        'nonce đã dùng cho một tin khác',
                        'this nonce was used for another message',
                    )
                log_id = int(earlier['id'])
            else:
                log_id = self._record_reaction_change(
                    db,
                    key,
                    clean,
                    digest,
                    seen,
                    agent_key=agent_key,
                    agent_config_version=agent_config_version,
                    goal_id=goal_id,
                    source_kind=source_kind,
                    effect_state=effect_state,
                    status=status,
                    status_reason=status_reason,
                )
            current = db.execute(
                f'SELECT * FROM dm_reactions WHERE {self._REACTION_KEY}', key
            ).fetchone()
            return {
                'state': _reaction_dict(current) if current else None,
                'log_id': log_id,
                'replayed': earlier is not None,
            }

        return self._write(apply)

    def _record_reaction_change(self, db, key, clean, digest, seen, **extra) -> int:
        """Log one change of a reaction and store (or remove) the reaction itself; returns the log id."""
        stamp = time.time()
        before = db.execute(
            f'SELECT * FROM dm_reactions WHERE {self._REACTION_KEY}', key
        ).fetchone()
        if RV.is_empty(clean):
            after = None
        else:
            after = {
                'value': clean['value'],
                'reasons': clean['reasons'],
                'axis': clean['axis'],
                'comment': clean['comment'],
                'content_sha': digest,
                'source_kind': extra['source_kind'],
            }

        def as_json(state):
            return None if state is None else json.dumps(state, ensure_ascii=False)

        log_id = int(
            db.execute(
                'INSERT INTO dm_reaction_log (session_id, message_id, reactor, agent_key, goal_id, source_kind, '
                'prev_json, next_json, nonce, effect_state, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (
                    *key,
                    extra['agent_key'] or '',
                    extra['goal_id'] or '',
                    extra['source_kind'],
                    as_json(_reaction_state(before)),
                    as_json(after),
                    clean['nonce'],
                    extra['effect_state'],
                    stamp,
                ),
            ).lastrowid
        )
        if after is None:
            db.execute(f'DELETE FROM dm_reactions WHERE {self._REACTION_KEY}', key)
            return log_id
        revision = int(
            db.execute(
                f'SELECT COUNT(*) FROM dm_reaction_log WHERE {self._REACTION_KEY}', key
            ).fetchone()[0]
        )
        row = {
            'session_id': key[0],
            'message_id': key[1],
            'reactor': key[2],
            'source_kind': extra['source_kind'],
            'agent_key': extra['agent_key'] or '',
            'agent_config_version': int(extra['agent_config_version'] or 0),
            'value': clean['value'],
            'reasons_json': json.dumps(clean['reasons'], ensure_ascii=False),
            'axis': clean['axis'],
            'comment': clean['comment'],
            'content_sha': digest,
            'seen_sha': seen,
            'stale': _flag(seen and seen != digest),
            'goal_id': extra['goal_id'] or '',
            'revision': revision,
            'log_id': log_id,
            'status': extra['status'],
            'status_reason': extra['status_reason'],
            'created_at': stamp,
            'updated_at': stamp,
        }
        db.execute(self._reaction_upsert_sql(), tuple(row[col] for col in self._REACTION_COLUMNS))
        return log_id

    def dm_agent_reactions_for(
        self, session_id: ChatId, message_ids: list[int]
    ) -> dict[int, list[Record]]:
        """{message_id: [reaction]}: what the chat's assistant put on the owner's messages (reactor agent:...)."""
        wanted = _int_list(message_ids)
        if not wanted:
            return {}
        grouped: dict[int, list[Record]] = {}
        fetched = self._read(
            "SELECT * FROM dm_reactions WHERE session_id = ? AND reactor LIKE 'agent:%' "
            f'AND message_id IN ({_placeholders(len(wanted))}) ORDER BY updated_at',
            [session_id, *wanted],
        )
        for row in fetched:
            grouped.setdefault(int(row['message_id']), []).append(_reaction_dict(row))
        return grouped

    def last_user_message_id(self, session_id: ChatId, before_id: int | None = None) -> int | None:
        """The newest message id the owner wrote in this chat, optionally below `before_id`; None if there is none."""
        sql = "SELECT MAX(id) FROM messages WHERE session_id = ? AND role = 'user'"
        params: list[Any] = [session_id]
        if before_id:
            sql += ' AND id < ?'
            params.append(int(before_id))
        newest = self._scalar(sql, params, default=None)
        return None if newest is None else int(newest)

    def dm_nonce_owner(self, nonce: str) -> tuple[str, int, str] | None:
        """(session_id, message_id, reactor) that already used `nonce`, or None. The route checks a resend
        before it looks up the author."""
        row = self._first(
            'SELECT session_id, message_id, reactor FROM dm_reaction_log WHERE nonce = ?',
            (str(nonce or '').strip(),),
        )
        if row is None:
            return None
        return row['session_id'], int(row['message_id']), row['reactor']

    def _log_rows(
        self, where: str, params: Sequence[Any], tail: str = ' ORDER BY id'
    ) -> list[Record]:
        return [
            _log_dict(row)
            for row in self._read(f'SELECT * FROM dm_reaction_log WHERE {where}{tail}', params)
        ]

    def pending_author_dm_logs(self, limit: int = 200) -> list[Record]:
        """Log rows still waiting for their author (`pending_author`: the resonance store failed at reaction time)."""
        return self._log_rows(
            "effect_state = 'pending_author'", (int(limit),), ' ORDER BY id LIMIT ?'
        )

    def set_dm_reaction_author(
        self, log_id: int, agent_key: str, agent_config_version: int = 0
    ) -> None:
        """Attach the author found for a `pending_author` row (and to the reaction, if it is still at that change),
        then hand the row back to the projector as `pending`."""
        entry_id = int(log_id)

        def attach(db):
            entry = db.execute(
                "SELECT * FROM dm_reaction_log WHERE id = ? AND effect_state = 'pending_author'",
                (entry_id,),
            ).fetchone()
            if entry is None:
                return
            db.execute(
                "UPDATE dm_reaction_log SET agent_key = ?, effect_state = 'pending' WHERE id = ?",
                (agent_key or '', entry_id),
            )
            db.execute(
                'UPDATE dm_reactions SET agent_key = ?, agent_config_version = ? '
                f'WHERE {self._REACTION_KEY} AND log_id = ?',
                (
                    agent_key or '',
                    int(agent_config_version or 0),
                    entry['session_id'],
                    int(entry['message_id']),
                    entry['reactor'],
                    entry_id,
                ),
            )

        self._write(attach)

    def dm_reaction_of(
        self, session_id: ChatId, message_id: int, reactor: str = 'owner'
    ) -> Record | None:
        row = self._first(
            f'SELECT * FROM dm_reactions WHERE {self._REACTION_KEY}',
            (session_id, int(message_id), reactor),
        )
        return _reaction_dict(row) if row else None

    def dm_reactions_for(
        self, session_id: ChatId, message_ids: list[int], reactor: str = 'owner'
    ) -> dict[int, Record]:
        """{message_id: reaction} of `reactor` over a page of messages, in one read."""
        wanted = _int_list(message_ids)
        if not wanted:
            return {}
        hits_found = self._read(
            'SELECT * FROM dm_reactions WHERE session_id = ? AND reactor = ? '
            f'AND message_id IN ({_placeholders(len(wanted))})',
            [session_id, reactor, *wanted],
        )
        return {int(row['message_id']): _reaction_dict(row) for row in hits_found}

    # ── pinned messages (a chat's table of contents) ──

    def set_message_pinned(
        self, session_id: ChatId, message_id: int, pinned: bool, top: bool = False
    ) -> bool:
        """Pin or unpin one message; False when the message is not in that chat. `top` ("Move to top" on the pin
        bar) gives an already pinned message the newest pin time so it leads the bar."""
        target = int(message_id)
        if self.message_row(session_id, target) is None:
            return False
        if not pinned:
            self._changed(
                'DELETE FROM message_pins WHERE session_id = ? AND message_id = ?',
                (session_id, target),
            )
            return True

        def pin(db):
            db.execute(
                'INSERT OR IGNORE INTO message_pins (session_id, message_id, created_at) VALUES (?, ?, ?)',
                (session_id, target, time.time()),
            )
            if top:
                db.execute(
                    'UPDATE message_pins SET created_at = ? WHERE session_id = ? AND message_id = ?',
                    (time.time(), session_id, target),
                )

        self._write(pin)
        return True

    def pinned_messages(
        self, session_id: ChatId, limit: int = 100, text_max: int = 600
    ) -> list[Record]:
        """Pinned messages for the bar above the chat, newest pin first: id, role, start of the text, its time and
        when it was pinned."""
        result_rows = self._read(
            'SELECT m.id, m.role, substr(m.content, 1, ?) AS content, m.ts, p.created_at '
            'FROM message_pins p JOIN messages m ON m.id = p.message_id AND m.session_id = p.session_id '
            'WHERE p.session_id = ? ORDER BY p.created_at DESC, m.id DESC LIMIT ?',
            (int(text_max), session_id, int(limit)),
        )
        return [
            {
                'message_id': int(row['id']),
                'role': row['role'],
                'text': row['content'] or '',
                'ts': row['ts'],
                'pinned_at': row['created_at'],
            }
            for row in result_rows
        ]

    def pinned_message_ids(self, session_id: ChatId, message_ids: list[int]) -> set:
        """Which of `message_ids` are pinned in this chat, in one read."""
        wanted = _int_list(message_ids)
        if not wanted:
            return set()
        records = self._read(
            'SELECT message_id FROM message_pins WHERE session_id = ? '
            f'AND message_id IN ({_placeholders(len(wanted))})',
            [session_id, *wanted],
        )
        return {int(row['message_id']) for row in records}

    # ── reaction change log ──

    def dm_reaction_log(self, session_id: ChatId, message_id: int) -> list[Record]:
        return self._log_rows('session_id = ? AND message_id = ?', (session_id, int(message_id)))

    def dm_reaction_log_row(self, log_id: int) -> Record | None:
        found = self._log_rows('id = ?', (int(log_id),), '')
        return found[0] if found else None

    def pending_dm_reaction_logs(self, limit: int = 200) -> list[Record]:
        return self._log_rows("effect_state = 'pending'", (int(limit),), ' ORDER BY id LIMIT ?')

    def dm_pair_logs(self, session_id: ChatId, message_id: int, reactor: str) -> list[Record]:
        return self._log_rows(self._REACTION_KEY, (session_id, int(message_id), reactor))

    def mark_dm_reaction_effects(
        self, log_ids: list[int], state: str, refs: Record | None = None
    ) -> None:
        wanted = _int_list(log_ids)
        if not wanted:
            return
        packed = None if refs is None else json.dumps(refs, ensure_ascii=False, sort_keys=True)
        self._changed(
            'UPDATE dm_reaction_log SET effect_state = ?, effect_refs_json = COALESCE(?, effect_refs_json) '
            f'WHERE id IN ({_placeholders(len(wanted))})',
            [state, packed, *wanted],
        )

    def set_dm_reaction_status(
        self,
        session_id: ChatId,
        message_id: int,
        reactor: str,
        log_id: int | None,
        status: str,
        reason: str = '',
    ) -> Record | None:
        """The host records the displayed status (projector, review turn), only while the reaction is still at
        change `log_id`."""
        if status not in RV.STATUSES:
            raise DmReactionError(400, 'trạng thái reaction không hợp lệ')
        key = (session_id, int(message_id), reactor)
        sql = f'UPDATE dm_reactions SET status = ?, status_reason = ? WHERE {self._REACTION_KEY}'
        params: list[Any] = [status, str(reason or '')[:300], *key]
        if log_id is not None:
            sql += ' AND log_id = ?'
            params.append(int(log_id))

        def mark(db):
            if db.execute(sql, params).rowcount != 1:
                return None
            row = db.execute(
                f'SELECT * FROM dm_reactions WHERE {self._REACTION_KEY}', key
            ).fetchone()
            return _reaction_dict(row) if row else None

        return self._write(mark)

    def _open_reactions(self, columns: str, statuses, limit: int) -> list[sqlite3.Row]:
        wanted = [str(item) for item in statuses or []]
        if not wanted:
            return []
        return self._read(
            f'SELECT {columns} FROM dm_reactions WHERE log_id IS NOT NULL '
            f'AND status IN ({_placeholders(len(wanted))}) ORDER BY updated_at LIMIT ?',
            [*wanted, int(limit)],
        )

    def dm_open_reaction_logs(self, statuses, limit: int = 200) -> list[int]:
        """Change ids (`log_id`) of the reactions now in one of `statuses` (the projector writes status back)."""
        return [int(row['log_id']) for row in self._open_reactions('log_id', statuses, limit)]

    def dm_open_reaction_rows(self, statuses, limit: int = 200) -> list[Record]:
        """Like dm_open_reaction_logs, but the whole reactions, for the projector's batch reconciliation."""
        return [_reaction_dict(row) for row in self._open_reactions('*', statuses, limit)]

    def dm_reaction_log_rows(self, log_ids: list[int]) -> dict[int, Record]:
        """{log_id: log row} for many ids in one read."""
        wanted = sorted(set(_int_list(log_ids)))
        if not wanted:
            return {}
        entries = self._log_rows(f'id IN ({_placeholders(len(wanted))})', wanted, '')
        return {int(entry['id']): entry for entry in entries}

    def recent_dm_feedback(
        self, agent_key: str, since: float, limit: int = 15, reactor: str = 'owner'
    ) -> list[Record]:
        """Live reactions of `reactor` on answers by agent `agent_key` in private chats (all its `agent:<slug>`
        chats together, context `dm:<agent_key>`), newest first."""
        if not agent_key:
            return []
        listed = self._read(
            'SELECT * FROM dm_reactions WHERE agent_key = ? AND reactor = ? AND updated_at >= ? '
            'ORDER BY updated_at DESC, message_id DESC LIMIT ?',
            (agent_key, reactor, float(since), int(limit)),
        )
        return [_reaction_dict(row) for row in listed]

    def _set_dm_reaction_time(self, session_id: ChatId, message_id: int, ts: float) -> None:
        """Tests only: move a reaction's update time back."""
        self._changed(
            'UPDATE dm_reactions SET updated_at = ? WHERE session_id = ? AND message_id = ?',
            (float(ts), session_id, int(message_id)),
        )

    # ── reading conversations ──

    def get_messages(self, session_id: ChatId) -> list[Record]:
        matches = self._read(
            f'SELECT id, role, content, ts, tool_calls_json, {self._VOICE_FIELD} '
            'FROM messages WHERE session_id = ? ORDER BY ts, id',
            [session_id],
        )
        return [_chat_message_dict(row) for row in matches]

    def messages_fingerprint(
        self, session_id: ChatId, upto_id: int | None = None
    ) -> tuple[int, int, int, int]:
        """(message count, highest id, id of the newest message, CRC of its text) of a conversation, or of its
        messages up to `upto_id`. Lets a reader (session_assets_scan.py) tell whether anything changed without
        loading the messages: two index lookups and one message, however long the chat.

        It sees every change this store makes today: append and rewind move the count or the highest id, a delete
        moves the count, and the only in-place edit (replace_last_message) changes the newest message. A NEW method
        rewriting an older message's text must show up here, or those readers go stale."""
        scope, params = 'session_id = ?', [session_id]
        if upto_id is not None:
            scope += ' AND id <= ?'
            params.append(int(upto_id))
        totals = self._first(
            f'SELECT COUNT(*), COALESCE(MAX(id), 0) FROM messages WHERE {scope}', params
        )
        count, highest = (int(totals[0] or 0), int(totals[1] or 0)) if totals else (0, 0)
        newest = self._first(
            f'SELECT id, content FROM messages WHERE {scope} ORDER BY ts DESC, id DESC LIMIT 1',
            params,
        )
        if newest is None:
            return (count, highest, 0, 0)
        checksum = zlib.crc32(str(newest[1] or '').encode('utf-8', 'replace'))
        return (count, highest, int(newest[0]), checksum)

    def messages_after(self, session_id: ChatId, after_id: int = 0) -> list[sqlite3.Row]:
        """(id, role, content, ts) rows of every message whose id is above `after_id`, in display order."""
        return self._read(
            'SELECT id, role, content, ts FROM messages WHERE session_id = ? AND id > ? ORDER BY ts, id',
            (session_id, int(after_id or 0)),
        )

    def count_messages(self, session_id: ChatId) -> int:
        return int(
            self._scalar('SELECT COUNT(*) AS n FROM messages WHERE session_id = ?', (session_id,))
        )

    def get_messages_page(
        self,
        session_id: ChatId,
        limit: int = 30,
        before: tuple[float, int] | None = None,
        with_tools: bool = True,
    ) -> Record:
        """One page of a conversation counted back from its end, for a chat view that loads as it scrolls.

        `before` is the (ts, id) of the oldest message on screen; the next page is what comes before it. The page
        is returned oldest first with `has_more` saying whether older messages remain (one extra row is fetched
        instead of counting the table).

        `with_tools=False` leaves the stored tool calls out (the chat view never shows them, and on chats whose
        tools read files or pages they were about 70% of the payload): the column is not read and no message
        carries a `tool_calls` key."""
        size = max(1, int(limit))
        fields = (
            'id, role, content, ts, '
            + ('tool_calls_json, ' if with_tools else '')
            + self._VOICE_FIELD
        )
        where, params = self._before_cursor('session_id = ?', [session_id], before)
        fetched = self._read(
            f'SELECT {fields} FROM messages WHERE {where} ORDER BY ts DESC, id DESC LIMIT ?',
            [*params, size + 1],
        )
        page = [_chat_message_dict(row) for row in fetched[:size]]
        page.reverse()
        return {'messages': page, 'has_more': len(fetched) > size}

    # ── the history list ──

    def list_sessions(
        self,
        limit: int = 50,
        brain: Any = None,
        include_archived: bool = False,
        project: str | None = None,
        channel: str | None = None,
        also_channels: list[str] | None = None,
        archived_only: bool = False,
        unread_first: bool = False,
    ) -> list[Record]:
        """Conversations for a history list; pinned ones always first.

        `project`: empty for all, "none" for chats in no project (project ids are uuid hex, never "none"), else
        that project. `brain`: one spelling or a list of them (loc_brain).
        `channel`: None is the Chat page's own list (partner, bot, team and inbox chats left out); "*" is every
        channel; "owner" is every channel but a chatbot's customer chats (self-learning); anything else is that
        channel only, plus `also_channels` (an agent's history also holds the chats of the bots using it).
        `archived_only`: the "Archived" view. `unread_first`: unread chats right after the pinned ones, so the
        first page of the history column holds every red dot; other callers keep plain newest first.

        Pinned chats keep the order the owner dragged them into (pin_order), the unordered ones after them; ties
        on updated_at (two writes in one clock tick) go to the row created later."""
        where_sql, params = self._list_where(
            brain, include_archived, project, channel, also_channels, archived_only
        )
        unread_rank = (
            f'CASE WHEN s.pinned = 1 THEN 0 ELSE {UNREAD_SQL} END DESC, ' if unread_first else ''
        )
        preview = (
            "(SELECT substr(content, 1, 80) FROM messages WHERE session_id = s.id AND role = 'user' "
            'ORDER BY ts, id LIMIT 1) AS preview'
        )
        hits_found = self._read(
            'SELECT s.id, s.title, s.brain, s.engine, s.model, s.channel, s.cli_session_id, s.created_at, '
            's.updated_at, s.msg_count, s.pinned, s.project_id, s.pinned_provider, s.pinned_model, s.archived, '
            f'{preview}, {UNREAD_SQL} AS unread '
            f'FROM sessions s LEFT JOIN pin_order po ON po.session_id = s.id {where_sql} '
            'ORDER BY s.pinned DESC, CASE WHEN s.pinned = 1 THEN (po.pos IS NULL) ELSE 0 END, '
            f'CASE WHEN s.pinned = 1 THEN po.pos ELSE 0 END, {unread_rank}s.updated_at DESC, s.rowid DESC '
            'LIMIT ?',
            [*params, limit],
        )
        listed = []
        for row in hits_found:
            item = dict(row)
            item['unread'] = bool(row['unread'])
            item['archived'] = bool(row['archived'])
            listed.append(item)
        return listed

    def count_archived(
        self,
        brain: Any = None,
        project: str | None = None,
        channel: str | None = None,
        also_channels: list[str] | None = None,
    ) -> int:
        """How many archived chats the same list holds (the number on the history column's "Archived" row)."""
        where_sql, params = self._list_where(brain, True, project, channel, also_channels, True)
        return int(self._scalar(f'SELECT COUNT(*) AS n FROM sessions s {where_sql}', params))

    def _list_where(self, brain, include_archived, project, channel, also_channels, archived_only):
        """WHERE of list_sessions and of every count beside it, so a list and its numbers never disagree."""
        terms: list[str] = []
        params: list[Any] = []
        brain_term, brain_params = loc_brain(brain)
        if brain_term:
            terms.append(brain_term)
            params.extend(brain_params)
        if archived_only:
            terms.append('s.archived = 1')
        elif not include_archived:
            terms.append('s.archived = 0')
        if project == 'none':
            terms.append("(s.project_id IS NULL OR s.project_id = '')")
        elif project:
            terms.append('s.project_id = ?')
            params.append(project)
        if channel == 'owner':
            more_terms, more_params = _channel_exclusions(KENH_BOT)
        elif channel == '*':
            more_terms, more_params = [], []
        elif channel:
            names = [channel] + [
                extra for extra in also_channels or [] if extra and extra != channel
            ]
            if len(names) == 1:
                more_terms = ['s.channel = ?']
            else:
                more_terms = [f's.channel IN ({",".join("?" for _ in names)})']
            more_params = names
        else:
            more_terms, more_params = _channel_exclusions(
                KENH_CONG_SU + KENH_BOT + KENH_TEAM + INBOX_AGENT_CHANNELS
            )
        terms.extend(more_terms)
        params.extend(more_params)
        return ('WHERE ' + ' AND '.join(terms) if terms else ''), params

    def _partner_unread_rows(self, columns: str, brain: Any, prefixes: Sequence[str], skip: Any):
        """Unread, unarchived chats whose channel starts with one of `prefixes`, minus `skip`."""
        skip_sql, skip_params = _exclusion_clause(skip)
        brain_term, brain_params = loc_brain(brain)
        any_prefix = ' OR '.join('s.channel LIKE ?' for _ in prefixes)
        sql = f'SELECT {columns} FROM sessions s WHERE s.archived = 0 AND ({any_prefix}) AND {UNREAD_SQL} = 1'
        if brain_term:
            sql += f' AND {brain_term}'
        return self._read(
            sql + skip_sql, [p + '%' for p in prefixes] + list(brain_params) + skip_params
        )

    def unread_summary(self, brain: Any = None, skip: Any = None) -> dict[str, int]:
        """Unread chats per rail entry: `chat` (the Chat page's own list) and `workspace` (partner and workflow
        chats), archived ones left out, with the dot rule of each history row (UNREAD_SQL). `skip`: chats still
        running or open on screen, not counted."""
        chat = self.count_unread(brain=brain, skip=skip)
        partner = self._partner_unread_rows('COUNT(*)', brain, KENH_CONG_SU, skip)
        return {'chat': chat, 'workspace': int(partner[0][0] or 0) if partner else 0}

    def channel_unread(
        self,
        brain: Any,
        prefixes: tuple[str, ...] = ('agent:', 'workflow:'),
        skip: Any = None,
        cap: int = 99,
    ) -> dict[str, dict[str, int]]:
        """{channel: {"chats": unread chats, "n": unread replies, at most `cap`}} over the unarchived chats whose
        channel starts with one of `prefixes`. An assistant's number is made of the very dots of its history rows
        (each chat's own read mark), not of a per-assistant mark that opening any one of its chats cleared.
        `skip`: chats running or open on screen, which the history shows without a dot either."""
        prefixes = tuple(prefix for prefix in prefixes or () if prefix)
        if not prefixes:
            return {}
        rows = self._partner_unread_rows(
            's.id, s.channel, '
            'COALESCE((SELECT r.read_at FROM session_read r WHERE r.session_id = s.id), 0) AS ra',
            brain,
            prefixes,
            skip,
        )
        ceiling = max(1, int(cap))
        tally: dict[str, dict[str, int]] = {}
        for row in rows:
            bucket = tally.setdefault(str(row['channel']), {'chats': 0, 'n': 0})
            bucket['chats'] += 1
            if bucket['n'] >= ceiling:
                continue
            fresh = self._first(
                'SELECT COUNT(*) FROM (SELECT 1 FROM messages WHERE session_id = ? '
                "AND role = 'assistant' AND ts > ? LIMIT ?)",
                (row['id'], float(row['ra'] or 0), ceiling),
            )
            replies = max(1, int(fresh[0] or 0)) if fresh else 1
            bucket['n'] = min(ceiling, bucket['n'] + replies)
        return tally

    def count_unread(
        self,
        brain: Any = None,
        project: str | None = None,
        skip: Any = None,
        channel: str | None = None,
        also_channels: list[str] | None = None,
    ) -> int:
        """Unread, unarchived chats of a history list: the Chat page's (or, with `channel`/`also_channels`, one
        assistant's), optionally in one project or with project="none" in none (the dot on "Chưa xếp nhóm").
        `skip`: chats running or open on screen, not counted."""
        skip_sql, skip_params = _exclusion_clause(skip)
        where_sql, params = self._list_where(brain, False, project, channel, also_channels, False)
        return int(
            self._scalar(
                f'SELECT COUNT(*) FROM sessions s {where_sql} AND {UNREAD_SQL} = 1{skip_sql}',
                list(params) + skip_params,
            )
        )

    def mark_read(self, session_id: ChatId, at: float | None = None) -> bool:
        """The owner has this chat on screen: everything up to now is read. False when the chat does not exist yet
        (a new chat whose id the dashboard made before the server stored it). A read mark never moves back."""
        moment = float(time.time() if at is None else at)
        touched = self._changed(
            'INSERT INTO session_read(session_id, read_at) '
            'SELECT ?, ? WHERE EXISTS (SELECT 1 FROM sessions WHERE id = ?) '
            'ON CONFLICT(session_id) DO UPDATE SET read_at = excluded.read_at '
            'WHERE session_read.read_at < excluded.read_at',
            (session_id, moment, session_id),
        )
        return bool(touched)

    def mark_unread(self, session_id: ChatId) -> bool:
        """ "Mark as unread": forget the read mark so the replies count as new again. Only channels that show a dot
        at all (UNREAD_SQL) get it back; the answer says whether this one did."""
        self._changed('DELETE FROM session_read WHERE session_id = ?', (session_id,))
        return self.is_unread(session_id)

    def is_unread(self, session_id: ChatId) -> bool:
        return bool(
            self._scalar(
                f'SELECT {UNREAD_SQL} AS unread FROM sessions s WHERE s.id = ?', (session_id,)
            )
        )

    def brain_gan_nhat(self) -> str:
        """Brain of the most recently updated unarchived chat: the brain "in use".

        MCP Hub falls back on it when a tool call comes without an `X-Naota-Vault` header (any Codex session the
        owner opened by hand, see mcp_hub.resolve_vault). Every channel writes `brain` on every turn, so this needs
        no state file of its own. Not list_sessions(limit=1): that one puts pinned chats first, which may be a
        month-old pin in another brain."""
        row = self._first(
            "SELECT brain FROM sessions WHERE archived = 0 AND brain IS NOT NULL AND TRIM(brain) != '' "
            'ORDER BY updated_at DESC LIMIT 1'
        )
        return (row['brain'] if row else '') or ''

    def moc_cap_nhat_theo_kenh(self, brain: Any, tien_to: str) -> dict[str, float]:
        """{channel: newest updated_at} over the channels starting with `tien_to` (e.g. "agent:"). The Partners page
        sorts by it and shows the time of the last message on each card. Chats without messages do not count:
        clicking an assistant creates an empty chat, which is not "just talked"."""
        brain_term, brain_params = loc_brain(brain)
        sql = 'SELECT channel, MAX(updated_at) AS m FROM sessions s WHERE s.channel LIKE ? AND s.msg_count > 0'
        params: list[Any] = [tien_to + '%']
        if brain_term:
            sql += f' AND {brain_term}'
            params.extend(brain_params)
        return {
            row['channel']: float(row['m'] or 0)
            for row in self._read(sql + ' GROUP BY channel', params)
        }

    def agent_activity(
        self, brain: Any, since: dict[str, float], cap: int = 99, count: bool = True
    ) -> dict[str, dict[str, float]]:
        """Private partner chats: {slug: {"n": partner replies after since[slug] (at most `cap`), "last_at": newest
        message of either side}} over every `agent:<slug>` chat of this brain. `last_at` reads the messages, not
        sessions.updated_at, which a rename or an archive also moves. `count=False` reads only `last_at` (n is 0):
        the unread number of a partner's row now comes from channel_unread."""
        brain_term, brain_params = loc_brain(brain)
        in_brain = f' AND {brain_term}' if brain_term else ''
        joined = f'messages m JOIN sessions s ON s.id = m.session_id WHERE s.channel = ?{in_brain}'
        newest = f'(SELECT MAX(m.ts) FROM {joined})'
        activity: dict[str, dict[str, float]] = {}
        for slug, seen_at in since.items():
            scope = ['agent:' + str(slug), *brain_params]
            if count:
                row = self._first(
                    f"SELECT (SELECT COUNT(*) FROM (SELECT 1 FROM {joined} AND m.role = 'assistant' "
                    f'AND m.ts > ? LIMIT ?)), {newest}',
                    [*scope, float(seen_at or 0), max(1, int(cap)), *scope],
                )
            else:
                row = self._first(f'SELECT 0, {newest}', scope)
            replies, last = (row[0], row[1]) if row else (0, 0)
            activity[str(slug)] = {'n': int(replies or 0), 'last_at': float(last or 0)}
        return activity

    # ── pins, model and effort of one chat ──

    def set_pinned(self, session_id: ChatId, pinned: bool = True) -> None:
        """Pin or unpin. updated_at stays: pinning is not talking, and moving it would reshuffle every other chat.
        Unpinning drops the chat's place in the pinned order; pinning again puts it after the ordered ones."""

        def toggle(db):
            db.execute('UPDATE sessions SET pinned = ? WHERE id = ?', (_flag(pinned), session_id))
            db.execute('DELETE FROM pin_order WHERE session_id = ?', (session_id,))

        self._write(toggle)

    def set_pin_order(self, ids: list[str]) -> int:
        """The owner's order of pinned chats, first to last; only pinned chats take a place and updated_at is not
        touched. Chats not listed (the dialog shows one brain at a time) keep their place. Returns rows placed."""
        ordered = list(dict.fromkeys(str(item) for item in ids or [] if str(item or '').strip()))

        def place(db):
            placed = 0
            for position, chat_id in enumerate(ordered):
                if not db.execute(
                    'SELECT 1 FROM sessions WHERE id = ? AND pinned = 1', (chat_id,)
                ).fetchone():
                    continue
                db.execute(
                    'INSERT OR REPLACE INTO pin_order(session_id, pos) VALUES (?, ?)',
                    (chat_id, position),
                )
                placed += 1
            return placed

        return int(self._write(place) or 0)

    def _ensure_session(self, session_id: ChatId, brain: str | None) -> bool:
        """True when the chat exists, creating it first when `brain` is given. The dashboard makes a chat's id
        before the first turn reaches the server, and the owner may file it in a project or pick its model before
        that; create_session ignores a race with the turn itself (ON CONFLICT DO NOTHING)."""
        if self.get_session(session_id):
            return True
        if not brain:
            return False
        self.create_session(brain=brain, session_id=session_id)
        return self.get_session(session_id) is not None

    def set_project(
        self, session_id: ChatId, project_id: str | None, *, brain: str | None = None
    ) -> bool:
        """File the chat in a project; an empty project_id takes it out of every project. With `brain` the chat
        is created if needed, so a new chat lands in the project open on screen. True when a chat was labelled."""
        if not self._ensure_session(session_id, brain):
            return False
        label = (project_id or '').strip() or None
        self._changed('UPDATE sessions SET project_id = ? WHERE id = ?', (label, session_id))
        return True

    def set_pinned_model(
        self,
        session_id: ChatId,
        provider: str | None,
        model: str | None,
        *,
        brain: str | None = None,
        by_owner: bool | None = None,
    ) -> bool:
        """Pin a model to ONE chat; an empty provider unpins it (back to the global default) and drops the model
        too, since a model without its provider cannot be routed. `by_owner`: True/False records who chose it,
        None (a stamp) leaves that record alone. Creates the chat like set_project."""
        chosen_provider = (provider or '').strip() or None
        chosen_model = (model or '').strip() or None if chosen_provider else None
        if not self._ensure_session(session_id, brain):
            return False

        def pin(db):
            db.execute(
                'UPDATE sessions SET pinned_provider = ?, pinned_model = ? WHERE id = ?',
                (chosen_provider, chosen_model, session_id),
            )
            if by_owner is not None:
                db.execute(
                    'INSERT INTO session_prefs(session_id, pinned_by_owner) VALUES (?, ?) '
                    'ON CONFLICT(session_id) DO UPDATE SET pinned_by_owner = excluded.pinned_by_owner',
                    (session_id, _flag(by_owner and chosen_provider)),
                )

        self._write(pin)
        return True

    def set_pinned_reasoning(
        self, session_id: ChatId, level: str | None, *, brain: str | None = None
    ) -> bool:
        """Pin the effort level of ONE chat (empty: follow the settings again). Creates the chat like set_project."""
        if not self._ensure_session(session_id, brain):
            return False
        self._changed(
            'INSERT INTO session_prefs(session_id, pinned_reasoning) VALUES (?, ?) '
            'ON CONFLICT(session_id) DO UPDATE SET pinned_reasoning = excluded.pinned_reasoning',
            (session_id, (level or '').strip() or None),
        )
        return True

    # ── projects ──

    def create_project(self, name: str, *, icon: str = '', brain: str = 'brain') -> str:
        new_id = uuid.uuid4().hex
        stamp = time.time()
        title = (name or '').strip()[:80] or 'Project'
        self._changed(
            'INSERT INTO projects (id, name, icon, brain, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)',
            (new_id, title, _clean_icon(icon), brain or 'brain', stamp, stamp),
        )
        return new_id

    def list_projects(
        self,
        brain: str | None = None,
        skip: Any = None,
        channel: str | None = None,
        also_channels: list[str] | None = None,
    ) -> list[Record]:
        """Projects with their chat counts for one history column.

        `session_count`: the project's chats that history shows once the project is picked (archived left out):
        the Chat page's own list, or with `channel` (+ `also_channels`) one assistant's history on the Partners
        page. `total_count`: every chat of the project on every channel, archived included, since deleting the
        project unlinks them all. `unread_count` follows the same history rules, minus `skip`. Only whether
        instructions exist is read here, never their 4000 characters."""
        history_where, history_params = self._list_where(
            None, False, None, channel, also_channels, False
        )
        # _list_where always holds a channel rule here; the fallback keeps the SQL valid should that change.
        history_where = history_where or 'WHERE 1 = 1'
        skip_sql, skip_params = _exclusion_clause(skip)
        owner_where, owner_params = ('WHERE p.brain = ?', [brain]) if brain else ('', [])
        counts = (
            '(SELECT COUNT(*) FROM sessions s WHERE s.project_id = p.id) AS total_count, '
            f'(SELECT COUNT(*) FROM sessions s {history_where} AND s.project_id = p.id) AS session_count, '
            f'(SELECT COUNT(*) FROM sessions s {history_where} AND s.project_id = p.id '
            f'AND {UNREAD_SQL}{skip_sql}) AS unread_count, '
            '(SELECT COUNT(*) FROM project_files f WHERE f.project_id = p.id) AS file_count, '
            '(SELECT COUNT(*) FROM project_links l WHERE l.project_id = p.id) AS link_count, '
            "(CASE WHEN COALESCE(TRIM(p.instructions), '') <> '' THEN 1 ELSE 0 END) AS has_instructions"
        )
        # The owner's dragged order first (project_order); projects never ordered follow, pinned ones on top,
        # then the most recent.
        result_rows = self._read(
            f'SELECT p.id, p.name, p.icon, p.brain, p.pinned, p.created_at, p.updated_at, {counts} '
            f'FROM projects p LEFT JOIN project_order po ON po.project_id = p.id {owner_where} '
            'ORDER BY (po.pos IS NULL), po.pos, p.pinned DESC, p.updated_at DESC, p.rowid DESC',
            [*history_params, *history_params, *skip_params, *owner_params],
        )
        return [dict(row) for row in result_rows]

    def set_project_order(self, brain: str, ids: list[str]) -> int:
        """The owner's order of the projects of `brain`, first to last. A project of that brain left out of `ids`
        loses its place (it goes after the ordered ones). updated_at is not touched. Returns rows placed."""
        ordered = list(dict.fromkeys(str(item) for item in ids or [] if str(item or '').strip()))

        def place(db):
            db.execute(
                'DELETE FROM project_order WHERE project_id IN (SELECT id FROM projects WHERE brain = ?)',
                (brain,),
            )
            placed = 0
            for position, project_id in enumerate(ordered):
                if db.execute(
                    'SELECT 1 FROM projects WHERE id = ? AND brain = ?', (project_id, brain)
                ).fetchone():
                    db.execute(
                        'INSERT OR REPLACE INTO project_order(project_id, pos) VALUES (?, ?)',
                        (project_id, position),
                    )
                    placed += 1
            return placed

        return int(self._write(place) or 0)

    def get_project(self, project_id: str) -> Record | None:
        row = self._first('SELECT * FROM projects WHERE id = ?', (project_id,))
        return dict(row) if row else None

    def set_project_pinned(self, project_id: str, pinned: bool) -> bool:
        """Pin a project to the top of its list without touching updated_at: that column sorts the unpinned ones,
        and an unpinned project would otherwise jump to the top of them with no work done in it."""
        return bool(
            self._changed(
                'UPDATE projects SET pinned = ? WHERE id = ?', (_flag(pinned), project_id)
            )
        )

    def get_project_full(self, project_id: str) -> Record | None:
        """A project with its instructions, files, links (each with its one-line description), notes and repos.
        Only for the open project drawer: the left-hand list is redrawn often and needs just the counts."""
        project = self.get_project(project_id)
        if not project:
            return None
        described = self.project_asset_notes(project_id)
        project['files'] = self._list_assets('project', 'file', project_id)
        project['links'] = self._list_assets('project', 'link', project_id)
        for kind, items, ref_field in (
            ('file', project['files'], 'path'),
            ('link', project['links'], 'url'),
        ):
            for item in items:
                note = described.get((kind, str(item.get(ref_field) or ''))) or {}
                item['description'] = note.get('description', '')
        project['notes'] = self.list_project_notes(project_id)
        project['repos'] = self.list_project_repos(project_id)
        return project

    def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        icon: str | None = None,
        instructions: str | None = None,
    ) -> None:
        """Rename, change the icon and/or the instructions. None leaves a field alone; "" clears it (a blank name
        is ignored). Instructions are cut to PROJECT_INSTRUCTIONS_MAX when saved, so what is stored is exactly
        what Naota reads."""
        changes: Record = {}
        if name is not None and (name or '').strip()[:80]:
            changes['name'] = name.strip()[:80]
        if icon is not None:
            changes['icon'] = _clean_icon(icon)
        if instructions is not None:
            changes['instructions'] = (instructions or '').strip()[:PROJECT_INSTRUCTIONS_MAX]
        if not changes:
            return
        changes['updated_at'] = time.time()
        assignments = ', '.join(f'{column} = ?' for column in changes)
        self._changed(
            f'UPDATE projects SET {assignments} WHERE id = ?', [*changes.values(), project_id]
        )

    # Rows owned by a project and removed with it. Chats are never deleted with a project, only unlabelled; the
    # repo clones and each chat's branch stay in github_repos.
    _PROJECT_OWNED = (
        'project_files',
        'project_links',
        'project_order',
        'project_notes',
        'project_asset_notes',
        'project_repos',
    )

    def delete_project(self, project_id: str) -> int:
        """Delete a project; its chats lose the label but stay. Returns how many chats were unlabelled. Everything
        happens in one transaction, so a failure never leaves orphaned chats or documents."""

        def remove(db):
            unlabelled = db.execute(
                'UPDATE sessions SET project_id = NULL WHERE project_id = ?', (project_id,)
            ).rowcount
            for table in self._PROJECT_OWNED:
                db.execute(f'DELETE FROM {table} WHERE project_id = ?', (project_id,))
            db.execute('DELETE FROM projects WHERE id = ?', (project_id,))
            return unlabelled or 0

        return self._write(remove)

    # ── documents and links of a project or of a chat ──
    # Projects and chats share one drawer on screen, so both use the same helpers below. Removing an item only
    # detaches it: the file on disk has a life of its own. Chats differ in two ways: their tables cascade on
    # delete, and they cap how many items one chat may collect. Callers check paths with the brain's path fence
    # (main._safe_path) first; this store does not know which brain a path belongs to.

    _ASSET_TABLES = {
        ('project', 'file'): (
            'project_files',
            'project_id',
            'path',
            'id, path, name, pinned, added_at',
        ),
        ('project', 'link'): (
            'project_links',
            'project_id',
            'url',
            'id, url, label, pinned, added_at',
        ),
        ('session', 'file'): (
            'session_files',
            'session_id',
            'path',
            'id, path, name, pinned, added_at',
        ),
        ('session', 'link'): (
            'session_links',
            'session_id',
            'url',
            'id, url, label, pinned, added_at',
        ),
    }
    _NOTE_TABLES = {
        'project': ('project_asset_notes', 'project_id'),
        'session': ('session_asset_notes', 'session_id'),
    }

    def _list_assets(self, scope: str, kind: str, owner_id: str) -> list[Record]:
        table, owner_col, _ref, fields = self._ASSET_TABLES[(scope, kind)]
        # rowid breaks ties on added_at: two adds in one clock tick are common on a fast Windows machine.
        records = self._read(
            f'SELECT {fields} FROM {table} WHERE {owner_col} = ? ORDER BY pinned DESC, added_at DESC, rowid DESC',
            (owner_id,),
        )
        return [dict(row) for row in records]

    def _attach_asset(
        self, scope: str, kind: str, owner_id: str, ref: str, caption: str, cap: int | None
    ) -> str | None:
        """Attach one file path or URL. An item already attached returns its id; a full owner returns None."""
        table, owner_col, ref_col, _fields = self._ASSET_TABLES[(scope, kind)]
        label_col = 'name' if kind == 'file' else 'label'

        def attach(db):
            present = db.execute(
                f'SELECT id FROM {table} WHERE {owner_col} = ? AND {ref_col} = ?', (owner_id, ref)
            ).fetchone()
            if present:
                return str(present['id'])
            if cap is not None:
                held = db.execute(
                    f'SELECT COUNT(*) FROM {table} WHERE {owner_col} = ?', (owner_id,)
                ).fetchone()[0]
                if held >= cap:
                    return None
            new_id = uuid.uuid4().hex
            db.execute(
                f'INSERT INTO {table} (id, {owner_col}, {ref_col}, {label_col}, pinned, added_at) '
                'VALUES (?, ?, ?, ?, 0, ?)',
                (new_id, owner_id, ref, caption, time.time()),
            )
            return new_id

        return self._write(attach)

    def _attach_file(
        self, scope: str, owner_id: str, path: str, name: str, cap: int | None
    ) -> str | None:
        relative = (path or '').strip()
        if not relative:
            return None
        shown = (name or '').strip() or relative.replace('\\', '/').split('/')[-1]
        return self._attach_asset(scope, 'file', owner_id, relative, shown[:160], cap)

    def _attach_link(
        self, scope: str, owner_id: str, url: str, label: str, cap: int | None
    ) -> str | None:
        address = (url or '').strip()
        if not address:
            return None
        # The duplicate check uses the full address; only the stored copy is cut to 2000 characters.
        table, owner_col, _ref, _fields = self._ASSET_TABLES[(scope, 'link')]
        present = self._first(
            f'SELECT id FROM {table} WHERE {owner_col} = ? AND url = ?', (owner_id, address)
        )
        if present:
            return str(present['id'])
        return self._attach_asset(
            scope, 'link', owner_id, address[:2000], (label or '').strip()[:160], cap
        )

    def _detach_asset(self, scope: str, kind: str, owner_id: str, asset_id: str) -> bool:
        """Detach one item, scoped to its owner (an id from the client must not reach another owner's rows). Its
        description is keyed by the stored path or URL, so it goes first, while the row still names it."""
        table, owner_col, ref_col, _fields = self._ASSET_TABLES[(scope, kind)]
        notes_table, _notes_owner = self._NOTE_TABLES[scope]

        def detach(db):
            db.execute(
                f'DELETE FROM {notes_table} WHERE {owner_col} = ? AND kind = ? AND ref IN '
                f'(SELECT {ref_col} FROM {table} WHERE id = ? AND {owner_col} = ?)',
                (owner_id, kind, asset_id, owner_id),
            )
            return db.execute(
                f'DELETE FROM {table} WHERE id = ? AND {owner_col} = ?', (asset_id, owner_id)
            ).rowcount

        return bool(self._write(detach))

    def _pin_asset(self, scope: str, kind: str, owner_id: str, asset_id: str, pinned: bool) -> bool:
        table, owner_col, _ref, _fields = self._ASSET_TABLES[(scope, kind)]
        return bool(
            self._changed(
                f'UPDATE {table} SET pinned = ? WHERE id = ? AND {owner_col} = ?',
                (_flag(pinned), asset_id, owner_id),
            )
        )

    def _asset_descriptions(self, scope: str, owner_id: str) -> dict[tuple, Record]:
        table, owner_col = self._NOTE_TABLES[scope]
        listed = self._read(
            f'SELECT kind, ref, description, source FROM {table} WHERE {owner_col} = ?', (owner_id,)
        )
        return {
            (str(row['kind']), str(row['ref'])): {
                'description': str(row['description']),
                'source': str(row['source']),
            }
            for row in listed
        }

    def _describe_asset(
        self, scope: str, owner_id: str, kind: str, ref: str, description: str, source: str
    ) -> bool:
        """One-line description of an attached file or link; an empty one removes it. False when nothing with that
        path or URL is attached, since a description of something absent would never be shown."""
        if kind not in _ASSET_DESCRIBED_KINDS:
            return False
        ref = str(ref or '').strip()
        table, owner_col, ref_col, _fields = self._ASSET_TABLES[(scope, kind)]
        if not ref or not self._read(
            f'SELECT 1 FROM {table} WHERE {owner_col} = ? AND {ref_col} = ?', (owner_id, ref)
        ):
            return False
        notes_table, _owner = self._NOTE_TABLES[scope]
        line = _one_line(description, PROJECT_ASSET_NOTE_MAX)
        if not line:
            self._changed(
                f'DELETE FROM {notes_table} WHERE {owner_col} = ? AND kind = ? AND ref = ?',
                (owner_id, kind, ref),
            )
            return True
        origin = source if source in PROJECT_NOTE_SOURCES else 'naota'
        self._changed(
            f'INSERT INTO {notes_table} ({owner_col}, kind, ref, description, source, updated_at) '
            f'VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT({owner_col}, kind, ref) DO UPDATE SET '
            'description = excluded.description, source = excluded.source, updated_at = excluded.updated_at',
            (owner_id, kind, ref, line, origin, time.time()),
        )
        return True

    def _all_paths(self, table: str) -> set:
        return {
            str(row['path'])
            for row in self._read(f'SELECT DISTINCT path FROM {table}')
            if (row['path'] or '').strip()
        }

    def add_project_file(self, project_id: str, path: str, name: str = '') -> str | None:
        """Attach a file of the brain to a project; the same path twice returns the first id."""
        return self._attach_file('project', project_id, path, name, None)

    def all_project_file_paths(self) -> set:
        """Every path some project points to, as stored (relative). media_gc keeps those files alive as long as
        the project, though the media cache is otherwise cleaned by age."""
        return self._all_paths('project_files')

    def remove_project_file(self, project_id: str, file_id: str) -> bool:
        return self._detach_asset('project', 'file', project_id, file_id)

    def set_project_file_pinned(self, project_id: str, file_id: str, pinned: bool) -> bool:
        return self._pin_asset('project', 'file', project_id, file_id, pinned)

    def add_project_link(self, project_id: str, url: str, label: str = '') -> str | None:
        return self._attach_link('project', project_id, url, label, None)

    def remove_project_link(self, project_id: str, link_id: str) -> bool:
        return self._detach_asset('project', 'link', project_id, link_id)

    def set_project_link_pinned(self, project_id: str, link_id: str, pinned: bool) -> bool:
        return self._pin_asset('project', 'link', project_id, link_id, pinned)

    # ── what Naota learnt about a project ──
    # A NOTE is one durable line about the project (a fact, a settled decision, a term). Naota writes them while
    # it works (tool `naota_project`) and the owner in the drawer; the owner's notes never make room for others.

    def list_project_notes(self, project_id: str) -> list[Record]:
        matches = self._read(
            'SELECT id, kind, text, source, created_at, updated_at FROM project_notes '
            'WHERE project_id = ? ORDER BY created_at DESC, rowid DESC',
            (project_id,),
        )
        return [dict(row) for row in matches]

    def add_project_note(
        self,
        project_id: str,
        text: str,
        *,
        kind: str = 'fact',
        source: str = 'naota',
        session_id: ChatId = '',
    ) -> Record:
        """Save one note; returns {"id", "created", "dropped"}. The same note in other case or accents is the same
        note (created False, its id returned). At the cap Naota's oldest note makes room and `dropped` holds its
        text; a project full of the owner's notes saves nothing (id "")."""
        nothing = {'id': '', 'created': False, 'dropped': ''}
        cleaned = _note_text(text)
        if cleaned is None:
            return nothing
        line, norm = cleaned
        kind = kind if kind in PROJECT_NOTE_KINDS else 'fact'
        source = source if source in PROJECT_NOTE_SOURCES else 'naota'

        def save(db):
            twin = db.execute(
                'SELECT id FROM project_notes WHERE project_id = ? AND text_norm = ?',
                (project_id, norm),
            ).fetchone()
            if twin:
                return {'id': str(twin[0]), 'created': False, 'dropped': ''}
            dropped = ''
            held = db.execute(
                'SELECT COUNT(*) FROM project_notes WHERE project_id = ?', (project_id,)
            ).fetchone()[0]
            if held >= PROJECT_NOTES_CAP:
                oldest = db.execute(
                    "SELECT id, text FROM project_notes WHERE project_id = ? AND source = 'naota' "
                    'ORDER BY created_at ASC, rowid ASC LIMIT 1',
                    (project_id,),
                ).fetchone()
                if not oldest:
                    return dict(nothing)
                db.execute('DELETE FROM project_notes WHERE id = ?', (oldest[0],))
                dropped = str(oldest[1])
            note_id, stamp = uuid.uuid4().hex[:8], time.time()
            db.execute(
                'INSERT INTO project_notes (id, project_id, kind, text, text_norm, source, session_id, '
                'created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    note_id,
                    project_id,
                    kind,
                    line,
                    norm,
                    source,
                    (session_id or '')[:200] or None,
                    stamp,
                    stamp,
                ),
            )
            return {'id': note_id, 'created': True, 'dropped': dropped}

        return self._write(save)

    def update_project_note(
        self,
        project_id: str,
        note_id: str,
        *,
        text: str | None = None,
        kind: str | None = None,
        source: str | None = None,
    ) -> bool:
        """Rewrite a note. `source` is given when the OWNER edits: the note becomes theirs and is never dropped."""
        changes: Record = {}
        if text is not None:
            cleaned = _note_text(text)
            if cleaned is None:
                return False
            changes['text'], changes['text_norm'] = cleaned
        if kind in PROJECT_NOTE_KINDS:
            changes['kind'] = kind
        if source in PROJECT_NOTE_SOURCES:
            changes['source'] = source
        if not changes:
            return False
        changes['updated_at'] = time.time()
        assignments = ', '.join(f'{column} = ?' for column in changes)
        return bool(
            self._changed(
                f'UPDATE project_notes SET {assignments} WHERE id = ? AND project_id = ?',
                [*changes.values(), note_id, project_id],
            )
        )

    def remove_project_note(self, project_id: str, note_id: str) -> bool:
        return bool(
            self._changed(
                'DELETE FROM project_notes WHERE id = ? AND project_id = ?', (note_id, project_id)
            )
        )

    def project_asset_notes(self, project_id: str) -> dict[tuple, Record]:
        """Descriptions of a project's attachments, keyed (kind, ref): kind "file" or "link", ref its path or URL."""
        return self._asset_descriptions('project', project_id)

    def set_project_asset_note(
        self, project_id: str, kind: str, ref: str, description: str, source: str = 'naota'
    ) -> bool:
        """Describe one attached file or link in one line (empty removes it); False when it is not attached."""
        return self._describe_asset('project', project_id, kind, ref, description, source)

    # ── GitHub repos of a project ──
    # Only the list lives here. Clones, each chat's worktree and pushes stay in github_repos; removing a repo
    # from the list never touches a clone or a chat that already has it.

    def list_project_repos(self, project_id: str) -> list[Record]:
        fetched = self._read(
            'SELECT full_name, added_at FROM project_repos WHERE project_id = ? ORDER BY added_at, rowid',
            (project_id,),
        )
        return [dict(row) for row in fetched]

    def project_repo_names(self, project_id: str) -> list[str]:
        return [
            str(repo['full_name'])
            for repo in self.list_project_repos(project_id)
            if repo.get('full_name')
        ]

    def set_project_repos(self, project_id: str, full_names: list[str]) -> dict[str, list[str]]:
        """Make the project's repos exactly `full_names` (checked by the caller), comparing without case. A repo
        kept keeps its place and added_at. Returns {"added": [...], "removed": [...]}."""
        wanted: list[str] = []
        wanted_keys: set = set()
        for raw in full_names or []:
            name = str(raw or '').strip()
            if name and name.lower() not in wanted_keys:
                wanted.append(name)
                wanted_keys.add(name.lower())
        wanted = wanted[:PROJECT_REPOS_MAX]
        wanted_keys = {name.lower() for name in wanted}
        current = self.project_repo_names(project_id)
        current_keys = {name.lower() for name in current}
        added = [name for name in wanted if name.lower() not in current_keys]
        removed = [name for name in current if name.lower() not in wanted_keys]
        if not added and not removed:
            return {'added': added, 'removed': removed}

        def sync(db):
            for name in removed:
                db.execute(
                    'DELETE FROM project_repos WHERE project_id = ? AND full_name = ?',
                    (project_id, name),
                )
            base = time.time()
            for offset, name in enumerate(added):
                # A microsecond apart, so the order they were given is the order they are listed.
                db.execute(
                    'INSERT OR IGNORE INTO project_repos (project_id, full_name, added_at) VALUES (?, ?, ?)',
                    (project_id, name, base + offset * 1e-6),
                )

        self._write(sync)
        return {'added': added, 'removed': removed}

    # ── documents and links attached by hand to a chat ──
    # Unlike the "files and links in this chat" list, which main.sessions_assets infers from the messages, these
    # are what the owner chose to attach; both sources are merged when read. A team keeps its documents here.

    def list_session_files(self, session_id: ChatId) -> list[Record]:
        return self._list_assets('session', 'file', session_id)

    def list_session_links(self, session_id: ChatId) -> list[Record]:
        return self._list_assets('session', 'link', session_id)

    def add_session_file(self, session_id: ChatId, path: str, name: str = '') -> str | None:
        """Attach a file of the brain to a chat; the same path returns the first id, a full chat returns None."""
        return self._attach_file('session', session_id, path, name, SESSION_ASSETS_MAX)

    def remove_session_file(self, session_id: ChatId, file_id: str) -> bool:
        return self._detach_asset('session', 'file', session_id, file_id)

    def set_session_file_pinned(self, session_id: ChatId, file_id: str, pinned: bool) -> bool:
        return self._pin_asset('session', 'file', session_id, file_id, pinned)

    def add_session_link(self, session_id: ChatId, url: str, label: str = '') -> str | None:
        return self._attach_link('session', session_id, url, label, SESSION_ASSETS_MAX)

    def remove_session_link(self, session_id: ChatId, link_id: str) -> bool:
        return self._detach_asset('session', 'link', session_id, link_id)

    def session_asset_notes(self, session_id: ChatId) -> dict[tuple, Record]:
        """{(kind, ref): {"description", "source"}} of the documents attached to a chat."""
        return self._asset_descriptions('session', session_id)

    def set_session_asset_note(
        self, session_id: ChatId, kind: str, ref: str, description: str, source: str = 'naota'
    ) -> bool:
        """set_project_asset_note for a chat's attached documents."""
        return self._describe_asset('session', session_id, kind, ref, description, source)

    def set_session_link_pinned(self, session_id: ChatId, link_id: str, pinned: bool) -> bool:
        return self._pin_asset('session', 'link', session_id, link_id, pinned)

    def all_session_file_paths(self) -> set:
        """Every path some chat points to, for media_gc, like all_project_file_paths."""
        return self._all_paths('session_files')

    # ── conversation upkeep ──

    def rename(self, session_id: ChatId, title: str) -> None:
        self._changed(
            'UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?',
            ((title or '').strip()[:120], time.time(), session_id),
        )

    def delete(self, session_id: ChatId) -> None:
        """Delete a conversation. Messages and attachments follow by cascade (the triggers clean the search
        index); the side tables without a foreign key are cleared here."""

        def remove(db):
            for table in ('pin_order', 'session_read', 'session_prefs'):
                db.execute(f'DELETE FROM {table} WHERE session_id = ?', (session_id,))
            db.execute('DELETE FROM sessions WHERE id = ?', (session_id,))

        self._write(remove)

    def message_texts(self, session_id: ChatId) -> list[tuple]:
        """(ts, text with tool calls) for each message of one chat; chat_delete_files finds the chat's files here."""
        return _texts_with_tools(
            self._read(
                'SELECT ts, content, tool_calls_json FROM messages WHERE session_id = ?',
                [session_id],
            )
        )

    def texts_mentioning(self, needle: str, since: float = 0.0) -> list[tuple]:
        """(ts, text with tool calls) for messages in ANY chat, written since `since`, that contain `needle`. The
        time filter comes first in the query, so only recent text is scanned."""
        if not needle:
            return []
        hits_found = self._read(
            'SELECT ts, content, tool_calls_json FROM messages WHERE ts >= ? '
            'AND (instr(content, ?) > 0 OR instr(tool_calls_json, ?) > 0)',
            (float(since), needle, needle),
        )
        return _texts_with_tools(hits_found)

    def archive(self, session_id: ChatId, archived: bool = True) -> None:
        # updated_at stays: archiving is no activity, and a chat brought back keeps its own date in the list.
        self._changed(
            'UPDATE sessions SET archived = ? WHERE id = ?', (_flag(archived), session_id)
        )

    def archive_stale(self, channel: str, before_ts: float) -> int:
        """Archive the chats of one channel idle since `before_ts`; returns how many. Messaging channels (Telegram)
        start new chats all the time, so the list grows though each chat is small. Nothing is lost: search and
        list_sessions(include_archived=True) still find them."""
        moved = self._changed(
            'UPDATE sessions SET archived = 1 WHERE channel = ? AND archived = 0 AND updated_at < ?',
            (channel, float(before_ts)),
        )
        return moved or 0

    def relabel_channel(self, session_id: ChatId, old: str, new: str) -> bool:
        """Move one conversation from channel `old` to `new`, only while it is still on `old` (an admin channel's
        agent chat made before it carried its agent, so it shows in that agent's history). True if moved."""
        moved = self._changed(
            'UPDATE sessions SET channel = ? WHERE id = ? AND channel = ?',
            (str(new), str(session_id), str(old)),
        )
        return bool(moved)

    def set_compact(self, session_id: ChatId, summary: str, count: int) -> None:
        """Store the compaction summary: `summary` stands for the first `count` user/assistant messages."""
        self._changed(
            'UPDATE sessions SET compact_summary = ?, compact_count = ? WHERE id = ?',
            (summary, int(count), session_id),
        )

    def set_last_input_tokens(self, session_id: ChatId, tokens: int) -> None:
        """Input tokens of the turn just finished (see `last_input_tokens` in _ADDED_COLUMNS)."""
        self._changed(
            'UPDATE sessions SET last_input_tokens = ? WHERE id = ?',
            (max(0, int(tokens or 0)), session_id),
        )

    def set_last_context_input_tokens(
        self, session_id: ChatId, tokens: int, provider: str = 'codex'
    ) -> None:
        """Input of the LAST model request as the engine measured it, never a turn total. Written only from a real
        per-request measurement (subscription_usage); rotation prefers it to last_input_tokens, which adds up
        every request of a tool loop."""
        self._changed(
            'INSERT INTO subscription_request_context(session_id, provider, input_tokens) '
            'SELECT id, ?, ? FROM sessions WHERE id = ? '
            'ON CONFLICT(session_id) DO UPDATE SET provider = excluded.provider, '
            'input_tokens = excluded.input_tokens',
            (provider, max(0, int(tokens or 0)), session_id),
        )

    def clear_last_context_input_tokens(self, session_id: ChatId, provider: str = 'codex') -> None:
        self._write(lambda db: subscription_context_store.clear(db, session_id, provider))

    def reply_activity(self, session_id: ChatId) -> tuple[float, int]:
        """(time of the newest assistant message, characters of user and assistant text) of a conversation: what
        compaction.cold_cache_rotates needs (how long the thread sat idle, how big a fresh thread seeded from the
        transcript would be) in one indexed aggregate."""
        row = self._first(
            "SELECT MAX(CASE WHEN role = 'assistant' THEN ts END), COALESCE(SUM(LENGTH(content)), 0) "
            "FROM messages WHERE session_id = ? AND role IN ('user', 'assistant')",
            [session_id],
        )
        if row is None:
            return 0.0, 0
        return float(row[0] or 0.0), int(row[1] or 0)

    def mark_thread_rotated(self, session_id: ChatId) -> None:
        """Remember msg_count at the rotation just made (see `thread_rotated_msg`)."""
        self._changed(
            'UPDATE sessions SET thread_rotated_msg = msg_count WHERE id = ?', (session_id,)
        )

    # ── engines' native threads ──

    def _bind_thread(
        self, session_id: ChatId, column: str, thread_id: str, measured_by: str = ''
    ) -> None:
        """Store an engine's thread id. A different id than before makes the stored request measurement of
        `measured_by` describe the wrong thread, so it is cleared in the same transaction."""

        def bind(db):
            stamp = time.time()
            if measured_by:
                current = db.execute(
                    f'SELECT {column} FROM sessions WHERE id = ?', (session_id,)
                ).fetchone()
                if current and current[0] != thread_id:
                    subscription_context_store.clear(db, session_id, measured_by)
            db.execute(
                f'UPDATE sessions SET {column} = ?, updated_at = ? WHERE id = ?',
                (thread_id, stamp, session_id),
            )
            if column == 'cli_session_id':
                # Every Claude Code thread a chat ever had, so usage does not count older ones as background work.
                db.execute(
                    'INSERT OR IGNORE INTO cli_session_history(cli_session_id, session_id, bound_at) VALUES (?, ?, ?)',
                    (thread_id, session_id, stamp),
                )

        self._write(bind)

    def _drop_thread(self, session_id: ChatId, column: str, measured_by: str = '') -> None:
        def drop(db):
            db.execute(
                f'UPDATE sessions SET {column} = NULL WHERE id = ? AND {column} IS NOT NULL',
                [session_id],
            )
            if measured_by:
                subscription_context_store.clear(db, session_id, measured_by)

        self._write(drop)

    def set_cli_session_id(self, session_id: ChatId, cli_session_id: str) -> None:
        """Bind Claude Code's thread. An empty id is ignored and does NOT clear: use clear_cli_session_id().
        (A call with "" once meant to clear silently did nothing, and the next turn resumed a thread missing a
        turn.)"""
        if cli_session_id:
            self._bind_thread(session_id, 'cli_session_id', cli_session_id, 'claude-code')

    def set_codex_thread_id(self, session_id: ChatId, thread_id: str) -> None:
        """Bind the Codex thread so the next turn resumes it."""
        if thread_id:
            self._bind_thread(session_id, 'codex_thread_id', thread_id, 'codex')

    def clear_codex_thread_id(self, session_id: ChatId) -> None:
        """The Codex thread went stale: another engine took a turn in the same conversation."""
        self._drop_thread(session_id, 'codex_thread_id', 'codex')

    def clear_cli_session_id(self, session_id: ChatId) -> None:
        """The Claude Code thread went stale: another engine took a turn in the same conversation."""
        self._drop_thread(session_id, 'cli_session_id', 'claude-code')

    def set_grok_session_id(self, session_id: ChatId, grok_id: str) -> None:
        """Bind Grok Build's thread so the next turn resumes it with `--resume`."""
        if grok_id:
            self._bind_thread(session_id, 'grok_session_id', grok_id)

    def clear_grok_session_id(self, session_id: ChatId) -> None:
        self._drop_thread(session_id, 'grok_session_id')

    def set_agy_conversation_id(self, session_id: ChatId, conversation_id: str) -> None:
        """Bind the Antigravity conversation (agy_warm.py resumes it next turn); kept in AGY_THREAD_COLUMN."""
        if conversation_id:
            self._bind_thread(session_id, AGY_THREAD_COLUMN, conversation_id)

    def clear_agy_conversation_id(self, session_id: ChatId) -> None:
        self._drop_thread(session_id, AGY_THREAD_COLUMN)

    # Engine label -> column of its native thread. API engines rebuild their context from the transcript every
    # turn and never go stale, so they are not listed. A new engine that keeps a thread adds one line here.
    _MACH_NATIVE = {
        'cli': 'cli_session_id',
        'codex': 'codex_thread_id',
        'grok-cli': 'grok_session_id',
        'antigravity-cli': AGY_THREAD_COLUMN,
    }
    # Engines whose stored request measurement belongs to their thread and goes with it.
    _MEASURED_BY = {'cli_session_id': 'claude-code', 'codex_thread_id': 'codex'}

    def clear_native_threads(self, session_id: ChatId, keep: str = '') -> list[str]:
        """Drop the native thread of EVERY engine except `keep`, the one running this turn.

        A native thread is valid only while it holds the whole conversation. As soon as another engine answers a
        turn, every other thread lacks it, and resuming one makes the engine "forget" the middle of the chat.
        Returns the engine labels cleared, for the run log."""
        kept_column = self._MACH_NATIVE.get(str(keep or ''), '')
        current = self.get_session(session_id) or {}
        cleared: list[str] = []
        for label, column in self._MACH_NATIVE.items():
            if column == kept_column or not (current.get(column) or ''):
                continue
            self._drop_thread(session_id, column, self._MEASURED_BY.get(column, ''))
            cleared.append(label)
        return cleared

    # ── titles ──

    def _untitled(self, session_id: ChatId) -> bool:
        """True for an existing conversation that has no title yet."""
        existing = self.get_session(session_id)
        return bool(existing) and not (existing.get('title') or '').strip()

    def auto_title(self, session_id: ChatId, first_user_message: str) -> str | None:
        """Title an untitled conversation after its first question; returns the title set, or None."""
        chosen = title_from_message(first_user_message) if self._untitled(session_id) else ''
        if chosen:
            self.rename(session_id, chosen)
        return chosen or None

    def name_group_session(self, session_id: ChatId, group_name: str) -> bool:
        """Name a bot's GROUP chat after the group: the whole group shares one thread, and a title from its first
        message ("[Chị Hoa] @Trợ lý A ...") names only whoever wrote first. Only an untitled chat is named (never
        over the owner's title) and only once the group's name is known; a new group may have none yet and the
        next turn tries again. True when a name was set."""
        group_title = ' '.join(str(group_name or '').split())[:80]
        applies = bool(group_title) and self._untitled(session_id)
        if applies:
            self.rename(session_id, group_title)
        return applies

    # ── search ──

    _sanitize_fts = staticmethod(_fts_safe_query)

    _HIT_FIELDS = (
        's.title, s.brain, s.engine, s.updated_at, COALESCE(s.pinned, 0) AS pinned, '
        'COALESCE(s.archived, 0) AS archived, s.project_id, s.channel'
    )

    def search(
        self,
        query: str,
        limit: int = 30,
        brain: Any = None,
        channel: str | None = None,
        also_channels: list[str] | None = None,
    ) -> list[Record]:
        """Full-text search over every conversation (FTS5 when available, LIKE otherwise), pinned chats first.

        `brain` takes the same spellings as list_sessions. `channel` empty searches every channel except team
        chats (opening a team chat from the main search would talk into it with the main brain); a channel
        limits it to that one plus `also_channels`, for the search box of one partner's history."""
        text = (query or '').strip()
        if not text:
            return []
        filters, filter_params = loc_brain(brain)
        scope = f' AND {filters}' if filters else ''
        scope_params = list(filter_params)
        wanted_channel = str(channel or '').strip()
        if wanted_channel:
            names = [wanted_channel] + [c for c in also_channels or [] if c and c != wanted_channel]
            if len(names) == 1:
                scope += ' AND s.channel = ?'
            else:
                scope += f' AND s.channel IN ({",".join("?" for _ in names)})'
            scope_params += names
        else:
            scope += " AND COALESCE(s.channel, '') NOT LIKE 'team:%' AND COALESCE(s.channel, '') NOT LIKE 'teammate:%'"
        match = _fts_safe_query(text) if self._fts_enabled else ''
        if match:
            try:
                return self._fts_hits(match, scope, scope_params, limit)
            except sqlite3.OperationalError:
                pass  # a MATCH that still fails after sanitising falls back to LIKE
        escaped = text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        result_rows = self._read(
            'SELECT m.session_id, m.role, m.ts, '
            'substr(m.content, max(1, instr(m.content, ?) - 30), 120) AS snippet, '
            f'{self._HIT_FIELDS} FROM messages m JOIN sessions s ON s.id = m.session_id '
            f"WHERE m.content LIKE ? ESCAPE '\\'{scope} ORDER BY pinned DESC, m.ts DESC LIMIT ?",
            [text, f'%{escaped}%', *scope_params, limit],
        )
        return [dict(row) for row in result_rows]

    def _fts_hits(
        self, match: str, scope: str, scope_params: list[Any], limit: int
    ) -> list[Record]:
        records = self._read(
            "SELECT m.session_id, m.role, m.ts, snippet(messages_fts, 0, '>>>', '<<<', '…', 12) AS snippet, "
            f'{self._HIT_FIELDS} FROM messages_fts '
            'JOIN messages m ON m.id = messages_fts.rowid JOIN sessions s ON s.id = m.session_id '
            f'WHERE messages_fts MATCH ?{scope} ORDER BY pinned DESC, rank LIMIT ?',
            [match, *scope_params, limit],
        )
        return [dict(row) for row in records]

    def close(self) -> None:
        """Close every reader, fold the WAL back into the main file and close the writer."""
        self._closed = True
        with self._rconns_lock:
            readers, self._rconns = list(self._rconns), weakref.WeakSet()
        for reader in readers:
            with contextlib.suppress(Exception):
                reader.close()
        with self._lock:
            with contextlib.suppress(Exception):
                self._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            self._conn.close()


class _ReaderConn(sqlite3.Connection):
    """A per-thread read connection (SessionStore._read_conn); subclassed only so it can be weakly referenced."""


# One store per process.
_store: SessionStore | None = None
_store_lock = threading.Lock()


def get_store() -> SessionStore:
    """The process-wide store, opened on first use (double-checked under a lock)."""
    global _store
    current = _store
    if current is None:
        with _store_lock:
            if _store is None:
                _store = SessionStore()
            current = _store
    return current
