"""Automatic background model: choose the two models that background work runs on.

Background jobs used to run on the provider's default model, which on a plan is the strongest and
priciest one. With `model.auxiliary.auto` switched on, each provider gets two picks instead (see
model_routing.background_spec): `light` for work Naota starts by itself and `mid` for work the
owner handed over.

This file deliberately has no table of model names. Names change faster than Naota releases; a
name-based rule was already wrong for the ChatGPT plan on the day it was proposed. The choice is
made from the list the PROVIDER returns for this account (ids, plus its own descriptions and
prices when it sends them), read once by the main brain, which may say "I do not know" for either
slot. No answer, or an id missing from the list, means no pick, and background work then runs on
MAIN's own model just as it did before this file existed.

It runs again only when the provider's list changes (a new model, a plan that unlocks more, a
model withdrawn), which `signature` detects. A pick the owner made by hand is never overwritten;
that decision belongs to `model_routing.background_auto`, not to this module.

Everything here is a pure helper except one coroutine. The host (main.py) supplies how to fetch a
list and how to ask the main brain, so tests need neither network nor engine.
"""

from __future__ import annotations

import hashlib
import json
from typing import Awaitable, Callable, Optional

# Longer than this is a marketplace (OpenRouter lists hundreds) rather than one vendor's line-up:
# too long to rank in one short call, and its owner pays per token and chooses models on purpose.
MAX_MODELS = 60
DESCRIPTION_MAX = 200
TIERS = ('light', 'mid')
_PRICE_MAX = 60

# How often the provider's list is refetched to spot a change (the fetch uses no tokens), and how
# soon a failed attempt is retried.
RECHECK_S = 24 * 3600
RETRY_S = 3600


_PROMPT_TASK = (
    'First order the chat models of the list from lightest to heaviest, stopping at the main chat '
    'model (leave out anything heavier than it, and anything you cannot place). That is the '
    '"ladder": background jobs start low on it and climb only when a lighter model fails them.',
    'Then pick two starting points from the ladder:',
    '- "light": the lightest, cheapest model that still follows instructions and returns short '
    'JSON. It does small text jobs: turning a chat into memory notes, suggesting a next message, '
    'sorting an error.',
    '- "mid": a middle model, cheaper than the main chat model when the list has one, and reliable '
    'enough to carry out a multi-step job with tools on its own (a scheduled job that sends a '
    'message or files a report).',
    '',
    'Rules:',
    '- Use only ids from the list, copied exactly.',
    "- Judge by the provider's descriptions and prices first, then by what you reliably know about "
    'these models. Model names change often: if you do not recognise a name and nothing in the '
    'list tells you what it is, do not guess from how the name sounds.',
    '- When you are not sure for a slot, answer null for it, and leave a model you cannot place '
    'out of the ladder. A wrong pick is worse than no pick.',
    '- Never pick a model that is not for chat (image, audio, embedding, moderation).',
    '- "mid" must not be heavier than the main chat model, and "light" must not be heavier than '
    '"mid".',
    '',
    'Models:',
)

_PROMPT_ANSWER = (
    'Answer with one JSON object and nothing else: {"ladder": ["<lightest id>", "...", '
    '"<heaviest id, at most the main chat model>"], "light": "<id or null>", "mid": "<id or null>"}'
)


def _clean(value) -> str:
    return str(value or '').strip()


def normalize(models) -> list:
    """[{id, description, price}] from ids or dicts; order kept, repeats and blanks dropped."""
    result = []
    taken = set()
    for item in models or []:
        if isinstance(item, dict):
            model_id = _clean(item.get('id'))
            description = _clean(item.get('description'))
            price = _clean(item.get('price'))
        else:
            model_id, description, price = _clean(item), '', ''
        if not model_id or model_id in taken:
            continue
        taken.add(model_id)
        result.append(
            {
                'id': model_id,
                'description': ' '.join(description.split())[:DESCRIPTION_MAX],
                'price': price[:_PRICE_MAX],
            }
        )
    return result


def signature(models) -> str:
    """Changes exactly when the list behind a pick changes (ids, descriptions or prices)."""
    triples = sorted((m['id'], m['description'], m['price']) for m in normalize(models))
    digest = hashlib.sha256(json.dumps(triples, ensure_ascii=False).encode('utf-8'))
    return digest.hexdigest()[:16]


def _model_line(model: dict) -> str:
    parts = ['- ' + model['id']]
    if model['description']:
        parts.append(model['description'])
    if model['price']:
        parts.append('price: ' + model['price'])
    return ' | '.join(parts)


def build_prompt(provider_label: str, models, main_model: str) -> str:
    intro = (
        'You are configuring an assistant app. Below is the list of models the provider "'
        f'{provider_label or ""}" offers to this account, exactly as the provider lists them '
        "(the id, then the provider's own description and price when it gives them)."
    )
    main = _clean(main_model) or "(the provider's default)"
    listing = '\n'.join(_model_line(model) for model in normalize(models))
    head = f'{intro}\nThe main chat model is: {main}\n\n'
    return head + '\n'.join(_PROMPT_TASK) + '\n' + listing + '\n\n' + _PROMPT_ANSWER


def _json_object(answer):
    """The outermost {...} of `answer` parsed, or None."""
    text = str(answer or '')
    opening = text.find('{')
    closing = text.rfind('}')
    if opening < 0 or closing <= opening:
        return None
    try:
        return json.loads(text[opening : closing + 1])
    except (ValueError, TypeError):
        return None


def _listed(value, known) -> str:
    candidate = value.strip() if isinstance(value, str) else ''
    return candidate if candidate in known else ''


def parse(answer: str, models) -> Optional[dict]:
    """{"light": id or "", "mid": id or "", "ladder": [ids]} from the brain's reply, or None when
    the reply is not the JSON that was asked for.

    An id missing from the list is dropped, never repaired: a name the provider did not list would
    break every background job using it. The ladder keeps the brain's order without repeats. If the
    brain gave a ladder but no starting points, they come from the ladder (its first rung and its
    middle rung); if it gave starting points but no ladder, those points form the ladder.
    """
    known = {m['id'] for m in normalize(models)}
    data = _json_object(answer)
    if not isinstance(data, dict):
        return None
    if not any(name in data for name in TIERS + ('ladder',)):
        return None
    picks = {tier: _listed(data.get(tier), known) for tier in TIERS}
    rungs = data.get('ladder')
    ladder = []
    for rung in rungs if isinstance(rungs, list) else []:
        model_id = _listed(rung, known)
        if model_id and model_id not in ladder:
            ladder.append(model_id)
    if ladder:
        if picks['light'] not in ladder:
            picks['light'] = ladder[0]
        if picks['mid'] not in ladder:
            picks['mid'] = ladder[len(ladder) // 2]
    else:
        ladder = list(
            dict.fromkeys(model_id for model_id in (picks['light'], picks['mid']) if model_id)
        )
    light, mid = picks['light'], picks['mid']
    if light and mid and light in ladder and mid in ladder:
        if ladder.index(light) > ladder.index(mid):
            # "light" sitting above "mid" contradicts itself: the ladder's order wins.
            picks['light'] = mid
    picks['ladder'] = ladder
    return picks


def due(state: dict, now: float) -> bool:
    """Whether this provider's list should be looked at again."""
    if isinstance(state, dict) and state.get('sig'):
        return now - float(state.get('checked') or 0) >= RECHECK_S
    return now >= float((state or {}).get('retry_at') or 0)


async def choose(
    provider_label: str, models, main_model: str, ask: Callable[[str], Awaitable[str]]
) -> Optional[dict]:
    """Ask the main brain once: {"light", "mid", "ladder"} (picks may be ""), or None with no
    usable answer.

    An empty list, a single model, or a marketplace-sized list is settled without asking.
    """
    listed = normalize(models)
    if not listed:
        return None
    # One model leaves MAIN's own as the only choice; a marketplace is too long to rank.
    if len(listed) == 1 or len(listed) > MAX_MODELS:
        return {'light': '', 'mid': '', 'ladder': []}
    reply = await ask(build_prompt(provider_label, listed, main_model))
    return parse(reply, listed)


def changed(old: dict, new: dict) -> bool:
    before = old or {}
    after = new or {}
    for tier in TIERS:
        if str(before.get(tier) or '') != str(after.get(tier) or ''):
            return True
    return list(before.get('ladder') or []) != list(after.get('ladder') or [])
