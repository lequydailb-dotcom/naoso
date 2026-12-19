"""Benchmark how well NAOTA finds the right skill for a request: the old router vs skill_finder.

    python tools/skill_routing_bench.py                       # the tests' synthetic 44-skill brain
    python tools/skill_routing_bench.py --cases <cases.json> --brain <brain dir>
    python tools/skill_routing_bench.py -v           # also print one line per request

cases.json holds {"cases": [{"q": request, "expect": slug or list of slugs or null, "recent": [...]}]}.
Without --brain the skills are taken from the same file: {"skills": {slug: {"name", "group",
"description", "body"}}}.

For requests that have a right skill it counts:
  old list    the skill was in the old router list at all (40 entries, 4,000 characters,
              descriptions cut at 150, alphabetical as on a brain where nothing was used yet)
  old pick    the old Phase 8 selector (word overlap over 150-char descriptions) loaded it
  new top     skill_finder ranks it first
  new shown   it is among the turn's suggestions
For requests no skill fits it counts how often something was suggested anyway (false)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'server'))
os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-skillbench-'))

FIXTURE = ROOT / 'tests' / 'fixtures' / 'skill_routing_cases.json'

# The old router's limits and the old selector's thresholds, frozen as they were.
_OLD_DESC_CHARS = 150
_OLD_LIST_ENTRIES = 40
_OLD_LIST_CHARS = 4000
_OLD_MIN_SCORE = 0.24
_OLD_MIN_MARGIN = 0.08


def write_brain(skills: dict, brain: Path) -> Path:
    """Write each fixture skill as `skills/<slug>/SKILL.md` under `brain` and return `brain`."""
    for slug, spec in skills.items():
        folder = brain / 'skills' / slug
        folder.mkdir(parents=True, exist_ok=True)
        fields = (
            ('name', spec.get('name') or slug),
            ('description', spec.get('description') or ''),
            ('group', spec.get('group') or 'Chung'),
        )
        lines = ['---'] + [
            f'{key}: {json.dumps(value, ensure_ascii=False)}' for key, value in fields
        ]
        text = '\n'.join(lines) + '\n---\n' + (spec.get('body') or '') + '\n'
        (folder / 'SKILL.md').write_text(text, encoding='utf-8')
    return brain


def _cut(meta: dict) -> dict:
    return {**meta, 'description': (meta.get('description') or '')[:_OLD_DESC_CHARS]}


def _old_router_slugs(brain: Path) -> set:
    """Slugs the old router list would have shown on a fresh brain."""
    from skill_router import cat_theo_ngan_sach, list_enabled_meta

    ordered = sorted(list_enabled_meta(brain), key=lambda meta: meta['slug'])
    shown, _ = cat_theo_ngan_sach(
        [_cut(meta) for meta in ordered], _OLD_LIST_ENTRIES, _OLD_LIST_CHARS
    )
    return {meta['slug'] for meta in shown}


def _normalise(value: str) -> str:
    """Casefold, strip accents and keep words of two or more ASCII letters or digits."""
    decomposed = unicodedata.normalize('NFKD', str(value or '').casefold())
    plain = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ' '.join(re.findall(r'[a-z0-9]{2,}', plain))


def _phase8_score(query: str, item: dict) -> float:
    """The Phase 8 lazy skill score, kept verbatim in effect: overlap with name and summary."""
    wanted = _normalise(query)
    terms = set(wanted.split())
    name = _normalise(item.get('name') or '')
    aliases = {_normalise(alias) for alias in item.get('aliases') or []}
    summary = _normalise(item.get('summary') or '')
    naming = set(' '.join([name, *aliases]).split())
    vocabulary = naming.union(summary.split())
    coverage = len(terms & vocabulary) / max(1, len(terms))
    precision = len(terms & naming) / max(1, len(naming))
    score = 0.52 * coverage + 0.25 * precision
    if wanted and (wanted in summary or wanted in name):
        score += 0.13
    if wanted == name or wanted in aliases:
        score += 0.25
    return min(1.0, score)


def _phase8_selector(brain: Path, state_dir: Path):
    """The old Phase 8 selector: registry candidates over manifests cut at 150 chars, its own
    score, a floor of 0.24 and a lead of at least 0.08 over the runner-up."""
    from capability_registry import CapabilityRegistry
    from skill_router import list_skill_manifests

    registry = CapabilityRegistry(state_dir)
    registry.refresh_skills(brain, [_cut(meta) for meta in list_skill_manifests(brain)])

    def select(query):
        skills = [
            hit
            for hit in registry.search(query, brain, 40)
            if str(hit.get('kind') or '') == 'skill'
        ]
        scored = [(_phase8_score(query, hit), hit) for hit in skills]
        scored.sort(key=lambda pair: (-pair[0], pair[1]['capability_id']))
        best_score, best = scored[0] if scored else (0.0, None)
        lead = best_score - scored[1][0] if len(scored) > 1 else _OLD_MIN_MARGIN
        if best is None or best_score < _OLD_MIN_SCORE or lead < _OLD_MIN_MARGIN:
            return None
        return str((best.get('metadata') or {}).get('slug') or best.get('name') or '')

    return select


def _right_answers(expect) -> set:
    """`expect` is one slug, a list of equally right slugs, or empty when no skill fits."""
    if isinstance(expect, list):
        return set(expect)
    return {expect} if expect else set()


def evaluate(brain: Path, cases: list, verbose: bool = False, old: bool = True) -> dict:
    """Run every case through skill_finder (and the old router unless `old` is False)."""
    import skill_finder

    skill_finder.reset_memory()
    visible, old_select = set(), None
    if old:
        visible = _old_router_slugs(brain)
        old_select = _phase8_selector(brain, Path(tempfile.mkdtemp(prefix='naota-skillbench-reg-')))
    counters = (
        'old_list old_pick new_top new_shown new_load false false_load old_false_pick wrong_load'
    )
    tally = dict.fromkeys(counters.split(), 0)
    positives = negatives = 0
    lines = []
    for case in cases:
        query, expect = case['q'], case.get('expect')
        right = _right_answers(expect)
        suggestions = skill_finder.suggest(brain, query, case.get('recent') or [])
        ranked = [item.slug for item in suggestions]
        top = ranked[0] if ranked else None
        sure = skill_finder.confident(suggestions)
        old_choice = old_select(query) if old_select else None
        if right:
            positives += 1
            hit_shown = bool(right.intersection(ranked))
            tally['old_list'] += bool(right & visible)
            tally['old_pick'] += old_choice in right
            tally['new_top'] += top in right
            tally['new_shown'] += hit_shown
            tally['new_load'] += top in right and sure
            tally['wrong_load'] += top is not None and top not in right and sure
            passed = hit_shown
        else:
            negatives += 1
            tally['false'] += bool(ranked)
            tally['false_load'] += sure
            tally['old_false_pick'] += bool(old_choice)
            passed = not ranked
        detail = [
            (item.slug, round(item.score, 2), round(item.coverage, 2)) for item in suggestions
        ]
        lines.append((passed, query, expect, detail, old_choice))
    if verbose:
        for passed, query, expect, detail, old_choice in lines:
            mark = 'ok   ' if passed else 'MISS '
            print(f'{mark}{query!r} -> want {expect}: {detail} | old pick {old_choice}')
    return {'positive': positives, 'negative': negatives, **tally}


# (label, count key, base key, show percent)
_REPORT_ROWS = (
    ('old list  : right skill visible at all     ', 'old_list', 'positive', True),
    ('old pick  : old selector loaded it         ', 'old_pick', 'positive', True),
    ('new top   : ranked first                   ', 'new_top', 'positive', True),
    ("new shown : among the turn's suggestions   ", 'new_shown', 'positive', True),
    ('new load  : confident enough to preload    ', 'new_load', 'positive', True),
    ('wrong load: preloaded the wrong skill      ', 'wrong_load', 'positive', False),
    ('false     : suggested when none fits       ', 'false', 'negative', True),
)


def report(result: dict) -> str:
    """The benchmark result as a short plain-text table."""
    out = [f'{result["positive"]} requests with a right skill, {result["negative"]} with none']
    for label, key, base, percent in _REPORT_ROWS:
        line = f'{label}{result[key]}/{result[base]}'
        if percent:
            line += f' ({100 * result[key] // max(1, result[base])}%)'
        out.append(line)
    out.append(
        'false load: preloaded when none fits       '
        f'{result["false_load"]}/{result["negative"]} (old selector: {result["old_false_pick"]}/{result["negative"]})'
    )
    return '\n'.join(out)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        '--brain', help='brain folder with skills/ (default: the synthetic brain of the fixture)'
    )
    parser.add_argument('--cases', default=str(FIXTURE))
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()
    data = json.loads(Path(args.cases).read_text(encoding='utf-8'))
    if args.brain:
        root = Path(args.brain)
    else:
        root = write_brain(data['skills'], Path(tempfile.mkdtemp(prefix='naota-skillbench-')))
    print(report(evaluate(root, data['cases'], args.verbose)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
