"""Deleting a chat also deletes the files that were sent in it.

    python tests/run.py chat_delete_files      (offline, no model calls)

A file dropped into a chat box is put in the staging folder, and the message
carries its path. Deleting the chat used to leave that file behind until the
staging sweep ran (3 days later). Now:

  1. The pure part: which staged files a chat's text refers to. The main chat's
     "[File đính kèm ...]" block, a path containing spaces, a path inside a
     sentence or a tool call, a path followed by a huge run of words. Never a
     file outside staging, a path trick, a symlink, or a file that is missing.
  2. Names get reused: an old message never claims a newer file with the same
     name, and an old mention never protects one.
  3. Deleting a chat removes its sent files but keeps: a file another chat still
     mentions, a file an open Kanban task, reminder or loop names, every brain
     file it mentions, and everything when the chat is only archived. Any error
     keeps the files and never makes the delete itself fail.
  4. The delete confirmation mentions the files, in both languages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-chat-delete-files-')
BRAINS = Path(tempfile.mkdtemp(prefix='naota-chat-delete-files-brains-')).resolve()
os.environ['BRAINS_DIR'] = str(BRAINS)
BRAIN_DIR = BRAINS / 'Brain Default'
(BRAIN_DIR / 'Naota' / 'loops').mkdir(parents=True)

import main  # noqa: E402
import chat_delete_files as C  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fails = []


def check(name, cond, extra='') -> None:
    note = f'  [{str(extra)[:400]}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


STAGING = Path(main.STAGING)
STAGING.mkdir(parents=True, exist_ok=True)
NOW = time.time()
DAY = 86400


def stage(name, data=b'x' * 10, age=0.0):
    """Put a file into staging, as if uploaded `age` seconds ago."""
    path = STAGING / name
    path.write_bytes(data)
    os.utime(path, (NOW - age, NOW - age))
    return path


def set_mtime(path, when):
    os.utime(path, (when, when))


def attached_block(*paths):
    """The block the main chat puts in front of a message carrying files
    (dashboard/app.js tinDocFile)."""
    listed = '\n'.join('- ' + str(path) for path in paths)
    return '[File đính kèm để ĐỌC (đường dẫn):\n' + listed + '\nMặc định: chỉ đọc]\n\nxem giúp'


def raise_error(error):
    def raiser(*_a, **_k):
        raise error

    return raiser


# Part 1: which staged files a piece of text refers to.
photo = stage('ảnh căn cước (1).png')
contract = stage('hop dong.pdf')
note = stage('note.txt')
brain_file = BRAIN_DIR / 'Sources' / 'goc.pdf'
brain_file.parent.mkdir(parents=True)
brain_file.write_bytes(b'brain file')
secret = Path(tempfile.mkdtemp(prefix='naota-chat-delete-files-out-')) / 'secret.txt'
secret.write_text('keep me', encoding='utf-8')
try:
    os.symlink(secret, STAGING / 'link.txt')
    symlinks_work = True
except OSError:
    symlinks_work = False

found = C.files_of([(NOW, attached_block(photo, contract, brain_file))], STAGING)
check(
    'the attached-file block: both staged files, names with spaces and accents',
    set(found) == {photo.name, contract.name},
    found,
)
check(
    'a brain file named in the same block is not a sent file',
    all(str(brain_file) != entry[0] for entry in found.values()),
)
found = C.files_of([(NOW, 'đã đọc xong ' + str(note) + '. Còn gì nữa không?')], STAGING)
check('a path inside a sentence is cut back to the real file', set(found) == {'note.txt'}, found)
tool_call = '{"name": "naota_read_file", "input": {"path": "' + str(contract) + '"}}'
found = C.files_of([(NOW, tool_call)], STAGING)
check('a path inside a tool call', set(found) == {'hop dong.pdf'}, found)
path_then_essay = str(note) + ' ' + ' '.join(['chữ'] * 30000)
began = time.time()
found = C.files_of([(NOW, path_then_essay)], STAGING)
check(
    'CANARY: a path followed by a very long sentence neither raises nor stalls',
    set(found) == {'note.txt'} and time.time() - began < 2.0,
    (found, time.time() - began),
)
check(
    'a Windows separator after the folder is read too',
    any(root.endswith('\\') for root in C._roots(STAGING)),
)
not_real = [
    (NOW, str(STAGING) + '/../' + secret.name),
    (NOW, str(STAGING) + '/missing.png'),
]
found = C.files_of(not_real, STAGING)
check('CANARY: a path trick or a file that is not there is never taken', found == {}, found)
if symlinks_work:
    check(
        'CANARY: a symlink in staging is never taken',
        C.files_of([(NOW, str(STAGING / 'link.txt'))], STAGING) == {},
    )
check('no text, nothing', C.files_of([(NOW, None), (NOW, '')], STAGING) == {})

# Part 2: reused names, compared by time.
new_upload = stage('image.jpg')  # just uploaded, maybe still sitting in a composer
found = C.files_of([(NOW - 4 * DAY, attached_block(new_upload))], STAGING)
check(
    'CANARY: a message older than the file never takes it (an earlier image.jpg)',
    found == {},
    found,
)
claimed = C.files_of([(NOW, attached_block(new_upload))], STAGING)
check('a message written after the upload takes it', set(claimed) == {'image.jpg'}, claimed)
check(
    'an older mention elsewhere does not shield it',
    C.still_mentioned(claimed, [(NOW - 4 * DAY, 'image.jpg')]) == set(),
)
check(
    'a newer mention elsewhere does',
    C.still_mentioned(claimed, [(NOW + 5, 'xem image.jpg')]) == {'image.jpg'},
)
check(
    'open background work (no time) always does',
    C.still_mentioned(claimed, [(None, 'gửi image.jpg')]) == {'image.jpg'},
)

# Part 3: deleting through the real route.
client = TestClient(main.app, base_url='http://127.0.0.1:8080')
SAME_ORIGIN = {'origin': 'http://127.0.0.1:8080'}
store = main.get_store()


def new_chat(*texts):
    sid = store.create_session(brain=str(BRAIN_DIR))
    for text in texts:
        store.append_message(sid, 'user', text)
    return sid


def delete_chat(sid):
    reply = client.post(f'/sessions/{sid}/delete', headers=SAME_ORIGIN)
    return reply.status_code, (reply.json() if reply.status_code == 200 else reply.text)


only_here = stage('chi-o-day.jpg', b'y' * 2048, age=5)
shared = stage('dung-chung.png', age=5)
first_chat = new_chat(attached_block(only_here, shared, brain_file), 'ok')
second_chat = new_chat(attached_block(shared))
status_code, reply = delete_chat(first_chat)
check(
    'the route answers ok and counts the files it removed',
    status_code == 200 and reply.get('ok') and reply.get('files_removed') == 1,
    reply,
)
check('the file sent only in this chat is gone', not only_here.exists())
check('CANARY: a file another chat still mentions stays', shared.exists())
check('CANARY: a brain file the chat mentioned stays', brain_file.exists())
check('the chat itself is gone', store.get_session(first_chat) is None)
status_code, reply = delete_chat(second_chat)
check(
    'deleting the last chat that mentions it removes the shared file',
    not shared.exists() and reply.get('files_removed') == 1,
    reply,
)

later_upload = stage('image.jpg', age=0)
set_mtime(later_upload, NOW + 3600)  # uploaded after the chat below was written
older_chat = new_chat(attached_block(later_upload))
status_code, reply = delete_chat(older_chat)
check(
    'CANARY: deleting an old chat leaves a newer upload of the same name',
    later_upload.exists() and reply.get('files_removed') == 0,
    reply,
)

archived_file = stage('luu-tru.png', age=5)
archived_chat = new_chat(attached_block(archived_file))
client.post(f'/sessions/{archived_chat}/archive', data={'archived': '1'}, headers=SAME_ORIGIN)
check('archiving keeps the files', archived_file.exists())


def queue_task(name):
    main.tasks_feature.store.enqueue(
        str(BRAIN_DIR), 'Gửi file cho khách', 'Gửi ' + name + ' cho khách lúc 9h'
    )


def write_reminder(name):
    (BRAIN_DIR / 'Naota' / 'reminders.json').write_text(
        json.dumps([{'text': 'nhắc gửi ' + name}], ensure_ascii=False), encoding='utf-8'
    )


def write_loop(name):
    (BRAIN_DIR / 'Naota' / 'loops' / 'gui-file.md').write_text(
        '---\nenabled: false\n---\nMỗi sáng gửi ' + name + '\n', encoding='utf-8'
    )


# Background work that still names a file keeps it alive.
for label, file_name, record_work in (
    ('an open Kanban task', 'cho-task.pdf', queue_task),
    ('a reminder', 'cho-reminder.pdf', write_reminder),
    ('a loop', 'cho-loop.pdf', write_loop),
):
    named_file = stage(file_name, age=5)
    sid = new_chat(attached_block(named_file))
    record_work(file_name)
    status_code, reply = delete_chat(sid)
    check(
        f'CANARY: a file {label} still names stays',
        status_code == 200 and named_file.exists() and store.get_session(sid) is None,
        reply,
    )

original_files_of = C.files_of
C.files_of = raise_error(RuntimeError('boom'))
try:
    unread_file = stage('loi-doc.png', age=5)
    sid = new_chat(attached_block(unread_file))
    status_code, reply = delete_chat(sid)
    check(
        'a failure reading the files never fails the delete, and keeps them',
        status_code == 200
        and reply.get('ok')
        and unread_file.exists()
        and store.get_session(sid) is None,
        reply,
    )
finally:
    C.files_of = original_files_of

original_pending = main._pending_work_texts
main._pending_work_texts = raise_error(OSError('unreadable'))
try:
    unread_file = stage('loi-viec-nen.png', age=5)
    sid = new_chat(attached_block(unread_file))
    status_code, reply = delete_chat(sid)
    check(
        'background work that cannot be read keeps every file',
        status_code == 200 and unread_file.exists(),
        reply,
    )
finally:
    main._pending_work_texts = original_pending

replaced = stage('doi-giua-chung.png', age=5)
found = C.files_of([(NOW, attached_block(replaced))], STAGING)
set_mtime(replaced, NOW + 10)  # a new upload replaced it between finding and removing
check(
    'a file replaced between the two steps is kept',
    C.remove(found)['files'] == 0 and replaced.exists(),
)

# Part 4: the confirmation wording.
for lang, phrase in (('vi', 'file đã gửi'), ('en', 'files sent')):
    strings = json.loads(
        (ROOT / 'dashboard' / 'i18n' / (lang + '.json')).read_text(encoding='utf-8')
    )
    check(
        lang + ': the delete confirmation says the sent files go too',
        phrase in strings.get('sess.del_ask', ''),
        strings.get('sess.del_ask'),
    )

checked_text = (Path(SERVER) / 'chat_delete_files.py').read_text(encoding='utf-8') + Path(
    __file__
).read_text(encoding='utf-8')
check(
    'no em or en dash in the new files',
    not any(dash in checked_text for dash in (chr(0x2014), chr(0x2013))),
)

print()
if fails:
    print(f'FAIL - test_chat_delete_files: {len(fails)}')
    raise SystemExit(1)
print('ALL PASS')
