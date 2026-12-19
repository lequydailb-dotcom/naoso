"""The inbox's 5-second poll stops re-downloading the channel list (follow-up to #1999).

    python tests/run.py inbox_tick_channels

Offline. Page one of GET /conversations includes the channel list: labels, forms and, since
#1999, the logos of the networks every Store pack channel reaches. That list only changes when
a pack is installed, yet the inbox fetched it again on every 5-second tick. Contract now:
1. with no extra parameter page one still includes `channels`, so page load and other callers
   see no change;
2. `channels=0` drops just that key and keeps the rest of page one;
3. later pages never included it;
4. conversations.js sends `channels=0` only on a tick (`im`) and only once it has a list.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: F401
import os
import tempfile

STATE = tempfile.mkdtemp(prefix='naota-inbox-tick-')
os.environ['NAOTA_STATE_DIR'] = STATE

import main  # noqa: E402
import conversations  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []


def check(label, passed, extra=''):
    """Print a result line, with a short dump of `extra` when it fails."""
    detail = f'  [{str(extra)[:300]}]' if extra and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        fails.append(label)


def seed_customer_messages(count):
    """Log `count` customer messages on one Telegram account, one chat each."""
    for n in range(count):
        conversations.ghi_su_kien(
            {
                'account_id': 'acc-1',
                'channel': 'telegram',
                'external_chat_id': f'c{n}',
                'sender_id': f'u{n}',
                'sender_type': 'customer',
                'text': f'hi {n}',
            }
        )


def fetch_page(**params):
    response = client.get('/conversations', params={'limit': 2, **params})
    return response.status_code, response.json()


seed_customer_messages(3)
client = TestClient(main.app, base_url='http://127.0.0.1:8080')

status, full_page = fetch_page()
check(
    '1. the first page still carries the channel list by default',
    status == 200 and isinstance(full_page.get('channels'), list) and full_page['channels'],
    sorted(full_page),
)

status, slim_page = fetch_page(channels=0)
check(
    '2. channels=0 leaves the list out',
    status == 200 and 'channels' not in slim_page,
    sorted(slim_page),
)
PAGE_KEYS = ('items', 'stats', 'facets', 'tags', 'who_counts')
same_rows = [row['id'] for row in slim_page['items']] == [row['id'] for row in full_page['items']]
check(
    '2. ...and keeps the rest of the first page',
    all(key in slim_page for key in PAGE_KEYS) and same_rows,
    sorted(slim_page),
)

status, second_page = fetch_page(offset=2)
check('3. later pages carry no channel list', status == 200 and 'channels' not in second_page)

inbox_script = (DASHBOARD / 'conversations.js').read_text(encoding='utf-8')
check(
    '4. the inbox tick asks without the channel list once it has one',
    "listUrl(rowCount, 0) + (quiet && _channels.length ? '&channels=0' : '')" in inbox_script,
)

print()
print('FAILED: ' + ', '.join(fails) if fails else 'all ok')
raise SystemExit(1 if fails else 0)
