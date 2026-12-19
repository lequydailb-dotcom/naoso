"""A sign-in that Naota cannot renew shows when it ends and gets a reminder before it does.

Run alone, offline:  python tests/run.py oauth_expiry_reminder

Facebook Pages and Meta Ads connections hold a token good for about 60 days and come with no
refresh token. Once it lapsed, every Page tool simply failed with "Session has expired". The
behaviour pinned here:

  1. expiry_info / renewable: Meta sign-ins (and other refresh-less ones) are not renewable,
     a sign-in with a refresh token is.
  2. The health record, which /connect/health hands to the card, carries expires_at and
     expires_soon, and only for a sign-in that cannot renew.
  3. Inside the last 7 days exactly one bell notice is filed per connection and end date: not
     twice, not while the date is far off, never for a renewable sign-in. Meta first gets one
     attempt at extending the token.
  4. No token leaks into any of this.
  5. The card prints the date and offers Reconnect when the end is near (checked in the source).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-oauth-expiry-')

import connect_health  # noqa: E402
import oauth_expiry  # noqa: E402
import oauth_mcp  # noqa: E402
import secrets_store  # noqa: E402

problems = []


def check(label, passed, detail=''):
    tail = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        problems.append(label)


TOKEN = 'EAAsecretPAGEtoken123456'
NOW = time.time()
DAY = 86400


def store_sign_in(connection_id, provider, days_left, refresh=''):
    tokens = oauth_mcp._load()
    tokens[connection_id] = {
        'provider': provider,
        'access_token': secrets_store.encrypt(TOKEN),
        'refresh_token': secrets_store.encrypt(refresh),
        'expires_at': NOW + days_left * DAY,
        'token_endpoint': 'https://graph.example/oauth/access_token',
        'client_id': 'APP',
    }
    oauth_mcp._save(tokens)


class FakeInbox:
    """Just enough of the bell: add() honours dedup the way the real inbox does."""

    def __init__(self):
        self.items = []

    def add(self, text, **fields):
        key = fields.get('dedup')
        if key and any(existing.get('dedup') == key for existing in self.items):
            return {'duplicate': True}
        entry = {'text': text, **fields}
        self.items.append(entry)
        return entry


def run(coro):
    return asyncio.run(coro)


def ends_at(connection_id):
    return oauth_mcp.expiry_info(connection_id)['expires_at']


# Part 1: which sign-ins count as renewable.
store_sign_in('meta_far', 'meta', 40)
store_sign_in('meta_soon', 'meta', 3)
store_sign_in('meta_gone', 'meta', -1)
store_sign_in('google', 'google', 0.04, refresh='1//refresh')
store_sign_in('norefresh', '', 5)
check('Meta is not renewable', oauth_mcp.expiry_info('meta_far')['renewable'] is False)
check('a refresh-token sign-in is renewable', oauth_mcp.expiry_info('google')['renewable'] is True)
# Raised in review: remind for Meta only. Other providers lacking a refresh token store a guessed
# one-hour expires_at, which would sound a false "expired" alarm right after connecting.
check(
    'a non-Meta sign-in with no refresh token is left alone',
    oauth_mcp.expiry_info('norefresh')['renewable'] is True,
)
check('not signed in: no info', oauth_mcp.expiry_info('nobody') == {})
check('expiry_info holds no token', TOKEN not in json.dumps(oauth_mcp.expiry_info('meta_far')))


# Watch Meta's extension attempts: note which connection asked, and answer with whatever
# `long_lived_reply` holds (None means Meta refused, or gave back the same expiry).
class ExtendSpy:
    def __init__(self):
        self.asked_for = []
        self.current = ''
        self.long_lived_reply = None
        self.real_try_extend = oauth_mcp.try_extend

    async def long_lived(self, endpoint, client_id, secret, token):
        self.asked_for.append(self.current)
        return self.long_lived_reply

    async def try_extend(self, connection_id):
        self.current = connection_id
        return await self.real_try_extend(connection_id)


spy = ExtendSpy()
oauth_mcp._meta_longlive = spy.long_lived
oauth_mcp.try_extend = spy.try_extend
extends = spy.asked_for

# Parts 2 and 3: what review() gives the card, and the reminder it files.
bell = FakeInbox()


def review(connection_id, label, at=NOW):
    return run(oauth_expiry.review(connection_id, label, oauth_mcp, inbox=bell, now=at))


far = review('meta_far', 'Shop Page')
check(
    'far away: the card gets the end date, not soon',
    far.get('expires_at') and far.get('expires_soon') is False,
    far,
)
check('far away: no notice', not bell.items)
check('far away: no extend attempt', 'meta_far' not in extends)

soon = review('meta_soon', 'Shop Page')
check('within 7 days: the card says soon', soon.get('expires_soon') is True, soon)
check('within 7 days: Meta is tried once to extend', extends.count('meta_soon') == 1, extends)
check('within 7 days: one notice', len(bell.items) == 1, bell.items)
notice = bell.items[0] if bell.items else {}
notice_text = notice.get('text', '')
check(
    'the notice names the account and says reconnect',
    'Shop Page' in notice_text and ('Kết nối lại' in notice_text or 'Reconnect' in notice_text),
)
check(
    'the notice is deduplicated per connection and end date',
    notice.get('dedup') == oauth_expiry.dedup_key('meta_soon', ends_at('meta_soon')),
)
review('meta_soon', 'Shop Page', at=NOW + 600)
check('the next sweep files nothing new', len(bell.items) == 1, bell.items)
check('and does not try to extend again the same day', extends.count('meta_soon') == 1, extends)

expired = review('meta_gone', 'Ads')
check(
    'already expired: a notice that says so',
    len(bell.items) == 2 and expired.get('expires_soon') is True,
)
check('an expired token is not sent to Meta to extend', 'meta_gone' not in extends, extends)

renewable = review('google', 'Gmail')
check(
    'a renewable sign-in: no card date, no notice',
    renewable == {} and len(bell.items) == 2,
    renewable,
)
check(
    'no token in any notice',
    all(TOKEN not in json.dumps(entry, ensure_ascii=False) for entry in bell.items),
)

# Reconnecting yields a fresh end date, so the reminder window opens again, once.
store_sign_in('meta_soon', 'meta', 2)
review('meta_soon', 'Shop Page', at=NOW + 2 * DAY)
check('a new end date (after a reconnect) is reminded again', len(bell.items) == 3, len(bell.items))

# Extending: the stored end date changes only when Meta states a genuine later one.
store_sign_in('meta_x', 'meta', 3)
original_end = ends_at('meta_x')
oauth_expiry._last_try.clear()
extension_cases = (
    (
        'a reply without expires_in leaves the end date alone (no silent 60-day guess)',
        {'access_token': 'EAAnew' + 'n' * 40},
    ),
    (
        'the same remaining time measured again does not move the date',
        {'access_token': 'EAAsame' + 's' * 40, 'expires_in': 3 * DAY - 5},
    ),
)
for label, reply in extension_cases:
    spy.long_lived_reply = reply
    run(oauth_mcp.try_extend('meta_x'))
    check(label, ends_at('meta_x') == original_end)
spy.long_lived_reply = {'access_token': 'EAAlong' + 'l' * 40, 'expires_in': 60 * DAY}
run(oauth_mcp.try_extend('meta_x'))
check('a real later end date from Meta is taken', ends_at('meta_x') > original_end + 50 * DAY)
spy.long_lived_reply = None
check(
    'an end date that moves by seconds keeps the same reminder key',
    oauth_expiry.dedup_key('c', NOW + 10) == oauth_expiry.dedup_key('c', NOW + 12)
    or int((NOW + 10) // DAY) != int((NOW + 12) // DAY),
)

# Part 2 again, this time through the health check that feeds /connect/health.
oauth_expiry._last_try.clear()
health_bell = FakeInbox()
real_review = oauth_expiry.review


async def review_into_health_bell(connection_id, label, module, **_options):
    return await real_review(connection_id, label, module, inbox=health_bell)


oauth_expiry.review = review_into_health_bell
oauth_mcp.scope_report = lambda _connection_id: {'known': True, 'missing': []}
page_connection = {
    'id': 'meta_far',
    'label': 'Shop Page',
    'auth': 'oauth',
    'connector_id': 'facebook-pages',
}
run(connect_health.check_one(page_connection))
health = connect_health.snapshot().get('meta_far') or {}
check(
    'the health record carries the end date',
    health.get('expires_at') and health.get('expires_soon') is False,
    health,
)
check('and the sign-in still reads as working', health.get('ok') is True, health)
check('no token in the health record', TOKEN not in json.dumps(health))
oauth_expiry.review = real_review

# Part 5: the card in the dashboard.
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    "the card shows the server's line",
    re.search(r"if \((\w+)\.expiry_note\) \w+ \+= ' · ' \+ \1\.expiry_note;", console_js)
    is not None,
)
check(
    'an expiring sign-in gets the Reconnect button',
    re.search(r'\|\| (\w+)\.expires_soon\)\s*\)\s*return;', console_js) is not None,
)
health_note = health.get('expiry_note', '')
check(
    'the health snapshot carries a ready line with the date',
    'Signed in until' in health_note or 'dùng được tới' in health_note,
    health,
)
close_note = oauth_expiry.card_note(NOW + 2.5 * DAY, True, NOW)
check(
    'a close end date says how many days and to reconnect',
    '3' in close_note and ('Reconnect' in close_note or 'Kết nối lại' in close_note),
)

print()
if problems:
    print(f'{len(problems)} FAILED')
    raise SystemExit(1)
print('all ok')
