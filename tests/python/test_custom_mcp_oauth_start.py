"""A custom MCP whose OAuth start fails reports the auth mode actually left in storage."""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-mcp-oauth-')

import main  # noqa: E402
import mcp_store  # noqa: E402


class StartRequest:
    """Just enough of a Starlette request for connect_oauth_start."""

    url = SimpleNamespace(scheme='http', netloc='localhost:7777')
    headers = {}

    def __init__(self, conn_id):
        self.conn_id = conn_id

    async def json(self):
        return {'id': self.conn_id}


def add_oauth_connection(label, url):
    conn_id, error = mcp_store.add_connection(
        'custom', {'label': label, 'url': url, 'auth': 'oauth'}
    )
    assert not error
    return conn_id


async def check_failed_start_reports_stored_mode():
    # No token yet: the connection falls back to header auth. A token already there: stays oauth.
    for has_token, expected_auth in ((False, 'header'), (True, 'oauth')):
        conn_id = add_oauth_connection('OAuth test', 'https://mcp.example/mcp')
        refused_start = AsyncMock(return_value={'ok': False, 'error': 'authorization unavailable'})
        with (
            patch.object(main.oauth_mcp, 'start_auth', refused_start),
            patch.object(main.oauth_mcp, 'status', return_value={'connected': has_token}),
        ):
            result = await main.connect_oauth_start(StartRequest(conn_id))
        assert result['ok'] is False
        assert result['auth'] == expected_auth, result
        assert mcp_store.get_connection(conn_id)['auth'] == expected_auth


async def run_callback(callback_result, notify, extra_patches=()):
    with (
        patch.object(main.oauth_mcp, 'handle_callback', AsyncMock(return_value=callback_result)),
        patch.object(main.connect_health, 'check_by_id', AsyncMock(return_value={})),
        patch.object(main, '_write_codex_profile', lambda: None),
        patch.object(main, '_notify_owner', notify),
    ):
        for extra in extra_patches:
            extra.start()
        try:
            await main.connect_oauth_callback(state='s', code='c', error='', error_description='')
        finally:
            for extra in extra_patches:
                extra.stop()


async def check_enable_after_sign_in():
    """A sign-in link sent from chat leaves the connection off; the callback switches it on and
    tells that chat."""
    conn_id = add_oauth_connection('Chat sign-in', 'https://mcp.example/a')
    mcp_store.update_connection(conn_id, {'enabled': False})
    after = {'enable': True, 'chat': 'web:abc', 'brain': '/tmp/brain'}
    notify = AsyncMock()
    validates = patch.object(
        main.mcp_hub, 'validate_connection', AsyncMock(return_value={'ok': True, 'tools': 3})
    )
    await run_callback(
        {'ok': True, 'conn_id': conn_id, 'after': after, 'first_auth': False},
        notify,
        extra_patches=(validates,),
    )
    assert mcp_store.get_connection(conn_id)['enabled'] is True
    assert notify.await_count == 1 and notify.await_args.args[0] == 'web:abc', notify.await_args

    # With no `after`, a connection the owner switched off stays off after signing in again.
    mcp_store.update_connection(conn_id, {'enabled': False})
    notify.reset_mock()
    await run_callback({'ok': True, 'conn_id': conn_id, 'first_auth': False}, notify)
    assert mcp_store.get_connection(conn_id)['enabled'] is False
    assert notify.await_count == 0


asyncio.run(check_failed_start_reports_stored_mode())
asyncio.run(check_enable_after_sign_in())
print('OK - OAuth failure reports the persisted auth mode')
