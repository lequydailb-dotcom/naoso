"""The inbox's 5-second refresh does not download the channel list
again (#1999 follow-up).

    python tests/run.py inbox_tick_channels

No network. The first page of GET /conversations carries the
channel list (labels, forms, and since #1999 the logos of the
networks each Store pack channel reaches). It only changes when
a pack is installed, yet the inbox asked for it on every
5-second tick. Now:
1. without the parameter the first page still carries `channels`
   (page load, other callers unchanged),
2. `channels=0` leaves it out and keeps everything else of the
   first page,
3. later pages never carried it,
4. conversations.js asks with `channels=0` only on a tick (`quiet`)
   and only once it holds a channel list."""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: F401
import os
import tempfile

STATE = tempfile.mkdtemp(prefix='naota-inbox-tick-')
os.environ['NAOTA_STATE_DIR'] = STATE

import main  # noqa: E402
import conversations  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []


def verify(label, predicate, additional=''):
    print(
        ('ok   ' if predicate else 'FAIL ')
        + label
        + (('  [' + str(additional)[:300] + ']') if additional and not predicate else '')
    )
    if not predicate:
        fails.append(label)


for idx in range(3):
    conversations.ghi_su_kien(
        {
            'channel': 'telegram',
            'account_id': 'acc-1',
            'external_chat_id': f'c{idx}',
            'sender_type': 'customer',
            'sender_id': f'u{idx}',
            'text': f'hi {idx}',
        }
    )

c = TestClient(main.app, base_url='http://127.0.0.1:8080')
r = c.get('/conversations', params={'limit': 2})
jdx = r.json()
verify(
    '1. the first page still carries the channel list by default',
    r.status_code == 200 and isinstance(jdx.get('channels'), list) and jdx['channels'],
    sorted(jdx),
)
r0 = c.get('/conversations', params={'limit': 2, 'channels': 0})
j0 = r0.json()
verify(
    '2. channels=0 leaves the list out', r0.status_code == 200 and 'channels' not in j0, sorted(j0)
)
verify(
    '2. ...and keeps the rest of the first page',
    all(k in j0 for k in ('items', 'stats', 'facets', 'tags', 'who_counts'))
    and [it['id'] for it in j0['items']] == [it['id'] for it in jdx['items']],
    sorted(j0),
)
r2 = c.get('/conversations', params={'limit': 2, 'offset': 2})
verify(
    '3. later pages carry no channel list', r2.status_code == 200 and 'channels' not in r2.json()
)

src = (DASHBOARD / 'conversations.js').read_text(encoding='utf-8')
verify(
    '4. the inbox tick asks without the channel list once it has one',
    "listUrl(rowCount, 0) + (quiet && _channels.length ? '&channels=0' : '')" in src,
)

print()
print('FAILED: ' + ', '.join(fails) if fails else 'all ok')
raise SystemExit(1 if fails else 0)
