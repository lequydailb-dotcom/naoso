"""Regression test: a Zalo chatbot uses the NEXT ChatGPT OAuth account when quota runs out.

No network, no real Zalo messages, no real credentials.
    python tests/python/test_bot_oauth_rotation.py"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import base64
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

errs = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        errs.append(label)


settings = {
    'model': {
        'accounts': {
            'openai-oauth': [
                {'id': 'assistant', 'label': 'assistant', 'enabled': True},
                {'id': plan_accounts.MAIN, 'label': 'old', 'enabled': True},
            ]
        }
    }
}
orig_settings = config.read_settings
orig_has_extra = plan_accounts.has_extra
orig_usable = plan_accounts.usable
orig_creds = openai_oauth.valid_creds_for
orig_rest = model_routing.mark_rest
calls_log, rest_log = [], []


def creds(account_id):
    return {'access_token': 'token-' + account_id, 'account_id': 'chat-' + account_id}


config.read_settings = lambda: settings
plan_accounts.has_extra = lambda m, prov: prov == 'openai-oauth'
plan_accounts.usable = lambda m, prov: [
    {'id': a['id'], 'enabled': True} for a in m['accounts'][prov]
]
openai_oauth.valid_creds_for = creds
model_routing.mark_rest = lambda prov, account_id, seconds=0, **kw: rest_log.append(
    (prov, account_id, seconds)
)

BOT_CTX = turn_context.make('zalo_personal', 'user', 'group', 'group-mdn', la_chu=False)
BOT_CTX['bot_id'] = 'bot_lyly'


async def gather(factory, context=None):
    token_val = turn_context.bind(context) if context else None
    try:
        return [
            event async for event in R.stream(factory, 'token-main-original', 'chat-main-original')
        ]
    finally:
        if token_val:
            turn_context.reset(token_val)


async def _collect_mcp(token_val, account_id, message, tool_list, route_cfg):
    return [
        event
        async for event in engine.responses_with_mcp(
            token_val, account_id, 'gpt-test', message, 'off', tool_list, route_cfg
        )
    ]


async def account_stream(token_val, account_id):
    calls_log.append(account_id)
    yield {'type': 'meta', 'model': 'gpt-test'}
    if account_id == 'chat-assistant':
        yield {'type': 'limit_exceeded', 'raw': '{"error":{"code":"usage_limit_reached"}}'}
        yield {
            'type': 'error',
            'ma': 429,
            'tam_thoi': True,
            'content': 'ChatGPT 429: usage limit reached (usage_limit_reached)',
        }
    else:
        yield {'type': 'text', 'content': 'Đã trả lời qua tài khoản còn lượt'}


try:
    result = asyncio.run(gather(account_stream, BOT_CTX))
    record(
        'Models order assistant first, second account takes over',
        calls_log == ['chat-assistant', 'chat-main'],
    )
    record(
        "the failed account's meta/error never reaches the customer",
        [event['type'] for event in result] == ['meta', 'text'],
    )
    record(
        'one failed account is rested without resting both accounts',
        len(rest_log) == 1 and rest_log[0][1] == 'assistant',
    )
    record(
        "successful account's answer preserved",
        any('còn lượt' in event.get('content', '') for event in result),
    )

    calls_log.clear()
    rest_log.clear()
    plain = asyncio.run(gather(account_stream))
    record(
        'non-bot caller never touches saved account order',
        calls_log == ['chat-main-original'] and plain[0]['type'] == 'meta' and not rest_log,
    )

    async def tool_then_error(token_val, account_id):
        calls_log.append(account_id)
        yield {'type': 'meta', 'model': 'gpt-test'}
        yield {'type': 'tool_call', 'name': 'write_order', 'input': {}}
        yield {'type': 'error', 'ma': 429, 'tam_thoi': True, 'content': 'usage_limit_reached'}

    calls_log.clear()
    rest_log.clear()
    collected = asyncio.run(gather(tool_then_error, BOT_CTX))
    record(
        'tool call before quota prevents any account switch',
        len(calls_log) == 1
        and calls_log == ['chat-assistant']
        and not rest_log
        and any(event.get('type') == 'tool_call' for event in collected),
    )

    async def text_then_error(token_val, account_id):
        calls_log.append(account_id)
        yield {'type': 'text', 'content': 'partial'}
        yield {'type': 'error', 'ma': 429, 'tam_thoi': True, 'content': 'usage_limit_reached'}

    calls_log.clear()
    rest_log.clear()
    collected = asyncio.run(gather(text_then_error, BOT_CTX))
    record(
        'partial answer never reruns on another account',
        calls_log == ['chat-assistant'] and not rest_log and collected[0]['content'] == 'partial',
    )

    async def always_quota(token_val, account_id):
        calls_log.append(account_id)
        yield {
            'type': 'error',
            'ma': 429,
            'tam_thoi': True,
            'content': 'ChatGPT usage_limit_reached',
        }

    calls_log.clear()
    rest_log.clear()
    collected = asyncio.run(gather(always_quota, BOT_CTX))
    record(
        'two exhausted accounts tried only once each',
        calls_log == ['chat-assistant', 'chat-main'] and len(rest_log) == 2,
    )
    record(
        'final quota error not marked transient (prevents outer triple retry)',
        len(collected) == 1
        and collected[0]['type'] == 'error'
        and not collected[0].get('tam_thoi')
        and '2 tài khoản' in collected[0]['content'],
    )

    async def auth_then_success(token_val, account_id):
        calls_log.append(account_id)
        if account_id == 'chat-assistant':
            yield {'type': 'error', 'ma': 401, 'content': 'ChatGPT 401: Unauthorized'}
        else:
            yield {'type': 'text', 'content': 'ok'}

    calls_log.clear()
    rest_log.clear()
    collected = asyncio.run(gather(auth_then_success, BOT_CTX))
    record(
        'a bad login does not block the next signed-in account',
        calls_log == ['chat-assistant', 'chat-main'] and collected[-1]['content'] == 'ok',
    )

    # The real engine wrappers must preserve the exact message and the MCP tool scope.
    orig_engine = engine._responses_with_mcp_account
    captured_calls = []

    async def fake_mcp(token_val, account_id, model, messages, reasoning, tool_list, route):
        captured_calls.append((account_id, model, messages, reasoning, tool_list, route))
        if account_id == 'chat-assistant':
            yield {
                'type': 'error',
                'ma': 429,
                'tam_thoi': True,
                'content': 'ChatGPT usage_limit_reached',
            }
        else:
            yield {'type': 'text', 'content': 'MCP answer'}

    engine._responses_with_mcp_account = fake_mcp
    try:
        t = turn_context.bind(BOT_CTX)
        try:
            tool_list = [{'fn': 'naota_read_file', 'schema': {}}]
            route_cfg = {'naota_read_file': 'fake-sandbox-route'}
            message = [{'role': 'user', 'content': 'Hello'}]
            collected = asyncio.run(
                _collect_mcp('token-old', 'chat-old', message, tool_list, route_cfg)
            )
        finally:
            turn_context.reset(t)
        record(
            'MCP wrapper rotates without modifying permissions or history',
            len(captured_calls) == 2
            and collected[-1].get('content') == 'MCP answer'
            and all(
                call[2] is message and call[4] is tool_list and call[5] is route_cfg
                for call in captured_calls
            ),
        )
    finally:
        engine._responses_with_mcp_account = orig_engine

    # An extra auth.json is not the global default credentials slot.
    with tempfile.TemporaryDirectory(prefix='naota-bot-auth-') as dirname:
        cred_dir = Path(dirname)
        auth_path = cred_dir / 'auth.json'
        orig_home = plan_accounts.home
        orig_extra_creds = openai_oauth.valid_creds_for
        plan_accounts.home = (
            lambda provider, account_id, create=False: cred_dir
            if account_id == 'assistant'
            else None
        )
        openai_oauth.valid_creds_for = orig_creds
        try:

            def jwt(exp):
                payload = (
                    base64.urlsafe_b64encode(json.dumps({'exp': exp}).encode()).decode().rstrip('=')
                )
                return 'h.' + payload + '.s'

            auth_path.write_text(
                json.dumps(
                    {
                        'tokens': {
                            'access_token': jwt(time.time() + 3600),
                            'refresh_token': 'refresh-extra',
                            'account_id': 'extra-account',
                        },
                        'last_refresh': '',
                    }
                ),
                encoding='utf-8',
            )
            valid = openai_oauth.valid_creds_for('assistant')
            record(
                "reads the extra account's auth.json without changing global login",
                valid and valid['account_id'] == 'extra-account' and 'access_token' in valid,
            )

            auth_path.write_text(
                json.dumps(
                    {
                        'tokens': {
                            'access_token': jwt(time.time() - 60),
                            'refresh_token': 'refresh-extra',
                            'account_id': 'extra-account',
                        },
                        'last_refresh': '',
                    }
                ),
                encoding='utf-8',
            )
            orig_post = openai_oauth.httpx.post
            refreshes = []

            class Response:
                def raise_for_status(self):
                    pass

                def json(self):
                    return {
                        'access_token': jwt(time.time() + 3600),
                        'refresh_token': 'refresh-next',
                    }

            openai_oauth.httpx.post = lambda *a, **kw: (
                refreshes.append(kw.get('data')),
                Response(),
            )[1]
            try:
                valid = openai_oauth.valid_creds_for('assistant')
            finally:
                openai_oauth.httpx.post = orig_post
            saved = json.loads(auth_path.read_text(encoding='utf-8'))
            record(
                'extra refresh rotates its own credential, never account 1',
                valid
                and valid['account_id'] == 'extra-account'
                and saved['tokens']['refresh_token'] == 'refresh-next'
                and len(refreshes) == 1,
            )
            record(
                'extra auth remains private after atomic write',
                (stat.S_IMODE(auth_path.stat().st_mode) & 0o077) == 0,
            )
        finally:
            plan_accounts.home = orig_home
            openai_oauth.valid_creds_for = orig_extra_creds
finally:
    config.read_settings = orig_settings
    plan_accounts.has_extra = orig_has_extra
    plan_accounts.usable = orig_usable
    openai_oauth.valid_creds_for = orig_creds
    model_routing.mark_rest = orig_rest


if errs:
    raise SystemExit(f'FAILED {len(errs)}: {errs}')
print('ALL PASS')
