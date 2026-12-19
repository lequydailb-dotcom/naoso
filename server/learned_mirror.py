"""Keep a copy of what chatbots and agents have learned inside the brain folder itself.

The learned knowledge (a chatbot's reply-policy judge, agent lessons, the agent judge) lives in
SQLite stores under STATE_DIR and is keyed by ids that only mean something on this machine
(`bot_<uuid>`, `ag_<hex>`, `tm_<hex>`). Copying a brain, moving it to another computer or restoring
it from GitHub therefore used to lose all of it. The SQLite stores remain the authority; this
module writes a JSON copy into the brain and reads it back into stores that do not have the data
yet, the same approach as `Naota/kanban.json` in server/tasks.py.

Files under `<brain>/Naota/learned/`:

* `bots/<bot slug>.json`: judge knowledge free of customer chat text (role profile, tuning values,
  lessons, per-chat threshold offsets, and bootstrap cases the model wrote from the Agent text).
* `bots/<bot slug>.private.json`: judge cases whose text came from customer chats (automatic or
  labelled by the owner).
* `agents/<agent slug>.json`: scoped agent lessons (revoked ones too, so a revoked lesson still
  stops it being learned again), active presentation lessons, the agent's judge profile and
  offsets.
* `agents/<agent slug>.private.json`: the agent's judge cases, whose features hold a chat excerpt.

Privacy: plain files travel with the GitHub brain backup, `*.private.json` never does (git_brain
`_backup_skip` and the managed `.gitignore`). A folder copy keeps everything; a GitHub restore
keeps everything except the private files.

Ids are translated when importing:

* A bot file goes to the local bot whose brain is this brain and whose `slug` matches. When two
  local bots of one brain share a slug nobody can tell which is meant, so neither is mirrored or
  imported (a log line says so).
* An agent file goes to the live `resonance_agents` row for (brain, slug). No agent key is created
  just to import; the import happens when the agent first receives a key
  (`resonance_store.AGENT_KEY_HOOKS`) or on the next tick.
* Scopes and judge contexts: `dm:<agent_key>` <-> `dm`, `*` <-> `*`, and `team:<tm_id>` <->
  `team-name:<team name>` (dropped when the name is empty or not unique in the brain).

An import only fills sections that are still EMPTY locally (a bot with its own lessons keeps them),
stays inside the stores' limits and happens once per file content. `STATE_DIR/learned_mirror.json`
remembers, for each mirror file, the hash last seen or imported, the hash this machine last wrote
and the hash of the local data last exported. A file is rewritten only when the local data changed
since the last export, so two machines sharing a brain through GitHub do not keep overwriting each
other, and a file is deleted only if this machine wrote it (or when forced after "forget" or a bot
deletion).

An entity that learned nothing produces no file, and reading never creates a SQLite store.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import brain_ident
import config as cfgmod

VERSION = 1
PRIVATE_SUFFIX = '.private.json'
STATE_NAME = 'learned_mirror.json'
TICK_S = 600  # the background loop syncs every 10 minutes
FIRST_TICK_S = 90  # plus one pass shortly after start-up
AGENT_CASES_MAX = 500  # at most this many of the newest agent judge cases are imported
AGENT_REVOKED_MAX = 200  # and this many of the newest revoked agent lessons

_mirror_lock = threading.RLock()
# Store factories handed over by main.py; each takes `create` and returns the store or None.
_store_factories: dict[str, Callable[[bool], Any] | None] = {'resonance': None, 'judge': None}
# Stores this module opened itself when main.py gave no factory, by "<prefix>:<path>".
_cache: dict[str, Any] = {}

_BOT_SECTIONS = ('role_profile', 'tuning', 'lessons', 'threshold_offsets', 'cases')
_KIND_FOLDERS = (('bot', 'bots'), ('agent', 'agents'))
_TEAM_NAME_PREFIX = 'team-name:'


def configure(
    resonance: Callable[[bool], Any] | None = None, judge: Callable[[bool], Any] | None = None
) -> None:
    """Let main.py share its lazily built stores. A factory takes `create` and returns the store,
    or None when the store does not exist and `create` is False."""
    _store_factories.update(resonance=resonance, judge=judge)


def _log(message: str) -> None:
    print(f'[learned mirror] {message}', file=sys.stderr)


# ---- Files and hashes ---------------------------------------------------------------------------


def learned_dir(root: Any) -> Path:
    return Path(root) / 'Naota' / 'learned'


def _mirror_paths(brain_root: str, kind: str, stem: str) -> tuple[Path, Path]:
    """(public file, private file) of one mirrored bot or agent."""
    folder = learned_dir(brain_root) / ('bots' if kind == 'bot' else 'agents')
    return folder / (stem + '.json'), folder / (stem + PRIVATE_SUFFIX)


def _file_stem(slug: Any) -> str:
    """`slug` when it is safe as a file name inside `Naota/learned/<kind>/`, else ""."""
    candidate = str(slug or '').strip()
    if not candidate or len(candidate) > 120:
        return ''
    if candidate.startswith('.') or '..' in candidate:
        return ''
    if any(char in candidate for char in '/\\\0:'):
        return ''
    # "<x>.private" would collide with the private file of slug "<x>".
    if candidate.endswith('.private'):
        return ''
    return candidate


def _content_key(doc: dict) -> str:
    """The document as compact sorted JSON, minus its `updated` stamp: equal data, equal text."""
    without_stamp = {field: value for field, value in doc.items() if field != 'updated'}
    return json.dumps(without_stamp, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_digest(path: Path) -> str | None:
    try:
        content = path.read_bytes()
    except OSError:
        return None
    return _digest(content)


def _utc_stamp() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time()))


def _write_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + '.tmp')  # the backup skips `.tmp` files
    with open(staging, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(text)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass  # not every file system supports it; the replace below still happens
    os.replace(staging, path)


def _pretty_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + '\n'


class _SyncLedger:
    """The `learned_mirror.json` record:
    {"version": 1, "files": {absolute path: {"seen", "wrote", "local", "imported"}}}."""

    def __init__(self):
        self.path = Path(cfgmod.STATE_DIR) / STATE_NAME
        self.changed = False
        self.files = self._read()

    def _read(self) -> dict:
        try:
            stored = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        if isinstance(stored, dict) and isinstance(stored.get('files'), dict):
            return stored['files']
        return {}

    def entry(self, path: Path) -> dict:
        return dict(self.files.get(str(path)) or {})

    def update(self, path: Path, record: dict) -> None:
        key = str(path)
        if self.files.get(key) == record:
            return
        self.files[key] = record
        self.changed = True

    def forget(self, path: Path) -> None:
        if self.files.pop(str(path), None) is not None:
            self.changed = True

    def brain_roots(self) -> list[str]:
        """The brain of every tracked file (`<brain>/Naota/learned/<kind>/<file>`)."""
        roots = []
        for tracked in self.files:
            ancestors = Path(tracked).parents
            if len(ancestors) > 3:
                roots.append(str(ancestors[3]))
        return roots

    def flush(self) -> None:
        if not self.changed:
            return
        try:
            _write_atomically(self.path, _pretty_json({'version': VERSION, 'files': self.files}))
        except OSError as exc:
            _log(f'state not saved: {exc}')
            return
        self.changed = False


# ---- Stores (opened for reading only when they already exist) ----------------------------------


def _reply_policy():
    import chatbot_reply_policy_store

    return chatbot_reply_policy_store


def _reply_policy_db_exists() -> bool:
    return _reply_policy().db_path().exists()


def _own_store(prefix: str, path: Path, create: bool, opener: Callable[[Path], Any]):
    if not create and not path.is_file():
        return None
    cache_key = f'{prefix}:{path}'
    if cache_key not in _cache:
        _cache[cache_key] = opener(path)
    return _cache[cache_key]


def _resonance(create: bool = False):
    factory = _store_factories.get('resonance')
    if factory is not None:
        return factory(create)

    def open_goal_store(path: Path):
        import resonance_store

        return resonance_store.GoalStore(path)

    return _own_store('rs', Path(cfgmod.STATE_DIR) / 'resonance.sqlite3', create, open_goal_store)


def _judge(create: bool = False):
    factory = _store_factories.get('judge')
    if factory is not None:
        return factory(create)
    import agent_judge_store

    store_path = Path(cfgmod.STATE_DIR) / agent_judge_store.STORE_NAME
    return _own_store('aj', store_path, create, agent_judge_store.JudgeStore)


def _table_exists(conn, table: str) -> bool:
    found = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return found is not None


def _read_teams() -> list[dict]:
    """Rows of `team.sqlite3`, opened read-only; [] when that store is absent."""
    db_file = Path(cfgmod.STATE_DIR) / 'team.sqlite3'
    if not db_file.is_file():
        return []
    read_only_uri = f'file:{db_file.as_posix()}?mode=ro'
    try:
        with closing(sqlite3.connect(read_only_uri, uri=True, timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            if not _table_exists(conn, 'teams'):
                return []
            query = 'SELECT team_id, brain_id, name, status FROM teams'
            return [dict(row) for row in conn.execute(query)]
    except sqlite3.Error as exc:
        _log(f'teams unreadable: {exc}')
        return []


class _TeamScopes:
    """Translate team scopes of one brain between local team ids and team names. A name used by
    two live teams translates to nothing."""

    def __init__(self, root: str, teams: list[dict]):
        in_brain = [team for team in teams if brain_ident.same_brain(team.get('brain_id'), root)]
        self.name_of = {team['team_id']: str(team.get('name') or '').strip() for team in in_brain}
        live_ids_by_name: dict[str, list[str]] = {}
        for team in in_brain:
            if team.get('status') == 'archived':
                continue
            label = str(team.get('name') or '').strip()
            live_ids_by_name.setdefault(label, []).append(team['team_id'])
        self.id_of = {
            label: ids[0] for label, ids in live_ids_by_name.items() if label and len(ids) == 1
        }

    def scope_out(self, scope: str, key: str) -> str | None:
        """Local scope -> portable scope, or None when it cannot travel."""
        local = str(scope or '')
        if local == '*':
            return '*'
        if local == 'dm:' + key:
            return 'dm'
        if not local.startswith('team:'):
            return None
        label = self.name_of.get(local[len('team:') :], '')
        if label and label in self.id_of:
            return _TEAM_NAME_PREFIX + label
        return None

    def scope_in(self, scope: str, key: str) -> str | None:
        """Portable scope -> local scope, or None when this machine has no match."""
        portable = str(scope or '')
        if portable == '*':
            return '*'
        if portable == 'dm':
            return 'dm:' + key
        if not portable.startswith(_TEAM_NAME_PREFIX):
            return None
        team_id = self.id_of.get(portable[len(_TEAM_NAME_PREFIX) :])
        return f'team:{team_id}' if team_id else None


def _decoded(value: Any) -> Any:
    """A JSON column as data: text is parsed, a dict or list passes, anything else (or JSON null)
    becomes {}."""
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
    elif isinstance(value, (dict, list)):
        parsed = value
    else:
        parsed = {}
    return {} if parsed is None else parsed


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _dict_items(value: Any) -> list[dict]:
    return [item for item in (value or []) if isinstance(item, dict)]


def _row_exists(conn, sql: str, params: tuple) -> bool:
    return conn.execute(sql, params).fetchone() is not None


# ---- Bots: export -------------------------------------------------------------------------------


def _bot_case_record(row) -> dict:
    return {
        'chat_id': row['chat_id'] or '',
        'ts': row['ts'],
        'text': row['text'] or '',
        'tokens': row['tokens'] or '',
        'features': _decoded(row['features_json']),
        'correct_verdict': row['correct_verdict'],
        'reason': row['reason'] or '',
        'source': row['source'],
        'weight': row['weight'],
    }


def _bot_knowledge(bot_id: str) -> tuple[dict, list[dict]]:
    """(shareable sections, private cases) of one bot; empty when the judge store is absent."""
    shareable: dict = {
        'role_profile': None,
        'tuning': {},
        'lessons': [],
        'threshold_offsets': [],
        'cases': [],
    }
    private_cases: list[dict] = []
    if not _reply_policy_db_exists():
        return shareable, private_cases
    store = _reply_policy()
    bot_key = (str(bot_id),)
    with store._lock, store._conn() as conn:
        profile = conn.execute(
            'SELECT generated_text, agent_hash, updated_ts FROM role_profiles WHERE bot_id=?',
            bot_key,
        ).fetchone()
        if profile is not None and (profile['generated_text'] or profile['agent_hash']):
            shareable['role_profile'] = {
                'generated_text': profile['generated_text'] or '',
                'agent_hash': profile['agent_hash'] or '',
                'updated_ts': profile['updated_ts'],
            }
        tuning_rows = conn.execute(
            'SELECT key, value FROM tuning WHERE bot_id=? ORDER BY key', bot_key
        )
        shareable['tuning'] = {row['key']: row['value'] for row in tuning_rows}
        lesson_rows = conn.execute(
            'SELECT text, ts, source FROM lessons WHERE bot_id=? ORDER BY id', bot_key
        )
        shareable['lessons'] = [
            {'text': row['text'], 'source': row['source'] or '', 'ts': row['ts']}
            for row in lesson_rows
        ]
        offset_rows = conn.execute(
            'SELECT chat_id, offset, updated_ts FROM threshold_offsets '
            'WHERE bot_id=? ORDER BY chat_id',
            bot_key,
        )
        shareable['threshold_offsets'] = [
            {'chat_id': row['chat_id'], 'offset': row['offset'], 'updated_ts': row['updated_ts']}
            for row in offset_rows
        ]
        case_rows = conn.execute('SELECT * FROM cases WHERE bot_id=? ORDER BY ts, id', bot_key)
        for row in case_rows:
            # Bootstrap cases were written by the model from the Agent text: no customer words.
            target = shareable['cases'] if row['source'] == 'bootstrap' else private_cases
            target.append(_bot_case_record(row))
    return shareable, private_cases


def _bot_docs(bot: dict) -> tuple[dict | None, dict | None]:
    shareable, private_cases = _bot_knowledge(bot['id'])
    slug = bot.get('slug') or ''
    header = {
        'slug': slug,
        'name': bot.get('name') or '',
        'agent_slug': str((bot.get('agent') or {}).get('slug') or ''),
    }
    stamp = _utc_stamp()
    public_doc = None
    if any(shareable[section] for section in _BOT_SECTIONS):
        public_doc = {'version': VERSION, 'kind': 'bot', 'bot': header, 'updated': stamp}
        public_doc.update(shareable)
    private_doc = None
    if private_cases:
        private_doc = {
            'version': VERSION,
            'kind': 'bot-private',
            'bot': {'slug': slug},
            'updated': stamp,
            'cases': private_cases,
        }
    return public_doc, private_doc


# ---- Bots: import -------------------------------------------------------------------------------


def _insert_bot_cases(
    conn, bot_id: str, rows: list, bootstrap: bool, now: float, chats: set
) -> int:
    """Add mirrored judge cases to one bot without their old local ids. Every chat id touched is
    added to `chats` so the caller can trim per chat afterwards."""
    store = _reply_policy()
    inserted = 0
    for case in rows:
        if not isinstance(case, dict) or not case.get('correct_verdict'):
            continue
        source = 'bootstrap' if bootstrap else str(case.get('source') or 'auto')
        if source == 'bootstrap' and not bootstrap:
            continue  # bootstrap cases may only come from the shareable file
        text = str(case.get('text') or '')[: store.TEXT_MAX]
        tokens = str(case.get('tokens') or '') or ' '.join(store.tokens_of(text))
        chat_id = str(case.get('chat_id') or '')
        features = json.dumps(case.get('features') or {}, ensure_ascii=False)
        conn.execute(
            'INSERT INTO cases(bot_id, chat_id, ts, text, tokens, features_json, '
            'correct_verdict, reason, source, weight) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (
                bot_id,
                chat_id,
                _number(case.get('ts'), now),
                text,
                tokens,
                features,
                str(case['correct_verdict']),
                str(case.get('reason') or '')[:200],
                source,
                _number(case.get('weight'), 1.0),
            ),
        )
        chats.add(chat_id)
        inserted += 1
    return inserted


def _unique_bot_lessons(store, lessons: list[dict], now: float) -> list[tuple]:
    """(line, ts, source) per lesson, the first of lessons with the same words winning."""
    kept, seen_words = [], set()
    for lesson in lessons:
        line = ' '.join(str(lesson['text']).split())[:200]
        words = ' '.join(store.tokens_of(line))
        if words in seen_words:
            continue
        seen_words.add(words)
        kept.append((line, _number(lesson.get('ts'), now), str(lesson.get('source') or '')))
    return kept


def _import_bot(bot_id: str, pub: dict | None, priv: dict | None) -> dict[str, int]:
    """Fill the still-empty sections of one local bot from its mirror documents and count the
    rows added per section."""
    store = _reply_policy()
    bot = str(bot_id)
    counts = dict.fromkeys(
        ('lessons', 'tuning', 'offsets', 'role_profile', 'cases', 'private_cases'), 0
    )
    shared = pub if isinstance(pub, dict) and pub.get('kind') == 'bot' else {}
    private = priv if isinstance(priv, dict) and priv.get('kind') == 'bot-private' else {}
    has_shared = any(shared.get(section) for section in _BOT_SECTIONS)
    if not has_shared and not private.get('cases'):
        return counts
    now = time.time()
    touched_chats: set = set()
    with store._lock, store._conn() as conn:
        profile = shared.get('role_profile')
        if isinstance(profile, dict) and not _row_exists(
            conn, 'SELECT 1 FROM role_profiles WHERE bot_id=?', (bot,)
        ):
            conn.execute(
                'INSERT INTO role_profiles(bot_id, generated_text, agent_hash, updated_ts) '
                'VALUES(?,?,?,?)',
                (
                    bot,
                    str(profile.get('generated_text') or '')[:3000],
                    str(profile.get('agent_hash') or ''),
                    _number(profile.get('updated_ts'), now),
                ),
            )
            counts['role_profile'] = 1
        tuning = shared.get('tuning')
        for knob, setting in sorted((tuning if isinstance(tuning, dict) else {}).items()):
            counts['tuning'] += conn.execute(
                'INSERT OR IGNORE INTO tuning(bot_id, key, value, updated_ts) VALUES(?,?,?,?)',
                (bot, str(knob), str(setting), now),
            ).rowcount
        lessons = [
            lesson
            for lesson in _dict_items(shared.get('lessons'))
            if str(lesson.get('text') or '').strip()
        ]
        if lessons and not _row_exists(
            conn, 'SELECT 1 FROM lessons WHERE bot_id=? LIMIT 1', (bot,)
        ):
            for line, ts, source in _unique_bot_lessons(store, lessons, now)[-store.MAX_LESSONS :]:
                conn.execute(
                    'INSERT INTO lessons(bot_id, text, ts, source) VALUES(?,?,?,?)',
                    (bot, line, ts, source),
                )
                counts['lessons'] += 1
        limit = store.OFFSET_LIMIT
        for entry in shared.get('threshold_offsets') or []:
            if not isinstance(entry, dict) or not str(entry.get('chat_id') or ''):
                continue
            clamped = max(-limit, min(limit, _number(entry.get('offset'))))
            counts['offsets'] += conn.execute(
                'INSERT OR IGNORE INTO threshold_offsets(bot_id, chat_id, offset, updated_ts) '
                'VALUES(?,?,?,?)',
                (bot, str(entry['chat_id']), clamped, _number(entry.get('updated_ts'), now)),
            ).rowcount
        bootstrap_cases = shared.get('cases') or []
        if bootstrap_cases and not _row_exists(
            conn, "SELECT 1 FROM cases WHERE bot_id=? AND source='bootstrap' LIMIT 1", (bot,)
        ):
            counts['cases'] = _insert_bot_cases(
                conn, bot, bootstrap_cases, True, now, touched_chats
            )
        chat_cases = private.get('cases') or []
        if chat_cases and not _row_exists(
            conn, "SELECT 1 FROM cases WHERE bot_id=? AND source!='bootstrap' LIMIT 1", (bot,)
        ):
            counts['private_cases'] = _insert_bot_cases(
                conn, bot, chat_cases, False, now, touched_chats
            )
        if touched_chats:
            # Respect the store's caps: the bot-wide one, then each chat that got cases.
            store._trim_cases(conn, bot, '', now)
            for chat_id in sorted(touched_chats):
                if chat_id:
                    store._trim_cases(conn, bot, chat_id, now)
    return counts


# ---- Agents: export -----------------------------------------------------------------------------


def _agent_rows(rs) -> list[dict] | None:
    """The live agents, or None when their registry cannot be read (agent files are then left as
    they are)."""
    query = (
        'SELECT agent_key, brain_id, slug, status FROM resonance_agents '
        "WHERE status IN ('active','missing')"
    )
    try:
        with closing(rs._conn()) as conn:
            return [dict(row) for row in conn.execute(query)]
    except sqlite3.Error as exc:
        _log(f'agent registry unreadable: {exc}')
        return None


_PRESENTATION_FIELDS = (
    'lane',
    'key',
    'from_value',
    'to_value',
    'scope',
    'policy_version',
    'status_reason',
    'decided_by',
    'decided_at',
    'created_at',
)
_JUDGE_CASE_FIELDS = ('text_sha', 'label', 'weight', 'source', 'created_at')


def _agent_lesson_records(conn, agent_key: str, scopes: _TeamScopes) -> list[dict]:
    if not _table_exists(conn, 'agent_lessons'):
        return []
    records = []
    rows = conn.execute(
        'SELECT * FROM agent_lessons WHERE agent_key=? '
        "AND status IN ('active','revoked') ORDER BY created_at, id",
        (agent_key,),
    )
    for row in rows:
        portable = scopes.scope_out(row['scope'], agent_key)
        if portable is None:
            continue
        record = {field: row[field] for field in ('kind', 'text', 'source', 'status')}
        record.update(
            scope=portable,
            created_at=row['created_at'],
            revoked_at=row['revoked_at'],
            revoked_by=row['revoked_by'] or '',
            revoke_reason=row['revoke_reason'] or '',
        )
        records.append(record)
    return records


def _presentation_records(conn, brain_id: str, agent_key: str) -> list[dict]:
    rows = conn.execute(
        'SELECT * FROM lessons WHERE brain_id=? AND agent_key=? '
        "AND lane='presentation' AND status='active' AND goal_id='' ORDER BY created_at, id",
        (brain_id, agent_key),
    )
    return [{field: row[field] for field in _PRESENTATION_FIELDS} for row in rows]


def _judge_export(conn, agent_key: str, scopes: _TeamScopes) -> tuple[dict, list[dict]]:
    """(judge section of the shareable file, judge cases for the private file)."""
    judge: dict = {}
    profile = conn.execute('SELECT * FROM profiles WHERE agent_key=?', (agent_key,)).fetchone()
    if profile is not None:
        judge['profile'] = {
            field: profile[field]
            for field in ('role_text', 'eagerness', 'role_hash', 'eagerness_source')
        }
    offsets = []
    offset_rows = conn.execute(
        'SELECT context_ref, offset, updated_at FROM offsets WHERE agent_key=? ORDER BY context_ref',
        (agent_key,),
    )
    for row in offset_rows:
        context = scopes.scope_out(row['context_ref'], agent_key)
        if context in (None, '*'):
            continue
        offsets.append(
            {'context': context, 'offset': row['offset'], 'updated_at': row['updated_at']}
        )
    if offsets:
        judge['offsets'] = offsets
    cases = []
    case_rows = conn.execute(
        'SELECT * FROM cases WHERE agent_key=? ORDER BY created_at, id', (agent_key,)
    )
    for row in case_rows:
        context = scopes.scope_out(row['context_ref'], agent_key)
        if context in (None, '*'):
            continue
        record = {field: row[field] for field in _JUDGE_CASE_FIELDS}
        record['context'] = context
        record['features'] = _decoded(row['features_json'])
        cases.append(record)
    return judge, cases


def _agent_docs(agent: dict, teams: _TeamScopes) -> tuple[dict | None, dict | None]:
    agent_key, brain_id = agent['agent_key'], agent['brain_id']
    lessons: list[dict] = []
    presentation: list[dict] = []
    goals = _resonance(False)
    if goals is not None:
        with closing(goals._conn()) as conn:
            lessons = _agent_lesson_records(conn, agent_key, teams)
            presentation = _presentation_records(conn, brain_id, agent_key)
    judge: dict = {}
    judge_cases: list[dict] = []
    judges = _judge(False)
    if judges is not None:
        with closing(judges._conn()) as conn:
            judge, judge_cases = _judge_export(conn, agent_key, teams)
    stamp = _utc_stamp()
    identity = {'slug': agent['slug']}
    public_doc = None
    if lessons or presentation or judge:
        public_doc = {
            'version': VERSION,
            'kind': 'agent',
            'agent': identity,
            'updated': stamp,
            'lessons': lessons,
            'presentation': presentation,
            'judge': judge,
        }
    private_doc = None
    if judge_cases:
        private_doc = {
            'version': VERSION,
            'kind': 'agent-private',
            'agent': dict(identity),
            'updated': stamp,
            'judge_cases': judge_cases,
        }
    return public_doc, private_doc


# ---- Agents: import -----------------------------------------------------------------------------


def _lessons_to_insert(lesson_api, entries: list[dict], agent_key: str, scopes, now: float):
    """Choose which mirrored agent lessons to insert, as ((scope, kind, text, norm, source,
    created, entry), status) sorted oldest first.

    Per scope, duplicates of the same words keep their newest copy and the store's active cap is
    honoured with the owner's lessons first; only the newest revoked lessons are taken.
    """
    active_by_scope: dict[str, list[tuple]] = {}
    revoked: list[tuple] = []
    for entry in entries:
        scope = scopes.scope_in(entry.get('scope'), agent_key)
        text = lesson_api.clean_text(entry.get('text'))
        norm = lesson_api.text_key(text)
        if scope is None or not norm:
            continue
        if entry.get('kind') not in lesson_api.KINDS:
            continue
        if entry.get('source') not in lesson_api.SOURCES:
            continue
        candidate = (
            scope,
            entry['kind'],
            text,
            norm,
            entry['source'],
            _number(entry.get('created_at'), now),
            entry,
        )
        status = entry.get('status')
        if status == 'active':
            active_by_scope.setdefault(scope, []).append(candidate)
        elif status == 'revoked':
            revoked.append(candidate)

    def created(candidate):
        return candidate[5]

    chosen: list[tuple] = []
    for candidates in active_by_scope.values():
        newest_per_text: dict[str, tuple] = {}
        for candidate in candidates:
            newest_per_text[candidate[3]] = candidate
        ranked = sorted(
            newest_per_text.values(), key=lambda c: (c[4] == 'owner', c[5]), reverse=True
        )
        chosen.extend((candidate, 'active') for candidate in ranked[: lesson_api.SCOPE_ACTIVE_CAP])
    newest_revoked = sorted(revoked, key=created)[-AGENT_REVOKED_MAX:]
    chosen.extend((candidate, 'revoked') for candidate in newest_revoked)
    return sorted(chosen, key=lambda pair: created(pair[0]))


def _import_agent_lessons(conn, lesson_api, agent_key, entries, scopes, now) -> int:
    added = 0
    for (scope, kind, text, norm, source, created, entry), status in _lessons_to_insert(
        lesson_api, entries, agent_key, scopes, now
    ):
        was_revoked = status == 'revoked'
        revoked_at = _number(entry.get('revoked_at'), now) if was_revoked else None
        revoked_by = str(entry.get('revoked_by') or '') if was_revoked else ''
        revoke_reason = str(entry.get('revoke_reason') or '')[:200] if was_revoked else ''
        cursor = conn.execute(
            'INSERT INTO agent_lessons(agent_key, scope, kind, text, text_norm, source, '
            'source_refs_json, status, created_at, revoked_at, revoked_by, revoke_reason) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                agent_key,
                scope,
                kind,
                text,
                norm,
                source,
                '[]',
                status,
                created,
                revoked_at,
                revoked_by,
                revoke_reason,
            ),
        )
        detail = {'scope': scope, 'status': status}
        lesson_api._event(conn, int(cursor.lastrowid), agent_key, 'import', 'mirror', detail, now)
        added += 1
    return added


def _import_presentation(goals, conn, brain_id, agent_key, entries, now) -> int:
    added = 0
    for entry in entries:
        if entry.get('lane') != 'presentation' or not str(entry.get('key') or ''):
            continue
        new_id = goals._insert_lesson(
            conn,
            brain_id,
            agent_key,
            'presentation',
            str(entry['key']),
            str(entry.get('from_value') or ''),
            str(entry.get('to_value') or ''),
            'active',
            now,
            reason='imported',
            scope=str(entry.get('scope') or 'agent'),
        )
        if new_id:
            added += 1
    return added


def _import_judge(judge: dict, cases: list[dict], agent_key, scopes, now, counts) -> None:
    import agent_judge_store

    judges = _judge(True)
    profile = judge.get('profile')
    if not isinstance(profile, dict):
        profile = None
    with judges._Tx(judges) as conn:
        if profile and not _row_exists(
            conn, 'SELECT 1 FROM profiles WHERE agent_key=?', (agent_key,)
        ):
            eagerness = profile.get('eagerness')
            if eagerness not in agent_judge_store.EAGERNESS:
                eagerness = agent_judge_store.DEFAULT_EAGERNESS
            conn.execute(
                'INSERT INTO profiles(agent_key, role_text, eagerness, role_hash, '
                'eagerness_source, updated_at) VALUES(?,?,?,?,?,?)',
                (
                    agent_key,
                    str(profile.get('role_text') or '')[:2000],
                    eagerness,
                    str(profile.get('role_hash') or ''),
                    str(profile.get('eagerness_source') or ''),
                    now,
                ),
            )
            counts['judge_profile'] = 1
        for entry in judge.get('offsets') or []:
            portable = entry.get('context') if isinstance(entry, dict) else None
            context = scopes.scope_in(portable, agent_key)
            if context in (None, '*'):
                continue
            counts['judge_offsets'] += conn.execute(
                'INSERT OR IGNORE INTO offsets(agent_key, context_ref, offset, updated_at) '
                'VALUES(?,?,?,?)',
                (
                    agent_key,
                    context,
                    agent_judge_store.clamp_offset(_number(entry.get('offset'))),
                    _number(entry.get('updated_at'), now),
                ),
            ).rowcount
        if not cases or _row_exists(
            conn, 'SELECT 1 FROM cases WHERE agent_key=? LIMIT 1', (agent_key,)
        ):
            return
        newest = sorted(cases, key=lambda case: _number(case.get('created_at')))[-AGENT_CASES_MAX:]
        for case in newest:
            context = scopes.scope_in(case.get('context'), agent_key)
            if context in (None, '*') or not case.get('label'):
                continue
            features = json.dumps(case.get('features') or {}, ensure_ascii=False, sort_keys=True)
            conn.execute(
                'INSERT INTO cases(agent_key, context_ref, text_sha, features_json, label, '
                'weight, decision_id, source, created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                (
                    agent_key,
                    context,
                    str(case.get('text_sha') or ''),
                    features,
                    str(case['label']),
                    _number(case.get('weight'), 1.0),
                    None,
                    str(case.get('source') or ''),
                    _number(case.get('created_at'), now),
                ),
            )
            counts['judge_cases'] += 1


def _import_agent(
    agent: dict, teams: _TeamScopes, pub: dict | None, priv: dict | None
) -> dict[str, int]:
    agent_key, brain_id = agent['agent_key'], agent['brain_id']
    counts = dict.fromkeys(
        ('lessons', 'presentation', 'judge_profile', 'judge_offsets', 'judge_cases'), 0
    )
    shared = pub if isinstance(pub, dict) and pub.get('kind') == 'agent' else {}
    private = priv if isinstance(priv, dict) and priv.get('kind') == 'agent-private' else {}
    now = time.time()
    lessons = _dict_items(shared.get('lessons'))
    presentation = _dict_items(shared.get('presentation'))
    if lessons or presentation:
        import agent_lessons

        goals = _resonance(True)
        agent_lessons.ensure(goals)
        with goals._Tx(goals) as conn:
            if lessons and not _row_exists(
                conn, 'SELECT 1 FROM agent_lessons WHERE agent_key=? LIMIT 1', (agent_key,)
            ):
                counts['lessons'] += _import_agent_lessons(
                    conn, agent_lessons, agent_key, lessons, teams, now
                )
            if presentation and not _row_exists(
                conn,
                'SELECT 1 FROM lessons WHERE brain_id=? AND agent_key=? '
                "AND lane='presentation' AND status='active' LIMIT 1",
                (brain_id, agent_key),
            ):
                counts['presentation'] += _import_presentation(
                    goals, conn, brain_id, agent_key, presentation, now
                )
    judge = shared.get('judge')
    if not isinstance(judge, dict):
        judge = {}
    judge_cases = _dict_items(private.get('judge_cases'))
    if judge or judge_cases:
        _import_judge(judge, judge_cases, agent_key, teams, now, counts)
    return counts


# ---- Syncing one mirrored entity ----------------------------------------------------------------


class _Entity:
    """A local bot or agent that a pair of mirror files belongs to."""

    def __init__(
        self,
        kind: str,
        name: str,
        ident: str,
        build: Callable[[], tuple[dict | None, dict | None]],
        load: Callable[[dict | None, dict | None], dict[str, int]],
    ):
        self.kind = kind
        self.name = name
        self.ident = ident  # the local bot id or agent key
        self.build = build  # () -> (public doc, private doc) of the local data
        self.load = load  # (public doc, private doc) -> imported row counts


def _read_doc(path: Path) -> dict | None:
    """A mirror document this version understands, or None."""
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(doc, dict):
            return None
        return doc if int(doc.get('version') or 0) <= VERSION else None
    except (OSError, ValueError, TypeError):
        return None


def _remove_mirror_file(ledger: _SyncLedger, path: Path, on_disk: str | None, force: bool):
    record = ledger.entry(path)
    if on_disk is None:
        ledger.forget(path)
        return ''
    if not force and record.get('wrote') != on_disk:
        return ''  # written by another machine: not ours to delete
    try:
        path.unlink()
    except OSError as exc:
        _log(f'cannot delete {path}: {exc}')
        return ''
    ledger.forget(path)
    return 'deleted'


def _write_or_delete(ledger: _SyncLedger, path: Path, doc: dict | None, force: bool) -> str:
    """Make one mirror file match the local data: 'wrote', 'deleted' or '' (nothing done)."""
    on_disk = _file_digest(path)
    if doc is None:
        return _remove_mirror_file(ledger, path, on_disk, force)
    record = ledger.entry(path)
    content = _content_key(doc)
    local_digest = _digest(content.encode('utf-8'))
    if on_disk is not None:
        if record.get('local') == local_digest:
            return ''  # the local data has not changed since this machine last exported it
        existing = _read_doc(path)
        if existing is not None and _content_key(existing) == content:
            ledger.update(
                path, {**record, 'local': local_digest, 'seen': on_disk, 'wrote': on_disk}
            )
            return ''
    text = _pretty_json(doc)
    try:
        _write_atomically(path, text)
    except OSError as exc:
        _log(f'cannot write {path}: {exc}')
        return ''
    written = _digest(text.encode('utf-8'))
    ledger.update(path, {**record, 'local': local_digest, 'seen': written, 'wrote': written})
    return 'wrote'


def _bump(report: dict, key: str, amount: int = 1) -> None:
    report[key] = report.get(key, 0) + amount


def _process(
    ledger: _SyncLedger,
    root: str,
    kind: str,
    name: str,
    ent: _Entity | None,
    *,
    blocked: bool = False,
    force: bool = False,
    report: dict | None = None,
) -> None:
    """Import new mirror content into `ent` (empty sections only), then export its current data.

    With no entity, files this machine wrote are removed (the bot moved or was deleted, the agent
    retired), unless `blocked` (ambiguous slug, unreadable registry) says to leave them alone.
    """
    if report is None:
        report = {}
    public_path, private_path = _mirror_paths(root, kind, name)
    if ent is None:
        if not blocked:
            for path in (public_path, private_path):
                if _write_or_delete(ledger, path, None, False) == 'deleted':
                    _bump(report, 'deleted')
        return
    incoming = {'public': None, 'private': None}
    changed_files: list[tuple[Path, str]] = []
    for which, path in (('public', public_path), ('private', private_path)):
        on_disk = _file_digest(path)
        if on_disk is not None and on_disk != ledger.entry(path).get('seen'):
            incoming[which] = _read_doc(path)
            changed_files.append((path, on_disk))
    if changed_files:
        try:
            counts = ent.load(incoming['public'], incoming['private'])
        except Exception as exc:  # noqa: BLE001 - a broken file must not stop the other entities
            _log(f'import {kind} {name} failed: {type(exc).__name__}: {exc}')
            return
        for path, on_disk in changed_files:
            ledger.update(path, {**ledger.entry(path), 'seen': on_disk, 'imported': on_disk})
        imported = sum(counts.values())
        if imported:
            _bump(report, 'imported', imported)
            _log(
                f'imported {imported} rows into {kind} {name} ({ent.ident}) from {learned_dir(root)}'
            )
    try:
        public_doc, private_doc = ent.build()
    except Exception as exc:  # noqa: BLE001
        _log(f'export {kind} {name} failed: {type(exc).__name__}: {exc}')
        return
    for path, doc in ((public_path, public_doc), (private_path, private_doc)):
        outcome = _write_or_delete(ledger, path, doc, force)
        if outcome:
            _bump(report, outcome)


def _mirror_stem(file_name: str) -> str | None:
    if file_name.endswith(PRIVATE_SUFFIX):
        return file_name[: -len(PRIVATE_SUFFIX)]
    if file_name.endswith('.json'):
        return file_name[: -len('.json')]
    return None


def _listed(root: str) -> dict[tuple[str, str], bool]:
    """(kind, name) of every mirror file found in the brain."""
    found: dict[tuple[str, str], bool] = {}
    for kind, folder in _KIND_FOLDERS:
        try:
            file_names = os.listdir(learned_dir(root) / folder)
        except OSError:
            continue
        for file_name in file_names:
            stem = _mirror_stem(file_name)
            if stem is not None and _file_stem(stem):
                found[(kind, stem)] = True
    return found


# ---- Snapshot of the local bots and agents ------------------------------------------------------


def _bot_root(bot: dict) -> str:
    brain = brain_ident.canonical(bot.get('brain'))
    if brain and os.path.isdir(brain):
        return brain
    return ''


def _load_bots() -> list[dict] | None:
    try:
        import chatbot_store

        with chatbot_store._lock:
            return [dict(bot) for bot in chatbot_store._load()['bots']]
    except Exception as exc:  # noqa: BLE001
        _log(f'bots unreadable: {type(exc).__name__}: {exc}')
        return None


class _World:
    """The local bots and agents at one moment, grouped by brain folder."""

    def __init__(self):
        self.bot_list = _load_bots()
        self.bots_readable = self.bot_list is not None
        self.bot_by: dict[str, dict[str, list[dict]]] = {}
        for bot in self.bot_list or []:
            brain, stem = _bot_root(bot), _file_stem(bot.get('slug'))
            if brain and stem:
                self.bot_by.setdefault(brain, {}).setdefault(stem, []).append(bot)
        goals = _resonance(False)
        agents = [] if goals is None else _agent_rows(goals)
        self.agents_readable = agents is not None
        self.agent_by: dict[str, dict[str, dict]] = {}
        for agent in agents or []:
            brain = brain_ident.canonical(agent.get('brain_id'))
            stem = _file_stem(agent.get('slug'))
            if brain and stem and os.path.isdir(brain):
                self.agent_by.setdefault(brain, {})[stem] = agent
        self._team_rows: list[dict] | None = None

    def teams(self, root: str) -> _TeamScopes:
        if self._team_rows is None:
            self._team_rows = _read_teams()
        return _TeamScopes(root, self._team_rows)

    def roots(self, extra: list[str]) -> list[str]:
        brains: list[str] = []
        for candidate in [*self.bot_by, *self.agent_by, *extra]:
            brain = brain_ident.canonical(candidate)
            if brain and brain not in brains and os.path.isdir(brain):
                brains.append(brain)
        return brains

    def _bot_entity(self, root: str, name: str) -> tuple[_Entity | None, bool]:
        same_slug = self.bot_by.get(root, {}).get(name) or [] if self.bots_readable else []
        if len(same_slug) > 1:
            _log(f'{len(same_slug)} bots share the slug {name!r} in {root}: not mirrored')
        if len(same_slug) != 1:
            # Blocked when the store is unreadable or the slug is shared; simply absent otherwise.
            return None, not self.bots_readable or bool(same_slug)
        bot = same_slug[0]

        def build():
            return _bot_docs(bot)

        def load(pub, priv):
            return _import_bot(bot['id'], pub, priv)

        return _Entity('bot', name, bot['id'], build, load), False

    def _agent_entity(self, root: str, name: str) -> tuple[_Entity | None, bool]:
        agent = self.agent_by.get(root, {}).get(name) if self.agents_readable else None
        if agent is None:
            return None, not self.agents_readable
        scopes = self.teams(root)

        def build():
            return _agent_docs(agent, scopes)

        def load(pub, priv):
            return _import_agent(agent, scopes, pub, priv)

        return _Entity('agent', name, agent['agent_key'], build, load), False

    def entity(self, root: str, kind: str, name: str) -> tuple[_Entity | None, bool]:
        """(entity, blocked); blocked means hands off the files (ambiguous slug, unreadable store)."""
        if kind == 'bot':
            return self._bot_entity(root, name)
        return self._agent_entity(root, name)


# ---- Public entry points ------------------------------------------------------------------------


def _tracked_entities(ledger: _SyncLedger, brain: str) -> list[tuple[str, str]]:
    """(kind, name) of every file the ledger tracks inside this brain."""
    found = []
    for tracked in ledger.files:
        path = Path(tracked)
        ancestors = path.parents
        if len(ancestors) <= 3 or str(ancestors[3]) != brain:
            continue
        folder = path.parent.name
        if folder not in ('bots', 'agents'):
            continue
        if path.name.endswith(PRIVATE_SUFFIX):
            stem = path.name[: -len(PRIVATE_SUFFIX)]
        else:
            stem = path.stem
        found.append(('bot' if folder == 'bots' else 'agent', stem))
    return found


def sync_brain(root: Any, world: _World | None = None, st: _SyncLedger | None = None) -> dict:
    """Import, then export, every mirrored bot and agent of one brain; returns counts."""
    counts = {}
    with _mirror_lock:
        ledger = st if st is not None else _SyncLedger()
        snapshot = world or _World()
        brain = brain_ident.canonical(root)
        if not brain or not os.path.isdir(brain):
            return counts
        wanted = dict(_listed(brain))
        for stem in snapshot.bot_by.get(brain, {}):
            wanted[('bot', stem)] = True
        for stem in snapshot.agent_by.get(brain, {}):
            wanted[('agent', stem)] = True
        for pair in _tracked_entities(ledger, brain):
            wanted[pair] = True
        for kind, name in sorted(wanted):
            ent, blocked = snapshot.entity(brain, kind, name)
            _process(ledger, brain, kind, name, ent, blocked=blocked, report=counts)
        if st is None:
            ledger.flush()
    return counts


def sync_all() -> dict:
    """Sync every brain that has a bot, a live agent or a mirror file this machine tracks. Cheap
    when nothing changed: a few SQLite reads per entity and no file written."""
    totals: dict = {}
    with _mirror_lock:
        ledger = _SyncLedger()
        snapshot = _World()
        for brain in snapshot.roots(ledger.brain_roots()):
            for key, amount in sync_brain(brain, snapshot, ledger).items():
                _bump(totals, key, amount)
        ledger.flush()
    return totals


def sync_bot(bot_id: str, force: bool = False) -> dict:
    """Sync one bot right away. `force` also deletes mirror files another machine wrote; it is
    used straight after the owner's "forget" so the forgotten chat text leaves the brain at once."""
    counts = {}
    with _mirror_lock:
        snapshot = _World()
        bot = next((item for item in snapshot.bot_list or [] if item.get('id') == bot_id), None)
        if bot is None:
            return counts
        brain, stem = _bot_root(bot), _file_stem(bot.get('slug'))
        if not brain or not stem:
            return counts
        ent, blocked = snapshot.entity(brain, 'bot', stem)
        ledger = _SyncLedger()
        _process(ledger, brain, 'bot', stem, ent, blocked=blocked, force=force, report=counts)
        ledger.flush()
    return counts


def remove_bot(bot: dict) -> int:
    """After a bot is deleted, remove its two mirror files, unless another bot of the same brain
    still uses that slug. Returns how many files went."""
    bot = bot or {}
    brain, stem = _bot_root(bot), _file_stem(bot.get('slug'))
    gone = []
    with _mirror_lock:
        snapshot = _World() if brain and stem else None
        in_use = snapshot is None or (
            snapshot.bots_readable and bool(snapshot.bot_by.get(brain, {}).get(stem))
        )
        if not in_use:
            ledger = _SyncLedger()
            for path in _mirror_paths(brain, 'bot', stem):
                gone.append(_write_or_delete(ledger, path, None, True) == 'deleted')
            ledger.flush()
    return sum(gone)


def on_bot_created(bot: dict) -> None:
    """Import a new bot's mirror at once, before its judge writes anything of its own."""
    try:
        if bot and bot.get('id'):
            sync_bot(str(bot['id']))
    except Exception as exc:  # noqa: BLE001 - the mirror must never make bot creation fail
        _log(f'bot import failed: {type(exc).__name__}: {exc}')


def on_agent_key(brain_id: str, slug: str, agent_key: str) -> None:
    """Hook for `resonance_store`: an agent key was just created for (brain, slug), so import that
    agent's mirror before it learns anything."""
    try:
        brain, stem = brain_ident.canonical(brain_id), _file_stem(slug)
        if not brain or not stem or not os.path.isdir(brain):
            return
        with _mirror_lock:
            found, blocked = _World().entity(brain, 'agent', stem)
            if found is not None and found.ident == agent_key:
                ledger = _SyncLedger()
                _process(ledger, brain, 'agent', stem, found, blocked=blocked)
                ledger.flush()
    except Exception as exc:  # noqa: BLE001 - the mirror must never make agent registration fail
        _log(f'agent import failed: {type(exc).__name__}: {exc}')


def _register_hook() -> None:
    try:
        import resonance_store

        listeners = getattr(resonance_store, 'AGENT_KEY_HOOKS', None)
        if listeners is not None and on_agent_key not in listeners:
            listeners.append(on_agent_key)
    except Exception as exc:  # noqa: BLE001
        _log(f'hook not registered: {type(exc).__name__}: {exc}')


_register_hook()
