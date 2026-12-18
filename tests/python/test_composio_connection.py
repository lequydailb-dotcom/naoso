"""A rejected Composio Connect key must send the user to the key stored in Naota.

Composio answers 401 with a message about AuthKit JWTs; read literally it sounds like an
expired login, so both the health check and the manual test must rephrase it.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json

import connect_health
import mcp_client
import mcp_hub
import mcp_store


COMPOSIO_401 = (
    'HTTP 401: {"error":"Authorization required","reason":'
    '"Bearer token rejected: not a valid AuthKit JWT for this resource, '
    'or no matching Composio account"}'
)
RECONNECT_HINT = 'Kết nối hoặc Kết nối lại'


def _composio_entry():
    return {
        'auth': 'apikey',
        'connector_id': 'composio',
        'headers': {'x-consumer-api-key': 'ck_invalid'},
        'id': 'composio-test',
        'label': 'Composio',
        'perm': 'readonly',
        'transport': 'http',
        'url': 'https://connect.composio.dev/mcp',
    }


class _PoolThatRejects:
    async def list_tools(self, spec, fresh=False) -> None:
        raise mcp_client.McpHttpError(COMPOSIO_401)


def test_health_names_rejected_composio_consumer_key() -> None:
    report = asyncio.run(connect_health.check_one(_composio_entry(), _PoolThatRejects()))
    text = report['message']
    assert report['ok'] is False and report['kind'] == 'auth'
    assert 'consumer key' in text.lower()
    assert 'Connect my agent' in text
    assert 'Naota' in text
    assert RECONNECT_HINT in text
    # It is a bad key, not an expired session, so the session wording must not appear.
    assert 'Hết phiên đăng nhập' not in text


def test_connect_test_names_rejected_composio_consumer_key(monkeypatch) -> None:
    monkeypatch.setattr(mcp_store, 'resolved', lambda enabled_only=False: [_composio_entry()])
    monkeypatch.setattr(mcp_client, 'pool', _PoolThatRejects())
    outcome = asyncio.run(mcp_hub.validate_connection('composio-test'))
    assert outcome['ok'] is False
    assert 'consumer key' in outcome['error'].lower()
    assert 'Connect my agent' in outcome['error']
    assert RECONNECT_HINT in outcome['error']


def test_catalog_uses_consumer_connect_instructions() -> None:
    catalog_file = ROOT / 'system' / 'mcp-catalog.json'
    connectors = json.loads(catalog_file.read_text(encoding='utf-8'))['connectors']
    setup_text = next(item for item in connectors if item['id'] == 'composio')['auth']['guide']
    assert 'Connect my agent' in setup_text
    assert 'x-consumer-api-key' in setup_text
    # The old platform dashboard flow is the wrong place to get this key.
    assert 'platform.composio.dev' not in setup_text


if __name__ == '__main__':
    import sys

    import pytest

    sys.exit(pytest.main([__file__, '-q']))
