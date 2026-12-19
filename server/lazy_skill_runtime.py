"""Skill source that works from manifests only, loading one skill body on demand (Phase 8).

Ranking reads every skill's manifest; only the single skill a request clearly needs has its body
read, and that body is checked against the exact manifest it was ranked from.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import capability_registry
import context_compiler
import skill_finder
import skill_router

SKILL_SOURCE_POLICY_VERSION = 'lazy-skill-source-v2'

_SKILL_AUTHORITY = 0.92
_MIN_BODY_LIMIT = 1000


def _canonical_digest(value) -> str:
    """sha256 of the value as canonical JSON (sorted keys, no spaces, UTF-8 kept)."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(text.encode()).hexdigest()


def _clean(value, fallback, limit: int) -> str:
    return str(value or fallback).strip()[:limit]


def _candidate(source: str, manifest) -> dict:
    skill = manifest['slug']
    name = _clean(manifest['name'], skill, 180)
    summary = _clean(manifest['description'], name, 2000)
    group = _clean(manifest['group'], 'Chung', 120)
    payload = dict(
        slug=skill,
        name=name,
        summary=summary,
        group=group,
        path=manifest['relative_path'],
        frontmatter_hash=manifest['frontmatter_hash'],
    )
    identity = hashlib.sha256((source + '|' + skill).encode()).hexdigest()[:24]
    return {
        'capability_id': 'skill_' + identity,
        'name': skill,
        'aliases': list(dict.fromkeys((skill, name, group))),
        'summary': summary,
        'kind': 'skill',
        'capability_revision': _canonical_digest(payload),
        'metadata': payload,
        '_task_manifest': manifest,
    }


def _task_candidates(brain, manifests) -> list[dict]:
    """A private frozen view of the given manifests; the brain-wide registry source is untouched."""
    source = capability_registry.brain_scope(brain) + ':skill:brain-skills'
    return [_candidate(source, manifest) for manifest in manifests]


@dataclass(frozen=True)
class SkillSelection:
    action: str
    reason: str
    capability_id: str = ''
    slug: str = ''
    score: float = 0.0
    runner_up_score: float = 0.0
    registry_revision: str = ''
    context_item: context_compiler.ContextItem | None = None


def _missing_description(manifest) -> bool:
    return not str(manifest.get('description') or '').strip()


class LazySkillSource:
    def __init__(self, registry: capability_registry.CapabilityRegistry) -> None:
        self.registry = registry
        # (resolved brain folder, language) -> (manifest signature, refresh summary)
        self._refresh_cache: dict[tuple[str, str], tuple[object, dict]] = {}
        self._incomplete: dict[tuple[str, str], int] = {}

    def refresh(self, brain: str | Path, lang: str = '') -> dict:
        # The language belongs to the cache key, not just the call: manifests carry the description
        # in the requested language (`description_<lang>`), and keeping the old set after a
        # language switch would score requests against the wrong text. A missing translation falls
        # back to the original (skill_router).
        key = (str(Path(brain).resolve()).casefold(), str(lang or ''))
        stamp = skill_router.skill_manifest_signature(brain)
        hit = self._refresh_cache.get(key)
        if hit and hit[0] == stamp:
            return dict(hit[1])
        listed = skill_router.list_skill_manifests(brain, lang)
        summary = self.registry.refresh_skills(brain, listed)
        summary['manifest_count'] = len(listed)
        summary['body_loaded_count'] = 0
        incomplete = len([item for item in listed if _missing_description(item)])
        summary['incomplete_manifest_count'] = incomplete
        self._incomplete[key] = incomplete
        self._refresh_cache[key] = (stamp, dict(summary))
        return summary

    def _unbound_view(self, brain, lang, descriptions):
        """(manifests, revision) without a task scope; registry errors propagate on purpose."""
        # The registry still gets refreshed (other readers use it), and an error here reaches the
        # caller so it keeps the legacy router.
        self.refresh(brain, lang=lang)
        base = self.registry.revision(brain)
        overlay = {'registry': base, 'routing_overlay': descriptions}
        revision = _canonical_digest(overlay) if descriptions else base
        return skill_router.list_skill_manifests(brain, lang), revision

    @staticmethod
    def _bound_view(task_scope, brain, lang):
        """(manifests, revision, candidates) frozen by the bound task scope."""
        manifests = task_scope.manifests(lang)
        snapshot = {
            'scope': task_scope.registry_revision,
            'lang': str(lang or ''),
            'manifests': manifests,
        }
        return manifests, _canonical_digest(snapshot), _task_candidates(brain, manifests)

    @staticmethod
    def _sections(slug, raw, query, session_key, limit):
        """The parts of a long, menu-style skill this objective needs, or None to use the old path.

        Added 2026-11-18 (section_select); a failure or an oversize pick never blocks the old path."""
        try:
            import section_select

            picked = section_select.for_skill(
                slug, raw, '', question=query, session=session_key, tool='lazy_skill'
            )
        except Exception:  # noqa: BLE001 - the saving must never stand in the way
            return None
        if picked is not None and len(picked) > limit:
            return None
        return picked

    def resolve(
        self,
        brain: str | Path,
        query: str,
        min_score: float = 0.24,
        ambiguity_margin: float = 0.08,
        max_body_chars: int = 12000,
        lang: str = '',
        descriptions: dict | None = None,
        session_key: str = '',
    ) -> SkillSelection:
        """Preload the body of the skill this request clearly needs, as ranked by skill_finder.

        `descriptions` are owner-applied routing descriptions (M4) for this chat, {slug: text},
        scored instead of the file's own. `min_score` and `ambiguity_margin` belonged to the
        word-overlap ranking this replaced and are ignored."""
        import improvement_task_skill_scope as task_scopes
        import improvement_blobs

        scope_errors = (
            task_scopes.ScopeUnavailable,
            improvement_blobs.AssetUnavailable,
            OSError,
            sqlite3.Error,
        )
        unavailable = SkillSelection('none', 'task_scope_unavailable')
        try:
            # With no bound scope this returns None without any I/O, so an error here always
            # comes from a bound (possibly dead) scope.
            task_scope = task_scopes.current(brain)
        except scope_errors:
            return unavailable
        bound = task_scope is not None
        pool = None
        view = None
        if bound:
            try:
                view = self._bound_view(task_scope, brain, lang)
            except scope_errors:
                # AdaptiveContext reads an exception or a fallback as leave to bring back its
                # legacy router; a dead bound owner has to suppress exactly that.
                return unavailable
        manifests, revision, pool = view or (*self._unbound_view(brain, lang, descriptions), None)
        # skill_finder ranks over the WHOLE text of every skill (description, "When to use",
        # learned requests) rather than word overlap with a description cut at 150 characters. A
        # body is loaded here only when the first match is clearly the one
        # (skill_finder.confident); otherwise nothing loads and the turn's suggestions
        # (main._skill_turn_head) put the few that fit in front of the model. An empty or missing
        # description no longer sends the turn back to the old router, since the finder reads
        # bodies too.
        ranked = skill_finder.suggest(
            brain, query, (), session_key, lang, descriptions=None if bound else descriptions
        )
        if not ranked:
            return SkillSelection('none', 'no_skill_needed', registry_revision=revision)
        best = ranked[0]
        runner_up = best.score / best.margin if best.margin else 0.0
        if not skill_finder.confident(ranked):
            return SkillSelection(
                'none',
                'not_confident',
                score=round(best.score, 6),
                runner_up_score=round(runner_up, 6),
                registry_revision=revision,
            )
        refusal = 'none' if bound else 'fallback'
        if pool is None:
            manifest = next((item for item in manifests if item.get('slug') == best.slug), None)
            pool = [] if not manifest else _task_candidates(brain, [manifest])
        chosen = None
        for candidate in pool:
            if (candidate.get('metadata') or {}).get('slug') == best.slug:
                chosen = candidate
                break
        if chosen is None:
            return SkillSelection(
                refusal,
                'source_unreadable',
                slug=best.slug,
                score=round(best.score, 6),
                registry_revision=revision,
            )
        score = best.score
        meta = chosen.get('metadata') or {}
        slug = str(meta.get('slug') or chosen.get('name') or '')
        capability = chosen['capability_id']

        def refuse(action, reason):
            return SkillSelection(action, reason, capability, slug, score, runner_up, revision)

        try:
            found = (
                task_scope.read(slug, expected_manifest=chosen['_task_manifest'])
                if bound
                else skill_router.read_skill_asset(brain, slug)
            )
        except scope_errors:
            return refuse('none', 'task_scope_unavailable')
        if found is None:
            return refuse(refusal, 'source_unreadable')
        drifted = found.relative_path != meta.get('path')
        if drifted or found.frontmatter_hash != meta.get('frontmatter_hash'):
            return refuse(refusal, 'source_manifest_changed')
        text = found.text
        limit = max(_MIN_BODY_LIMIT, int(max_body_chars))
        long_menu = bool(text.strip()) and len(text) > limit and bool(session_key)
        picked = self._sections(slug, text, query, session_key, limit) if long_menu else None
        if not text.strip() or (picked is None and len(text) > limit):
            return refuse(refusal, 'body_over_limit')
        body = (picked if picked is not None else skill_router.split_frontmatter(text)[1]).strip()
        if body == '':
            return refuse(refusal, 'body_empty')
        location = found.relative_path
        rendered = (
            f'Selected skill `{slug}`. Apply only when it ranked the current objective. '
            f'Source: file:{location}.\n{body}'
        )
        extra = {
            'slug': slug,
            'capability_revision': chosen.get('capability_revision') or '',
            'policy_version': SKILL_SOURCE_POLICY_VERSION,
        }
        if bound:
            extra['task_scope_hash'] = task_scope.scope_hash
            extra['task_inventory_hash'] = task_scope.inventory_hash
        if descriptions and not bound:
            # M4 telemetry: which description the router scored for the chosen skill.
            extra['routing_description'] = 'overlay' if slug in descriptions else 'canonical'
        context = context_compiler.ContextItem(
            id=capability,
            kind='selected_skill',
            content=rendered,
            source_ref=f'file:{location}:{found.content_hash}',
            token_cost=context_compiler.HeuristicTokenizer('skill', 'lazy').count_text(rendered),
            relevance=score,
            confidence=score,
            authority=_SKILL_AUTHORITY,
            freshness=1.0,
            required=False,
            trust='local_skill',
            metadata=extra,
        )
        return SkillSelection(
            'load',
            'selected',
            capability,
            slug,
            round(score, 6),
            round(runner_up, 6),
            revision,
            context,
        )
