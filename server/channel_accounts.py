"""Store of token-based CHANNEL ACCOUNTS (Telegram Bot, Zalo Bot, and any later `kind == "bot"`).

The token used to live INSIDE the bot record (`chatbot_store`): one bot, one token, one channel.
That mixed two different things. An ACCOUNT is an identity on a platform and owns a token; an
ASSIGNMENT says which Agent is on duty and with what rights. With the two apart, one AI staff
member can serve several accounts (a Telegram bot and a Zalo bot in the same role), an account can
change bots without losing its history, and the bot-account tab of the Conversations page lists
every account the same way whatever the channel.

The layout follows `chatbot_store`: records in JSON, tokens through `secrets_store`, and a token is
never handed to the interface.

An account MIGRATED from an old bot keeps that bot's id (`bot_xxx`) as its own id. The
conversation store keys an account as `f"{channel}:{bot_id}"`, so keeping the id leaves every old
conversation with the right account without touching a single SQLite row. New accounts get an id
of the form `acc_xxx`.

Accounts of a `kind == "account"` channel (personal Zalo) are NOT kept here: they live on the
Connections page (`mcp_store`) and their channel module lists them. This store holds only what
has a token.

A bot can still be attached to a personal Zalo, though, and a bot remembers its accounts by id.
So `get_account`, `get_token` and `tai_khoan_ao` give such an account a VIRTUAL copy built from the
enabled Zalo connection and carrying that connection's id unchanged, so that conversations written
by the reader loop and by the bot land on the same key. Nothing is written to the store for it.
"""

from __future__ import annotations

import contextlib
import json
import os
from threading import RLock
from time import time as _clock
from uuid import uuid4

import brain_ident
import channels
import kept
import localefmt
import secrets_store
from config import STATE_DIR

STORE_PATH = STATE_DIR / 'channel_accounts.json'
_store_lock = RLock()

LABEL_MAX = 80
LOI_KHONG_CO = 'Không có tài khoản kênh nào id đó'

_NOT_FOUND = (False, LOI_KHONG_CO)
_SECRET_FIELDS = ('token', 'token_enc')
_PATCHABLE = ('label', 'token', 'external_id', 'meta', 'brain')
_PERSONAL_ZALO = 'zalo_personal'
_EXTERNAL_MAX = 120
_BRAIN_MAX = 200


def _stamp() -> float:
    """Wall-clock seconds, the unit of `created_at` and `updated_at`."""
    return _clock()


def _empty_store() -> dict[str, object]:
    return {'version': 1, 'accounts': []}


def _read_text() -> str | None:
    """The store file as text, or None when it does not exist. Other read errors reach `_load`."""
    try:
        return STORE_PATH.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None


# 2026-11-13: every lookup (each incoming bot message, each bot list) used to read and parse this
# file again, mostly on the event loop, and GET /health/loop on the owner's VPS named this module
# among the five that froze the server. The text now comes from memory (kept.py). This module is
# the only writer and `_save` drops the kept text, so the very next lookup sees a change. Parsing
# still happens on every call on purpose: callers edit the dict they receive.
_TEXT = kept.Value(lambda: _read_text(), key=lambda: str(STORE_PATH), name='channel_accounts.json')


def _set_aside_broken_file() -> None:
    with contextlib.suppress(Exception):
        STORE_PATH.rename(STORE_PATH.with_suffix('.json.hong'))
    _TEXT.drop()


def _load() -> dict[str, object]:
    try:
        text = _TEXT.get()
        if text is None:
            return _empty_store()
        store = json.loads(text)
    except Exception:
        _set_aside_broken_file()
        return _empty_store()
    if isinstance(store, dict) and isinstance(store.get('accounts'), list):
        return store
    return _empty_store()


def _save(store: dict) -> None:
    """Replace the store file atomically and forget the kept text."""
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    staging = STORE_PATH.with_suffix('.json.tmp')
    body = json.dumps(store, ensure_ascii=False, indent=2)
    staging.write_text(body + '\n', encoding='utf-8')
    os.replace(staging, STORE_PATH)
    _TEXT.drop()


def _accounts() -> list:
    return _load()['accounts']


def _one_line(value: object) -> str:
    return ' '.join(str(value or '').split())


def _clean_kenh(v: object) -> str:
    """The channel id, lower-cased, when it is a channel that takes a bot token; else ''."""
    channel = str(v or '').strip().lower()
    return channel if channel in channels.bot_token_ids() else ''


def _clean_label(v: object) -> str:
    return _one_line(v)[:LABEL_MAX]


def _clean_external(v: object) -> str:
    return str(v or '').strip().lstrip('@')[:_EXTERNAL_MAX]


def _clean_brain(v: object) -> str:
    return _one_line(v)[:_BRAIN_MAX]


def _foreign_brain(owner: str, wanted: str) -> bool:
    """True when `owner` names a brain other than `wanted` (an unassigned owner never does)."""
    return bool(owner) and owner != wanted and not brain_ident.same_brain(owner, wanted)


def _public_meta(module, meta):
    """The meta a page may see. A channel lists what may leave in `PUBLIC_META`.

    Settings the channel declares (`account_settings_spec`) always stay, because the form edits
    them, and so does `network`, the core's own note of the account's social network (see
    `covered_networks`). A channel without `PUBLIC_META` shows its meta unchanged.
    """
    allowed = getattr(module, 'PUBLIC_META', None)
    if not isinstance(allowed, (tuple, list, set, frozenset)):
        return meta
    declared = {str(setting.get('key')) for setting in channels._account_settings(module)}
    visible = set(allowed) | declared | {'network'}
    return {key: value for key, value in (meta or {}).items() if key in visible}


def _public(record: dict) -> dict:
    channel = record.get('channel') or ''
    shown = {key: value for key, value in record.items() if key not in _SECRET_FIELDS}
    shown['token_set'] = bool(record.get('token_enc'))
    shown['kind'] = 'bot'
    spec = channels.spec(channel)
    shown['channel_label'] = spec.nhan if spec else str(record.get('channel') or '')
    shown['logo'] = spec.logo if spec else ''
    shown.setdefault('meta', {})
    shown['meta'] = _public_meta(channels.module(channel), shown['meta'])
    return shown


def _find(accounts: list, account_id: str) -> dict | None:
    return next((entry for entry in accounts if entry.get('id') == account_id), None)


# ------------------------------------------------------------
# Reading
# ------------------------------------------------------------
def list_accounts(channel: str = '', brain: str = '') -> list[dict]:
    """Accounts, optionally of one channel; an empty `brain` means every brain.

    Every brain is the old behaviour and what internal code needs (the poller has to see them
    all). With `brain`, the result is that brain's accounts PLUS those assigned to no brain. An
    unassigned account is an old record whose owner the migration could not infer (no bot on
    duty); it shows in every brain, since one card too many beats a live token that no screen
    shows and nobody can delete or reattach.
    """
    wanted_channel = str(channel or '').strip().lower()
    wanted_brain = _clean_brain(brain)

    def listed(entry):
        if wanted_channel and entry.get('channel') != wanted_channel:
            return False
        # The same brain however it is spelled ("brain" from the dashboard, an absolute path in
        # older records) is kept; a different one is not. Unassigned shows anywhere.
        mine = _clean_brain(entry.get('brain'))
        return not (wanted_brain and _foreign_brain(mine, wanted_brain))

    with _store_lock:
        return [_public(entry) for entry in _accounts() if listed(entry)]


def keys_of_other_brains(brain: str) -> list[str]:
    """Conversation account keys ("<channel>:<id>") of bot accounts owned by a brain OTHER than `brain`.

    The Conversations list of a brain hides these. It is a deny list on purpose, the same rule
    as `list_accounts`: an account without a brain, a personal Zalo connection (not in this
    store, so it belongs to no brain) and chats of an account deleted since all stay visible
    everywhere, so moving a Page to another brain never makes a chat vanish from every screen.
    An empty `brain` filters nothing.
    """
    wanted = _clean_brain(brain)
    if not wanted:
        return []
    with _store_lock:
        return [
            '%s:%s' % (entry.get('channel'), entry.get('id'))
            for entry in _accounts()
            if _foreign_brain(_clean_brain(entry.get('brain')), wanted)
        ]


def _ao_cua(conn_id: str, label: str = '') -> dict:
    """Virtual copy of a `kind == "account"` channel account (personal Zalo), shaped like `_public`."""
    spec = channels.spec(_PERSONAL_ZALO)
    if spec:
        default_label, channel_label, logo = (
            spec.nhan,
            channels.nhan_giao_dien(_PERSONAL_ZALO),
            spec.logo,
        )
    else:
        default_label = 'Zalo'
        channel_label = localefmt.chu('Zalo cá nhân', 'Personal Zalo')
        logo = 'zalo'
    return dict(
        id=conn_id,
        channel=_PERSONAL_ZALO,
        label=label or default_label,
        external_id='',
        brain='',
        meta={},
        token_set=True,
        kind='account',
        channel_label=channel_label,
        logo=logo,
        ao=True,
    )


def tai_khoan_ao() -> list[dict]:
    """Personal Zalo accounts from the Connections page, as channel accounts a bot can PICK."""
    with contextlib.suppress(Exception):
        import zalo_personal_channel

        listed = zalo_personal_channel.tai_khoan()
        return [_ao_cua(str(entry['id']), entry.get('label') or '') for entry in listed]
    return []


def _virtual(account_id: str) -> dict | None:
    return _find(tai_khoan_ao(), account_id)


def get_account(account_id: str) -> dict | None:
    with _store_lock:
        stored = _find(_accounts(), account_id)
        if stored is not None:
            return _public(stored)
    # Not in the store: maybe a personal Zalo connection. It is only looked up after a miss, so
    # the usual `bot_...` or `acc_...` path never has to read the connection settings.
    return _virtual(account_id)


def get_token(account_id: str) -> str:
    """The REAL token, for internal code only. It must NEVER reach the interface.

    A virtual account (personal Zalo) has no token. It returns the connection id itself as the
    "key", so the supervisor sees something to run and the Transport can find the connection
    with it. That is no secret.
    """
    with _store_lock:
        stored = _find(_accounts(), account_id)
        if stored is not None:
            return secrets_store.decrypt(stored.get('token_enc', '')) or ''
    return account_id if _virtual(account_id) is not None else ''


def owner_of(username: str, channel: str, exclude_id: str = '') -> dict | None:
    """Which account already holds this exact bot, matched on the getMe account name PER CHANNEL.

    Only ONE long-polling process may use a token; with two pollers on the same token the server
    answers 409 and both die. Account names are a namespace of their own on each platform.
    """
    name = _clean_external(username).lower()
    wanted_channel = _clean_kenh(channel)
    if not name:
        return None

    def holds(entry):
        if entry.get('id') == exclude_id:
            return False
        if wanted_channel and entry.get('channel') != wanted_channel:
            return False
        return _clean_external(entry.get('external_id')).lower() == name

    with _store_lock:
        holder = next(filter(holds, _accounts()), None)
        return None if holder is None else _public(holder)


# ------------------------------------------------------------
# Writing
# ------------------------------------------------------------
def _channel_refused(raw) -> str:
    vi = f"Kênh '{raw}' không gắn được tài khoản token. Kênh có: "
    en = f"Channel '{raw}' cannot take a token account. Available channels: "
    return localefmt.chu(vi, en) + ', '.join(channels.bot_token_ids())


def _already_taken(channel_name: str, external: str, holder: dict) -> str:
    held_by = holder.get('label') or external
    return localefmt.chu(
        f'Bot {channel_name} "{external}" đã có ở tài khoản "{held_by}" rồi. Mỗi token một tài khoản.',
        f'{channel_name} bot "{external}" is already in account "{held_by}". One account per token.',
    )


def create_account(data: dict, account_id: str = '') -> tuple[str | None, str]:
    """Create a token account. Returns (id, "") or (None, reason).

    `account_id` is only for MIGRATING an old bot (its id becomes the account id); leave it
    empty normally and an `acc_...` id is generated.
    """
    channel = _clean_kenh(data.get('channel'))
    if not channel:
        return None, _channel_refused(data.get('channel'))
    secret = str(data.get('token') or '').strip()
    channel_name = channels.nhan(channel)
    if not secret:
        return None, localefmt.chu(f'Thiếu token {channel_name}', f'Missing {channel_name} token')
    external = _clean_external(data.get('external_id'))
    holder = owner_of(external, channel) if external else None
    if holder:
        return None, _already_taken(channel_name, external, holder)
    with _store_lock:
        store = _load()
        new_id = str(account_id or '').strip() or 'acc_' + uuid4().hex[:10]
        if _find(store['accounts'], new_id) is not None:
            return None, localefmt.chu('Trùng id tài khoản', 'Duplicate account id')
        given_meta = data.get('meta')
        record = {
            'id': new_id,
            'channel': channel,
            # The OWNING brain. Accounts used to be global, so the bot-account tab mixed every
            # brain and nobody could tell which were theirs. Empty means unassigned: it shows in
            # every brain until some bot takes it.
            'brain': _clean_brain(data.get('brain')),
            'label': _clean_label(data.get('label')) or external or channel_name,
            'external_id': external,
            'token_enc': secrets_store.encrypt(secret),
            'meta': given_meta if isinstance(given_meta, dict) else {},
            'created_at': _stamp(),
            'updated_at': _stamp(),
        }
        store['accounts'].append(record)
        _save(store)
        return new_id, ''


def _apply_patch(entry: dict, patch: dict, account_id: str) -> str:
    """Write `patch` into `entry`; returns a refusal message, or '' once applied."""
    if 'external_id' in patch:
        external = _clean_external(patch.get('external_id'))
        if external and owner_of(external, entry.get('channel') or '', exclude_id=account_id):
            return localefmt.chu(
                f'Bot "{external}" đã có ở một tài khoản khác.',
                f'Bot "{external}" is already in another account.',
            )
        entry['external_id'] = external
    if 'label' in patch:
        label = _clean_label(patch.get('label'))
        if label:
            entry['label'] = label
    if 'brain' in patch:
        # Moving the account to another brain. Setting it back to EMPTY (unassigned, shown in
        # every brain) is allowed: it is the way out after assigning the wrong brain and then
        # deleting that brain.
        entry['brain'] = _clean_brain(patch.get('brain'))
    if 'token' in patch:
        secret = str(patch.get('token') or '').strip()
        if secret:
            entry['token_enc'] = secrets_store.encrypt(secret)
    if 'meta' in patch and isinstance(patch.get('meta'), dict):
        entry['meta'] = {**(entry.get('meta') or {}), **patch['meta']}
    return ''


def update_account(account_id: str, patch: dict) -> tuple[bool, str]:
    with _store_lock:
        store = _load()
        entry = _find(store['accounts'], account_id)
        if entry is None:
            return _NOT_FOUND
        refusal = _apply_patch(entry, patch, account_id)
        if refusal:
            return False, refusal
        entry['updated_at'] = _stamp()
        _save(store)
        return True, ''


def _auto_label(entry: dict) -> bool:
    """Whether the label is still one the system made up (empty, the id, or the channel name)."""
    label = str(entry.get('label') or '')
    generated = ('', str(entry.get('external_id') or ''), channels.nhan(entry.get('channel') or ''))
    return label in generated


def ghi_ten_that(account_id: str, ten: str) -> bool:
    """Record the account's real name (a Fanpage title...) that the channel learned at bot start.

    Returns True when something changed. The name goes into `meta.bot_name`. The label is only
    replaced while it is still a generated one (empty, the id, or the channel name), never over a
    label the user chose (an abbreviation...). Repo owner, 19/11/2026: the channel chip on the
    bot card showed a numeric Page ID instead of the Page title, because a Page attached by
    pasting a token only stored its id.
    """
    name = _clean_label(ten)
    if not account_id or not name:
        return False
    with _store_lock:
        store = _load()
        entry = _find(store['accounts'], account_id)
        if entry is None:
            return False
        changed = False
        meta = dict(entry.get('meta') or {})
        if meta.get('bot_name') != name:
            meta['bot_name'] = name
            entry['meta'] = meta
            changed = True
        if str(entry.get('label') or '') != name and _auto_label(entry):
            entry['label'] = name
            changed = True
        if changed:
            entry['updated_at'] = _stamp()
            _save(store)
        return changed


def delete_account(account_id: str) -> tuple[bool, str]:
    with _store_lock:
        store = _load()
        kept_entries = [entry for entry in store['accounts'] if entry.get('id') != account_id]
        if len(kept_entries) == len(store['accounts']):
            return _NOT_FOUND
        store['accounts'] = kept_entries
        _save(store)
        return True, ''


def ensure_from_bot(bot: dict) -> str | None:
    """MIGRATION: the account for an old bot record that still carries `token_enc`; returns its id.

    The account id is the bot id, so the conversation store's `f"{channel}:{bot_id}"` key stays
    the same. The encrypted `token_enc` is copied as is rather than decrypted and encrypted
    again: on a machine without the key, decrypting gives an empty string and the bot would
    silently lose its token in the migration.
    """
    bot_id = str(bot.get('id') or '')
    if not bot_id or not bot.get('token_enc'):
        return None
    with _store_lock:
        store = _load()
        if _find(store['accounts'], bot_id) is not None:
            return bot_id
        fallback = (channels.bot_token_ids() or ('telegram',))[0]
        channel = _clean_kenh(bot.get('channel')) or fallback
        store['accounts'].append(
            {
                'id': bot_id,
                'channel': channel,
                'label': _clean_label(bot.get('name')) or channels.nhan(channel),
                'external_id': _clean_external(bot.get('bot_username')),
                'token_enc': bot['token_enc'],
                'brain': _clean_brain(bot.get('brain')),
                'meta': {'di_tru_tu_bot': True},
                'created_at': float(bot.get('created_at') or _stamp()),
                'updated_at': _stamp(),
            }
        )
        _save(store)
        return bot_id


def _may_take(entry: dict, wanted: str, take_over: bool) -> bool:
    """An unowned account may always be taken; an owned one only on `take_over` from elsewhere."""
    current = _clean_brain(entry.get('brain'))
    if not current:
        return True
    return take_over and not brain_ident.same_brain(current, wanted)


def nhan_brain(account_id: str, brain: str, take_over: bool = False) -> bool:
    """An account with NO brain yet takes this one; an owned account is left alone unless `take_over`.

    Called when a bot takes an account: the bot's brain becomes the account's brain.
    `take_over=True` is only for a channel the user JUST ticked on the bot (the bot form shows
    channels of every brain, and ticking one of another brain moves it to the bot's brain).
    Editing a bot without adding channels never changes an owner behind the user's back.
    """
    wanted = _clean_brain(brain)
    if not account_id or not wanted:
        return False
    with _store_lock:
        store = _load()
        for entry in store['accounts']:
            if entry.get('id') == account_id and _may_take(entry, wanted, take_over):
                entry['brain'] = wanted
                entry['updated_at'] = _stamp()
                _save(store)
                return True
    return False


def dien_brain_con_thieu(brain_cua) -> int:
    """One-time MIGRATION: fill in `brain` on accounts from the old format; returns how many.

    The CALLER supplies `brain_cua(account_id)` (main.py, which can see `chatbot_store` too).
    This module cannot look bots up itself: `chatbot_store` already imports it, so a lookup the
    other way would be an import cycle.

    When nothing can be inferred (no bot on duty) the brain stays EMPTY rather than a guess at
    the default brain: an account without a brain shows in every brain, so the user still sees
    it and can reattach it, whereas a wrong guess hides it from the very brain being searched.
    """
    with _store_lock:
        store = _load()
        missing = [entry for entry in store['accounts'] if 'brain' not in entry]
        for entry in missing:
            try:
                owner = _clean_brain(brain_cua(entry.get('id') or ''))
            except Exception:  # noqa: BLE001 - a failed lookup leaves it empty; never block startup
                owner = ''
            entry['brain'] = owner
        if missing:
            _save(store)
    return len(missing)
