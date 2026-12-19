"""The Chatbot > Conversations list only shows chats that belong to the open brain.

    python tests/run.py conversations_brain_filter      (no network)

What went wrong before: GET /conversations took no `brain` argument. Under "All channels" the
dashboard sent no `account_ids`, so the default brain kept showing chats from two Pages that the
owner had already moved (bot included) to a different brain. Only the Channels tab honoured the
brain; the list, its totals and its facets did not.

Rules pinned below:
  1. given `brain`, chats of accounts assigned to ANOTHER brain disappear from the list, the
     total, the "needs you" counters, the facets and the head stats
  2. accounts of this brain, unassigned accounts, personal Zalo chats and chats whose account
     was deleted all stay
  3. the other brain sees its own chats, under either spelling of its key
  4. without `brain` nothing is filtered (internal callers, "all brains")
  5. the dashboard sends the open brain unless the Channels tab's "every brain" switch is on
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-conv-brain-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_SESSIONS_DB'] = str(Path(STATE_DIR) / 'sessions.db')
os.environ['BRAINS_DIR'] = str(Path(STATE_DIR) / 'brains')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts  # noqa: E402
import conversations  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    status = 'ok   ' if passed else 'FAIL '
    suffix = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(status + label + suffix)
    if not passed:
        failed_checks.append(label)


if STATE_DIR not in str(conversations.DB_PATH):
    print(f'FAIL the inbox store is not in the temp dir: {conversations.DB_PATH}. STOP.')
    sys.exit(1)

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)
brains_root = Path(os.environ['BRAINS_DIR'])
other_brain = brains_root / 'Brain Davis Looptours'
other_brain.mkdir(parents=True, exist_ok=True)


def new_bot(token, label, username, **extra):
    account_id, _ = channel_accounts.create_account(
        {'channel': 'telegram', 'token': token, 'label': label, 'bot_username': username, **extra}
    )
    return account_id


own_bot = new_bot('111:aaa', 'Shop chính', 'chinh_bot', brain='brain')
moved_bot = new_bot('222:bbb', 'Fanpage Davis', 'davis_bot', brain=str(other_brain))
unassigned_bot = new_bot('333:ccc', 'Chưa gán', 'loose_bot')
check('(setup) three accounts', own_bot and moved_bot and unassigned_bot)


def customer_says(channel, account_id, chat_id, text):
    conversations.ghi_su_kien(
        {
            'channel': channel,
            'account_id': account_id,
            'external_chat_id': chat_id,
            'chat_type': 'private',
            'sender_type': 'customer',
            'sender_id': 'k' + chat_id,
            'sender_name': 'Khách ' + chat_id,
            'text': text,
        }
    )


customer_says('telegram', own_bot, 'c-mine', 'Shop còn hàng không?')
customer_says('telegram', moved_bot, 'c-davis', 'Tour Đà Lạt giá bao nhiêu?')
customer_says('telegram', unassigned_bot, 'c-loose', 'Xin chào')
customer_says('zalo_personal', 'zp_conn1', 'c-zalo', 'Anh ơi')
customer_says('telegram', 'acc_deleted', 'c-gone', 'Tin cũ')


def fetch_chat_ids(url):
    body = client.get(url).json()
    return {item['external_chat_id'] for item in body.get('items', [])}, body


ALL_CHATS = {'c-mine', 'c-davis', 'c-loose', 'c-zalo', 'c-gone'}

# 4. no brain given: the list is untouched
unfiltered_ids, unfiltered = fetch_chat_ids('/conversations?limit=50')
check('4. without brain every chat comes back', ALL_CHATS <= unfiltered_ids, unfiltered_ids)

# 1 + 2. the default brain
ids, filtered = fetch_chat_ids('/conversations?limit=50&brain=brain')
check("1. the default brain no longer lists the moved Page's chat", 'c-davis' not in ids, ids)
check(
    "2. it keeps its own, the unassigned account, Zalo personal and a deleted account's chat",
    {'c-mine', 'c-loose', 'c-zalo', 'c-gone'} <= ids,
    ids,
)
check(
    '1. total counts the same chats as the list',
    filtered.get('total') == len(ids),
    (filtered.get('total'), ids),
)
check(
    '1. the facets leave the moved Page out',
    filtered['facets']['tong'] == unfiltered['facets']['tong'] - 1,
    (filtered['facets']['tong'], unfiltered['facets']['tong']),
)
check(
    '1. the head stats leave it out too',
    filtered['stats']['chua_doc'] == unfiltered['stats']['chua_doc'] - 1,
    (filtered['stats'], unfiltered['stats']),
)
needs_you = filtered['who_counts'].get('you_by_account') or {}
check(
    "1. 'needs you' per account does not count the moved Page",
    f'telegram:{moved_bot}' not in needs_you,
    needs_you,
)
needs_you_ids, _ = fetch_chat_ids('/conversations?limit=50&brain=brain&who=you')
check(
    "1. the 'needs you' filter leaves it out as well", 'c-davis' not in needs_you_ids, needs_you_ids
)

# 3. the other brain, by plain path and by the 'path:' spelling
davis_ids, _ = fetch_chat_ids('/conversations?limit=50&brain=' + str(other_brain))
check("3. Brain Davis lists its Page's chat", 'c-davis' in davis_ids, davis_ids)
check("3. and not the default brain's own account", 'c-mine' not in davis_ids, davis_ids)
prefixed_ids, _ = fetch_chat_ids('/conversations?limit=50&brain=path:' + str(other_brain))
check(
    "3. the 'path:' spelling of the same brain gives the same list",
    prefixed_ids == davis_ids,
    (prefixed_ids, davis_ids),
)

# the helper behind the filter
excluded_keys = channel_accounts.keys_of_other_brains('brain')
check(
    "helper: other brains' keys for the default brain",
    excluded_keys == [f'telegram:{moved_bot}'],
    excluded_keys,
)
check('helper: empty brain means no filter', channel_accounts.keys_of_other_brains('') == [])

# 5. dashboard wiring
dashboard_js = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
check(
    '5. the list URL carries the open brain',
    'brainParam()' in dashboard_js
    and "function brainParam() {\n\t\treturn _allBrains ? '' : '&brain='" in dashboard_js,
)
check(
    "5. the 'needs you' refresh carries it too",
    "api('/conversations?limit=1' + brainParam())" in dashboard_js,
)

TOUCHED_FILES = (
    'server/conversations.py',
    'server/channel_accounts.py',
    'server/routes/conversations.py',
    'dashboard/conversations.js',
    'tests/python/test_conversations_brain_filter.py',
)
for relative_path in TOUCHED_FILES:
    text = (ROOT / relative_path).read_text(encoding='utf-8')
    check(f'{relative_path} has no long dash', chr(0x2014) not in text and chr(0x2013) not in text)

if failed_checks:
    raise SystemExit(f'{len(failed_checks)} check(s) failed: {failed_checks}')
print('all ok')
