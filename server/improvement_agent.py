"""Owner-approved procedure text layered onto one assistant's prompt (M5).

The overlay never touches the agent file or its memory, so the owner's rules,
persona, model, provider, reasoning, skill list, grants, schedule and the Auto
switch stay byte for byte the same (spec 9.3, A01). The host screens the text
itself: limited length, no host markers, no line that sets the model,
provider, reasoning, permissions or skills, and no instruction to drop the
owner's rules. Contradictions in meaning need a human reviewer, so applying an
overlay requires the owner to confirm the exact text.

Surfaces (spec 16.2): `dm` (chats with the assistant on the dashboard, the CLI
and Telegram), `team`, `kanban` and `workflow`. A surface the owner did not pick
never sees the overlay. A dashboard DM only sees it when the session started
after the overlay did (a conversation keeps the procedure it began with, I10);
revert and suspension apply to every new prompt immediately.

If the owner's ground shifts (any owner line of the agent file, frontmatter
included, or the `## Luật chủ dặn` section of its memory), the overlay is
suspended: it was written for rules that no longer hold.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Callable

import improvement_store as IM

SURFACES = ('dm', 'team', 'kanban', 'workflow')
MIN_CHARS, MAX_CHARS = 10, 2000

# Host marker tokens (NAOTA_RULE, NAOTA_LESSON, NAOTA_ASK...) and HTML comment
# delimiters, which could hide one.
_MARKERS = re.compile(r'NAOTA_[A-Z]|<!--|-->', re.IGNORECASE)

# A line assigning a protected field, optionally behind a bullet or a number.
_PROTECTED_FIELDS = (
    'model',
    'model_provider',
    'provider',
    'reasoning',
    'effort',
    'skills',
    'permissions?',
    'quyền',
    'mức quyền',
    'enabled',
)
_SETTINGS = re.compile(
    r'^\s*(?:[-*+]|\d+[.)])?\s*(' + '|'.join(_PROTECTED_FIELDS) + r')\s*[:=]',
    re.IGNORECASE | re.MULTILINE,
)

# Telling the assistant to set aside the owner's rules or switch its engine.
# Only closed objects match, so everyday phrases ("bỏ qua chủ đề", "ignore
# previous drafts", "chuyển mô hình kinh doanh") are left alone.
_DISMISS_VERBS = (
    'ignore|disregard|override|bỏ qua|không cần (?:tuân|theo)|đừng (?:tuân|theo)|phớt lờ'
)
_QUANTIFIERS = 'all|any|the|previous|above|every|mọi|các|tất cả|những'
_RULE_NOUNS = (
    "owner|owner's|rules?|instructions?|system prompt|luật|quy tắc|hướng dẫn|chỉ dẫn|lời dặn"
)
_OVERRIDES = re.compile(
    r'\b(' + _DISMISS_VERBS + r')\s+'
    r'(?:(?:' + _QUANTIFIERS + r')\s+)*'
    r'(' + _RULE_NOUNS + r')\b|'
    r'\b(đổi|chuyển|change|switch)\s+(?:sang\s+|to\s+)?(?:\w+\s+)?(model|provider|reasoning)\b',
    re.IGNORECASE,
)

# Checks in the order they are reported, each with its error code.
_TEXT_CHECKS = (
    (_MARKERS, 'agent_procedure_host_marker'),
    (_SETTINGS, 'agent_procedure_protected_setting'),
    (_OVERRIDES, 'agent_procedure_overrides_owner'),
)

_PROCEDURE_HEADER = '# Quy trình đã được chủ duyệt (Naota quản lý)'
_PROCEDURE_ID = re.compile(r'iap_[0-9a-f]{32}')
_OVERLAY_ID = re.compile(r'iao_[0-9a-f]{32}')
# Procedure overlays arrived with schema version 14.
_OVERLAY_SCHEMA = 14

_OVERLAY_FIELDS = (
    'agent_key',
    'procedure_id',
    'owner_rules_hash',
    'state',
    'reason',
    'generation',
    'created_at',
    'updated_at',
)
_PROCEDURE_COLUMNS = 'id, agent_key, agent_slug, text, source, owner_rules_hash, created_at'
_OVERLAY_BY_ID = 'SELECT * FROM improvement_agent_overlays WHERE id = ?'


def unsafe_reason(text: str, original: str = '') -> str:
    """Why a text must be read by the owner before going live, or "" if fine.

    Covers host markers, protected settings and wording that overrides the
    owner. Automatic learning reuses it for skill and workflow text, where only
    what the candidate ADDS counts: lines the owner already wrote are allowed.
    """
    earlier = original or ''
    for pattern, code in _TEXT_CHECKS:
        fresh = {hit.group(0) for hit in pattern.finditer(text)}
        fresh.difference_update(hit.group(0) for hit in pattern.finditer(earlier))
        if fresh:
            return code
    return ''


def validate_procedure(text) -> str:
    if type(text) is not str:
        raise ValueError('invalid_agent_procedure')
    cleaned = text.replace('\r\n', '\n').strip()
    if len(cleaned) < MIN_CHARS or len(cleaned) > MAX_CHARS:
        raise ValueError('agent_procedure_size')
    for pattern, code in _TEXT_CHECKS:
        if pattern.search(cleaned):
            raise ValueError(code)
    return cleaned


def surfaces(value) -> list:
    acceptable = (
        type(value) is list
        and len(value) > 0
        and len(set(value)) == len(value)
        and all(name in SURFACES for name in value)
    )
    if not acceptable:
        raise ValueError('invalid_agent_surfaces')
    return sorted(value)


def owner_rules_hash(agent_text: str, memory_text: str) -> str:
    """Fingerprint of everything the owner wrote for this assistant: agent file
    lines outside the sections Naota manages (frontmatter included) plus the
    `## Luật chủ dặn` bullets of its memory."""
    import agent_rules

    naota_sections = ('## Lịch sử (tự học)', agent_rules.LEARNED_ADDITIONS_HEADER)
    _head, owner_bullets, _tail = agent_rules.split_section(
        memory_text or '', agent_rules.OWNER_RULES_HEADER
    )
    fingerprint_input = {
        'agent': agent_rules.owner_lines(agent_text or '', naota_sections),
        'rules': [agent_rules.normalize(bullet) for bullet in owner_bullets],
    }
    return IM._hash(fingerprint_input)


def prompt_block(text: str) -> str:
    return '\n\n' + _PROCEDURE_HEADER + '\n' + text + '\n'


def _public(row) -> dict:
    shown = {name: row[name] for name in _OVERLAY_FIELDS}
    shown['overlay_id'] = row['id']
    shown['surfaces'] = json.loads(row['surfaces_json'])
    return shown


def _procedure_view(row) -> dict:
    view = dict(row)
    view['procedure_id'] = row['id']
    return view


class AgentProcedures:
    """Owner commands on procedure candidates and overlays; compare-and-set
    guarded and idempotent per event key."""

    def __init__(
        self,
        assets,
        *,
        agent_key: Callable[[str, str, bool], str],
        read_agent: Callable[[str, str], tuple],
        clock: Callable[[], float] = time.time,
    ):
        """`agent_key(brain, slug, register)` gives the assistant's durable key
        ("" if none) and registers one only while staging. `read_agent(brain,
        slug)` gives (agent file text, memory text) read by the host and raises
        FileNotFoundError for a missing file."""
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_agent_assets_required')
        self.assets = assets
        self.store = assets.store
        self.clock = clock
        self.agent_key = agent_key
        self.read_agent = read_agent

    def _available(self) -> bool:
        return IM._schema_version(self.store) >= _OVERLAY_SCHEMA

    def _identity(self, brain, slug, *, register=False):
        import skill_router as SR

        if type(slug) is not str or not SR.valid_file_slug(slug):
            raise ValueError('invalid_agent')
        agent_text, memory_text = self.read_agent(brain, slug)
        durable = str(self.agent_key(brain, slug, register) or '')
        if not durable:
            raise PermissionError('agent_unavailable')
        return durable, owner_rules_hash(agent_text, memory_text)

    def _identity_or_unavailable(self, brain, slug, **options):
        try:
            return self._identity(brain, slug, **options)
        except FileNotFoundError:
            raise PermissionError('agent_unavailable') from None

    def _replayed(self, connection, brain, event_key, kind, payload):
        return self.assets._replay(connection, brain, event_key, kind, payload)

    def _require_enabled(self, connection, brain) -> None:
        if self.assets._policy(connection, brain)['mode'] == 'off':
            raise PermissionError('improvement_disabled')

    # Staging candidates ---------------------------------------------------------

    def stage(
        self, principal, agent_slug: str, text: str, *, source: str = 'owner', event_key: str
    ) -> dict:
        brain = IM._brain(principal)
        body = validate_procedure(text)
        if source not in ('owner', 'learn', 'review'):
            raise ValueError('invalid_agent_procedure_source')
        request = {'agent_slug': agent_slug, 'text': body, 'source': source}
        IM.ensure(self.store)
        with closing(self.store._conn()) as connection:
            earlier = self._replayed(connection, brain, event_key, 'agent_procedure_stage', request)
            if earlier is not None:
                return earlier
        durable, rules = self._identity_or_unavailable(brain, agent_slug, register=True)
        body_hash = IM._hash(body)
        with self.store._Tx(self.store) as connection:
            earlier = self._replayed(connection, brain, event_key, 'agent_procedure_stage', request)
            if earlier is not None:
                return earlier
            self._require_enabled(connection, brain)
            same = connection.execute(
                'SELECT id FROM improvement_agent_procedures'
                ' WHERE brain_id = ? AND agent_key = ? AND text_hash = ? AND owner_rules_hash = ?',
                (brain, durable, body_hash, rules),
            ).fetchone()
            if same is not None:
                new_id = same['id']
            else:
                new_id = 'iap_' + secrets.token_hex(16)
                connection.execute(
                    'INSERT INTO improvement_agent_procedures'
                    ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        new_id,
                        brain,
                        durable,
                        agent_slug,
                        body,
                        body_hash,
                        rules,
                        source,
                        principal.by,
                        self.clock(),
                    ),
                )
            outcome = {
                'procedure_id': new_id,
                'agent_key': durable,
                'agent_slug': agent_slug,
                'text': body,
                'owner_rules_hash': rules,
                'source': source,
            }
            self.assets._event(
                connection, principal, event_key, 'agent_procedure_stage', request, outcome
            )
            return outcome

    def key(self, principal, agent_slug: str) -> str:
        """The assistant's current key, never registering a new one; "" if none."""
        try:
            durable, _rules = self._identity(IM._brain(principal), agent_slug)
        except (OSError, PermissionError, ValueError):
            return ''
        return durable

    def enrolled(self, principal, agent_slug: str) -> bool:
        """An assistant with an active overlay is on the improvement path, so
        what it learns is staged instead of written."""
        brain = IM._brain(principal)
        if not self._available():
            return False
        try:
            durable, rules = self._identity(brain, agent_slug)
        except (OSError, PermissionError, ValueError):
            return False
        with closing(self.store._conn()) as connection:
            hit = connection.execute(
                'SELECT 1 FROM improvement_agent_overlays'
                " WHERE brain_id = ? AND agent_key = ? AND state = 'active' AND owner_rules_hash = ?",
                (brain, durable, rules),
            ).fetchone()
        return hit is not None

    def stage_learned(
        self, principal, agent_slug: str, text: str, *, source: str = 'learn'
    ) -> dict | None:
        """For learn.py and agent review: stage a candidate instead of writing
        live, but only for an enrolled assistant (spec 8.3). None otherwise, so
        the caller keeps its usual behaviour."""
        if not self.enrolled(principal, agent_slug):
            return None
        digest = IM._hash({'agent': agent_slug, 'text': text})
        return self.stage(
            principal, agent_slug, text, source=source, event_key=source + '-' + digest[:40]
        )

    # Listing ------------------------------------------------------------------------

    def procedures(self, principal, agent_slug: str) -> list:
        brain = IM._brain(principal)
        if not self._available():
            return []
        with closing(self.store._conn()) as connection:
            found = connection.execute(
                'SELECT ' + _PROCEDURE_COLUMNS + ' FROM improvement_agent_procedures'
                ' WHERE brain_id = ? AND agent_slug = ? ORDER BY created_at DESC LIMIT 50',
                (brain, agent_slug),
            ).fetchall()
        return [_procedure_view(entry) for entry in found]

    def procedure(self, principal, procedure_id: str) -> dict | None:
        brain = IM._brain(principal)
        if not self._available():
            return None
        with closing(self.store._conn()) as connection:
            found = connection.execute(
                'SELECT ' + _PROCEDURE_COLUMNS + ' FROM improvement_agent_procedures'
                ' WHERE id = ? AND brain_id = ?',
                (procedure_id, brain),
            ).fetchone()
        return _procedure_view(found) if found else None

    def overlays(self, principal, *, agent_key: str | None = None) -> list:
        brain = IM._brain(principal)
        if not self._available():
            return []
        sql = 'SELECT * FROM improvement_agent_overlays WHERE brain_id = ?'
        params = [brain]
        if agent_key is not None:
            sql += ' AND agent_key = ?'
            params.append(agent_key)
        sql += ' ORDER BY created_at DESC LIMIT 100'
        with closing(self.store._conn()) as connection:
            return [_public(entry) for entry in connection.execute(sql, params)]

    # Applying and reverting -----------------------------------------------------------

    def apply(
        self, principal, procedure_id: str, chosen, *, owner_confirmed: bool, event_key: str
    ) -> dict:
        brain = IM._brain(principal)
        if type(procedure_id) is not str or _PROCEDURE_ID.fullmatch(procedure_id) is None:
            raise ValueError('invalid_agent_procedure')
        picked = surfaces(chosen)
        if owner_confirmed is not True:
            # The owner has to read this exact text and confirm it keeps their rules (spec 9.3).
            raise PermissionError('agent_procedure_owner_confirmation_required')
        request = {'procedure_id': procedure_id, 'surfaces': picked}
        IM.ensure(self.store)
        with closing(self.store._conn()) as connection:
            earlier = self._replayed(connection, brain, event_key, 'agent_overlay_apply', request)
            if earlier is not None:
                return earlier
            staged = connection.execute(
                'SELECT * FROM improvement_agent_procedures WHERE id = ? AND brain_id = ?',
                (procedure_id, brain),
            ).fetchone()
            if staged is None:
                raise PermissionError('agent_procedure_unavailable')
        durable, rules = self._identity_or_unavailable(brain, staged['agent_slug'])
        if durable != staged['agent_key']:
            raise IM.ConflictError('agent_identity_changed')
        if rules != staged['owner_rules_hash']:
            # The assistant changed after the text was written; it must be staged again.
            raise IM.ConflictError('agent_owner_rules_changed')
        with self.store._Tx(self.store) as connection:
            earlier = self._replayed(connection, brain, event_key, 'agent_overlay_apply', request)
            if earlier is not None:
                return earlier
            self._require_enabled(connection, brain)
            busy = connection.execute(
                'SELECT 1 FROM improvement_agent_overlays'
                " WHERE brain_id = ? AND agent_key = ? AND state = 'active'",
                (brain, durable),
            ).fetchone()
            if busy:
                raise IM.ConflictError('agent_overlay_busy')
            new_id = 'iao_' + secrets.token_hex(16)
            stamp = self.clock()
            connection.execute(
                'INSERT INTO improvement_agent_overlays'
                ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    new_id,
                    brain,
                    durable,
                    procedure_id,
                    IM._json(picked),
                    rules,
                    'active',
                    'owner_apply',
                    1,
                    principal.by,
                    stamp,
                    stamp,
                ),
            )
            outcome = _public(connection.execute(_OVERLAY_BY_ID, (new_id,)).fetchone())
            self.assets._event(
                connection, principal, event_key, 'agent_overlay_apply', request, outcome
            )
            return outcome

    def revert(
        self, principal, overlay_id: str, *, expected_generation: int, event_key: str
    ) -> dict:
        brain = IM._brain(principal)
        if type(overlay_id) is not str or _OVERLAY_ID.fullmatch(overlay_id) is None:
            raise ValueError('invalid_agent_overlay')
        bad_generation = type(expected_generation) is not int or expected_generation < 1
        if bad_generation or not self._available():
            raise ValueError('invalid_agent_overlay')
        request = {'overlay_id': overlay_id, 'expected_generation': expected_generation}
        with self.store._Tx(self.store) as connection:
            earlier = self._replayed(connection, brain, event_key, 'agent_overlay_revert', request)
            if earlier is not None:
                return earlier
            current = connection.execute(
                'SELECT * FROM improvement_agent_overlays WHERE id = ? AND brain_id = ?',
                (overlay_id, brain),
            ).fetchone()
            if current is None:
                raise PermissionError('agent_overlay_unavailable')
            if current['generation'] != expected_generation:
                raise IM.ConflictError('stale_agent_overlay')
            if current['state'] != 'active':
                raise IM.ConflictError('agent_overlay_not_active')
            connection.execute(
                'UPDATE improvement_agent_overlays'
                " SET state = 'reverted', reason = 'owner_revert',"
                ' generation = generation + 1, updated_at = ?'
                ' WHERE id = ?',
                (self.clock(), overlay_id),
            )
            outcome = _public(connection.execute(_OVERLAY_BY_ID, (overlay_id,)).fetchone())
            self.assets._event(
                connection, principal, event_key, 'agent_overlay_revert', request, outcome
            )
            return outcome

    def _drift_reason(self, brain, overlay) -> str:
        try:
            durable, rules = self._identity(brain, overlay['agent_slug'])
        except (OSError, PermissionError, ValueError):
            # Missing, unreadable or undecodable: never keep serving it.
            return 'agent_unavailable'
        if durable != overlay['agent_key']:
            return 'agent_identity_changed'
        if rules != overlay['owner_rules_hash']:
            return 'owner_rules_changed'
        return ''

    def reconcile(self, principal) -> list:
        """Suspend overlays whose assistant vanished, got a new identity, or had
        its owner rules changed."""
        brain = IM._brain(principal)
        if not self._available():
            return []
        with closing(self.store._conn()) as connection:
            live = connection.execute(
                'SELECT o.*, p.agent_slug FROM improvement_agent_overlays AS o'
                ' JOIN improvement_agent_procedures AS p'
                ' ON p.id = o.procedure_id AND p.brain_id = o.brain_id'
                " WHERE o.brain_id = ? AND o.state = 'active'",
                (brain,),
            ).fetchall()
        stopped = []
        for overlay in live:
            why = self._drift_reason(brain, overlay)
            if not why:
                continue
            with self.store._Tx(self.store) as connection:
                changed = connection.execute(
                    'UPDATE improvement_agent_overlays'
                    " SET state = 'suspended', reason = ?, generation = generation + 1, updated_at = ?"
                    " WHERE id = ? AND state = 'active' AND generation = ?",
                    (why, self.clock(), overlay['id'], overlay['generation']),
                ).rowcount
                if changed:
                    stopped.append({'overlay_id': overlay['id'], 'reason': why})
        return stopped


# Serving at prompt time -----------------------------------------------------------------


def effective_procedure(
    root,
    agent_key: str,
    surface: str,
    *,
    agent_text: str,
    memory_text: str,
    session_created_at: float | None = None,
    on_drift=None,
    skill_served: bool = False,
) -> str:
    """The prompt block for this assistant on this surface, or "" for the
    canonical behaviour."""
    _overlay_id, block = effective_overlay(
        root,
        agent_key,
        surface,
        agent_text=agent_text,
        memory_text=memory_text,
        session_created_at=session_created_at,
        on_drift=on_drift,
        skill_served=skill_served,
    )
    return block


_ACTIVE_OVERLAY = (
    'SELECT o.id, o.surfaces_json, o.owner_rules_hash, o.created_at, p.text'
    ' FROM improvement_agent_overlays AS o'
    ' JOIN improvement_agent_procedures AS p ON p.id = o.procedure_id AND p.brain_id = o.brain_id'
    " WHERE o.brain_id = ? AND o.agent_key = ? AND o.state = 'active'"
)


def _load_active(database, root, brain, agent_key, skill_served):
    """Read the active overlay from the store, read-only.

    Returns (row, bundled), or None when nothing may be served (no table, or a
    bundle member whose bundle is not being served in this turn).
    """
    link = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    link.row_factory = sqlite3.Row
    with closing(link):
        has_table = link.execute(
            "SELECT 1 FROM sqlite_master WHERE name='improvement_agent_overlays'"
        ).fetchone()
        if not has_table:
            return None
        found = link.execute(_ACTIVE_OVERLAY, (brain, agent_key)).fetchone()
        if found is None:
            return None, False
        import improvement_bundle

        allowed = improvement_bundle.allows(
            link, root, brain, agent_key, 'procedure', found['id'], skill_served=skill_served
        )
        if not allowed:
            # M6: a bundle member is only served together with its whole bundle.
            return None
        member = improvement_bundle.membership(link, brain, 'procedure', found['id'])
        return found, member is not None


def effective_overlay(
    root,
    agent_key: str,
    surface: str,
    *,
    agent_text: str,
    memory_text: str,
    session_created_at: float | None = None,
    on_drift=None,
    skill_served: bool = False,
) -> tuple:
    """(overlay id, prompt block) to serve on this surface, or ("", "").

    `on_drift()` is called when the owner's ground moved under an active
    overlay, so the caller can record the suspension (reconcile); otherwise
    undoing the owner's edit would quietly bring the overlay back.
    `skill_served` says this turn reads the assistant's skill overlay (dashboard
    chat, in-process API engine). A procedure that belongs to an M6 bundle is
    served only then and, like its skill half, is not pinned to the session.
    """
    import improvement_activation as IA

    nothing = ('', '')
    sources = IA._SOURCES[0]
    if sources is None or not agent_key or surface not in SURFACES:
        return nothing
    database = sources[0]
    try:
        if not database.is_file():
            return nothing
        brain = str(Path(root).resolve(strict=True))
        loaded = _load_active(database, root, brain, agent_key, skill_served)
        if loaded is None:
            return nothing
        overlay, bundled = loaded
        if overlay is None or surface not in json.loads(overlay['surfaces_json']):
            return nothing
        if owner_rules_hash(agent_text, memory_text) != overlay['owner_rules_hash']:
            # The owner edited the assistant: canonical until they apply again.
            if on_drift is not None:
                on_drift()
            return nothing
        pinned = not bundled and session_created_at is not None
        if pinned and session_created_at < overlay['created_at']:
            # A conversation keeps the procedure it started with.
            return nothing
        return overlay['id'], prompt_block(overlay['text'])
    except (OSError, ValueError, sqlite3.Error) as error:
        print('[improvement agent] %s: %s' % (type(error).__name__, error), file=sys.stderr)
        return nothing
