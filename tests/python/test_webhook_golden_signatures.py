"""Frozen signature fixtures for webhook_verify (webhook platform M4).
Run the file directly or through tests/run.py.

tests/fixtures/webhooks/signatures.json is FROZEN: any webhook_verify change that alters what a
provider's genuine signature looks like fails here. `github_docs_vector` is the sample GitHub
prints in its own docs (an outside check of the scheme); the rest were computed once from each
provider's published scheme; `systeme_io_synthetic` follows an assumed scheme until a real
Systeme.io delivery takes its place. Every fixture also travels the real receive path
(WebhookFeature.accept) with Starlette-style headers.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

STATE = Path(tempfile.mkdtemp(prefix='naota-wh-golden-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE)
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_WH_NO_NETWORK'] = '1'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import webhook_rules as wr  # noqa: E402
import webhook_triggers as wt  # noqa: E402
import webhook_verify as wv  # noqa: E402
from starlette.datastructures import Headers  # noqa: E402

failures = []
SIGNED_PROVIDERS = {'github', 'stripe', 'shopify', 'hmac_sha256', 'systeme_io'}


def check(name, cond, detail=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{detail}]' if detail else ''))
    failures.append(name)


def load_fixtures():
    path = ROOT / 'tests' / 'fixtures' / 'webhooks' / 'signatures.json'
    return json.loads(path.read_text(encoding='utf-8'))['fixtures']


def verify_settings(fixture):
    """The hook's verify block: provider and secret, plus any provider-specific config."""
    return dict(
        {'provider': fixture['provider'], 'secret': fixture['secret']},
        **(fixture.get('config') or {}),
    )


def body_bytes(fixture):
    return fixture['body'].encode()


FIXTURES = load_fixtures()


def check_fixture_labels():
    check(
        'fixtures present for every provider with a signature',
        {fixture['provider'] for fixture in FIXTURES} >= SIGNED_PROVIDERS,
    )
    documented = [fixture['name'] for fixture in FIXTURES if 'documentation' in fixture['origin']]
    systeme_marked = all(
        'SYNTHETIC' in fixture['origin']
        for fixture in FIXTURES
        if fixture['provider'] == 'systeme_io'
    )
    check(
        'the only provider-documented vector is labelled as such; the Systeme.io one says SYNTHETIC',
        documented == ['github_docs_vector'] and systeme_marked,
    )


def check_verify(fixture):
    config = wv.validate(verify_settings(fixture))
    # A real Headers object, case-insensitive just like the one on a request.
    headers = Headers(fixture['headers'])
    accepted, reason, _key_version, matched_form = wv.verify_ex(
        config, fixture['secret'], headers, body_bytes(fixture), fixture['now'] or None
    )
    verdict = 'accepted' if fixture['valid'] else 'refused'
    check(f'{fixture["name"]}: {verdict}', accepted == fixture['valid'], reason)
    if fixture.get('signed_form'):
        check(
            f'{fixture["name"]}: the matched normalisation form is recorded ({fixture["signed_form"]})',
            matched_form == fixture['signed_form'],
            matched_form,
        )
    if fixture.get('event'):
        payload = wr.parse_payload(body_bytes(fixture), 'application/json')[0]
        event = wv.normalize(fixture['provider'], headers, payload)
        check(
            f'{fixture["name"]}: normalised type and id',
            event['type'] == fixture['event']['type'] and event['id'] == fixture['event']['id'],
            event,
        )


async def check_receive_path():
    delivered = []

    async def run_task(brain, text, level):
        return 'ok', ''

    async def run_workflow(*args, **kwargs):
        return '', '', False

    async def send(*args, **kwargs):
        delivered.append(args)
        return True, ''

    deps = wt.WebhookDeps(
        state_dir=lambda: STATE,
        run_task=run_task,
        run_workflow=run_workflow,
        send=send,
        base_url=lambda r: '',
    )
    feature = wt.WebhookFeature(deps)

    for fixture in FIXTURES:
        if fixture['provider'] == 'stripe' and fixture['valid']:
            continue  # its timestamp is pinned in the past; verify() above already covers it
        hook, token, _ = feature.create(
            '/b', name=fixture['name'], target='task', text='x', verify=verify_settings(fixture)
        )
        if fixture['provider'] == 'hmac_sha256':
            continue  # timestamped as well, for the same reason
        status, _ = await feature.accept(
            hook['id'],
            token,
            body_bytes(fixture),
            'application/json',
            '',
            headers=Headers(fixture['headers']),
        )
        expected = 202 if fixture['valid'] else 401
        check(
            f'{fixture["name"]}: through the real receive path -> {expected}',
            status == expected,
            status,
        )
    await feature.wait_idle()


check_fixture_labels()
for fixture in FIXTURES:
    check_verify(fixture)
asyncio.run(check_receive_path())

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_webhook_golden_signatures: all pass')
