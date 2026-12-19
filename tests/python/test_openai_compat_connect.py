"""Pointing the OpenAI-compatible provider at a new base URL must not send the saved key along.

The scenario: connect to one endpoint with a key, then switch to a different endpoint while the
key field is left blank. The stored key was given for the first host only, so the probe to the
second host carries no real key, and an endpoint that refuses the connection is reported as a
failure without touching the last working settings.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-oc-connect-')

import config as cfg  # noqa: E402
import main  # noqa: E402

FIRST_BASE = 'https://first.example/v1'
SECOND_BASE = 'https://second.example/v1'
REJECTED_BASE = 'https://rejected.example/v1'

# What the fake client was asked for: (url, Authorization header), in order.
seen_probes = []


MODEL_LIST = {'data': [{'id': 'test-model'}]}


def form_request(payload):
    """The endpoint only awaits request.json(), so that is all the stand-in offers."""

    async def read_payload():
        return payload

    return SimpleNamespace(json=read_payload)


class RecordingClient:
    """Replaces httpx.AsyncClient. Any URL on the 'rejected' host gets a 401."""

    def __init__(self, **_options):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def get(self, url, headers):
        seen_probes.append((url, headers.get('Authorization')))
        status = 401 if 'rejected.example' in url else 200
        return SimpleNamespace(status_code=status, json=lambda: MODEL_LIST)


async def connect(base, key):
    reply = await main.openai_compat_connect(form_request({'base': base, 'key': key}))
    return reply['ok']


async def scenario():
    with patch('httpx.AsyncClient', RecordingClient):
        assert await connect(FIRST_BASE, 'private-key')
        # The new endpoint twice in a row with the key field blank: the old key may not be
        # reused on either attempt.
        assert await connect(SECOND_BASE, '')
        assert await connect(SECOND_BASE, '')
        assert not await connect(REJECTED_BASE, 'new-key')

    first_probe, second_probe, repeat_probe = seen_probes[:3]
    assert first_probe == ('https://first.example/v1/models', 'Bearer private-key')
    assert second_probe == ('https://second.example/v1/models', 'Bearer none'), second_probe
    assert repeat_probe == ('https://second.example/v1/models', 'Bearer none')

    # The refused attempt must leave the last working settings in place.
    model_settings = cfg.read_settings()['model']
    assert model_settings['openai_compat_base'] == 'https://second.example/v1'
    assert (
        model_settings['openai_compat_key'] == ''
    ), 'Old key remained attached to the new endpoint'


asyncio.run(scenario())
print('OK - key stays bound to its original endpoint')
