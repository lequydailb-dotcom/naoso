"""A bot card's waiting list is cleared in a single request (owner request, 13/11/2026).

    python tests/run.py chatbot_bulk_allow      (no network)

With nine groups waiting, the owner had to go through "open the popup, press Allow this group, the
popup closes" nine times. The popup now has tick boxes and sends every ticked row at once, so
`/chatbots/{bot_id}/groups` and `/people` accept `chat_ids` (a JSON list) beside the old single
`chat_id`. Guarded here:

  1. Parsing: one id, several ids, or both fields; blanks and duplicates are dropped; a broken
     list is reported as an error rather than an empty success.
  2. A single write: the whole batch goes through one `update_bot`, onto the right list, keeping
     what the list already had.
  3. Routes: both routes share one body, and that body also removes every id from the approval
     queue.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bulk-allow-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    shown = ('  [' + str(extra) + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


# --- 1. reading the two form fields
PARSED = (
    ('one id, the form the old button sent', '-1001', '', ['-1001']),
    (
        'many ids as a JSON list, order kept',
        '',
        '["-1001", "-1002", "77"]',
        ['-1001', '-1002', '77'],
    ),
    (
        'blanks and repeats are dropped',
        '',
        '["-1001", " ", "-1001", " -1002 "]',
        ['-1001', '-1002'],
    ),
    ('both fields together are merged', '-1003', '["-1001"]', ['-1001', '-1003']),
    ('numbers in the list are read as ids', '', '[5550001, 5550002]', ['5550001', '5550002']),
)
for label, single, as_list, expected in PARSED:
    check(label, chatbot_store.parse_chat_ids(single, as_list) == (expected, ''))

REJECTED = (
    ('a list that is not JSON is an error', 'not json'),
    ('JSON that is not a list is an error', '{"a": 1}'),
    ('no id at all is an error', ''),
    ('a list with nothing usable is an error, not an empty success', '[[1], {"x": 2}, ""]'),
)
for label, as_list in REJECTED:
    ids, problem = chatbot_store.parse_chat_ids('', as_list)
    check(label, ids == [] and bool(problem), (ids, problem))

# --- 2. a batch is a single write
GROUP_1, GROUP_2, GROUP_3 = '5550001', '5550002', '5550003'
PERSON_1, PERSON_2 = '5550011', '5550012'
bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Bulk',
        'agent_slug': 'bulk',
        'brain': 'b',
        'groups': GROUP_1,
        'audience': 'chon',
        'people': PERSON_1,
    }
)
check('bot created', not create_error, create_error)


def listed(key):
    return chatbot_store.get_bot(bot_id)[key]


recorded_patches = []
original_update = chatbot_store.update_bot


def recording_update(target_bot, patch):
    recorded_patches.append(dict(patch))
    return original_update(target_bot, patch)


chatbot_store.update_bot = recording_update
try:
    done, problem = chatbot_store.set_listed(bot_id, 'groups', [GROUP_2, GROUP_3, GROUP_1], True)
    check('allowing three groups succeeds', done, problem)
    check('in ONE write', len(recorded_patches) == 1, recorded_patches)
    check(
        'the groups already allowed stay, the new ones are added once',
        listed('groups') == [GROUP_1, GROUP_2, GROUP_3],
        listed('groups'),
    )
    check('people are untouched by a groups batch', listed('people') == [PERSON_1])

    recorded_patches.clear()
    done, problem = chatbot_store.set_listed(bot_id, 'people', [PERSON_2], True)
    check(
        'people go onto the people list',
        done and listed('people') == [PERSON_1, PERSON_2],
        problem,
    )

    done, problem = chatbot_store.set_listed(bot_id, 'groups', [GROUP_1, GROUP_3], False)
    check(
        'ignoring takes the ids off the list and keeps the rest',
        done and listed('groups') == [GROUP_2],
        listed('groups'),
    )
    done, problem = chatbot_store.set_listed(bot_id, 'groups', ['5559999'], False)
    check(
        'ignoring a chat that was never allowed changes nothing',
        done and listed('groups') == [GROUP_2],
    )
finally:
    chatbot_store.update_bot = original_update

done, problem = chatbot_store.set_listed(bot_id, 'blocked', [GROUP_1], True)
check('only the two allow lists can be written this way', not done and bool(problem))
done, problem = chatbot_store.set_listed('no-such-bot', 'groups', [GROUP_1], True)
check(
    'an unknown bot is refused',
    not done and problem == chatbot_store.LOI_KHONG_CO_BOT,
    problem,
)

# --- 3. the two routes in main.py
MAIN_PY = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')


def route_signature(name):
    return (
        f'async def {name}(bot_id: str, chat_id: str = Form(""), chat_ids: str = Form(""), '
        'on: str = Form("1")):'
    )


check(
    'both routes take chat_ids next to chat_id, and neither field is required on its own',
    route_signature('chatbots_groups') in MAIN_PY and route_signature('chatbots_people') in MAIN_PY,
)
check(
    'both routes share one body',
    all(
        f'return _chatbots_set_listed(bot_id, "{key}", chat_id, chat_ids, on)' in MAIN_PY
        for key in ('groups', 'people')
    ),
)
shared_start = MAIN_PY.index('def _chatbots_set_listed(')
shared_body = MAIN_PY[shared_start : MAIN_PY.index('@app.post("/chatbots/{bot_id}/people")')]
check(
    'the shared body parses the ids, writes once and answers 400 on a bad list',
    'chatbot_store.parse_chat_ids(chat_id, chat_ids)' in shared_body
    and 'chatbot_store.set_listed(bot_id, key, ids, _form_switch_on(on))' in shared_body
    and 'return _setup_error(problem)' in shared_body
    and 'def _setup_error(message, status: int = 400):' in MAIN_PY,
)
check(
    'every id of the batch leaves the approval queue',
    'for chat in ids:\n        chatbot_runtime.bo_nhom_cho(bot_id, chat)' in shared_body,
)
check(
    'an unknown bot is still a 404',
    'return _no_such_bot()' in shared_body and '"No bot with that id"), 404)' in MAIN_PY,
)

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_chatbot_bulk_allow: all pass')
