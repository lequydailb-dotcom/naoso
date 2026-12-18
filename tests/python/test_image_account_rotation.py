"""Image generation moves to the next ChatGPT account only after an unmistakable quota error.

python tests/run.py image_account_rotation     (no network)
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-image-rotation-')

import config  # noqa: E402
import image_gen  # noqa: E402
import model_routing  # noqa: E402
import openai_oauth  # noqa: E402
import plan_accounts  # noqa: E402

failures = []


def expect(name, condition):
    print(('ok   ' if condition else 'FAIL ') + name)
    if not condition:
        failures.append(name)


PRIMARY_CREDS = {'access_token': 'token-primary', 'account_id': 'primary'}
SECONDARY_CREDS = {'access_token': 'token-secondary', 'account_id': 'secondary'}
settings = {'model': {'accounts': {'openai-oauth': []}}}
called_accounts = []
rested = []


def set_accounts(*accounts):
    """Replace the OpenAI login list: each item is (id, enabled)."""
    settings['model']['accounts']['openai-oauth'] = [
        {'id': account_id, 'enabled': enabled} for account_id, enabled in accounts
    ]


def oauth_accounts():
    return settings['model']['accounts']['openai-oauth']


def enabled_accounts(model, provider):
    return [{'id': account['id']} for account in model['accounts'][provider] if account['enabled']]


def creds_by_key(key):
    return SECONDARY_CREDS if key == 'assistant' else PRIMARY_CREDS


# Image requests that answer by which account they were sent from.


async def primary_hits_quota(payload, headers, timeout):
    account = headers.get('chatgpt-account-id')
    called_accounts.append(account)
    if account == 'primary':
        return None, 'ChatGPT 429: usage_limit_reached', 429
    return 'fake-image-b64', None, 200


async def rejects_prompt(payload, headers, timeout):
    called_accounts.append(headers.get('chatgpt-account-id'))
    return None, 'ChatGPT 400: invalid_request', 400


async def always_succeeds(payload, headers, timeout):
    called_accounts.append(headers.get('chatgpt-account-id'))
    return 'fake-image-b64', None, 200


def generate(prompt, request=None):
    """Run one generation with a clean call log; `request` swaps the fake image request."""
    called_accounts.clear()
    if request is not None:
        image_gen._mot_luot = request
    return asyncio.run(image_gen.generate_chatgpt(prompt))


set_accounts(('main', True), ('assistant', True))
config.read_settings = lambda: settings
openai_oauth.valid_creds = lambda: PRIMARY_CREDS
openai_oauth.valid_creds_for = creds_by_key
plan_accounts.usable = enabled_accounts
image_gen.host_model_candidates = lambda catalog=None: ['gpt-image-host']
image_gen.save_png_b64 = lambda *a, **kw: {
    'ok': True,
    'rel_path': 'attachments/image.png',
    'abs_path': '/fake/image.png',
    'file': 'image.png',
}
model_routing.mark_rest = lambda provider, account, seconds: rested.append(
    (provider, account, seconds)
)

# Quota on the first account: move on, and rest only that one.
result = generate('pink-haired fashion stylist', primary_hits_quota)
expect(
    'quota on account 1 rotates to account 2',
    result.get('ok') and called_accounts == ['primary', 'secondary'],
)
expect('only the exhausted account rests', rested == [('openai-oauth', 'main', 300)])

# Any other error must NOT resend the image request from another account.
rested.clear()
result = generate('invalid', rejects_prompt)
expect(
    'non-quota errors never retry with another account',
    not result.get('ok') and called_accounts == ['primary'] and not rested,
)

# An account the owner switched off on the Models page is never contacted.
oauth_accounts()[1]['enabled'] = False
result = generate('only account one', primary_hits_quota)
expect(
    'disabled secondary account is never used',
    not result.get('ok') and called_accounts == ['primary'],
)
oauth_accounts()[1]['enabled'] = True

# With the second account signed out, the real quota error must reach the owner.
openai_oauth.valid_creds_for = lambda key: None
result = generate('secondary not logged in')
expect(
    'secondary login absence preserves quota error',
    not result.get('ok') and '429' in result.get('error', ''),
)
openai_oauth.valid_creds_for = lambda key: SECONDARY_CREDS

# One account only: the old main-credential path keeps working as before.
set_accounts(('main', True))
result = generate('single account', always_succeeds)
expect(
    'single account behaviour remains unchanged',
    result.get('ok') and called_accounts == ['primary'],
)

# The only login, switched off by the owner, must not produce any image.
oauth_accounts()[0]['enabled'] = False
result = generate('owner disabled the only account')
expect('disabled sole account is never used', not result.get('ok') and called_accounts == [])

# Every account resting because of chat quota: still try one, as before rotation existed.
set_accounts(('main', True), ('assistant', True))
plan_accounts.usable = lambda model, provider: []
plan_accounts.fallback = lambda model, provider: {'id': 'main'}
result = generate('all accounts resting', always_succeeds)
expect(
    'all accounts resting still tries the first signed-in one',
    result.get('ok') and called_accounts == ['primary'],
)

# Every account switched off: there is nothing left to fall back on.
plan_accounts.fallback = lambda model, provider: None
result = generate('all accounts off')
expect('no fallback account means no image call', not result.get('ok') and called_accounts == [])

print()
if failures:
    print(f'{len(failures)} FAIL')
    raise SystemExit(1)
print('ALL PASS')
