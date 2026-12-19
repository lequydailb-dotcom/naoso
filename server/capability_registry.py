"""Sổ năng lực (capability registry) của Adaptive Context Runtime.

Sổ này chỉ là bản dẫn xuất: xoá đi thì dựng lại được từ ảnh chụp danh sách tool của MCP Hub
và cấu hình model. Vì vậy nó không bao giờ chứa credential, tham số hay kết quả gọi tool,
cũng không chứa nội dung chat.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

import config
import sqlite_tune


REGISTRY_SCHEMA_VERSION = 'registry-v1'

# Một "từ" để tìm kiếm: từ 2 ký tự chữ/số trở lên, không tính gạch dưới.
_TERM_PATTERN = re.compile(r'[^\W_]{2,}', re.UNICODE)

_QUOTE = '"'
_DERIVED_SCHEMA = {'type': 'object', 'properties': {}}

# Từ khoá trong tên tool dùng để đoán mức tác động khi route không khai báo.
_EFFECT_HINTS = (
    ('danger', ('delete', 'remove', 'cancel', 'execute', 'shell', 'danger')),
    ('write', ('write', 'create', 'update', 'send', 'post', 'edit', 'upload')),
)
# Mức tác động nào thì cần quyền tối thiểu nào.
_MODE_FOR_EFFECT = {'none': 'readonly', 'read': 'readonly', 'write': 'safe', 'danger': 'full'}

# Cột của từng bảng, viết gọn: tên trần là TEXT NOT NULL, hậu tố :pk là khoá chính
# kiểu TEXT, :int là INTEGER NOT NULL, :real là REAL NOT NULL.
_COLUMN_TYPES = {
    '': 'TEXT NOT NULL',
    'pk': 'TEXT PRIMARY KEY',
    'int': 'INTEGER NOT NULL',
    'real': 'REAL NOT NULL',
}
_TABLE_LAYOUT = {
    'registry_meta': 'key:pk value',
    'capability_sources': (
        'source_key:pk brain_scope source_type source_id_hash source_hash revision health '
        'capability_count:int active:int last_seen_at:real updated_at:real'
    ),
    'capabilities': (
        'capability_id:pk source_key brain_scope kind name aliases_json summary intent '
        'schema_json schema_hash capability_revision side_effect required_mode health '
        'active:int metadata_json updated_at:real'
    ),
    'model_profiles': (
        'profile_id:pk provider model kind configured:int source_hash revision '
        'metadata_json active:int updated_at:real'
    ),
}
_TABLE_EXTRAS = {
    'capabilities': ('FOREIGN KEY(source_key) REFERENCES capability_sources(source_key)',),
}
_INDEX_LAYOUT = (
    ('idx_cap_sources_scope', 'capability_sources', 'brain_scope,active'),
    ('idx_capabilities_scope', 'capabilities', 'brain_scope,active,health'),
    ('idx_capabilities_name', 'capabilities', 'brain_scope,name'),
    ('idx_capabilities_source_key', 'capabilities', 'source_key'),
)
_FTS_TABLE_SQL = (
    'CREATE VIRTUAL TABLE IF NOT EXISTS capabilities_fts USING fts5('
    'capability_id UNINDEXED,name,aliases,summary,intent,'
    "tokenize='unicode61 remove_diacritics 2')"
)


def _column_count(table: str) -> int:
    return len(_TABLE_LAYOUT[table].split())


def _create_statements() -> str:
    lines = []
    for table, layout in _TABLE_LAYOUT.items():
        definitions = []
        for token in layout.split():
            column, _, tag = token.partition(':')
            definitions.append(f'{column} {_COLUMN_TYPES[tag]}')
        definitions.extend(_TABLE_EXTRAS.get(table, ()))
        lines.append(f'CREATE TABLE IF NOT EXISTS {table} ({", ".join(definitions)});')
    for index, table, columns in _INDEX_LAYOUT:
        lines.append(f'CREATE INDEX IF NOT EXISTS {index} ON {table}({columns});')
    return '\n'.join(lines)


def _upsert_sql(table: str, key: str, refreshed: str) -> str:
    """INSERT cả hàng; trùng khoá thì chỉ ghi đè các cột trong `refreshed`.

    Mỗi mục của `refreshed` là tên cột (lấy từ excluded) hoặc 'cột=biểu thức'."""
    assignments = []
    for item in refreshed.split():
        column, sep, expression = item.partition('=')
        assignments.append(f'{column}={expression if sep else "excluded." + column}')
    holes = ','.join('?' * _column_count(table))
    return (
        f'INSERT INTO {table} VALUES({holes}) '
        f'ON CONFLICT({key}) DO UPDATE SET {",".join(assignments)}'
    )


_META_UPSERT = (
    'INSERT INTO registry_meta(key,value) VALUES(?,?) '
    'ON CONFLICT(key) DO UPDATE SET value=excluded.value'
)
_TOOL_SOURCE_UPSERT = _upsert_sql(
    'capability_sources',
    'source_key',
    'source_hash revision health capability_count active=1 last_seen_at updated_at',
)
_DERIVED_SOURCE_UPSERT = _upsert_sql(
    'capability_sources',
    'source_key',
    "source_hash revision health='healthy' capability_count active=1 last_seen_at updated_at",
)
_MODEL_UPSERT = _upsert_sql(
    'model_profiles',
    'profile_id',
    'kind configured source_hash revision metadata_json active=1 updated_at',
)
_CAPABILITY_INSERT = f'INSERT INTO capabilities VALUES({",".join("?" * 17)})'
_FTS_INSERT = 'INSERT INTO capabilities_fts VALUES(?,?,?,?,?)'


def _stable_dump(value: Any) -> str:
    """JSON ổn định (khoá sắp xếp, không khoảng trắng) để mọi lần băm ra cùng một chuỗi."""
    return json.dumps(value, default=str, separators=(',', ':'), sort_keys=True, ensure_ascii=False)


def _sha(value: Any) -> str:
    text = value if isinstance(value, str) else _stable_dump(value)
    return hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest()


def _intent_words(text: str) -> str:
    """Tối đa 80 từ (đã chữ thường hoá) để làm cột intent cho tìm kiếm."""
    return ' '.join(_TERM_PATTERN.findall(text.casefold())[:80])


def brain_scope(brain: str | Path | None) -> str:
    """Mã phạm vi của một brain: băm đường dẫn, để sổ không giữ đường dẫn thật
    và năng lực của hai brain không lẫn vào nhau."""
    target = brain or 'brain'
    try:
        normalized = str(Path(target).resolve())
    except Exception:
        normalized = str(target)
    return 'brain_' + _sha(normalized.casefold())[:20]


def _alias_list(tool: dict, route_meta: dict) -> list[str]:
    connection = route_meta.get('conn') or {}
    candidates = [tool.get('fn'), tool.get('name'), tool.get('server'), route_meta.get('tool')]
    for extra in (tool.get('aliases'), route_meta.get('aliases')):
        if isinstance(extra, (list, tuple, set)):
            candidates += list(extra)
    candidates += [connection.get('namespace'), connection.get('label')]

    collected: list[str] = []
    for candidate in candidates:
        text = str(candidate or '').strip()
        # Kèm bản thay _ và - bằng dấu cách, để người gõ tự nhiên vẫn khớp.
        for form in (text, text.replace('_', ' ').replace('-', ' ').strip()):
            if form and form not in collected:
                collected.append(form)
    return collected


def _guess_effect(name: str) -> str:
    lowered = str(name or '').casefold()
    for effect, hints in _EFFECT_HINTS:
        if any(hint in lowered for hint in hints):
            return effect
    return 'read'


def _source_identity(tool: dict, route_meta: dict, scope: str) -> tuple[str, str]:
    """(loại nguồn, khoá nguồn). Có kết nối MCP thì luôn là nguồn mcp."""
    connection = route_meta.get('conn') or {}
    if connection:
        kind = 'mcp'
        ident = connection.get('id') or connection.get('namespace') or tool.get('server')
        ident = str(ident or 'unknown')
    else:
        kind = str(route_meta.get('source_type') or '').strip()
        ident = str(route_meta.get('source_id') or '').strip()
        if not kind:
            kind, ident = 'builtin', str(tool.get('server') or 'naota')
    return kind, f'{scope}:{kind}:{ident}'


def _unpack_row(row: sqlite3.Row) -> dict:
    """Hàng `capabilities` thành dict; ba cột *_json được giải mã sang khoá không đuôi."""
    unpacked = dict(row)
    for key, fallback in (('aliases', '[]'), ('schema', '{}'), ('metadata', '{}')):
        unpacked[key] = json.loads(unpacked.pop(key + '_json') or fallback)
    return unpacked


def _clipped(manifest: dict, key: str, width: int, default: str = '') -> str:
    return str(manifest.get(key) or default)[:width]


def _valid_manifests(manifests: Iterable[dict]):
    """Lặp manifest dùng được, trả (manifest, slug, tên hiển thị, tóm tắt)."""
    for manifest in manifests or []:
        if not isinstance(manifest, dict):
            continue
        slug = str(manifest.get('slug') or '').strip()
        if slug:
            title = str(manifest.get('name') or slug).strip()[:180]
            blurb = str(manifest.get('description') or title).strip()[:2000]
            yield manifest, slug, title, blurb


class CapabilityRegistry:
    def __init__(self, state_dir: str | Path | None = None):
        self.state_dir = Path(state_dir or config.STATE_DIR)
        self.path = self.state_dir / 'capability_registry.db'
        self._handle: sqlite3.Connection | None = None
        self._guard = threading.RLock()
        self._has_fts = True
        self._scope_revisions: dict[str, str] = {}
        self._models_revision: str | None = None

    # ---- mở và giữ kết nối ------------------------------------------------------------

    def _connect_file(self) -> sqlite3.Connection:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        handle = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        try:
            handle.row_factory = sqlite3.Row
            handle.execute('PRAGMA journal_mode=WAL')
            # Ở WAL thì bỏ fsync mỗi lần commit (lý do ghi trong sqlite_tune.py).
            sqlite_tune.normal_if_wal(handle)
            handle.execute('PRAGMA foreign_keys=ON')
        except Exception:
            # Windows không cho đổi tên file còn đang mở, nên đóng trước khi cách ly.
            handle.close()
            raise
        return handle

    def _ensure_schema(self, handle: sqlite3.Connection) -> None:
        handle.executescript(_create_statements())
        # SQLite không có FTS5 thì vẫn chạy, chỉ tìm bằng LIKE.
        try:
            handle.execute(_FTS_TABLE_SQL)
        except sqlite3.OperationalError:
            self._has_fts = False
        else:
            self._has_fts = True
        handle.execute(_META_UPSERT, ('schema_version', REGISTRY_SCHEMA_VERSION))
        handle.commit()

    def _move_damaged_files(self) -> None:
        stamp = time.strftime('%Y%m%d-%H%M%S')
        for tail in ('', '-wal', '-shm'):
            damaged = Path(f'{self.path}{tail}')
            if not damaged.exists():
                continue
            try:
                os.replace(damaged, Path(f'{damaged}.corrupt-{stamp}'))
            except OSError:
                pass

    def _open_verified(self) -> sqlite3.Connection:
        """Mở sổ; file hỏng thì cất sang tên .corrupt-* rồi dựng sổ mới.

        Sổ chỉ là bản dẫn xuất nên dựng lại từ đầu không mất gì."""
        handle = None
        try:
            handle = self._connect_file()
            self._ensure_schema(handle)
            if handle.execute('PRAGMA quick_check').fetchone()[0] == 'ok':
                return handle
            raise sqlite3.DatabaseError('registry quick_check failed')
        except sqlite3.DatabaseError:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
        self._move_damaged_files()
        handle = self._connect_file()
        self._ensure_schema(handle)
        return handle

    def _db(self) -> sqlite3.Connection:
        with self._guard:
            if self._handle is None:
                self._handle = self._open_verified()
            return self._handle

    def close(self) -> None:
        with self._guard:
            handle, self._handle = self._handle, None
            if handle is not None:
                handle.close()
            self._scope_revisions.clear()
            self._models_revision = None

    # ---- dựng bản ghi -----------------------------------------------------------------

    @staticmethod
    def schema_hash(schema: Any) -> str:
        """Mã băm schema. Discovery, lease và executor đều gọi hàm này nên luôn khớp nhau."""
        return _sha(schema if isinstance(schema, dict) else {})

    @staticmethod
    def _record_for_tool(tool: dict, route_meta: dict, scope: str) -> dict:
        name = str(tool.get('fn') or tool.get('name') or '').strip()
        source_type, source_key = _source_identity(tool, route_meta, scope)
        schema = tool.get('schema')
        if not isinstance(schema, dict):
            schema = {'type': 'object', 'properties': {}}

        effect = str(route_meta.get('effect') or _guess_effect(name)).lower()
        if effect not in _MODE_FOR_EFFECT:
            effect = 'read'
        mode = str(route_meta.get('required_mode') or '').lower()
        if mode not in ('readonly', 'safe', 'full'):
            mode = _MODE_FOR_EFFECT[effect]

        description = str(tool.get('description') or name).strip()[:2000]
        aliases = _alias_list(tool, route_meta)
        # Bản sửa đổi chỉ tính trên phần model nhìn thấy và quyền cần có.
        visible = dict(
            name=name,
            aliases=aliases,
            summary=description,
            schema=schema,
            side_effect=effect,
            required_mode=mode,
        )
        record = dict(visible)
        record.update(
            source_type=source_type,
            source_key=source_key,
            source_id_hash=_sha(source_key)[:24],
            capability_id='cap_' + _sha(f'{source_key}|{name}')[:24],
            intent=_intent_words(f'{name} {description}'),
            schema_hash=_sha(schema),
            revision=_sha(visible),
            health=str(route_meta.get('health') or 'healthy'),
            metadata=dict(
                server=str(tool.get('server') or '')[:120],
                multiplexed=bool(route_meta.get('multiplexed', False)),
            ),
        )
        return record

    # ---- ghi vào sổ -------------------------------------------------------------------

    def _clear_source(self, handle: sqlite3.Connection, source_key: str) -> None:
        """Xoá mọi capability (và dòng FTS) của một nguồn trước khi ghi lại."""
        stale = [
            row[0]
            for row in handle.execute(
                'SELECT capability_id FROM capabilities WHERE source_key=?', (source_key,)
            )
        ]
        if stale and self._has_fts:
            # capability_id là cột UNINDEXED: xoá từng dòng là quét cả bảng FTS mỗi
            # lần, nên gom vào một câu IN (...).
            holes = ','.join('?' * len(stale))
            handle.execute(f'DELETE FROM capabilities_fts WHERE capability_id IN ({holes})', stale)
        handle.execute('DELETE FROM capabilities WHERE source_key=?', (source_key,))

    def _add_capability(self, handle: sqlite3.Connection, record: dict, row_values: tuple) -> None:
        handle.execute(_CAPABILITY_INSERT, row_values)
        if self._has_fts:
            handle.execute(
                _FTS_INSERT,
                (
                    record['capability_id'],
                    record['name'],
                    ' '.join(record['aliases']),
                    record['summary'],
                    record['intent'],
                ),
            )

    @staticmethod
    def _unchanged(handle: sqlite3.Connection, source_key: str, digest: str) -> bool:
        known = handle.execute(
            'SELECT source_hash,active FROM capability_sources WHERE source_key=?',
            (source_key,),
        ).fetchone()
        return bool(known) and known['source_hash'] == digest and bool(known['active'])

    def refresh_tools(self, brain: str | Path, tools: Iterable[dict], route: dict) -> dict:
        """Ghi ảnh chụp tool theo từng nguồn. Nguồn y như lần trước chỉ được cập nhật
        last_seen_at, không đổi revision, để cache phía sau không bị xoá oan."""
        scope = brain_scope(brain)
        routes = route or {}
        records = []
        for tool in tools or []:
            if isinstance(tool, dict):
                name = str(tool.get('fn') or tool.get('name') or '').strip()
                if name:
                    records.append(self._record_for_tool(tool, routes.get(name) or {}, scope))

        by_source: dict[str, list[dict]] = {}
        for record in records:
            by_source.setdefault(record['source_key'], []).append(record)

        stamp = time.time()
        touched = 0
        with self._guard:
            handle = self._db()
            with handle:
                touched += self._retire_missing(handle, scope, set(by_source), stamp)
                for source_key, members in by_source.items():
                    touched += self._write_tool_source(handle, scope, source_key, members, stamp)
                handle.execute(_META_UPSERT, (f'last_refresh:{scope}', str(stamp)))
                self._scope_revisions.pop(scope, None)
        return dict(
            brain_scope=scope,
            capability_count=len(records),
            source_count=len(by_source),
            changed_sources=touched,
            revision=self.revision(brain),
        )

    @staticmethod
    def _retire_missing(handle: sqlite3.Connection, scope: str, present: set, stamp: float) -> int:
        """Tắt mềm các nguồn tool không còn trong ảnh chụp mới; trả số nguồn đã tắt.

        Phải tính cả nguồn 'plugin': plugin đã gỡ mà vẫn active thì capability của nó
        cứ "healthy" mãi và bộ chọn tool vẫn chọn. Nguồn skill và workflow có hàm
        refresh riêng quản lý nên không đụng tới ở đây."""
        live = handle.execute(
            'SELECT source_key FROM capability_sources '
            "WHERE active=1 AND brain_scope=? AND source_type IN ('mcp','builtin','plugin')",
            (scope,),
        )
        vanished = {row[0] for row in live} - present
        for source_key in vanished:
            for table in ('capability_sources', 'capabilities'):
                handle.execute(
                    f'UPDATE {table} SET active=0,updated_at=? WHERE source_key=?',
                    (stamp, source_key),
                )
        return len(vanished)

    def _write_tool_source(
        self, handle: sqlite3.Connection, scope: str, source_key: str, members: list, stamp: float
    ) -> int:
        """Ghi lại một nguồn tool. Trả 1 nếu nguồn có thay đổi, 0 nếu không."""
        members.sort(key=lambda record: record['name'])
        digest = _sha(
            [{k: record[k] for k in ('name', 'revision', 'health')} for record in members]
        )
        if self._unchanged(handle, source_key, digest):
            handle.execute(
                'UPDATE capability_sources SET last_seen_at=? WHERE source_key=?',
                (stamp, source_key),
            )
            return 0

        lead = members[0]
        source_row = (source_key, scope, lead['source_type'], lead['source_id_hash'], digest)
        handle.execute(
            _TOOL_SOURCE_UPSERT,
            source_row + (digest[:24], 'healthy', len(members), 1, stamp, stamp),
        )
        self._clear_source(handle, source_key)
        # Hai tool trùng tên trong một nguồn ra cùng capability_id: chỉ giữ bản đầu,
        # vì IntegrityError sẽ rollback cả lần refresh của brain.
        written: set[str] = set()
        for record in members:
            if record['capability_id'] in written:
                continue
            written.add(record['capability_id'])
            self._add_capability(
                handle,
                record,
                (record['capability_id'], source_key, scope, 'tool', record['name'])
                + (_stable_dump(record['aliases']), record['summary'], record['intent'])
                + (_stable_dump(record['schema']), record['schema_hash'], record['revision'])
                + (record['side_effect'], record['required_mode'], record['health'], 1)
                + (_stable_dump(record['metadata']), stamp),
            )
        return 1

    @staticmethod
    def _derived(
        prefix: str,
        source_key: str,
        slug: str,
        aliases: list,
        blurb: str,
        intent_text: str,
        metadata: dict,
    ) -> dict:
        return dict(
            capability_id=prefix + _sha(f'{source_key}|{slug}')[:24],
            name=slug,
            aliases=aliases,
            summary=blurb,
            intent=_intent_words(intent_text),
            revision=_sha(metadata),
            metadata=metadata,
        )

    def refresh_workflows(self, brain: str | Path, manifests: Iterable[dict]) -> dict:
        """Đưa workflow vào sổ dưới kind `workflow`: chỉ metadata và hợp đồng vào/ra,
        không kèm thân các node.

        Bộ chọn tool lọc bỏ kind này như với `skill`, nên thêm workflow không làm
        prompt đầu phình ra."""
        scope = brain_scope(brain)
        source_key = f'{scope}:workflow:brain-workflows'
        records = []
        for manifest, slug, title, blurb in _valid_manifests(manifests):
            details = dict(
                slug=slug,
                name=title,
                summary=blurb,
                revision=_clipped(manifest, 'revision', 128),
                adapter=_clipped(manifest, 'adapter', 60),
                node_count=int(manifest.get('node_count') or 0),
                max_risk=_clipped(manifest, 'max_risk', 20, 'none'),
                resumable=bool(manifest.get('resumable')),
                has_write_node=bool(manifest.get('has_write_node')),
                nested_slugs=list(manifest.get('nested_slugs') or []),
                input_contract=manifest.get('input_contract') or {},
                output_contract=manifest.get('output_contract') or {},
                path=_clipped(manifest, 'relative_path', 500),
            )
            names = list(dict.fromkeys([slug, title]))
            records.append(
                self._derived(
                    'workflow_', source_key, slug, names, blurb, f'{title} {blurb}', details
                )
            )
        return self._refresh_derived_kind(brain, scope, source_key, 'workflow', records)

    def refresh_skills(self, brain: str | Path, manifests: Iterable[dict]) -> dict:
        """Đưa skill vào sổ từ metadata và đường dẫn; không bao giờ đọc thân SKILL.md."""
        scope = brain_scope(brain)
        source_key = f'{scope}:skill:brain-skills'
        records = []
        for manifest, slug, title, blurb in _valid_manifests(manifests):
            group = str(manifest.get('group') or 'Chung').strip()[:120]
            details = dict(
                slug=slug,
                name=title,
                summary=blurb,
                group=group,
                path=_clipped(manifest, 'relative_path', 500),
                frontmatter_hash=_clipped(manifest, 'frontmatter_hash', 128),
            )
            names = list(dict.fromkeys([slug, title, group]))
            records.append(
                self._derived(
                    'skill_', source_key, slug, names, blurb, f'{title} {blurb} {group}', details
                )
            )
        return self._refresh_derived_kind(brain, scope, source_key, 'skill', records)

    def _refresh_derived_kind(
        self, brain: str | Path, scope: str, source_key: str, kind: str, records: list[dict]
    ) -> dict:
        """Phần ghi chung cho nguồn dẫn xuất chỉ có metadata (skill, workflow).

        Chúng không phải tool: schema rỗng, tác động `read`, và bộ chọn lọc theo kind
        nên không bao giờ lọt vào danh sách tool gửi cho model."""
        records.sort(key=lambda record: record['name'])
        digest = _sha([{k: record[k] for k in ('name', 'revision')} for record in records])
        stamp = time.time()
        with self._guard:
            handle = self._db()
            with handle:
                changed = not self._unchanged(handle, source_key, digest)
                handle.execute(
                    _DERIVED_SOURCE_UPSERT,
                    (source_key, scope, kind, _sha(source_key)[:24], digest, digest[:24])
                    + ('healthy', len(records), 1, stamp, stamp),
                )
                if changed:
                    self._clear_source(handle, source_key)
                    schema_text = _stable_dump(_DERIVED_SCHEMA)
                    schema_digest = _sha(_DERIVED_SCHEMA)
                    for record in records:
                        self._add_capability(
                            handle,
                            record,
                            (record['capability_id'], source_key, scope, kind, record['name'])
                            + (_stable_dump(record['aliases']), record['summary'])
                            + (record['intent'], schema_text, schema_digest, record['revision'])
                            + ('read', 'readonly', 'healthy', 1)
                            + (_stable_dump(record['metadata']), stamp),
                        )
                handle.execute(_META_UPSERT, (f'last_refresh_{kind}:{scope}', str(stamp)))
                self._scope_revisions.pop(scope, None)
        return dict(
            brain_scope=scope,
            capability_count=len(records),
            changed_sources=int(changed),
            revision=self.revision(brain),
        )

    @staticmethod
    def _profile_key(provider: str, model: str) -> str:
        return 'model_' + _sha(f'{provider}|{model}')[:24]

    def refresh_model_profile(
        self,
        provider: str,
        model: str,
        kind: str = 'unknown',
        configured: bool = True,
        metadata: dict | None = None,
    ) -> dict:
        provider = str(provider or 'unknown')
        model = str(model or 'unknown')
        # Chỉ giữ giá trị đơn giản; dict lồng hay đối tượng lạ không vào sổ.
        plain = {
            str(key)[:80]: value
            for key, value in (metadata or {}).items()
            if value is None or isinstance(value, (str, int, float, bool))
        }
        fingerprint = dict(
            provider=provider, model=model, kind=kind, configured=bool(configured), metadata=plain
        )
        digest = _sha(fingerprint)
        profile_key = self._profile_key(provider, model)
        stamp = time.time()
        with self._guard:
            handle = self._db()
            with handle:
                handle.execute(
                    _MODEL_UPSERT,
                    (profile_key, provider, model, str(kind or 'unknown'), int(bool(configured)))
                    + (digest, digest[:24], _stable_dump(plain), 1, stamp),
                )
                self._models_revision = None
                self._scope_revisions.clear()
        return {'profile_id': profile_key, 'revision': digest[:24]}

    # ---- đọc --------------------------------------------------------------------------

    @staticmethod
    def _model_revisions(handle: sqlite3.Connection) -> list:
        cursor = handle.execute(
            'SELECT revision FROM model_profiles WHERE active=1 ORDER BY profile_id'
        )
        return [row[0] for row in cursor]

    def revision(self, brain: str | Path | None = None) -> str:
        scope = brain_scope(brain)
        with self._guard:
            known = self._scope_revisions.get(scope)
            if known is None:
                handle = self._db()
                cursor = handle.execute(
                    'SELECT capability_revision FROM capabilities '
                    'WHERE active=1 AND brain_scope=? ORDER BY capability_id',
                    (scope,),
                )
                snapshot = {
                    'caps': [row[0] for row in cursor],
                    'models': self._model_revisions(handle),
                }
                known = 'reg_' + _sha(snapshot)[:24]
                self._scope_revisions[scope] = known
            return known

    def model_revision(self) -> str:
        with self._guard:
            if self._models_revision is None:
                self._models_revision = 'models_' + _sha(self._model_revisions(self._db()))[:24]
            return self._models_revision

    def inventory_status(self, brain: str | Path | None = None) -> dict:
        """Ảnh chụp năng lực đã có chưa và cũ bao lâu. Ảnh chụp 0 năng lực vẫn tính là có."""
        meta_key = f'last_refresh:{brain_scope(brain)}'
        with self._guard:
            found = (
                self._db()
                .execute('SELECT value FROM registry_meta WHERE key=?', (meta_key,))
                .fetchone()
            )
        when = 0.0
        if found:
            try:
                when = float(found[0])
            except (TypeError, ValueError):
                when = 0.0
        return dict(
            ready=when > 0,
            refreshed_at=when,
            age_seconds=max(0.0, time.time() - when) if when else None,
            revision=self.revision(brain),
        )

    def search(self, query: str, brain: str | Path, limit: int = 80) -> list[dict]:
        scope = brain_scope(brain)
        terms = list(dict.fromkeys(_TERM_PATTERN.findall(str(query or '').casefold())))
        if not terms:
            return []
        cap = min(max(int(limit or 80), 1), 500)
        with self._guard:
            handle = self._db()
            rows = self._full_text(handle, terms, scope, cap) if self._has_fts else []
            if not rows:
                # Không có FTS hoặc FTS không ra gì: dò thô theo từ đầu tiên.
                needle = f'%{terms[0]}%'
                rows = handle.execute(
                    'SELECT cap.*, src.source_type, 0.0 AS fts_rank '
                    'FROM capabilities cap '
                    'JOIN capability_sources src ON src.source_key = cap.source_key '
                    'WHERE cap.brain_scope = ? AND cap.active = 1 AND ('
                    'lower(cap.name) LIKE ? OR lower(cap.summary) LIKE ? '
                    'OR lower(cap.aliases_json) LIKE ?) '
                    'ORDER BY cap.name LIMIT ?',
                    (scope, needle, needle, needle, cap),
                ).fetchall()
        return [_unpack_row(row) for row in rows]

    @staticmethod
    def _full_text(handle: sqlite3.Connection, terms: list, scope: str, cap: int) -> list:
        # Mỗi từ thành một tiền tố trong ngoặc kép, nối bằng OR; nhiều nhất 20 từ.
        prefixes = [_QUOTE + term.replace(_QUOTE, '') + _QUOTE + '*' for term in terms[:20]]
        try:
            return handle.execute(
                'SELECT cap.*, src.source_type, bm25(capabilities_fts) AS fts_rank '
                'FROM capabilities_fts '
                'JOIN capabilities cap ON cap.capability_id = capabilities_fts.capability_id '
                'JOIN capability_sources src ON src.source_key = cap.source_key '
                'WHERE capabilities_fts MATCH ? AND cap.brain_scope = ? AND cap.active = 1 '
                'ORDER BY fts_rank LIMIT ?',
                (' OR '.join(prefixes), scope, cap),
            ).fetchall()
        except sqlite3.OperationalError:
            return []

    def get_capabilities(self, capability_ids: Iterable[str], brain: str | Path) -> list[dict]:
        """Lấy đúng schema theo ID, vẫn khoá trong phạm vi brain, trả theo thứ tự đã xin."""
        wanted = [str(cap_id) for cap_id in capability_ids or [] if str(cap_id)]
        if not wanted:
            return []
        scope = brain_scope(brain)
        holes = ','.join('?' * len(wanted))
        with self._guard:
            rows = (
                self._db()
                .execute(
                    'SELECT cap.*, src.source_type FROM capabilities cap '
                    'JOIN capability_sources src ON src.source_key = cap.source_key '
                    f'WHERE cap.capability_id IN ({holes}) AND cap.brain_scope = ? '
                    "AND cap.active = 1 AND cap.health = 'healthy'",
                    (*wanted, scope),
                )
                .fetchall()
            )
        found = {}
        for row in rows:
            unpacked = _unpack_row(row)
            found[unpacked['capability_id']] = unpacked
        return [found[cap_id] for cap_id in wanted if cap_id in found]

    def get_model_profile(self, provider: str, model: str) -> dict:
        provider_name = str(provider or 'unknown')
        model_name = str(model or 'unknown')
        with self._guard:
            found = (
                self._db()
                .execute(
                    'SELECT * FROM model_profiles WHERE active=1 AND profile_id=?',
                    (self._profile_key(provider_name, model_name),),
                )
                .fetchone()
            )
        if found is None:
            return dict(
                provider=provider_name,
                model=model_name,
                kind='unknown',
                configured=False,
                metadata={},
                revision='unobserved',
            )
        profile = dict(found)
        profile['metadata'] = json.loads(profile.pop('metadata_json') or '{}')
        profile['configured'] = bool(profile.get('configured'))
        return profile

    def integrity_check(self, brain: str | Path | None = None) -> dict:
        scope = brain_scope(brain)
        with self._guard:
            handle = self._db()

            def first_cell(sql: str, *params):
                return handle.execute(sql, params).fetchone()[0]

            verdict = first_cell('PRAGMA quick_check')
            capability_total = first_cell(
                'SELECT count(*) FROM capabilities WHERE active=1 AND brain_scope=?', scope
            )
            source_total = first_cell(
                'SELECT count(*) FROM capability_sources WHERE active=1 AND brain_scope=?', scope
            )
            # Cùng kind và tên mà xuất hiện hơn một lần là sổ đang lỗi.
            clashes = first_cell(
                'SELECT count(*) FROM (SELECT 1 FROM capabilities '
                'WHERE active=1 AND brain_scope=? GROUP BY kind, name HAVING count(*) > 1)',
                scope,
            )
            fts_rows = (
                first_cell('SELECT count(*) FROM capabilities_fts') if self._has_fts else None
            )
        return dict(
            ok=verdict == 'ok' and clashes == 0,
            quick_check=verdict,
            capabilities=capability_total,
            sources=source_total,
            duplicate_names=clashes,
            fts_enabled=self._has_fts,
            fts_rows=fts_rows,
            revision=self.revision(brain),
        )

    def drop_connection(self, conn_id: str) -> int:
        """Xoá hẳn mọi hàng của một kết nối MCP người dùng đã xoá; trả số nguồn đã xoá.

        Lần refresh thường chỉ tắt mềm (active=0), và chỉ khi đúng brain đó được refresh
        lại, có khi chẳng bao giờ. Trong lúc đó tên tool, mô tả và alias của kết nối đã
        xoá vẫn nằm trong sổ. Người dùng bấm xoá là muốn mất thật, nên ở đây xoá cứng.

        So đuôi `:mcp:<id>` bằng Python thay vì LIKE: phần đầu khoá là phạm vi brain,
        có thể chứa ký tự mà LIKE hiểu là ký tự đại diện."""
        if not conn_id:
            return 0
        ending = f':mcp:{conn_id}'
        with self._guard:
            handle = self._db()
            with handle:
                cursor = handle.execute(
                    "SELECT source_key FROM capability_sources WHERE source_type='mcp'"
                )
                doomed = [row[0] for row in cursor if str(row[0]).endswith(ending)]
                for source_key in doomed:
                    for table in ('capabilities', 'capability_sources'):
                        handle.execute(f'DELETE FROM {table} WHERE source_key=?', (source_key,))
            return len(doomed)


_shared: CapabilityRegistry | None = None


def get_registry() -> CapabilityRegistry:
    """Sổ dùng chung cho cả tiến trình, tạo ở lần gọi đầu."""
    global _shared
    if _shared is None:
        _shared = CapabilityRegistry()
    return _shared
