"""OAuth start and callback for a custom MCP connection.

When the start step fails, the answer must name the auth mode that is really stored afterwards.
The callback switches a connection on only when the sign-in link asked for it.
"""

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
    """The few request attributes connect_oauth_start reads."""

    url = SimpleNamespace(scheme='http', netloc='localhost:7777')
    headers = {}

    def __init__(self, conn_id):
        self.conn_id = conn_id

    async def json(self):
        return {'id': self.conn_id}


def new_oauth_connection(label, url):
    conn_id, error = mcp_store.add_connection(
        'custom', {'label': label, 'url': url, 'auth': 'oauth'}
    )
    assert not error
    return conn_id


def stored_field(conn_id, key):
    return mcp_store.get_connection(conn_id)[key]


async def failed_start_reports_stored_mode():
    # Without a token the connection drops back to header auth; with one it stays on oauth.
    cases = ((False, 'header'), (True, 'oauth'))
    for token_present, auth_after in cases:
        conn_id = new_oauth_connection('OAuth test', 'https://mcp.example/mcp')
        start_refused = AsyncMock(return_value={'ok': False, 'error': 'authorization unavailable'})
        with (
            patch.object(main.oauth_mcp, 'start_auth', start_refused),
            patch.object(main.oauth_mcp, 'status', return_value={'connected': token_present}),
        ):
            answer = await main.connect_oauth_start(StartRequest(conn_id))
        assert answer['ok'] is False
        assert answer['auth'] == auth_after, answer
        assert stored_field(conn_id, 'auth') == auth_after


async def finish_sign_in(callback_payload, notify_owner, more_patches=()):
    """Drive connect_oauth_callback with the OAuth exchange and side effects stubbed out."""
    with (
        patch.object(main.oauth_mcp, 'handle_callback', AsyncMock(return_value=callback_payload)),
        patch.object(main.connect_health, 'check_by_id', AsyncMock(return_value={})),
        patch.object(main, '_write_codex_profile', lambda: None),
        patch.object(main, '_notify_owner', notify_owner),
    ):
        for extra_patch in more_patches:
            extra_patch.start()
        try:
            await main.connect_oauth_callback(state='s', code='c', error='', error_description='')
        finally:
            for extra_patch in more_patches:
                extra_patch.stop()


async def callback_enables_only_when_asked():
    """A link sent from chat leaves the connection off until sign-in; the callback then turns it
    on and reports back to that chat."""
    conn_id = new_oauth_connection('Chat sign-in', 'https://mcp.example/a')
    mcp_store.update_connection(conn_id, {'enabled': False})
    notify_owner = AsyncMock()
    tools_found = patch.object(
        main.mcp_hub, 'validate_connection', AsyncMock(return_value={'ok': True, 'tools': 3})
    )
    follow_up = {'enable': True, 'chat': 'web:abc', 'brain': '/tmp/brain'}
    await finish_sign_in(
        {'ok': True, 'conn_id': conn_id, 'after': follow_up, 'first_auth': False},
        notify_owner,
        more_patches=(tools_found,),
    )
    assert stored_field(conn_id, 'enabled') is True
    assert (
        notify_owner.await_count == 1 and notify_owner.await_args.args[0] == 'web:abc'
    ), notify_owner.await_args

    # No `after` block: a connection the owner turned off stays off after a fresh sign-in.
    mcp_store.update_connection(conn_id, {'enabled': False})
    notify_owner.reset_mock()
    await finish_sign_in({'ok': True, 'conn_id': conn_id, 'first_auth': False}, notify_owner)
    assert stored_field(conn_id, 'enabled') is False
    assert notify_owner.await_count == 0


asyncio.run(failed_start_reports_stored_mode())
asyncio.run(callback_enables_only_when_asked())
print('OK - OAuth failure reports the persisted auth mode')
