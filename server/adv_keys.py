"""Gateway lists behind the two "bring your own address" model cards.

A card holds several gateways (a seller's base URL plus its key) and uses them in order:

- "OpenAI Compatible" ('openai-compat') is where the advanced API keys live. It speaks the OpenAI
  format, which nearly every seller offers (NVIDIA Build, Kimi, OpenRouter clones, LiteLLM), and
  lists models at {base}/models, so the owner picks a model rather than typing its name.
- "Claude Compatible" ('anthropic-compat') covers Claude resellers and the "anthropic" endpoints
  of Kimi, MiniMax and DeepSeek.

Fitting into the existing code: engine, aux_engine and main._provider_key read
`model.<prefix>_base/_key/_models`. The list is saved in `model.<field>`, each gateway's key in
the encrypted `model.account_keys` dict (the store the other API cards use, never sent to the
browser), and the gateway in use is COPIED into those older fields. Every existing path keeps
working and only ever sees one gateway, the active one.

Rotation works like the other API cards (spec 6.4): a gateway out of quota rests
(model_routing.mark_rest) and the next enabled gateway that is not resting takes over. A machine
set up before lists existed, with one gateway in the older fields only, reads it as gateway 1.
"""

from __future__ import annotations

import hashlib
import time
from urllib.parse import urlparse

import model_routing

OPENAI = 'openai-compat'
ANTHROPIC = 'anthropic-compat'
ADVANCED = OPENAI  # the card carrying the advanced API keys
PROVIDERS = (OPENAI, ANTHROPIC)

# Per card: "field" stores the list, "legacy" prefixes the three copied fields, "idp" prefixes a
# gateway id (and its key in model.account_keys), "legacy_id" names the gateway read from the
# older fields. The Anthropic list keeps the field name "adv_keys" so saved gateways still load.
_SPEC = {
    OPENAI: dict(
        field='adv_keys_openai', legacy='openai_compat', idp='advo_', legacy_id='advo_main'
    ),
    ANTHROPIC: dict(field='adv_keys', legacy='anthropic_compat', idp='adv_', legacy_id='adv_main'),
}
FIELDS = tuple(spec['field'] for spec in _SPEC.values())

_CHAT_SUFFIX = '/chat/completions'
_LEGACY_PARTS = ('_base', '_key', '_models')


def field(card: str) -> str:
    return _SPEC[card]['field']


def legacy_id(card: str) -> str:
    return _SPEC[card]['legacy_id']


def _legacy(card: str, part: str) -> str:
    """Name of one copied field, e.g. "openai_compat_base"."""
    return _SPEC[card]['legacy'] + part


def norm_base(card: str, base: str) -> str:
    text = str(base or '').strip()
    if card == ANTHROPIC:
        import engine

        return engine.normalize_anthropic_compat_base(text)
    text = text.rstrip('/')
    # People often paste the chat URL instead of the base.
    if text.endswith(_CHAT_SUFFIX):
        text = text[: -len(_CHAT_SUFFIX)].rstrip('/')
    return text


def new_id(card: str, seed: str = '') -> str:
    digest = hashlib.sha1(f'{seed}{time.time_ns()}'.encode('utf-8')).hexdigest()
    return _SPEC[card]['idp'] + digest[:10]


def host(address: str) -> str:
    """The recognisable part of an address, such as "api.moonshot.ai"."""
    try:
        return urlparse(address).netloc or address
    except Exception:
        return address


def _unique_models(models) -> list:
    kept = []
    for name in models or []:
        name = str(name or '').strip()
        if name and name not in kept:
            kept.append(name)
    return kept


def _from_saved(card: str, saved: dict, keys: dict) -> dict:
    raw_base = str(saved['base'])
    return {
        'id': str(saved['id']),
        'label': str(saved.get('label') or '') or host(raw_base),
        'base': norm_base(card, saved['base']),
        'key': str(keys.get(saved['id']) or ''),
        'models': _unique_models(saved.get('models')),
        'enabled': saved.get('enabled') is not False,
    }


def _from_legacy(card: str, cfg: dict) -> list:
    """The single gateway of a machine from before lists existed, or []."""
    base = norm_base(card, cfg.get(_legacy(card, '_base')) or '')
    if not base:
        return []
    models = cfg.get(_legacy(card, '_models'))
    if not models and card == OPENAI:
        # The old OpenAI card kept its model list in the catalog.
        models = (cfg.get('catalog') or {}).get(OPENAI)
    gateway = {
        'id': _SPEC[card]['legacy_id'],
        'label': host(base),
        'base': base,
        'key': str(cfg.get(_legacy(card, '_key')) or ''),
        'models': _unique_models(models),
        'enabled': True,
    }
    return [gateway]


def gateways(settings: dict, card: str) -> list:
    """The card's gateways in order, [{id, label, base, key, models, enabled}], keys taken from
    the encrypted store."""
    cfg = settings or {}
    saved = cfg.get(_SPEC[card]['field'])
    if not (isinstance(saved, list) and saved):
        return _from_legacy(card, cfg)
    keys = cfg.get('account_keys') or {}
    usable = [g for g in saved if isinstance(g, dict) and g.get('id') and g.get('base')]
    return [_from_saved(card, g, keys) for g in usable]


def active(settings: dict, card: str, now: float = None):
    """The gateway chat uses now: the first enabled one that is not resting, or None."""
    return next(
        (
            g
            for g in gateways(settings, card)
            if g['enabled'] and not model_routing.resting_until(card, g['id'], now)
        ),
        None,
    )


def _clear_legacy(settings: dict, card: str) -> None:
    settings[_legacy(card, '_base')] = ''
    settings[_legacy(card, '_key')] = ''
    settings[_legacy(card, '_models')] = []


def _mirror(settings: dict, card: str, gateway) -> bool:
    """Copy `gateway` into the older fields every existing path reads; True when the address
    changed. A card model the new gateway does not offer becomes its first model, so switching
    sellers (kimi-k2 against MiniMax-M2) keeps working."""
    if not gateway:
        return False
    base_field, key_field, models_field = (_legacy(card, part) for part in _LEGACY_PARTS)
    offered = gateway['models']
    moved = gateway['base'] != (settings.get(base_field) or '')
    settings[base_field] = gateway['base']
    settings[key_field] = gateway['key']
    settings[models_field] = list(offered)
    catalog = settings.setdefault('catalog', {}) if (offered or moved) else None
    if offered:
        catalog[card] = list(offered)
        chosen = model_routing.profile(settings, card).get('model')
        if chosen and chosen not in offered:
            model_routing.set_profile(settings, card, model=offered[0])
    elif moved:
        # A different seller: its model list is fetched live again.
        catalog.pop(card, None)
    return moved


def _store(settings: dict, card: str, listed: list) -> None:
    """Save the list (keys apart, in the encrypted dict) and drop keys of removed gateways."""
    spec = _SPEC[card]
    keys = settings.setdefault('account_keys', {})
    public = ('id', 'label', 'base', 'models', 'enabled')
    settings[spec['field']] = [{name: g[name] for name in public} for g in listed]
    for gateway in listed:
        secret = gateway.get('key')
        if secret:
            keys[gateway['id']] = secret
        else:
            keys.pop(gateway['id'], None)
    present = {gateway['id'] for gateway in listed}
    stale = [name for name in keys if name.startswith(spec['idp']) and name not in present]
    for name in stale:
        del keys[name]
    if not listed:
        # The last gateway is gone: its copy must go too, or it would read back as gateway 1.
        _clear_legacy(settings, card)


def sync(settings: dict, card: str) -> None:
    """Copy the active gateway (or the first enabled one while all rest) into the older fields;
    empty them when the card has no gateway left."""
    listed = gateways(settings, card)
    chosen = active(settings, card) or next((g for g in listed if g['enabled']), None)
    if chosen:
        _mirror(settings, card, chosen)
    elif not listed:
        _clear_legacy(settings, card)


def add(settings: dict, card: str, label: str, base: str, key: str, models=()) -> dict:
    """Append a checked gateway; it becomes active if it is the first one able to run."""
    listed = gateways(settings, card)
    clean_base = norm_base(card, base)
    gateway = {
        'id': new_id(card, clean_base),
        'label': str(label or '').strip() or host(clean_base),
        'base': clean_base,
        'key': str(key or ''),
        'models': _unique_models(models),
        'enabled': True,
    }
    _store(settings, card, listed + [gateway])
    sync(settings, card)
    return gateway


def update(
    settings: dict, card: str, gateway_id: str, label=None, base=None, key=None, models=None
) -> bool:
    listed = gateways(settings, card)
    target = next((g for g in listed if g['id'] == gateway_id), None)
    if target is None:
        return False
    if label is not None:
        target['label'] = str(label).strip() or target['label']
    if base is not None:
        clean_base = norm_base(card, base)
        if not key and clean_base != target['base']:
            # A saved key belongs to its old address and never follows it to a new one.
            target['key'] = ''
        target['base'] = clean_base
    if key:
        target['key'] = str(key)
    if models is not None:
        target['models'] = _unique_models(models)
    _store(settings, card, listed)
    sync(settings, card)
    return True


def save_list(settings: dict, card: str, items: list, removed=()) -> None:
    """Apply order, on/off and names from the page. A gateway the page left out (a stale page)
    stays unless `removed` names it, the rule model_routing uses for accounts."""
    known = {g['id']: g for g in gateways(settings, card)}
    dropped = set(removed or ())
    ordered = []
    for item in items or []:
        current = known.get(str((item or {}).get('id') or ''))
        if not current or current['id'] in dropped:
            continue
        edited = dict(current)
        if 'enabled' in item:
            edited['enabled'] = item['enabled'] is not False
        if item.get('label'):
            edited['label'] = str(item['label']).strip() or edited['label']
        ordered.append(edited)
    placed = {g['id'] for g in ordered}
    ordered.extend(
        g
        for gateway_id, g in known.items()
        if gateway_id not in placed and gateway_id not in dropped
    )
    _store(settings, card, ordered)
    sync(settings, card)


def forget(settings: dict, card: str) -> None:
    """Disconnect the card: every gateway goes, with its key."""
    every_id = [g['id'] for g in gateways(settings, card)]
    save_list(settings, card, [], removed=every_id)
    settings[_SPEC[card]['field']] = []


def _same_key(held: str, wanted: str) -> bool:
    """A gateway without a key runs as "none" (an OpenAI-format server on the owner's own
    machine needs none)."""
    return (held or 'none') == (wanted or 'none')


def rest_and_rotate(settings: dict, card: str, key: str, seconds: float) -> bool:
    """A chat turn on the gateway holding `key` ran out of quota: rest it and let the next one
    take over. True when another gateway did (the caller then saves the settings)."""
    listed = gateways(settings, card)
    in_use = norm_base(card, settings.get(_legacy(card, '_base')))
    holders = [g for g in listed if _same_key(g['key'], key)]
    spent = next((g for g in holders if g['base'] == in_use), None)
    if spent is None and holders:
        spent = holders[0]
    if spent is None:
        return False
    model_routing.mark_rest(card, spent['id'], seconds=max(1.0, float(seconds or 0)))
    successor = active(settings, card)
    if not successor or successor['id'] == spent['id']:
        return False
    _mirror(settings, card, successor)
    return True


def account_no(settings: dict, card: str, key: str):
    """(position from 1, label) of the gateway holding `key`, or (0, "")."""
    if key:
        for position, g in enumerate(gateways(settings, card), start=1):
            if _same_key(g['key'], key):
                return position, g['label']
    return 0, ''


def _masked(key: str) -> str:
    return '••••' + key[-4:] if key and key != 'none' else ''


def view(settings: dict, card: str, now: float = None) -> list:
    """Rows for the Models page: the key reduced to its last 4 characters."""
    return [
        {
            'id': g['id'],
            'label': g['label'],
            'host': host(g['base']),
            'base': g['base'],
            'key': _masked(g['key']),
            'models': g['models'],
            'enabled': g['enabled'],
            'resting_until': model_routing.resting_until(card, g['id'], now),
        }
        for g in gateways(settings, card)
    ]
