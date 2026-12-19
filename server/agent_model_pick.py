"""Choose a model for a NEW assistant among the models this machine can actually run.

An assistant created from chat, installed from the Store or learned by NAOTA used to stay on
"Default" and so ran whatever the main card ran, whatever the job. Now two fixed rules decide, so
the outcome is repeatable and explainable:

1. `tier_of` rates how heavy the work is from the name, role, group, tags, skills and the opening
   of the instructions: "deep" for code, security, data, finance, law and research, "light" for
   translation, notes and reminders, "standard" for the rest (marketing, writing, sales, customer
   care: what a customer reads decides a sale, so customer care never goes on the lightest line).
2. `pick` walks the owner's usage order and takes the first card an assistant can run on:
   - Claude has one line per tier (Opus, Sonnet, Haiku, the CLI's own aliases), chosen by tier.
   - Every other card (ChatGPT via Codex, Antigravity, Grok Build, API keys) uses the "light" and
     "mid" picks the main brain made from that account's own model list (`model.auto_background`,
     see auto_background.py). Heavy work keeps the model set on the card. No model names are
     hard-coded for those cards: they change faster than NAOTA ships.
   - A card without picks keeps its own model for every tier; the tier still sets thinking.
   The usage order itself is never touched.

main is never imported here; it passes the cards in (`main._agent_model_cards`).
"""

from __future__ import annotations

import re
from typing import Iterable

_LEVELS = ('deep', 'standard', 'light')


def _phrases(block: str) -> tuple:
    """Split a comma separated block of phrases (newlines allowed) into a tuple."""
    return tuple(item.strip() for item in block.replace('\n', ',').split(',') if item.strip())


# Store and NAOTA assistant groups. A group is a stronger signal than a word in the text, so a
# matching group decides the tier by itself.
_GROUPS = {
    'deep': _phrases("""
        lập trình, bảo mật, kiểm thử, làm game, bản đồ gis, điện toán không gian, học thuật,
        tài chính, y tế, nghiên cứu, ai, dữ liệu, pháp lý
    """),
    'standard': _phrases("""
        chăm sóc khách hàng, cskh, marketing, thiết kế, bán hàng, quảng cáo trả phí,
        quản lý dự án, sản phẩm, vận hành, nội dung
    """),
}
_TIER_BY_GROUP = {group: level for level, groups in _GROUPS.items() for group in groups}

_HEAVY_TERMS = _phrases("""
    code, coding, coder, developer, engineer, engineering, programmer, programming, software,
    backend, frontend, full-stack, devops, database, sql, api, architect, architecture,
    security, pentest, penetration, vulnerability, debug, refactor, code review, reviewer,
    data, analyst, analytics, machine learning, statistics, statistician, research, researcher,
    finance, financial, accounting, accountant, tax, audit, legal, lawyer, contract, compliance,
    strategy, strategist, investment, medical, clinical, scientist, math,
    lập trình, kỹ sư, kiến trúc, bảo mật, lỗ hổng, dữ liệu, phân tích, thống kê, nghiên cứu,
    tài chính, kế toán, thuế, kiểm toán, pháp lý, luật sư, hợp đồng, tuân thủ, chiến lược,
    đầu tư, y khoa, khoa học, review code, sửa lỗi code, viết code
""")
_LIGHT_TERMS = _phrases("""
    translator, translate, translation, reminder, note taker, note-taking, faq, scheduling,
    appointment, meeting notes,
    phiên dịch, dịch thuật, nhắc việc, nhắc lịch, ghi chú, biên bản, đặt lịch, hỏi đáp, tóm tắt tin
""")

# Claude Code aliases per tier; each alias always points at the newest model of its line. The API
# card looks for the same word inside its model ids.
_CLAUDE_LINE = {'deep': 'opus', 'standard': 'sonnet', 'light': 'haiku'}
# Thinking level per tier, only written when the assistant has none ("standard" keeps default).
_THINKING = {'deep': 'high', 'light': 'low'}

_HEAD_FACTOR = 3  # a hit in name/role/group/tags/skills weighs three hits in the instructions
_BODY_LIMIT = 1500  # the opening of the instructions is where an assistant says what it is
_THRESHOLD = 3


def _matcher(terms: Iterable[str]) -> re.Pattern:
    """One regex for whole-word hits of any term, longest terms tried first."""
    unique = {term.strip().lower() for term in terms if term.strip()}
    ordered = sorted(unique, key=len, reverse=True)
    alternation = '|'.join(map(re.escape, ordered))
    return re.compile(rf'(?<!\w)(?:{alternation})(?!\w)')


_HEAVY = _matcher(_HEAVY_TERMS)
_LIGHT = _matcher(_LIGHT_TERMS)


def _strings(value) -> list:
    """A frontmatter value as a list of strings (a scalar becomes one item, empty becomes none)."""
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None]
    if not value:
        return []
    return [str(value)]


def _score(pattern: re.Pattern, head: str, body: str) -> int:
    return _HEAD_FACTOR * len(pattern.findall(head)) + len(pattern.findall(body))


def tier_of(meta: dict | None, body: str = '') -> str:
    """Rate one assistant 'deep', 'standard' or 'light'. Pure text reading, no model call."""
    info = meta or {}
    tags = _strings(info.get('tags'))
    group = str(info.get('group') or '').strip().lower()
    for label in (group, *(tag.strip().lower() for tag in tags)):
        if label in _TIER_BY_GROUP:
            return _TIER_BY_GROUP[label]
    head_parts = [str(info.get(key) or '') for key in ('name', 'role', 'description')]
    head_parts += [group, *tags, *_strings(info.get('skills'))]
    head = ' \n'.join(head_parts).lower()
    opening = str(body or '')[:_BODY_LIMIT].lower()
    heavy = _score(_HEAVY, head, opening)
    light = _score(_LIGHT, head, opening)
    if heavy > light and heavy >= _THRESHOLD:
        return 'deep'
    if light > heavy and light >= _THRESHOLD:
        return 'light'
    return 'standard'


def _claude_api_model(models, line: str) -> str:
    """First id of a Claude line in a card's list (the shipped lists put the newest first)."""
    return next((str(m or '') for m in models or () if line in str(m or '').lower()), '')


def _picked_model(level: str, picks, models) -> str:
    """The background pick to use on a non-Claude card, '' to fall back to the card's model.

    Light work takes "light" and then "mid", standard work takes "mid", heavy work takes none.
    A pick that is not in the card's known list any more is skipped: that list changed since.
    """
    chosen = picks if isinstance(picks, dict) else {}
    wanted = {'light': ('light', 'mid'), 'standard': ('mid',)}.get(level, ())
    known = {str(m) for m in models or ()}
    for key in wanted:
        candidate = str(chosen.get(key) or '').strip()
        if candidate and (candidate in known or not known):
            return candidate
    return ''


def _card_model(card: dict, provider: str, level: str) -> str:
    """The model `card` would run an assistant of `level` on."""
    if provider == 'anthropic-cli':
        return _CLAUDE_LINE[level]
    own = str(card.get('model') or '')
    if provider == 'anthropic-api':
        found = _claude_api_model(card.get('models'), _CLAUDE_LINE[level])
    else:
        found = _picked_model(level, card.get('picks'), card.get('models'))
    return found or own


def pick(tier: str, cards) -> dict:
    """{provider, model, tier} from the first card with a model for `tier`; {} if none can.

    `cards` is a list of {"provider", "model", "models", "picks"} in the owner's usage order,
    already limited to cards an assistant can run on. `model` is what the card runs, `models` its
    known list and `picks` the {"light", "mid"} chosen by the main brain (possibly empty).
    """
    level = tier if tier in _LEVELS else 'standard'
    for card in cards or ():
        entry = card or {}
        provider = str(entry.get('provider') or '').strip()
        model = _card_model(entry, provider, level).strip() if provider else ''
        if model:
            return {'provider': provider, 'model': model, 'tier': level}
    return {}


def choose(meta: dict | None, body: str, cards) -> dict:
    """Frontmatter keys for a NEW assistant without a model: model, model_provider, maybe reasoning.

    Empty when it already names a model (the owner's or the pack's choice wins) or when no card
    can run it (then it stays on "Default" as before). A thinking level is only added when the
    assistant has none of its own.
    """
    info = meta or {}
    if str(info.get('model') or '').strip():
        return {}
    level = tier_of(info, body)
    found = pick(level, cards)
    if not found:
        return {}
    keys = {'model': found['model'], 'model_provider': found['provider']}
    has_thinking = bool(str(info.get('reasoning') or '').strip())
    if level in _THINKING and not has_thinking:
        keys['reasoning'] = _THINKING[level]
    return keys
