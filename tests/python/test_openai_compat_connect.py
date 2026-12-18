"""Switching the OpenAI-compatible base URL must not carry the saved API key to the new host.

Sequence exercised: connect to one endpoint with a key, then point at a different endpoint
with the key box left empty. The stored key belongs to the first host only, so the probe to
the second host goes out with no real key, and a rejected endpoint is reported as such.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import os
import tempfile
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-oc-connect-')

import config as cfg  # noqa: E402
import main  # noqa: E402

FIRST_BASE = 'https://first.example/v1'
SECOND_BASE = 'https://second.example/v1'
REJECTED_BASE = 'https://rejected.example/v1'

# Every probe the fake client receives, as (url, Authorization header).
probes = []


class FakeRequest:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code

    def json(self):
        return {'data': [{'id': 'test-model'}]}


class RecordingClient:
    """Stands in for httpx.AsyncClient; the 'rejected' host answers 401."""

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        pass

    async def get(self, url, headers):
        probes.append((url, headers.get('Authorization')))
        return FakeResponse(401 if 'rejected.example' in url else 200)


async def connect(base, key):
    return await main.openai_compat_connect(FakeRequest({'base': base, 'key': key}))


async def run_checks():
    with patch('httpx.AsyncClient', RecordingClient):
        assert (await connect(FIRST_BASE, 'private-key'))['ok']
        # Same new endpoint twice with an empty key box: neither attempt may reuse the old key.
        assert (await connect(SECOND_BASE, ''))['ok']
        assert (await connect(SECOND_BASE, ''))['ok']
        assert not (await connect(REJECTED_BASE, 'new-key'))['ok']

    assert probes[0] == ('https://first.example/v1/models', 'Bearer private-key')
    assert probes[1] == ('https://second.example/v1/models', 'Bearer none'), probes[1]
    assert probes[2] == ('https://second.example/v1/models', 'Bearer none')

    # The failed attempt must not have overwritten the last good settings.
    saved = cfg.read_settings()['model']
    assert saved['openai_compat_base'] == 'https://second.example/v1'
    assert saved['openai_compat_key'] == '', 'Old key remained attached to the new endpoint'


asyncio.run(run_checks())
print('OK - key stays bound to its original endpoint')
