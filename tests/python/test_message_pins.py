"""Pinning an answer into the chat's outline (the pin button under each answer).

    python tests/run.py message_pins

Runs against the real host app through TestClient; no model is called. Covered: pin and unpin,
the `pinned` flag in both history routes (`/sessions/{id}` and `/sessions/{id}/messages`), only
answers can be pinned, 404 for an unknown message or chat, 400 for a bad body, pins removed with
a rewind or a deleted chat, and pins kept apart per chat. Also the `/pins` list the pin bar reads.
"""

import _paths  # noqa: F401  (puts server/ on sys.path, private temp folder)

import os
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-msg-pins-')

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

failed = []


def check(label, passed, detail=''):
    note = f'  {str(detail)[:300]}' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


client = TestClient(main.app, base_url='http://127.0.0.1:8080')
store = main.get_store()

plan_chat = store.create_session(brain='brain')
other_chat = store.create_session(brain='brain')
plan_question = store.append_message(plan_chat, 'user', 'Lên kế hoạch tháng 11')
plan_answer = store.append_message(plan_chat, 'assistant', '# Kế hoạch tháng 11\n\nTuần 1: ...')
budget_question = store.append_message(plan_chat, 'user', 'Thêm ngân sách')
budget_answer = store.append_message(plan_chat, 'assistant', 'Ngân sách 20 triệu')
other_answer = store.append_message(other_chat, 'assistant', 'Cuộc khác')


def set_pin(chat, message, body):
    return client.post(f'/sessions/{chat}/messages/{message}/pin', json=body)


def answer_flags(chat):
    """{answer id: pinned flag} as the chat history route reports it."""
    history = client.get(f'/sessions/{chat}?limit=50').json().get('messages') or []
    return {row['id']: row.get('pinned') for row in history if row.get('role') == 'assistant'}


def pin_order(chat):
    return [row['message_id'] for row in client.get(f'/sessions/{chat}/pins').json()['pins']]


def pin_and_unpin():
    reply = set_pin(plan_chat, plan_answer, {'pinned': True})
    check(
        'pinning an answer: 200 and pinned true',
        reply.status_code == 200 and reply.json() == {'ok': True, 'pinned': True},
        reply.text,
    )
    flags = answer_flags(plan_chat)
    check(
        'history flags each answer correctly',
        flags == {plan_answer: True, budget_answer: False},
        flags,
    )
    older_page = client.get(f'/sessions/{plan_chat}/messages?limit=50').json()
    older_rows = older_page.get('messages') or []
    check(
        'the older-messages page (scrolling up) carries the flag too',
        any(row['id'] == plan_answer and row.get('pinned') is True for row in older_rows),
        older_rows,
    )
    again = set_pin(plan_chat, plan_answer, {'pinned': True})
    check(
        'pinning twice does not duplicate',
        again.status_code == 200
        and store.pinned_message_ids(plan_chat, [plan_answer, budget_answer]) == {plan_answer},
    )
    check(
        'user messages carry no pinned flag',
        all('pinned' not in row for row in older_rows if row.get('role') == 'user'),
        older_rows,
    )

    reply = set_pin(plan_chat, plan_answer, {'pinned': False})
    check(
        'unpinning: 200 and pinned false',
        reply.status_code == 200
        and reply.json()['pinned'] is False
        and answer_flags(plan_chat)[plan_answer] is False,
        reply.text,
    )


def refused_requests():
    reply = set_pin(plan_chat, plan_question, {'pinned': True})
    check(
        'a question cannot be pinned (409)',
        reply.status_code == 409 and not reply.json()['ok'],
        reply.text,
    )
    check(
        'message from another chat: 404',
        set_pin(plan_chat, other_answer, {'pinned': True}).status_code == 404,
    )
    check(
        'unknown chat: 404', set_pin('khong-co', plan_answer, {'pinned': True}).status_code == 404
    )
    for body in ({}, {'pinned': 'yes'}, {'pinned': 1}):
        check(f'bad body {body}: 400', set_pin(plan_chat, plan_answer, body).status_code == 400)
    not_json = client.post(
        f'/sessions/{plan_chat}/messages/{plan_answer}/pin',
        content=b'x',
        headers={'content-type': 'application/json'},
    )
    check('a body that is not JSON: 400', not_json.status_code == 400)


def pins_stay_per_chat():
    set_pin(plan_chat, budget_answer, {'pinned': True})
    set_pin(other_chat, other_answer, {'pinned': True})
    check(
        "one chat's pins never show in another",
        answer_flags(plan_chat) == {plan_answer: False, budget_answer: True}
        and answer_flags(other_chat) == {other_answer: True},
    )


def pin_bar_list():
    # chat-pins.js shows the whole list, newest pin first, and offers "Move to top"
    time.sleep(0.02)
    set_pin(plan_chat, plan_answer, {'pinned': True})
    listing = client.get(f'/sessions/{plan_chat}/pins').json()
    newest = listing['pins'][0]
    check(
        'GET /pins: newest first, with role, text and times',
        [row['message_id'] for row in listing['pins']] == [plan_answer, budget_answer]
        and newest['role'] == 'assistant'
        and newest['text'].startswith('# Kế hoạch tháng 11')
        and newest['pinned_at'] > 0
        and newest['ts'] > 0,
        listing,
    )
    time.sleep(0.02)
    moved = set_pin(plan_chat, budget_answer, {'pinned': True, 'top': True})
    check(
        'top=true brings a pinned answer to the front',
        moved.status_code == 200 and pin_order(plan_chat) == [budget_answer, plan_answer],
    )
    time.sleep(0.02)
    set_pin(plan_chat, plan_answer, {'pinned': True})
    check(
        'pinning again without top leaves the order alone',
        pin_order(plan_chat) == [budget_answer, plan_answer],
    )
    check('GET /pins of the other chat lists only its own', pin_order(other_chat) == [other_answer])
    check(
        'GET /pins of an unknown chat: 404',
        client.get('/sessions/khong-co/pins').status_code == 404,
    )
    set_pin(plan_chat, plan_answer, {'pinned': False})


def pins_follow_deletes():
    store.rewind_from(plan_chat, budget_question)
    leftover = store._read('SELECT 1 FROM message_pins WHERE message_id = ?', (budget_answer,))
    check(
        'rewinding past an answer drops its pin',
        store.pinned_message_ids(plan_chat, [budget_answer]) == set() and not leftover,
    )
    store.delete(other_chat)
    leftover = store._read('SELECT 1 FROM message_pins WHERE session_id = ?', (other_chat,))
    check('deleting a chat drops its pins', not leftover)


pin_and_unpin()
refused_requests()
pins_stay_per_chat()
pin_bar_list()
pins_follow_deletes()

print()
if failed:
    raise SystemExit(f'FAIL {len(failed)}: ' + '; '.join(failed[:5]))
print('TẤT CẢ PASS')
