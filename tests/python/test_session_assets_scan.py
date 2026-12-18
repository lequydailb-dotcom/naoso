"""A conversation's files and links are scanned once, then only new messages are read (2026-11-12).

    python tests/run.py session_assets_scan

A customer reported that teams loaded very slowly, worse after hours of work in one team.
Since 0.518.0 a team opens on its Info tab, which calls GET /sessions/{id}/assets, and that
endpoint used to read EVERY message of the team on each open (1.5 s for 3,000 messages, slowing
every other request meanwhile). session_assets_scan.py now remembers what the messages mention.

Two promises are guarded: the result equals a full re-read (compared against the old algorithm
after appends, an edit, a delete and a rewind), and an open with nothing new reads no message.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import random
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-assets-scan-'))

from fastapi.testclient import TestClient  # noqa: E402
import channel_context  # noqa: E402
import main  # noqa: E402
import session_assets_scan as scan  # noqa: E402
from sessions import get_store  # noqa: E402

fails = []
NOT_A_FILE_LINK = ('#', 'mailto:', 'data:', 'tel:')
FILE_FIELDS = ('name', 'label', 'image', 'exists', 'ts')
LINK_FIELDS = ('url', 'ts', 'vai')


def check(name, cond, extra=''):
    detail = '  [' + str(extra)[:600] + ']' if not cond and extra != '' else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


BRAIN = tempfile.mkdtemp(prefix='naota-brain-assets-scan-')
brain_root = Path(BRAIN).resolve()
docs = brain_root / 'docs'
docs.mkdir()
for doc_name in ('plan.md', 'price.md', 'moved.md', 'late.md'):
    (docs / doc_name).write_text(doc_name, encoding='utf-8')
(docs / 'moved.md').unlink()  # still linked from the chat, but gone from disk

store = get_store()
client = TestClient(main.app, base_url='http://127.0.0.1')


def remember_file(files, resolved, entry, ts):
    """Keep the first sighting's fields but move its timestamp to the latest mention."""
    files.setdefault(os.path.normcase(str(resolved)), entry)['ts'] = ts


def reference_scan(session_id):
    """The 0.545.2 algorithm: walk every message in order on every call."""
    files, links = {}, {}
    for message in store.get_messages(session_id):
        text = message.get('content') or ''
        if not text:
            continue
        ts = message.get('ts') or 0
        for target in channel_context.markdown_targets(text):
            raw = target['raw']
            if '://' in raw or raw.startswith(NOT_A_FILE_LINK):
                continue
            candidate = channel_context._vault_markdown_candidate(raw, str(brain_root))
            resolved = main._ts_trong_brain(brain_root, candidate) if candidate else None
            if resolved:
                entry = {'p': resolved, 'label': target['nhan'], 'image': target['hinh'], 'ts': ts}
                remember_file(files, resolved, entry, ts)
        for raw in channel_context.extract_paths(text):
            resolved = main._ts_trong_brain(brain_root, Path(raw))
            if resolved and resolved.is_file():
                entry = {'p': resolved, 'label': '', 'image': False, 'ts': ts}
                remember_file(files, resolved, entry, ts)
        for url in channel_context.extract_urls(text):
            links.setdefault(url, {'url': url, 'ts': ts, 'vai': message.get('role') or ''})
    file_rows = [
        {
            'name': seen['p'].name,
            'label': seen['label'],
            'image': seen['image'],
            'exists': seen['p'].is_file(),
            'ts': seen['ts'],
        }
        for seen in files.values()
    ]
    newest_first = sorted(file_rows, key=lambda row: row['ts'], reverse=True)
    return newest_first, sorted(links.values(), key=lambda row: row['ts'], reverse=True)


def endpoint_scan(session_id):
    body = client.get(f'/sessions/{session_id}/assets').json()
    file_rows = [{k: row[k] for k in FILE_FIELDS} for row in body['files']]
    link_rows = [{k: row[k] for k in LINK_FIELDS} for row in body['links']]
    return file_rows, link_rows


def matches_reference(session_id, name):
    expected, actual = reference_scan(session_id), endpoint_scan(session_id)
    check(name, expected == actual, {'old': expected, 'new': actual})


def new_session(session_id):
    store.get_or_create(session_id, brain=BRAIN, engine='cli', model='x')


random.seed(7)
MESSAGE_PIECES = [
    'Xong rồi anh: [Kế hoạch](docs/plan.md) và ![banner](docs/price.md)',
    'File ở `' + str(docs / 'price.md') + '` nhé, xem thêm https://example.com/a.',
    'Bản cũ [đã dời](docs/moved.md), ngoài brain /etc/passwd, giả định `'
    + str(docs / 'nope.md')
    + '`',
    'Tham khảo https://example.com/b và https://example.com/a',
    'Anh xem `' + str(docs / 'plan.md') + '` rồi [bảng giá](docs/price.md)',
    'Không có gì để nhắc ở tin này.',
    'Sẽ tạo sau: `' + str(docs / 'soon.md') + '` và [file muộn](docs/late.md)',
]


def post_random_message(session_id, number):
    role = 'user' if number % 3 == 0 else 'assistant'
    store.append_message(session_id, role, random.choice(MESSAGE_PIECES) + f' (tin {number})')


LONG_TEAM = 'team-long'
new_session(LONG_TEAM)
for number in range(40):
    post_random_message(LONG_TEAM, number)

scan.forget()
stats_before = scan.stats()
matches_reference(LONG_TEAM, 'the first read gives the same files and links as reading everything')
check('and it was one full read', scan.stats()['full'] == stats_before['full'] + 1, scan.stats())

# ---- Nothing new: no message is read again ----
incremental_reads = []
real_messages_after = store.messages_after


def counting_messages_after(*args, **kwargs):
    incremental_reads.append(args)
    return real_messages_after(*args, **kwargs)


store.messages_after = counting_messages_after
try:
    hits_before = scan.stats()['hits']
    endpoint_scan(LONG_TEAM)
    endpoint_scan(LONG_TEAM)
    check('an open with nothing new reads no message', incremental_reads == [], incremental_reads)
    check('and counts as a hit', scan.stats()['hits'] == hits_before + 2, scan.stats())

    # ---- New messages: only those are read ----
    last_seen_id = store.messages_fingerprint(LONG_TEAM)[1]
    for number in range(40, 46):
        post_random_message(LONG_TEAM, number)
    matches_reference(
        LONG_TEAM, 'after new messages the answer is still the same as reading everything'
    )
    check(
        'only the new messages were read',
        len(incremental_reads) == 1 and incremental_reads[0][1] == last_seen_id,
        incremental_reads,
    )
finally:
    store.messages_after = real_messages_after

# ---- "Exists" reflects the disk now, not the disk at scan time ----
(docs / 'soon.md').write_text('made after its message', encoding='utf-8')
matches_reference(LONG_TEAM, 'a bare path whose file is made later shows up without a new message')
check(
    'the file made later is listed',
    any(row['name'] == 'soon.md' for row in endpoint_scan(LONG_TEAM)[0]),
)
(docs / 'late.md').unlink()
(docs / 'soon.md').unlink()
matches_reference(LONG_TEAM, 'a deleted file: the linked one stays as missing, the bare one leaves')
files_by_name = {row['name']: row for row in endpoint_scan(LONG_TEAM)[0]}
check(
    'linked and deleted stays, marked missing',
    files_by_name.get('late.md', {}).get('exists') is False,
    files_by_name,
)
check('bare and deleted leaves the list', 'soon.md' not in files_by_name, files_by_name)

# ---- An edit, a delete, a rewind: the scan starts over ----
full_reads_before = scan.stats()['full']
store.append_message(
    LONG_TEAM, 'assistant', 'Tin cuối: [một file](docs/plan.md) https://example.com/last'
)
matches_reference(LONG_TEAM, 'before the edit')
check(
    'the last message is edited in place',
    store.replace_last_message(LONG_TEAM, 'assistant', 'Đã sửa: https://example.com/edited'),
)
matches_reference(LONG_TEAM, 'an edited message: its old link is gone, its new one is there')
check('the edit caused a full read', scan.stats()['full'] == full_reads_before + 1, scan.stats())
urls = [row['url'] for row in endpoint_scan(LONG_TEAM)[1]]
check(
    'old link gone, new link there',
    'https://example.com/last' not in urls and 'https://example.com/edited' in urls,
    urls,
)

message_ids = [message['id'] for message in store.get_messages(LONG_TEAM)]
store.rewind_from(LONG_TEAM, message_ids[len(message_ids) // 2])
matches_reference(LONG_TEAM, 'after a rewind the answer matches what is left')

# ---- A second conversation stays separate, and the cache has a size limit ----
new_session('other')
store.append_message('other', 'assistant', 'Chỉ có https://example.com/other')
matches_reference('other', 'another conversation has its own list')
matches_reference(LONG_TEAM, 'and the first one is unchanged')
for index in range(scan.MAX_SESSIONS + 5):
    session_id = f'many-{index}'
    new_session(session_id)
    store.append_message(session_id, 'assistant', f'https://example.com/{index}')
    endpoint_scan(session_id)
check('kept conversations are bounded', scan.stats()['sessions'] <= scan.MAX_SESSIONS, scan.stats())

print('')
if fails:
    print(f'RED: {len(fails)}')
    sys.exit(1)
print('All green.')
