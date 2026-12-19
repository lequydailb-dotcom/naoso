"""When Composio turns down a Connect key, the user is pointed at the key saved in Naota.

Composio replies 401 with text about AuthKit JWTs. Taken at face value that reads like an
expired sign-in, so the health check and the manual connection test both have to reword it.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json

import connect_health
import mcp_client
import mcp_hub
import mcp_store


REJECTION = (
    'HTTP 401: {"error":"Authorization required","reason":'
    '"Bearer token rejected: not a valid AuthKit JWT for this resource, '
    'or no matching Composio account"}'
)
RECONNECT_HINT = 'Kết nối hoặc Kết nối lại'
KEY_PAGE = 'Connect my agent'


def composio_row():
    """A stored Composio connection carrying a consumer key that the server will refuse."""
    return dict(
        id='composio-test',
        label='Composio',
        connector_id='composio',
        transport='http',
        url='https://connect.composio.dev/mcp',
        auth='apikey',
        headers={'x-consumer-api-key': 'ck_invalid'},
        perm='readonly',
    )


class RefusingPool:
    async def list_tools(self, spec, fresh=False) -> None:
        raise mcp_client.McpHttpError(REJECTION)


def test_health_names_rejected_composio_consumer_key() -> None:
    result = asyncio.run(connect_health.check_one(composio_row(), RefusingPool()))
    assert (result['ok'], result['kind']) == (False, 'auth')
    message = result['message']
    assert 'consumer key' in message.lower()
    assert KEY_PAGE in message
    assert 'Naota' in message
    assert RECONNECT_HINT in message
    # A wrong key is not an expired session, so the session wording must stay out.
    assert 'Hết phiên đăng nhập' not in message


def test_connect_test_names_rejected_composio_consumer_key(monkeypatch) -> None:
    monkeypatch.setattr(mcp_client, 'pool', RefusingPool())
    monkeypatch.setattr(mcp_store, 'resolved', lambda enabled_only=False: [composio_row()])
    verdict = asyncio.run(mcp_hub.validate_connection('composio-test'))
    assert verdict['ok'] is False
    error = verdict['error']
    assert 'consumer key' in error.lower()
    assert KEY_PAGE in error
    assert RECONNECT_HINT in error


def test_catalog_uses_consumer_connect_instructions() -> None:
    catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
    composio = next(entry for entry in catalog['connectors'] if entry['id'] == 'composio')
    guide = composio['auth']['guide']
    assert KEY_PAGE in guide
    assert 'x-consumer-api-key' in guide
    # This key does not come from the old platform dashboard.
    assert 'platform.composio.dev' not in guide


if __name__ == '__main__':
    import sys

    import pytest

    sys.exit(pytest.main([__file__, '-q']))
