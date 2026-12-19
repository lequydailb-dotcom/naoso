"""Which provider and model a turn runs on: the usage order, each card's model and effort, and
several accounts per provider.

Spec: model-routing-spec. Every function takes the `model` section of settings.json as a plain
dict and reads or writes only that, so this module never imports main and tests stand alone.

Keys it owns inside settings["model"]:

  order: provider ids in usage order, e.g. ["anthropic-cli", "openai-oauth"]; the first is MAIN.
  profiles: provider -> {"model", "reasoning"}, what each card runs for chat.
  defaults: provider -> {"model", "reasoning"}, the provider's starting config.
  accounts: provider -> [{"id", "label", "enabled"}], the accounts or keys of a card, in order.
  account_keys: account id -> key, encrypted at rest under "model.account_keys.*".
  telegram_chats: chat key -> {"provider", "model"}, set with /model inside that chat.
  agent_chats: "<brain>|<slug>" -> {"provider", "model", "reasoning"}, pins for chatting with one
    assistant (model and thinking level independently), set from that chat's chips.
  routing_version: 1 once migrate() has run.

Older fields are kept in step for the ~150 places that still read them: `main` mirrors order[0]
and its profile, `reasoning` mirrors MAIN's effort, and an API provider's old key field holds the
key of its first enabled account."""

from __future__ import annotations

import hashlib
import json
import threading
import time

import config as cfgmod

LEVELS = ('off', 'low', 'medium', 'high', 'xhigh', 'ultra')
ROUTING_VERSION = 1
OFF_PROFILE = {'model': '', 'reasoning': 'off'}
# Level used wherever nobody chose one (a new card, the main chat, the background model). It was
# "off", which gave weak answers to everyone who never opened the setting. "off" can still be
# picked, and a model without reasoning levels still runs as "off" (see nearest_effort).
DEFAULT_LEVEL = 'high'
# Marks that raise_default_reasoning() already ran on a settings file.
REASONING_DEFAULT_VERSION = 1

_API_KEY_LABEL = 'Key 1'
_LABEL_MAX = 60


def level_or_default(value) -> str:
    """`value` when it is a known level, otherwise DEFAULT_LEVEL."""
    if value in LEVELS:
        return value
    return DEFAULT_LEVEL


def _rank(level: str) -> int:
    return LEVELS.index(level)


# Effort ---------------------------------------------------------------------------------------


def nearest_effort(level: str, supported) -> str:
    """Level a model actually runs at: the chosen one if the model has it, else the closest level it
    has (a tie goes to the lower). "off" sends no reasoning parameter, and a model with no levels
    always runs "off". The saved choice itself is left untouched."""
    wanted = level if level in LEVELS else 'off'
    offered = [lvl for lvl in (supported or ()) if lvl in LEVELS and lvl != 'off']
    if wanted == 'off' or not offered:
        return 'off'
    if wanted in offered:
        return wanted
    target = _rank(wanted)
    return min(offered, key=lambda lvl: (abs(_rank(lvl) - target), _rank(lvl)))


# Order and card profiles ----------------------------------------------------------------------


def _distinct(ids) -> list:
    """Trimmed, non-empty ids in first-seen order."""
    seen = []
    for raw in ids or []:
        item = str(raw or '').strip()
        if item and item not in seen:
            seen.append(item)
    return seen


def _old_main(m: dict) -> dict:
    """{'provider','model'} from `main`, or from the engine fields older settings used before it
    (the same rule as main._effective_main)."""
    current = m.get('main') or {}
    if current.get('provider'):
        return {'provider': current['provider'], 'model': current.get('model') or ''}
    engine = m.get('engine')
    by_engine = {'openrouter': 'openrouter_model', 'anthropic-api': 'claude_model'}
    if engine in by_engine:
        return {'provider': engine, 'model': m.get(by_engine[engine]) or ''}
    if engine and engine != 'cli':
        return {'provider': engine, 'model': ''}
    return {'provider': 'anthropic-cli', 'model': m.get('claude_model') or ''}


def stored_order(m: dict) -> list:
    return _distinct((m or {}).get('order'))


def _order_or_main(m: dict) -> list:
    return stored_order(m) or [_old_main(m)['provider']]


def order(m: dict, connected=None) -> list:
    """Usage order for routing: the stored order (limited to `connected` providers when that list is
    given), then connected providers the stored order does not know yet. Settings from before the
    order existed have MAIN alone in front."""
    base = _order_or_main(m)
    if connected is None:
        return base
    live = _distinct(connected)
    kept = [provider for provider in base if provider in live]
    return kept + [provider for provider in live if provider not in kept]


def main_provider(m: dict) -> str:
    stored = stored_order(m)
    if stored:
        return stored[0]
    return _old_main(m)['provider']


def _as_profile(source: dict) -> dict:
    return {
        'model': str(source.get('model') or ''),
        'reasoning': level_or_default(source.get('reasoning')),
    }


def default_profile(m: dict, provider: str) -> dict:
    starting = ((m or {}).get('defaults') or {}).get(provider) or {}
    return _as_profile(starting)


def profile(m: dict, provider: str) -> dict:
    """Model and effort a card runs for chat. A card never edited takes MAIN's older fields when it
    is MAIN, or the provider's starting config otherwise."""
    saved = ((m or {}).get('profiles') or {}).get(provider)
    if isinstance(saved, dict):
        return _as_profile(saved)
    legacy = _old_main(m)
    if legacy['provider'] != provider:
        return default_profile(m, provider)
    return {'model': legacy['model'], 'reasoning': level_or_default(m.get('reasoning'))}


def sync_main(m: dict) -> None:
    """Copy order[0] and its profile into `main` and `reasoning`; nothing else writes those two."""
    stored = stored_order(m)
    if not stored:
        return
    head = stored[0]
    chosen = profile(m, head)
    m['main'] = {'provider': head, 'model': chosen['model']}
    m['reasoning'] = chosen['reasoning']


def _pin_profile(m: dict, provider: str) -> dict:
    """The card's stored profile, writing its current effective one first if it has none."""
    return m.setdefault('profiles', {}).setdefault(provider, profile(m, provider))


def set_profile(m: dict, provider: str, model=None, reasoning=None) -> None:
    updated = profile(m, provider)
    if model is not None:
        updated['model'] = str(model or '')
    if reasoning is not None:
        updated['reasoning'] = level_or_default(reasoning)
    m.setdefault('profiles', {})[provider] = updated
    if provider == main_provider(m):
        sync_main(m)


def set_order(m: dict, ids) -> None:
    """Store a new usage order. Card profiles stay; MAIN becomes the new first card."""
    wanted = _distinct(ids)
    if not wanted:
        return
    # Freeze every card's current profile before MAIN moves, so no card changes model.
    for provider in wanted:
        _pin_profile(m, provider)
    m['order'] = wanted
    sync_main(m)


def promote(m: dict, provider: str, model=None) -> None:
    """Make `provider` MAIN (the composer's model chip, old callers of _set_main_model). The other
    cards keep their order among themselves; the previous MAIN becomes fallback 1."""
    current = _order_or_main(m)
    for card in current:
        _pin_profile(m, card)
    m['order'] = [provider, *(card for card in current if card != provider)]
    target = _pin_profile(m, provider)
    if model is not None:
        target['model'] = str(model or '')
    sync_main(m)


def add_to_order(m: dict, provider: str) -> None:
    """A provider connected just now joins at the END of the order (spec 2.1.5)."""
    stored = stored_order(m)
    if not provider or provider in stored:
        return
    m['order'] = stored + [provider]
    if not stored:
        sync_main(m)


def drop_from_order(m: dict, provider: str) -> None:
    """A provider without any login left leaves the order; MAIN passes to the next card."""
    stored = stored_order(m)
    if len(stored) > 1 and provider in stored:
        m['order'] = [card for card in stored if card != provider]
        sync_main(m)


# Accounts -------------------------------------------------------------------------------------


def _stable_account_id(seed: str) -> str:
    digest = hashlib.sha1(seed.encode('utf-8')).hexdigest()
    return 'acc_' + digest[:10]


def new_account_id() -> str:
    return _stable_account_id(str(time.time_ns()))


def accounts(m: dict, provider: str, key_field: str = '') -> list:
    """A card's accounts in order, as [{"id", "label", "enabled", "key"}]. An API provider from an
    older version that has a key in its old field and no list yet shows that key as account 1."""
    section = m or {}
    listed = (section.get('accounts') or {}).get(provider)
    if isinstance(listed, list) and listed:
        keys = section.get('account_keys') or {}
        return [
            {
                'id': str(entry['id']),
                'label': str(entry.get('label') or ''),
                'enabled': entry.get('enabled') is not False,
                'key': str(keys.get(entry['id']) or ''),
            }
            for entry in listed
            if isinstance(entry, dict) and entry.get('id')
        ]
    if not key_field or not section.get(key_field):
        return []
    only = {'id': _stable_account_id(provider), 'label': _API_KEY_LABEL, 'enabled': True}
    only['key'] = str(m[key_field])
    return [only]


def save_accounts(m: dict, provider: str, lst: list, key_field: str = '') -> None:
    """Store a card's accounts (order, labels, on/off, keys). The old key field is set to the first
    enabled account's key, and keys of accounts no longer listed are removed."""
    keys = m.setdefault('account_keys', {})
    previous = {entry['id'] for entry in accounts(m, provider, key_field)}
    cleaned = []
    for entry in lst or []:
        if not (isinstance(entry, dict) and entry.get('id')):
            continue
        account_id = str(entry['id'])
        cleaned.append(
            {
                'id': account_id,
                'label': str(entry.get('label') or '')[:_LABEL_MAX],
                'enabled': entry.get('enabled') is not False,
            }
        )
        if entry.get('key'):
            keys[account_id] = str(entry['key'])
    m.setdefault('accounts', {})[provider] = cleaned
    for removed in previous - {entry['id'] for entry in cleaned}:
        keys.pop(removed, None)
        clear_rest(provider, removed)
    if not key_field:
        return
    # Read the saved list itself: accounts() falls back to the old field when the list is empty.
    leading = next((entry for entry in cleaned if entry['enabled'] and keys.get(entry['id'])), None)
    m[key_field] = keys[leading['id']] if leading else ''


# Resting accounts (quota spent) ---------------------------------------------------------------

_resting: dict = {}  # "provider:account" -> epoch seconds when it may be tried again
_stated_rests: set = set()  # rests whose end the provider stated; only these survive a restart
_rest_lock = threading.Lock()
_rests_read = False


def _rest_file():
    return cfgmod.STATE_DIR / 'account_rest.json'


def _read_rests() -> None:
    """Read the stated rests from disk once per process; expired ones are skipped."""
    global _rests_read
    if _rests_read:
        return
    _rests_read = True
    try:
        stored = json.loads(_rest_file().read_text(encoding='utf-8')) or {}
        now = time.time()
        for key, until in stored.items():
            if float(until) <= now:
                continue
            _resting[str(key)] = float(until)
            _stated_rests.add(str(key))
    except Exception:  # noqa: BLE001 - missing or unreadable file: nothing is resting
        pass


def _write_rests() -> None:
    now = time.time()
    lasting = {
        key: until for key, until in _resting.items() if key in _stated_rests and until > now
    }
    try:
        _rest_file().write_text(json.dumps(lasting), encoding='utf-8')
    except Exception:  # noqa: BLE001 - a lost file costs one failed call after a restart, no more
        pass


def rest_key(provider: str, account_id: str) -> str:
    return f'{provider}:{account_id or "-"}'


def mark_rest(
    provider: str, account_id: str, seconds: float = 0, until: float = 0, persist: bool = False
) -> None:
    """Rest one account. `persist` only when the provider said when it resets, so after a restart
    no job is sent to an account known to be empty (spec 3)."""
    ends = float(until or 0)
    if not ends:
        ends = time.time() + max(1.0, float(seconds or 0))
    with _rest_lock:
        _read_rests()
        key = rest_key(provider, account_id)
        _resting[key] = ends
        was_lasting = key in _stated_rests
        if persist:
            _stated_rests.add(key)
        else:
            _stated_rests.discard(key)
        if persist or was_lasting:
            _write_rests()


def clear_rest(provider: str, account_id: str) -> None:
    with _rest_lock:
        _read_rests()
        key = rest_key(provider, account_id)
        removed = _resting.pop(key, None) is not None
        if removed and key in _stated_rests:
            _stated_rests.discard(key)
            _write_rests()


def resting_until(provider: str, account_id: str, now: float = None) -> float:
    with _rest_lock:
        _read_rests()
        ends = _resting.get(rest_key(provider, account_id), 0.0)
    moment = time.time() if now is None else now
    return ends if ends > moment else 0.0


def _ready(entry: dict, key_field: str) -> bool:
    """Enabled, and holding a key when the card needs one."""
    return entry['enabled'] and bool(entry['key'] or not key_field)


def usable_accounts(m: dict, provider: str, key_field: str = '', now: float = None) -> list:
    return [
        entry
        for entry in accounts(m, provider, key_field)
        if _ready(entry, key_field) and not resting_until(provider, entry['id'], now)
    ]


def active_account(m: dict, provider: str, key_field: str = '', now: float = None):
    """First enabled account that is not resting. When every one rests, the first enabled one, so
    the caller meets the provider's own error rather than an empty key. None when there is none."""
    awake = usable_accounts(m, provider, key_field, now)
    if awake:
        return awake[0]
    candidates = accounts(m, provider, key_field)
    return next((entry for entry in candidates if _ready(entry, key_field)), None)


def account_for_key(m: dict, provider: str, key: str, key_field: str = ''):
    if not key:
        return None
    return next((entry for entry in accounts(m, provider, key_field) if entry['key'] == key), None)


# Background chain -----------------------------------------------------------------------------

# On Automatic (`auxiliary.auto` true) the background provider follows MAIN, and the model is one
# of two picks per provider stored in `auto_background` (auto_background.py chooses them):
#   light: work Naota starts itself (self-learning, next-message suggestions, judges, triage);
#   mid:   work the owner handed over (reminders, loops, Kanban, workflows).
# A provider without picks yet runs MAIN's own model, as background work did before.
TIERS = ('light', 'mid')


def background_auto(m: dict) -> bool:
    """Whether the background model is on Automatic.

    Once written, the flag decides. Settings from before it have none, and an old migration filled
    `auxiliary` with the first provider's starting config, so a set provider is no proof the owner
    chose it. Without the flag it counts as Automatic when unset, or when it still equals MAIN's
    starting config; anything else was picked by hand and is never replaced."""
    section = m or {}
    aux = section.get('auxiliary') or {}
    if 'auto' in aux:
        return aux.get('auto') is True
    provider = aux.get('provider') or ''
    model = aux.get('model') or ''
    if not (provider or model):
        return True
    if provider != main_provider(section):
        return False
    return model == default_profile(section, provider)['model']


def background_picks(m: dict, provider: str) -> dict:
    picks = ((m or {}).get('auto_background') or {}).get(provider)
    return picks if isinstance(picks, dict) else {}


def background_spec(m: dict, tier: str = 'mid') -> dict:
    """{'provider','model','reasoning','auto'} of the background model; unset means Claude Code.

    `tier` matters only on Automatic, choosing which of the two picks runs (see TIERS)."""
    section = m or {}
    aux = section.get('auxiliary') or {}
    effort = level_or_default(aux.get('reasoning'))
    if not background_auto(section):
        return {
            'provider': aux.get('provider') or 'anthropic-cli',
            'model': aux.get('model') or '',
            'reasoning': effort,
            'auto': False,
        }
    provider = main_provider(section) or 'anthropic-cli'
    pick = background_picks(section, provider).get(tier if tier in TIERS else 'mid')
    model = str(pick or '') or profile(section, provider)['model']
    return {'provider': provider, 'model': model, 'reasoning': effort, 'auto': True}


def background_chain(m: dict, connected=None, first: dict = None, once=()) -> list:
    """Order tried for background work: the background model (or `first`, such as an assistant's
    own model), then the Models page order from the top (MAIN, fallback 1, 2, ...), each on the
    model and effort of its card, or its starting config when the card has none. A provider and
    model pair appears once; providers in `once` (plans, whose quota belongs to the account rather
    than the model) appear once at all.

    Owner: "việc nền đúng thứ tự nhưng phải bắt đầu từ cài đặt việc nền". Before (spec 2.4.3) MAIN
    came LAST on its starting config, so a background job whose model ran dry skipped the main card
    and its settings and went straight to fallback 1."""
    starting = (m or {}).get('defaults') or {}
    candidates = [dict(first or background_spec(m), step='background')]
    for index, provider in enumerate(order(m, connected)):
        card = profile(m, provider)
        # A card runs what was picked on it. With nothing picked, the provider's starting config
        # (a plan card's starting model is empty and the CLI would run its own, often priciest,
        # default); older settings recorded no starting config, so the card stands in for it.
        chosen = card if card['model'] or provider not in starting else default_profile(m, provider)
        candidates.append(
            {
                'provider': provider,
                'model': chosen['model'],
                'reasoning': chosen['reasoning'],
                'step': 'fallback' if index else 'main',
            }
        )
    chain = []
    tried = set()
    for step in candidates:
        provider = step['provider']
        identity = (provider, '' if provider in once else step['model'])
        if identity in tried:
            continue
        tried.add(identity)
        chain.append(step)
    return chain


# Telegram -------------------------------------------------------------------------------------


def telegram_pin(m: dict, chat_key: str) -> dict:
    pin = ((m or {}).get('telegram_chats') or {}).get(str(chat_key or '')) or {}
    if not pin.get('provider'):
        return {}
    return {'provider': pin['provider'], 'model': pin.get('model') or ''}


def set_telegram_pin(m: dict, chat_key: str, provider: str, model: str = '') -> None:
    pins = m.setdefault('telegram_chats', {})
    key = str(chat_key or '')
    if not provider:
        pins.pop(key, None)
        return
    pins[key] = {'provider': provider, 'model': model or ''}


# Pins for chatting with an assistant ----------------------------------------------------------


def agent_chat_key(brain_key: str, slug: str) -> str:
    """`agent_chats` key of one assistant: its brain (the normalised key the session store writes)
    and its slug."""
    brain = str(brain_key or '').strip()
    return brain + '|' + str(slug or '').strip()


def _agent_pin_record(m: dict, key: str):
    record = ((m or {}).get('agent_chats') or {}).get(str(key or '')) or {}
    return record if isinstance(record, dict) else None


def agent_chat_pin(m: dict, key: str) -> dict:
    """{'provider','model'} pinned for chatting with one assistant, or {}.

    Set from the model chip of a chat with it, for those chats only: its background work (Kanban
    jobs, reminders, loops, team turns, workflow steps, a dedicated bot) keeps its own settings."""
    record = _agent_pin_record(m, key)
    provider = str((record or {}).get('provider') or '').strip()
    if not provider:
        return {}
    return {'provider': provider, 'model': str(record.get('model') or '').strip()}


def agent_chat_reasoning(m: dict, key: str) -> str:
    """Thinking level pinned for chatting with one assistant, or "". Set from the effort chip of a
    chat with it; background work keeps the level in the assistant's settings."""
    record = _agent_pin_record(m, key)
    level = str(record.get('reasoning') or '').strip() if record is not None else ''
    return level if level in LEVELS else ''


def _edit_agent_pin(m: dict, key: str, **changes) -> None:
    """Apply `changes` to one assistant's pin record, dropping empty fields, and remove the record
    when neither a provider nor a level is left."""
    pins = m.get('agent_chats')
    if not isinstance(pins, dict):
        pins = m['agent_chats'] = {}
    slot = str(key or '')
    current = pins.get(slot)
    record = dict(current) if isinstance(current, dict) else {}
    record.update(changes)
    record = {field: value for field, value in record.items() if value}
    if record.get('provider') or record.get('reasoning'):
        pins[slot] = record
    else:
        pins.pop(slot, None)


def set_agent_chat_pin(m: dict, key: str, provider: str, model: str = '') -> None:
    """Set, or clear with an empty provider, one assistant's chat model pin in `m`. Its thinking
    level pin is left as it is."""
    chosen = str(provider or '').strip()
    _edit_agent_pin(m, key, provider=chosen, model=str(model or '').strip() if chosen else '')


def set_agent_chat_reasoning(m: dict, key: str, level: str) -> None:
    """Set, or clear with "" or an unknown level, one assistant's chat thinking level. The model pin
    stays."""
    wanted = str(level or '').strip()
    _edit_agent_pin(m, key, reasoning=wanted if wanted in LEVELS else '')


# Migration ------------------------------------------------------------------------------------


def migrate(
    m: dict, *, connected_ids, defaults: dict, key_fields: dict, telegram_chat_keys=()
) -> bool:
    """Move older settings to this layout once (spec 4). Running it again does nothing once
    routing_version is set. True when something changed."""
    if int((m or {}).get('routing_version') or 0) >= ROUTING_VERSION:
        return False
    legacy = _old_main(m)
    head = legacy['provider']
    new_order = [head, *(p for p in _distinct(connected_ids) if p != head)]
    m['order'] = new_order
    starting = m.setdefault('defaults', {})
    for provider, config in (defaults or {}).items():
        starting.setdefault(provider, _as_profile(config or {}))
    cards = m.setdefault('profiles', {})
    cards.setdefault(
        head, {'model': legacy['model'], 'reasoning': level_or_default(m.get('reasoning'))}
    )
    for provider in new_order[1:]:
        cards.setdefault(provider, default_profile(m, provider))
    # Each API key becomes account 1 of its card, under a stable id so a rerun adds no duplicate.
    card_accounts = m.setdefault('accounts', {})
    keys = m.setdefault('account_keys', {})
    for provider, field in (key_fields or {}).items():
        if not field or not m.get(field) or card_accounts.get(provider):
            continue
        account_id = _stable_account_id(provider)
        card_accounts[provider] = [{'id': account_id, 'label': _API_KEY_LABEL, 'enabled': True}]
        keys.setdefault(account_id, m[field])
    # The background model keeps an explicit choice; an unset one takes the first card's start.
    aux = m.setdefault('auxiliary', {})
    if aux.get('provider') or aux.get('model'):
        if aux.get('reasoning') not in LEVELS:
            aux['reasoning'] = DEFAULT_LEVEL
    else:
        first = default_profile(m, new_order[0])
        aux.update(
            {'provider': new_order[0], 'model': first['model'], 'reasoning': first['reasoning']}
        )
    # The one shared Telegram pin becomes a pin on every Telegram chat Naota knows, then goes away.
    shared = m.get('telegram') or {}
    if shared.get('provider'):
        for chat_key in _distinct(telegram_chat_keys):
            m.setdefault('telegram_chats', {}).setdefault(
                chat_key, {'provider': shared['provider'], 'model': shared.get('model') or ''}
            )
        m['telegram'] = {'provider': '', 'model': ''}
    m['routing_version'] = ROUTING_VERSION
    sync_main(m)
    return True


def _lift_level(entry, field: str = 'reasoning') -> None:
    if isinstance(entry, dict) and entry.get(field) not in LEVELS[1:]:
        entry[field] = DEFAULT_LEVEL


def raise_default_reasoning(m: dict) -> bool:
    """Lift, once, every "off" or missing level the old default left to DEFAULT_LEVEL: the main
    chat, each card's profile and starting config, the background model and Naota Core. Other
    explicit levels ("low", "medium"...) stay. A chat's own chip, an assistant chat pin and an
    assistant's own level were chosen in that place and are left alone. After this one run, "off"
    picked again on the Models page stays "off". True when anything changed (the mark counts)."""
    section = m if isinstance(m, dict) else {}
    if int(section.get('reasoning_default_version') or 0) >= REASONING_DEFAULT_VERSION:
        return False
    _lift_level(section)
    for group in ('profiles', 'defaults'):
        for entry in (section.get(group) or {}).values():
            _lift_level(entry)
    if isinstance(section.get('auxiliary'), dict):
        _lift_level(section['auxiliary'])
    if section.get('core_reasoning') == 'off':
        section['core_reasoning'] = DEFAULT_LEVEL
    section['reasoning_default_version'] = REASONING_DEFAULT_VERSION
    return True
