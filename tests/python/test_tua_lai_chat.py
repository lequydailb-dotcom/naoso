"""The rewind button under a question in the chat, server side.

    python tests/run.py tua_lai_chat      (no network)

Pressing rewind removes that question and every message after it, puts the question back in the
composer, and the chat carries on from there. The button itself lives in chat-acts.js and app.js
(tests/js/test_chat_acts.js covers it). This file covers:
  1. the session store deletes from the chosen user message to the end, keeps everything before,
     and corrects msg_count;
  2. the endpoint locates the question by its text counted from the end (`nth` for repeats),
     even when the stored message carries a context block or attachment lines, and a plain
     "ok" never matches a later "ok làm đi";
  3. the engines' native threads are dropped since they still remember the removed turns, and a
     compaction summary is dropped when it covers removed turns but kept when it covers only
     the kept ones;
  4. a chat that is still answering refuses, and text that matches nothing deletes nothing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tualai-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import sessions  # noqa: E402

failed_labels = []


def expect(label, passed, detail=''):
    extra = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + extra)
    if not passed:
        failed_labels.append(label)


def transcript(store, session_id):
    return [(message['role'], message['content']) for message in store.get_messages(session_id)]


def compaction(row):
    return row.get('compact_count'), row.get('compact_summary')


# Part 1: the session store on its own.
store = sessions.SessionStore(Path(tempfile.mkdtemp(prefix='sess-')) / 's.db')
session = store.create_session(brain='brain', engine='cli', title='t', channel='web')
message_ids = []
for question, answer in (('một', 'đáp một'), ('hai', 'đáp hai'), ('ba', 'đáp ba')):
    message_ids.append(store.append_message(session, 'user', question))
    message_ids.append(store.append_message(session, 'assistant', answer))
expect(
    'a non-user message is not a rewind point',
    store.rewind_from(session, message_ids[1]) == 0 and len(store.get_messages(session)) == 6,
)
other_session = store.create_session(brain='brain')
expect(
    "another session's message is not a rewind point",
    store.rewind_from(other_session, message_ids[2]) == 0 and len(store.get_messages(session)) == 6,
)
removed = store.rewind_from(session, message_ids[2])
expect("rewinding to 'hai' deletes it and everything after", removed == 4, removed)
expect(
    '...and keeps everything before it',
    transcript(store, session) == [('user', 'một'), ('assistant', 'đáp một')],
    transcript(store, session),
)
message_count = store.get_session(session)['msg_count']
expect('...msg_count follows', int(message_count) == 2, message_count)

# Parts 2 to 4: the HTTP endpoint.
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

http = TestClient(main.app)
live_store = main.get_store()


def new_chat(messages, cli=None, codex=None, compact=None):
    """A web chat holding `messages`, optionally with engine threads and a compaction summary."""
    chat = live_store.create_session(brain='brain', engine='cli', title='t', channel='web')
    for role, content in messages:
        live_store.append_message(chat, role, content)
    if cli:
        live_store.set_cli_session_id(chat, cli)
    if codex:
        live_store.set_codex_thread_id(chat, codex)
    if compact:
        live_store.set_compact(chat, 'tóm tắt', compact)
    return chat


def rewind(chat, **form):
    return http.post(f'/sessions/{chat}/rewind', data=form)


TWO_DRAFTS = [
    ('user', '[FILE ĐANG MỞ trong trình sửa của Naota: notes/a.md]\n\nviết lại đoạn mở bài'),
    ('assistant', 'bản một'),
    ('user', 'ok'),
    ('assistant', 'xong'),
    ('user', 'viết lại đoạn mở bài'),
    ('assistant', 'bản hai'),
    ('user', 'ok'),
    ('assistant', 'xong hai'),
]
WITH_PICTURE = 'gửi kèm ảnh\n\n\U0001f4ce uploads/x.png'

chat = new_chat(TWO_DRAFTS, cli='mach-claude', codex='mach-codex', compact=6)
response = rewind(chat, text='ok', nth='0')
expect(
    "rewind to the LAST 'ok' answers ok",
    response.status_code == 200 and response.json().get('ok'),
    response.text,
)
remaining = [content for _role, content in transcript(live_store, chat)]
expect(
    '...deletes that question and its answer only',
    response.json().get('deleted') == 2 and remaining[-1] == 'bản hai',
    transcript(live_store, chat),
)
row = live_store.get_session(chat)
expect(
    '...drops the Claude Code and Codex threads',
    not row.get('cli_session_id') and not row.get('codex_thread_id'),
    (row.get('cli_session_id'), row.get('codex_thread_id')),
)
expect(
    '...a summary covering only kept turns stays',
    int(row.get('compact_count') or 0) == 6 and (row.get('compact_summary') or '') == 'tóm tắt',
    compaction(row),
)
expect('...the context meter goes back to 0', int(row.get('last_input_tokens') or 0) == 0)

chat = new_chat(TWO_DRAFTS, compact=6)
response = rewind(chat, text='viết lại đoạn mở bài', nth='1')
expect(
    'nth=1 finds the EARLIER copy, inside its context block',
    response.status_code == 200
    and response.json().get('deleted') == 8
    and transcript(live_store, chat) == [],
    (response.text, transcript(live_store, chat)),
)
row = live_store.get_session(chat)
expect(
    '...a summary covering deleted turns is dropped',
    int(row.get('compact_count') or 0) == 0 and not (row.get('compact_summary') or ''),
    compaction(row),
)

chat = new_chat(
    [
        ('user', 'ok'),
        ('assistant', 'a'),
        ('user', 'ok làm đi'),
        ('assistant', 'b'),
        ('user', WITH_PICTURE),
        ('assistant', 'c'),
    ]
)
response = rewind(chat, text='ok')
expect(
    "'ok' never matches a later 'ok làm đi'",
    response.status_code == 200
    and response.json().get('deleted') == 6
    and transcript(live_store, chat) == [],
    (response.text, transcript(live_store, chat)),
)
chat = new_chat([('user', 'a'), ('assistant', 'b'), ('user', WITH_PICTURE), ('assistant', 'c')])
response = rewind(chat, text='gửi kèm ảnh')
expect(
    'a message sent with attachment lines is found by its typed text',
    response.status_code == 200 and response.json().get('deleted') == 2,
    response.text,
)

untouched = new_chat(TWO_DRAFTS)
response = rewind(untouched, text='câu chưa từng hỏi')
expect(
    'unknown text: 404 and nothing deleted',
    response.status_code == 404
    and response.json().get('ly_do') == 'khong_thay'
    and len(live_store.get_messages(untouched)) == 8,
    response.text,
)
response = rewind(untouched, text='bản hai')
expect(
    "an answer's text is never a rewind point",
    response.status_code == 404 and len(live_store.get_messages(untouched)) == 8,
    response.text,
)
response = rewind('khong-co', text='ok')
expect('unknown session: 404', response.status_code == 404, response.text)

real_get_job = main._CHAT_RUNTIME.get_job
main._CHAT_RUNTIME.get_job = lambda sid: object() if sid == untouched else None
try:
    response = rewind(untouched, text='ok')
finally:
    main._CHAT_RUNTIME.get_job = real_get_job
expect(
    'refused while the chat is answering',
    response.status_code == 409
    and response.json().get('ly_do') == 'dang_chay'
    and len(live_store.get_messages(untouched)) == 8,
    response.text,
)

print()
if failed_labels:
    raise SystemExit(f'FAIL {len(failed_labels)}: ' + '; '.join(failed_labels[:4]))
print('All green.')
