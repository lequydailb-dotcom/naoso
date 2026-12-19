"""Image generation switches to the next ChatGPT login only when the error is clearly a quota hit.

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

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


# Login id on the Models page -> the credentials the fake OAuth layer returns for it.
MAIN_CREDS = {'access_token': 'token-primary', 'account_id': 'primary'}
HELPER_CREDS = {'access_token': 'token-secondary', 'account_id': 'secondary'}
fake_settings = {'model': {'accounts': {'openai-oauth': []}}}
accounts_contacted = []
rest_calls = []


def use_logins(*pairs):
    """Install a fresh OpenAI login list built from (login id, enabled) pairs."""
    fake_settings['model']['accounts']['openai-oauth'] = [
        {'id': login_id, 'enabled': enabled} for login_id, enabled in pairs
    ]


def logins():
    return fake_settings['model']['accounts']['openai-oauth']


def usable_logins(model, provider):
    return [{'id': entry['id']} for entry in model['accounts'][provider] if entry['enabled']]


def creds_for_login(login_id):
    if login_id == 'assistant':
        return HELPER_CREDS
    return MAIN_CREDS


# Fake image requests. Each one logs the account header it was sent with, then answers.
async def quota_on_main(payload, headers, timeout):
    account = headers.get('chatgpt-account-id')
    accounts_contacted.append(account)
    if account == 'primary':
        return None, 'ChatGPT 429: usage_limit_reached', 429
    return 'fake-image-b64', None, 200


async def bad_request(payload, headers, timeout):
    accounts_contacted.append(headers.get('chatgpt-account-id'))
    return None, 'ChatGPT 400: invalid_request', 400


async def always_ok(payload, headers, timeout):
    accounts_contacted.append(headers.get('chatgpt-account-id'))
    return 'fake-image-b64', None, 200


def make_image(prompt, fake_request=None):
    """One generation with an empty contact log; `fake_request` replaces the image call if given."""
    accounts_contacted.clear()
    if fake_request is not None:
        image_gen._mot_luot = fake_request
    return asyncio.run(image_gen.generate_chatgpt(prompt))


def fake_saved_png(*args, **kwargs):
    return {
        'ok': True,
        'rel_path': 'attachments/image.png',
        'abs_path': '/fake/image.png',
        'file': 'image.png',
    }


def record_rest(provider, account, seconds):
    rest_calls.append((provider, account, seconds))


use_logins(('main', True), ('assistant', True))
config.read_settings = lambda: fake_settings
openai_oauth.valid_creds = lambda: MAIN_CREDS
openai_oauth.valid_creds_for = creds_for_login
plan_accounts.usable = usable_logins
image_gen.host_model_candidates = lambda catalog=None: ['gpt-image-host']
image_gen.save_png_b64 = fake_saved_png
model_routing.mark_rest = record_rest

# The first login runs out of quota: the second one is tried, and only the first is rested.
outcome = make_image('pink-haired fashion stylist', quota_on_main)
expect(
    'quota on account 1 rotates to account 2',
    outcome.get('ok') and accounts_contacted == ['primary', 'secondary'],
)
expect('only the exhausted account rests', rest_calls == [('openai-oauth', 'main', 300)])

# Any other failure must not be retried from a different login.
rest_calls.clear()
outcome = make_image('invalid', bad_request)
expect(
    'non-quota errors never retry with another account',
    not outcome.get('ok') and accounts_contacted == ['primary'] and not rest_calls,
)

# A login switched off on the Models page is left alone.
logins()[1]['enabled'] = False
outcome = make_image('only account one', quota_on_main)
expect(
    'disabled secondary account is never used',
    not outcome.get('ok') and accounts_contacted == ['primary'],
)
logins()[1]['enabled'] = True

# If the second login has no valid session, the owner must see the original quota error.
openai_oauth.valid_creds_for = lambda login_id: None
outcome = make_image('secondary not logged in')
expect(
    'secondary login absence preserves quota error',
    not outcome.get('ok') and '429' in outcome.get('error', ''),
)
openai_oauth.valid_creds_for = lambda login_id: HELPER_CREDS

# With a single login the older main-credential path behaves exactly as it used to.
use_logins(('main', True))
outcome = make_image('single account', always_ok)
expect(
    'single account behaviour remains unchanged',
    outcome.get('ok') and accounts_contacted == ['primary'],
)

# That single login switched off by the owner: no image may be produced.
logins()[0]['enabled'] = False
outcome = make_image('owner disabled the only account')
expect('disabled sole account is never used', not outcome.get('ok') and accounts_contacted == [])

# Every login resting after chat quota: one attempt is still made, as before rotation existed.
use_logins(('main', True), ('assistant', True))
plan_accounts.usable = lambda model, provider: []
plan_accounts.fallback = lambda model, provider: {'id': 'main'}
outcome = make_image('all accounts resting', always_ok)
expect(
    'all accounts resting still tries the first signed-in one',
    outcome.get('ok') and accounts_contacted == ['primary'],
)

# Every login switched off: nothing remains to fall back on.
plan_accounts.fallback = lambda model, provider: None
outcome = make_image('all accounts off')
expect(
    'no fallback account means no image call',
    not outcome.get('ok') and accounts_contacted == [],
)

print()
if failed_labels:
    print(f'{len(failed_labels)} FAIL')
    raise SystemExit(1)
print('ALL PASS')
