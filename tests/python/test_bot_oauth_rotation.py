"""Regression: when one ChatGPT OAuth account runs out of quota, a Zalo bot moves on to the next one.

Offline: no network, no real Zalo traffic, no real credentials.
    python tests/python/test_bot_oauth_rotation.py"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import base64
import contextlib
import json
import os
import stat
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bot-oauth-state-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-bot-oauth-brain-')

import bot_oauth_rotation as R  # noqa: E402
import engine  # noqa: E402
import openai_oauth  # noqa: E402
import plan_accounts  # noqa: E402
import model_routing  # noqa: E402
import config  # noqa: E402
import turn_context  # noqa: E402

failed = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


@contextlib.contextmanager
def patched(target, **replacements):
    """Swap attributes on `target` for the duration of the block, then restore them."""
    saved = {name: getattr(target, name) for name in replacements}
    for name, value in replacements.items():
        setattr(target, name, value)
    try:
        yield saved
    finally:
        for name, value in saved.items():
            setattr(target, name, value)


# Two ChatGPT plan accounts in Models order: the extra "assistant" one first, then the main login.
SETTINGS = {
    'model': {
        'accounts': {
            'openai-oauth': [
                {'id': 'assistant', 'label': 'assistant', 'enabled': True},
                {'id': plan_accounts.MAIN, 'label': 'old', 'enabled': True},
            ]
        }
    }
}
accounts_tried = []
rested = []
QUOTA_429 = {'type': 'error', 'ma': 429, 'tam_thoi': True}

BOT_TURN = turn_context.make('zalo_personal', 'user', 'group', 'group-mdn', la_chu=False)
BOT_TURN['bot_id'] = 'bot_lyly'


def fake_creds(account_id):
    return {'access_token': 'token-' + account_id, 'account_id': 'chat-' + account_id}


def usable_accounts(models, provider):
    return [{'id': entry['id'], 'enabled': True} for entry in models['accounts'][provider]]


def note_rest(provider, account_id, seconds=0, **kwargs):
    rested.append((provider, account_id, seconds))


def reset_logs():
    accounts_tried.clear()
    rested.clear()


async def _drain(factory):
    return [item async for item in R.stream(factory, 'token-main-original', 'chat-main-original')]


def run_rotation(factory, turn=None):
    """Run R.stream over `factory`, inside a bot turn when `turn` is given."""

    async def inside_turn():
        if not turn:
            return await _drain(factory)
        bound = turn_context.bind(turn)
        try:
            return await _drain(factory)
        finally:
            turn_context.reset(bound)

    return asyncio.run(inside_turn())


# ----- scripted account streams ------------------------------------------------------------------


async def first_account_exhausted(token, account_id):
    accounts_tried.append(account_id)
    yield {'type': 'meta', 'model': 'gpt-test'}
    if account_id != 'chat-assistant':
        yield {'type': 'text', 'content': 'Đã trả lời qua tài khoản còn lượt'}
        return
    yield {'type': 'limit_exceeded', 'raw': '{"error":{"code":"usage_limit_reached"}}'}
    yield dict(QUOTA_429, content='ChatGPT 429: usage limit reached (usage_limit_reached)')


async def tool_then_quota(token, account_id):
    accounts_tried.append(account_id)
    yield {'type': 'meta', 'model': 'gpt-test'}
    yield {'type': 'tool_call', 'name': 'write_order', 'input': {}}
    yield dict(QUOTA_429, content='usage_limit_reached')


async def text_then_quota(token, account_id):
    accounts_tried.append(account_id)
    yield {'type': 'text', 'content': 'partial'}
    yield dict(QUOTA_429, content='usage_limit_reached')


async def every_account_exhausted(token, account_id):
    accounts_tried.append(account_id)
    yield dict(QUOTA_429, content='ChatGPT usage_limit_reached')


async def first_login_broken(token, account_id):
    accounts_tried.append(account_id)
    if account_id == 'chat-assistant':
        yield {'type': 'error', 'ma': 401, 'content': 'ChatGPT 401: Unauthorized'}
        return
    yield {'type': 'text', 'content': 'ok'}


def check_rotation():
    answer = run_rotation(first_account_exhausted, BOT_TURN)
    record(
        'Models order assistant first, second account takes over',
        accounts_tried == ['chat-assistant', 'chat-main'],
    )
    record(
        "the failed account's meta/error never reaches the customer",
        [item['type'] for item in answer] == ['meta', 'text'],
    )
    record(
        'one failed account is rested without resting both accounts',
        len(rested) == 1 and rested[0][1] == 'assistant',
    )
    record(
        "successful account's answer preserved",
        any('còn lượt' in item.get('content', '') for item in answer),
    )

    reset_logs()
    outside_bot = run_rotation(first_account_exhausted)
    record(
        'non-bot caller never touches saved account order',
        accounts_tried == ['chat-main-original']
        and outside_bot[0]['type'] == 'meta'
        and not rested,
    )

    reset_logs()
    answer = run_rotation(tool_then_quota, BOT_TURN)
    record(
        'tool call before quota prevents any account switch',
        len(accounts_tried) == 1
        and accounts_tried == ['chat-assistant']
        and not rested
        and any(item.get('type') == 'tool_call' for item in answer),
    )

    reset_logs()
    answer = run_rotation(text_then_quota, BOT_TURN)
    record(
        'partial answer never reruns on another account',
        accounts_tried == ['chat-assistant'] and not rested and answer[0]['content'] == 'partial',
    )

    reset_logs()
    answer = run_rotation(every_account_exhausted, BOT_TURN)
    record(
        'two exhausted accounts tried only once each',
        accounts_tried == ['chat-assistant', 'chat-main'] and len(rested) == 2,
    )
    record(
        'final quota error not marked transient (prevents outer triple retry)',
        len(answer) == 1
        and answer[0]['type'] == 'error'
        and not answer[0].get('tam_thoi')
        and '2 tài khoản' in answer[0]['content'],
    )

    reset_logs()
    answer = run_rotation(first_login_broken, BOT_TURN)
    record(
        'a bad login does not block the next signed-in account',
        accounts_tried == ['chat-assistant', 'chat-main'] and answer[-1]['content'] == 'ok',
    )


# ----- the real engine wrapper keeps the message and the tool scope ------------------------------


def check_mcp_wrapper():
    seen_calls = []

    async def scripted_mcp_account(token, account_id, model, messages, reasoning, tools, route):
        seen_calls.append((account_id, model, messages, reasoning, tools, route))
        if account_id == 'chat-assistant':
            yield dict(QUOTA_429, content='ChatGPT usage_limit_reached')
            return
        yield {'type': 'text', 'content': 'MCP answer'}

    tools = [{'fn': 'naota_read_file', 'schema': {}}]
    routes = {'naota_read_file': 'fake-sandbox-route'}
    history = [{'role': 'user', 'content': 'Hello'}]

    async def drain_wrapper():
        stream = engine.responses_with_mcp(
            'token-old', 'chat-old', 'gpt-test', history, 'off', tools, routes
        )
        return [item async for item in stream]

    with patched(engine, _responses_with_mcp_account=scripted_mcp_account):
        bound = turn_context.bind(BOT_TURN)
        try:
            answer = asyncio.run(drain_wrapper())
        finally:
            turn_context.reset(bound)
        untouched = all(
            call[2] is history and call[4] is tools and call[5] is routes for call in seen_calls
        )
        record(
            'MCP wrapper rotates without modifying permissions or history',
            len(seen_calls) == 2 and answer[-1].get('content') == 'MCP answer' and untouched,
        )


# ----- an extra account's auth.json is separate from the main login ------------------------------


def fake_jwt(expires_at):
    claims = json.dumps({'exp': expires_at}).encode()
    encoded = base64.urlsafe_b64encode(claims).decode().rstrip('=')
    return f'h.{encoded}.s'


def write_auth(path, expires_at):
    tokens = {
        'access_token': fake_jwt(expires_at),
        'refresh_token': 'refresh-extra',
        'account_id': 'extra-account',
    }
    path.write_text(json.dumps({'tokens': tokens, 'last_refresh': ''}), encoding='utf-8')


class RefreshReply:
    def raise_for_status(self):
        return None

    def json(self):
        return {'access_token': fake_jwt(time.time() + 3600), 'refresh_token': 'refresh-next'}


def check_extra_account_auth(real_valid_creds):
    with tempfile.TemporaryDirectory(prefix='naota-bot-auth-') as folder:
        account_home = Path(folder)
        auth_file = account_home / 'auth.json'

        def home_of(provider, account_id, create=False):
            return account_home if account_id == 'assistant' else None

        with (
            patched(plan_accounts, home=home_of),
            patched(openai_oauth, valid_creds_for=real_valid_creds),
        ):
            write_auth(auth_file, time.time() + 3600)
            creds = openai_oauth.valid_creds_for('assistant')
            record(
                "reads the extra account's auth.json without changing global login",
                creds and creds['account_id'] == 'extra-account' and 'access_token' in creds,
            )

            write_auth(auth_file, time.time() - 60)
            refresh_bodies = []

            def fake_post(*args, **kwargs):
                refresh_bodies.append(kwargs.get('data'))
                return RefreshReply()

            with patched(openai_oauth.httpx, post=fake_post):
                creds = openai_oauth.valid_creds_for('assistant')
            stored = json.loads(auth_file.read_text(encoding='utf-8'))
            record(
                'extra refresh rotates its own credential, never account 1',
                creds
                and creds['account_id'] == 'extra-account'
                and stored['tokens']['refresh_token'] == 'refresh-next'
                and len(refresh_bodies) == 1,
            )
            record(
                'extra auth remains private after atomic write',
                (stat.S_IMODE(auth_file.stat().st_mode) & 0o077) == 0,
            )


def main():
    real_valid_creds = openai_oauth.valid_creds_for
    with (
        patched(config, read_settings=lambda: SETTINGS),
        patched(plan_accounts, has_extra=lambda models, provider: provider == 'openai-oauth'),
        patched(plan_accounts, usable=usable_accounts),
        patched(openai_oauth, valid_creds_for=fake_creds),
        patched(model_routing, mark_rest=note_rest),
    ):
        check_rotation()
        check_mcp_wrapper()
        check_extra_account_auth(real_valid_creds)

    if failed:
        raise SystemExit(f'FAILED {len(failed)}: {failed}')
    print('ALL PASS')


if __name__ == '__main__':
    main()
