"""In a one-to-one chat the assistant can put an emoji on the owner's message.

    python tests/run.py dm_agent_reactions

The owner asked for assistants to react to other people's messages by themselves, while only the
owner's own reactions teach anything. In a 1:1 chat the assistant answers every owner message, so
it decides within that turn: it writes a line `NAOTA_REACT: <name>`, the host strips it, and once
the answer is saved the emoji goes on the owner's message. No engine runs in this file.
- The line never reaches the owner, the saved answer or memory; an unknown emoji is dropped.
- It is stored as the assistant's reaction on the owner's message (emoji only) and written as
  already projected: no wake reason, no judge label, nothing for the feedback projector to learn.
- The chat history shows the chips (`agent_reactions`) on the owner's message; every open tab
  gets `chat_agent_reaction`.
- The owner still reacts only to answers, an assistant only to the owner's messages.
- Only the dashboard prompt mentions the line (the one surface that shows the chip).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-dmreact-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-dmreact-brains-')

import main  # noqa: E402
import sessions  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  {str(detail)[:400]}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


def refusal_code(action):
    """The DmReactionError code `action` raises, or None when it is accepted."""
    try:
        action()
    except sessions.DmReactionError as err:
        return err.code
    return None


agents_dir = main._agents_dir('brain')
agents_dir.mkdir(parents=True, exist_ok=True)
(agents_dir / 'lan.md').write_text(
    '---\nname: Lan\nrole: chăm sóc khách\n---\nNói ngắn.\n', encoding='utf-8'
)

# Part 1: the marker line.
text, emoji = main._strip_dm_react('Dạ em cảm ơn anh!\nNAOTA_REACT: love\n')
check(
    'the line is stripped and its emoji read',
    (text, emoji) == ('Dạ em cảm ơn anh!', 'love'),
    (text, emoji),
)
text, emoji = main._strip_dm_react('NAOTA_REACT: heart\nOk\n  NAOTA_REACT: haha  \nxong')
check(
    'every line goes; an unknown emoji is dropped, the first known one wins',
    (text, emoji) == ('Ok\nxong', 'haha'),
    (text, emoji),
)
check('no line: the text is untouched', main._strip_dm_react('Bài đây.') == ('Bài đây.', ''))
MARKER_SHAPES = (
    ('Dạ.\n<!-- NAOTA_REACT: love -->', ('Dạ.', 'love')),
    ('Ok\nNAOTA_REACT: love.', ('Ok', 'love')),
    ('Ok\n`NAOTA_REACT: love`', ('Ok', 'love')),
    ('Ok\nNAOTA_REACT: <love>', ('Ok', 'love')),
    ('Ok\nNAOTA_REACT: \u2764\ufe0f', ('Ok', 'love')),
    ('Thanks! NAOTA_REACT: haha\nNext', ('Thanks!\nNext', 'haha')),
    ('<!-- NAOTA_REACT: wow -->', ('', 'wow')),
)
for raw_answer, expected in MARKER_SHAPES:
    stripped = main._strip_dm_react(raw_answer)
    check(f'every form of the marker is removed: {raw_answer!r}', stripped == expected, stripped)

emoji_box: list = []
final_answer = main._ket_luot_agent(
    'brain', 'lan', 'cảm ơn em', 'Dạ không có gì ạ.\nNAOTA_REACT: love', react_out=emoji_box
)
check(
    'the end of an assistant turn strips it and hands the emoji back',
    final_answer == 'Dạ không có gì ạ.' and emoji_box == ['love'],
    (final_answer, emoji_box),
)
cli_answer = main._ket_luot_agent('brain', 'lan', 'hi', 'Chào anh\nNAOTA_REACT: like')
check('the CLI caller (no box) still gets the line stripped', cli_answer == 'Chào anh')

# Part 2: the prompt.
dashboard_prompt = main._agent_chat_prompt('brain', 'lan', conv_sid='s1')
telegram_prompt = main._agent_chat_prompt('brain', 'lan', channel='telegram', conv_sid='s1')
check(
    'the dashboard chat tells the assistant about NAOTA_REACT, as a hidden block',
    '<!-- NAOTA_REACT: <name> -->' in dashboard_prompt and 'love' in dashboard_prompt,
)
check('Telegram (no chips there) does not', 'NAOTA_REACT' not in telegram_prompt)

# Part 3: storage, the live frame and history.
store = main.get_store()
session = store.create_session(brain='brain', channel='agent:lan')
owner_msg = store.append_message(session, 'user', 'Cảm ơn em nhiều nhé')
answer_msg = store.append_message(session, 'assistant', 'Dạ không có gì ạ.')
frames = []


async def capture_frame(event):
    frames.append(event)


main._CHAT_RUNTIME.publish = capture_frame


def react(owner_id, answer_id, value):
    asyncio.run(main._dm_agent_react(store, session, 'brain', 'lan', owner_id, answer_id, value))


def agent_rows(message_id):
    return store.dm_agent_reactions_for(session, [message_id]).get(message_id) or []


react(owner_msg, answer_msg, 'love')
rows = agent_rows(owner_msg)
check(
    "the emoji sits on the owner's message as the assistant's",
    len(rows) == 1
    and rows[0]['value'] == 'love'
    and rows[0]['reactor'].startswith('agent:')
    and rows[0]['source_kind'] == 'member',
    rows,
)
log_rows = store.dm_reaction_log(session, owner_msg)
check(
    'written as already projected: the feedback projector never learns from it',
    len(log_rows) == 1
    and log_rows[0]['effect_state'] == 'done'
    and not store.pending_dm_reaction_logs(),
    log_rows,
)
check(
    "the owner's own reaction slot is untouched", store.dm_reaction_of(session, owner_msg) is None
)
last_frame = frames[-1] if frames else {}
first_chip = (last_frame.get('agent_reactions') or [{}])[0]
check(
    'every tab is told, with the answer id to find the bubble',
    bool(frames)
    and last_frame['type'] == 'chat_agent_reaction'
    and last_frame['message_id'] == owner_msg
    and last_frame['answer_id'] == answer_msg
    and first_chip['name'] == 'Lan'
    and first_chip['value'] == 'love',
    frames,
)
frames_before = len(frames)
react(owner_msg, answer_msg, 'love')
check(
    'the same turn again writes and sends nothing more',
    len(store.dm_reaction_log(session, owner_msg)) == 1 and len(frames) == frames_before,
)

second_owner_msg = store.append_message(session, 'user', 'Tuyệt vời!')
react(0, 0, 'wow')
check(
    "no message id (an emoji with no words): the owner's latest message",
    (agent_rows(second_owner_msg) or [{}])[0].get('value') == 'wow',
)

page = store.get_messages_page(session, limit=20)
main._gan_reaction(store, session, page['messages'])
messages_by_id = {message['id']: message for message in page['messages']}
expected_chip = {
    'agent_key': rows[0]['reactor'][len('agent:') :],
    'name': 'Lan',
    'source_kind': 'member',
    'value': 'love',
    'reasons': [],
    'comment': '',
}
owner_chips = messages_by_id[owner_msg].get('agent_reactions')
check(
    "history: chips on the owner's messages, shaped like the team chat's",
    owner_chips == [expected_chip],
    owner_chips,
)
check(
    "history: answers keep the owner's reaction field, no agent chips",
    'reaction' in messages_by_id[answer_msg]
    and 'agent_reactions' not in messages_by_id[answer_msg],
)

# The owner still reacts only to answers, an assistant only to the owner's messages.
owner_on_owner = refusal_code(
    lambda: store.set_dm_reaction(session, owner_msg, value='like', nonce='o1')
)
check('owner reaction on an owner message: refused (409)', owner_on_owner == 409)
agent_on_answer = refusal_code(
    lambda: store.set_dm_reaction(
        session, answer_msg, value='like', nonce='o2', reactor='agent:x', source_kind='member'
    )
)
check('assistant reaction on an answer: refused (409)', agent_on_answer == 409)

# main.py wiring: the dashboard turn adds the emoji after saving the answer, and also when the
# answer has no words.
main_source = main.Path(main.__file__).read_text(encoding='utf-8')
check(
    'the dashboard turn hands the box to the end-of-turn handler',
    'react_out=reaction' in main_source,
)
check(
    'and reacts after saving the answer, and with no answer',
    main_source.count('await _dm_agent_react(t.store, t.sid, t.brain,') == 2,
)
check(
    "the corrected answer frame says it replaces the turn's answer",
    '"tts": False, "replace": True,' in main_source,
)

print(f'\nFAIL - {len(failures)} FAIL' if failures else '\nOK')
raise SystemExit(1 if failures else 0)
