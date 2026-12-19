"""Breaker for a plan account its provider LOCKED (terms of service): keep Naota off the card's other accounts.

Providers can lock a plan account. Google's wording for Antigravity is "This service has been
disabled in this account for violation of Terms of Service. Please submit an appeal to continue
using this product." Google's consumer FAQ lists wrapping `agy` inside other apps, and automated
account rotation, as unsupported. Before this module a lock looked like any other refused run: the
account rested for 6 hours (aux_engine.cooldown_for, a 403), the same job ran straight away on the
card's next Google account, and the locked account was retried 6 hours later. The owner keeps
rotation on for subscription plans and its users accept that risk; what Naota can do is avoid
making a lock worse.

How the breaker works: the first lock seen on a plan card pauses the WHOLE card, all of its
accounts. Chat turns, customer bots, workflow steps, team turns and background work then move to
the next card in the usage order, never to another account of the locked card. The owner gets one
notice saying what to do. The pause survives a restart, and lifts once the owner switches off or
removes the locked account on the Models page (plan_accounts.save) or picks the card deliberately
(main._clear_pin_limit), so the remaining accounts only run again after a person has checked.

Only the provider's own wording for a locked account trips it, and only inside an engine's own
error (an `error` event, a failed final, an HTTP error). Answers never count, since an answer can
quote text from a customer, an email or a web page, and no customer should be able to pause the
owner's card by getting a bot to repeat the sentence. A quota refusal or a lost sign-in never trips
it. While a card is paused, a caller that runs it anyway receives the LOCKED account
(plan_accounts.fallback), which the provider refuses again, never a healthy one. config, inbox and
plan_accounts are imported lazily so the detector can be tested on its own.

Paths that call a plan's HTTP endpoint directly (ChatGPT: bots' Responses calls, the owner's
text-only turns and image look-ups in engine via bot_oauth_rotation, dictation in stt, image
vision, image generation, ChatGPT Live) share this breaker: a lock they hit trips it
(`note_error`), and while the card is paused they refuse here with `refusal` rather than call the
account, so a voice call or a dictated sentence never reaches a healthy account of a paused card.
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import suppress
from pathlib import Path
from time import time as _now

# Lower-case phrases a provider uses for a locked account, matched within a single line. The first
# two are Google's sentence as quoted by users on Google's forum (Antigravity CLI, Gemini CLI,
# December 2026). OpenAI calls a deactivated account `account_deactivated`; Anthropic's API says
# "This organization has been disabled."
_LOCK_PHRASES = (
    'disabled in this account for violation of terms of service',
    'submit an appeal to continue using this product',
    'account_deactivated',
    'account has been deactivated',
    'organization has been disabled',
)
# Lines about an MCP server concern that server's account, not the plan (like signin_loss._NOT_THE_PLAN).
_NOT_THE_PLAN = ('mcp',)
ERROR_SCAN_CHARS = 2000

_STATE_FILE = 'plan_bans.json'
_CARD_NAMES = {
    'antigravity-cli': 'Antigravity CLI',
    'openai-oauth': 'ChatGPT',
    'grok-cli': 'Grok Build',
    'anthropic-cli': 'Claude Code',
}
_DETAIL_LIMIT = 300
_cache = {'key': None, 'data': {}}


def _log(message: str) -> None:
    print(f'[plan ban] {message}', file=sys.stderr)


def _bilingual(vietnamese: str, english: str) -> str:
    import localefmt

    return localefmt.chu(vietnamese, english)


def _card_name(provider: str) -> str:
    return _CARD_NAMES.get(provider, provider)


def _is_lock_line(line: str) -> bool:
    about_mcp = any(marker in line for marker in _NOT_THE_PLAN)
    return not about_mcp and any(phrase in line for phrase in _LOCK_PHRASES)


def is_ban_error(text) -> bool:
    """True when an engine's own ERROR says the provider locked the plan account.

    Never give it an answer (see the module note).
    """
    head = str(text or '').strip()[:ERROR_SCAN_CHARS].lower()
    return any(_is_lock_line(line) for line in head.splitlines())


def _path() -> Path:
    """Where the locks are kept: plan_bans.json in Naota's state folder."""
    import config

    return Path(config.STATE_DIR) / _STATE_FILE


def _fingerprint(target: Path):
    """(path, mtime, size) of the state file, or None when it cannot be read."""
    try:
        info = target.stat()
    except OSError:
        return None
    return str(target), info.st_mtime_ns, info.st_size


def _parse(target: Path) -> dict:
    try:
        parsed = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _state() -> dict:
    """{provider: {account_id: {'at': epoch, 'text': str}}}, read again only after the file changes."""
    target = _path()
    fingerprint = _fingerprint(target)
    if fingerprint is None:
        _cache.update(key=None, data={})
    elif _cache['key'] != fingerprint:
        _cache.update(key=fingerprint, data=_parse(target))
    return _cache['data']


def _store(state: dict) -> None:
    target = _path()
    staging = target.with_name(target.name + '.tmp')
    try:
        staging.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        _private_mode(staging)
        os.replace(staging, target)
    except OSError as exc:
        _log(f'save: {type(exc).__name__}: {exc}')
    _cache['key'] = None


def _private_mode(path: Path) -> None:
    """Owner-only permissions where the OS supports them (not on Windows)."""
    with suppress(OSError):
        os.chmod(path, 0o600)


def _copy_cards(state: dict) -> dict:
    """A writable copy holding only well-formed cards."""
    return {card: dict(accounts) for card, accounts in state.items() if isinstance(accounts, dict)}


def locked(provider) -> dict:
    """{account_id: {'at', 'text'}} for the card's accounts known to be locked."""
    entry = _state().get(str(provider or ''))
    return dict(entry) if isinstance(entry, dict) else {}


def paused(provider) -> bool:
    """True while the breaker holds the card: an account is locked and the owner has not acted."""
    return len(locked(provider)) > 0


def _model_accounts(provider: str) -> list:
    import config
    import plan_accounts

    model_settings = config.read_settings().get('model') or {}
    return plan_accounts.accounts(model_settings, provider)


def _owner_turned_off(provider: str, account: str) -> bool:
    """True when the owner switched this account off on the Models page and another account of
    the card is still on, so the card runs without it.

    False when that cannot be told, and when no other account is on: a card left with only a
    switched-off account still runs on it (plan_accounts.current), so its lock must still pause the
    card and be reported.
    """

    def decide() -> bool:
        roster = _model_accounts(provider)
        this_off = any(entry['id'] == account and not entry['enabled'] for entry in roster)
        return this_off and any(entry['enabled'] for entry in roster if entry['id'] != account)

    # Unknown counts as "on", so the lock is still recorded.
    return _safely(decide, False)


def _record(card: str, account: str, text, now, tell: bool) -> bool:
    state = _copy_cards(_state())
    first_lock = not state.get(card)
    if account in state.get(card, {}):
        return False
    when = _now() if now is None else now
    summary = ' '.join(str(text or '').split())[:_DETAIL_LIMIT]
    state.setdefault(card, {})[account] = {'at': float(when), 'text': summary}
    _store(state)
    _log(f'{card} account {account} was locked by its provider: the card is paused')
    if tell and first_lock:
        _notify_owner(card, account, summary)
    return first_lock


def trip(provider, account, text, now: float | None = None, tell: bool = True) -> bool:
    """Record that `account` of plan card `provider` is locked, which pauses the card.

    Returns True when the card was running until now (the owner is then told once). Never raises:
    recording a failure must not cause a second one.
    """
    card = str(provider or '')
    who = str(account or '') or 'main'
    # The owner has already switched this account off (the step the notice asks for after a lock),
    # so it no longer runs the card. Paths that always take account 1's token (dictation, image
    # vision, text-only turns) still run into its lock; recording it again would quietly pause the
    # healthy accounts the owner left on (the notice is deduplicated). `forget` follows the same rule.
    if not card or _owner_turned_off(card, who):
        return False
    try:
        return _record(card, who, text, now, tell)
    except Exception as exc:  # noqa: BLE001
        _log(f'trip {card}: {type(exc).__name__}: {exc}')
        return False


def note_error(provider: str, text, account: str = 'main') -> bool:
    """An engine's own error on a path that calls the plan directly: trip the breaker if it is a lock.

    True when this paused the card. Never give it an answer (see the module note).
    """
    return is_ban_error(text) and trip(provider, account, text)


def refusal(provider) -> str:
    """The error a direct-call path returns instead of calling a paused card; "" when it runs.

    The wording matches neither the lock sentence nor a lost sign-in, so it cannot trip or mark
    anything itself.
    """
    if paused(provider) is False:
        return ''
    name = _card_name(provider)
    english = f"{name} is paused because its provider locked one of the card's accounts."
    vietnamese = (
        f'{name} đang tạm ngắt vì nhà cung cấp đã khoá một tài khoản của thẻ. '
        'Xem thông báo ở chuông để mở lại.'
    )
    full_english = english + ' See the notice in the bell to reopen it.'
    # Without the locale helper, the plain English line is enough.
    return _safely(lambda: _bilingual(vietnamese, full_english), english)


def forget(provider, account_ids) -> bool:
    """The owner switched off or removed these accounts: drop their locks; the card runs again
    once none is left."""
    card = str(provider or '')
    gone = {str(item) for item in account_ids or ()}
    state = _state()
    current = state.get(card)
    touched = isinstance(current, dict) and bool(gone & set(current))
    if touched:
        state = _copy_cards(state)
        remaining = {key: value for key, value in state[card].items() if key not in gone}
        if remaining:
            state[card] = remaining
        else:
            del state[card]
        _store(state)
    return touched


def clear(provider) -> bool:
    """The owner picked the card deliberately: drop every lock on it. True when there was one."""
    card = str(provider or '')
    state = _state()
    had_locks = bool(state.get(card))
    if had_locks:
        _store({key: value for key, value in state.items() if key != card})
    return had_locks


def _safely(compute, fallback):
    """compute(), or `fallback` when it raises (settings unreadable, odd data)."""
    try:
        return compute()
    except Exception:  # noqa: BLE001
        return fallback


def _listed_names(provider: str, account: str):
    roster = _model_accounts(provider)
    position = next((i for i, entry in enumerate(roster) if entry['id'] == account), None)
    if position is None:
        return None
    several = len(roster) > 1
    label = roster[position]['label']
    if label:
        return label, label, several
    return f'tài khoản {position + 1}', f'account {position + 1}', several


def _account_names(provider: str, account: str) -> tuple:
    """(Vietnamese name, English name, several) for an account as the Models page shows it.

    The name is its label, or else its position in the card's list. `several` is True when the
    card holds more than one account, so the page shows the list with its Off and Remove buttons.
    """
    named = _safely(lambda: _listed_names(provider, account), None)
    if named is not None:
        return named
    if account == 'main':
        return 'tài khoản 1', 'account 1', False
    return 'một tài khoản', 'one account', True


def _next_steps(vi_account: str, en_account: str, several: bool) -> tuple:
    """(Vietnamese, English) advice on how to reopen the card."""
    if not several:
        return (
            'Khi tài khoản đã được mở lại, chọn lại thẻ làm model chính ở trang Models để dùng tiếp.',
            'Once the account is reopened, choose the card as the main model again on the Models '
            'page to use it.',
        )
    return (
        f'Ở trang Models, Tắt hoặc Gỡ {vi_account} trong danh sách tài khoản của thẻ thì thẻ chạy '
        'lại bằng các tài khoản còn lại; chọn lại thẻ làm model chính cũng mở lại.',
        f"On the Models page, turn off or remove {en_account} in the card's account list and the "
        'card runs again on the other accounts; choosing the card as the main model again also '
        'reopens it.',
    )


def _notify_owner(provider: str, account: str, detail: str) -> None:
    name = _card_name(provider)
    vi_account, en_account, several = _account_names(provider, account)
    vi_steps, en_steps = _next_steps(vi_account, en_account, several)
    vi_detail = f' Chi tiết: {detail}' if detail else ''
    en_detail = f' Details: {detail}' if detail else ''
    vietnamese = (
        f'{name}: {vi_account} vừa bị nhà cung cấp khoá (báo vi phạm điều khoản). Naota đã tạm '
        f'ngắt cả thẻ {name} và KHÔNG tự chuyển sang tài khoản khác của thẻ này; việc mới chạy bằng '
        'model kế tiếp trong thứ tự (nếu có). Nên làm: kháng nghị theo email của nhà cung cấp. '
        f'{vi_steps}{vi_detail}'
    )
    english = (
        f'{name}: {en_account} was just locked by its provider (a terms of service violation). '
        f'Naota paused the whole {name} card and will NOT move to another account of it; new work '
        "runs on the next model in the order (if any). What to do: appeal through the provider's "
        f'email. {en_steps}{en_detail}'
    )
    try:
        from inbox import add as add_notice

        add_notice(
            _bilingual(vietnamese, english), kind='system', dedup=f'plan-ban:{provider}:{account}'
        )
    except Exception as exc:  # noqa: BLE001 - a missed notice must never fail the turn
        _log(f'notice {provider}: {type(exc).__name__}: {exc}')
