"""Spread *dedicated chatbot* Responses calls over the owner's ChatGPT plan accounts.

The owner's own Codex CLI route already switches CODEX_HOME when a quota runs out, but chatbots
(read or write) talk to the Codex Responses backend directly, and until now they always took
openai_oauth.valid_creds() (account 1) whatever order the Models page gave the accounts. Only a
chatbot turn goes through the rotation here; the owner's model, a bot's pinned model, its tools
and its permission scope are never touched.

Once any text or tool call has gone out, no other account is tried: either could have had an
effect someone can see, and a tool loop that ran halfway must never run a second time."""

from __future__ import annotations

import asyncio
import sys

import config as cfgmod
import localefmt
import model_routing
import openai_oauth
import plan_accounts
import plan_ban
import turn_context

PROVIDER = 'openai-oauth'

# The provider's stable usage-limit wording only. A bare "limit" would also match errors about an
# oversized context or an unsupported model.
_QUOTA_WORDS = (
    'usage_limit_reached',
    'usage limit',
    "you've hit your usage limit",
    'quota exceeded',
    'quota_exceeded',
    'out of quota',
    'resource_exhausted',
)
_AUTH_WORDS = ('unauthorized', 'invalid_token', 'authentication failed', 'token expired')
# Events held back until the account proves it can answer (meta, limit notices).
_HELD_KINDS = ('meta', 'limit_exceeded')
_HELD_MAX = 16
_AUTH_REST_S = 180


def _mentions(text, words) -> bool:
    lowered = str(text or '').lower()
    return any(word in lowered for word in words)


def _quota_failure(ev: dict, held: list) -> bool:
    """An error event saying this account's quota is spent (or a 429, which is safe to move on
    from while nothing has left the stream yet)."""
    said_so = ev.get('type') == 'error' and (
        _mentions(ev.get('content'), _QUOTA_WORDS) or ev.get('ma') == 429
    )
    return said_so or (
        ev.get('type') == 'error'
        and any(
            item.get('type') == 'limit_exceeded' and _mentions(item.get('raw'), _QUOTA_WORDS)
            for item in held
        )
    )


def _auth_failure(event: dict) -> bool:
    rejected = event.get('ma') in (401, 403) or _mentions(event.get('content'), _AUTH_WORDS)
    return event.get('type') == 'error' and rejected


def _log(line: str) -> None:
    print('[bot oauth routing] ' + line, file=sys.stderr)


async def _single_account(events):
    """A one-account stream, passed on unchanged; an error that says account 1 is locked trips the
    breaker. Every caller on this path hands in account 1's token (openai_oauth.valid_creds)."""
    async for event in events:
        if (event or {}).get('type') == 'error':
            plan_ban.note_error(PROVIDER, event.get('content'), plan_accounts.MAIN)
        yield event


class _Rotation:
    """What the account loop learns along the way."""

    def __init__(self) -> None:
        self.tried = 0
        self.quota_event: dict | None = None
        self.move_on = False


def _early_verdict(event, held: list) -> str:
    """How an event seen before the account has said anything is handled: 'hold' it back, or the
    account hit its 'quota', was 'locked', failed to 'auth', or '' to pass the event on."""
    if (event or {}).get('type') in _HELD_KINDS:
        return 'hold'
    if _quota_failure(event, held):
        return 'quota'
    if event.get('type') == 'error' and plan_ban.is_ban_error(event.get('content')):
        return 'locked'
    return 'auth' if _auth_failure(event) else ''


async def _on_account(factory, account: str, creds: dict, rotation: _Rotation):
    """Run the turn on one account. Sets rotation.move_on when the account failed before it said
    or did anything, so the next one may try; otherwise the turn ends with this stream."""
    held: list = []
    spoke = False
    rotation.move_on = False
    async for event in factory(creds['access_token'], creds.get('account_id') or ''):
        kind = (event or {}).get('type')
        verdict = '' if spoke else _early_verdict(event, held)
        if verdict == 'hold':
            # An OAuth MCP stream sends meta before its HTTP request: hold it, so a failed
            # account's meta is never presented as the one that answered.
            if len(held) < _HELD_MAX:
                held.append(event)
        elif verdict == 'quota':
            # Nothing was said or done here. Rest only this account, so the turns that follow
            # begin on the next one.
            from aux_engine import COOLDOWN_QUOTA_S, cooldown_for

            rotation.quota_event = dict(event)
            rest_for = cooldown_for(event.get('content')) or COOLDOWN_QUOTA_S
            model_routing.mark_rest(PROVIDER, account, seconds=rest_for)
            _log(f'account {account} quota exhausted; rotating')
            rotation.move_on = True
            break
        elif verdict == 'locked':
            # The provider LOCKED this account. Do not reach for the next: the card pauses
            # (plan_ban), the owner hears about it, and this error closes the turn.
            plan_ban.trip(PROVIDER, account, event.get('content'))
            _log(f'account {account} was locked by its provider; not rotating')
            yield event
            break
        elif verdict == 'auth':
            # Same model, another credential; no point retrying a bad token three times.
            # The access token itself is never printed.
            model_routing.mark_rest(PROVIDER, account, seconds=_AUTH_REST_S)
            _log(f'account {account} authentication failed; rotating')
            rotation.move_on = True
            break
        else:
            for early in held:
                yield early
            held = []
            spoke = spoke or kind == 'tool_call' or (kind == 'text' and bool(event.get('content')))
            yield event
            if kind == 'error':
                # Failing halfway: tools may already have run.
                break
    else:
        for early in held:
            yield early


def _closing_error(rotation: _Rotation) -> dict:
    """The event that ends a turn no account could answer."""
    last = rotation.quota_event
    if last is None:
        none_left = localefmt.chu(
            'Không có tài khoản đã đăng nhập và còn lượt sử dụng.',
            'No signed-in account with usage left.',
        )
        return {'type': 'error', 'content': 'ChatGPT: ' + none_left}
    # A quota answer is not a short network blip: drop the hints so the generic retry wrapper
    # around this does not hit the same spent account three more times.
    for hint in ('tam_thoi', 'cho'):
        last.pop(hint, None)
    tried = rotation.tried
    note = localefmt.chu(
        f'(đã thử {tried} tài khoản ChatGPT khả dụng)',
        f'(tried {tried} usable ChatGPT account(s))',
    )
    last['content'] = str(last.get('content') or 'ChatGPT usage limit') + ' ' + note
    return last


async def _credentials(account: str):
    """Fresh, usable credentials for one account, or None (a broken one never blocks the rest)."""
    try:
        creds = await asyncio.to_thread(openai_oauth.valid_creds_for, account)
    except Exception as exc:  # noqa: BLE001
        _log(f'credentials for {account}: {type(exc).__name__}')
        return None
    usable = creds and creds.get('access_token') and not creds.get('stale')
    return creds if usable else None


async def _watch_main(events):
    """Pass a one-account stream through unchanged, tripping the breaker when the provider says account 1 is locked.
    Every caller of the one-account branches hands in account 1's token (openai_oauth.valid_creds)."""
    async for ev in events:
        if (ev or {}).get("type") == "error":
            plan_ban.note_error(PROVIDER, ev.get("content"), plan_accounts.MAIN)
        yield ev


async def stream(factory, access_token: str, account_id: str):
    """Stream one chatbot turn, account after usable account, until one of them answers.

    factory(access_token, chatgpt_account_id) yields native engine events. Anything that is not a
    chatbot turn, the signed-in owner's chat included, runs exactly as it always did. Accounts are
    tried in the order saved on the Models page."""
    # Every ChatGPT HTTP call passes through here, so the lock breaker (plan_ban) covers them all:
    # a paused card is refused before any request, and a lock met on account 1 (owner turns,
    # image look-ups, single-account installs) trips it.
    refused = plan_ban.refusal(PROVIDER)
    context = {} if refused else (turn_context.current() or {})
    settings_model = None
    if not refused and context.get('bot_id') and not context.get('la_chu'):
        settings_model = cfgmod.read_settings().get('model') or {}
    if refused:
        yield {'type': 'error', 'content': refused}
    elif settings_model is None or not plan_accounts.has_extra(settings_model, PROVIDER):
        async for event in _single_account(factory(access_token, account_id)):
            yield event
    else:
        async for event in _rotate(factory, settings_model):
            yield event


async def _rotate(factory, settings_model: dict):
    rotation = _Rotation()
    for entry in plan_accounts.usable(settings_model, PROVIDER):
        account = entry['id']
        creds = await _credentials(account)
        if creds is None:
            continue
        rotation.tried += 1
        try:
            async for event in _on_account(factory, account, creds, rotation):
                yield event
        except Exception as error:
            # An unknown failure: its side effects are unknown too, so no fresh start.
            # (Cancellation is not an Exception and still propagates.)
            _log(f'stream failed: {type(error).__name__}')
            yield {'type': 'error', 'content': f'ChatGPT: {type(error).__name__}'}
            rotation.move_on = False
        if not rotation.move_on:
            break
    else:
        yield _closing_error(rotation)
