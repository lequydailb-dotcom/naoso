"""The Try button: run a message through a bot as if it were real, yet send and record nothing.

    python tests/run.py try_bot      (no network)

Why it exists: a Telegram bot added to a group kept quiet, and the only way to find out why was
to post in the real group. Try walks the same steps a real message takes (the who-may-speak gate,
the group reply judge, the Agent's answer) and shows where it ended, with these guarantees:
  1. no channel receives anything, and neither the Inbox nor the bot log gets an entry;
  2. the reply judge records no decision, so self-learning and self-review stay unskewed;
  3. rate limits are not checked and not used up;
  4. the Agent runs read-only whatever level the bot has, so a test cannot place an order or
     send a message through a tool;
  5. the engine session stays clean (draft mode: nothing stored, the RAM history rolled back).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-try-')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_log  # noqa: E402
import chatbot_reply_policy as reply_policy  # noqa: E402
import chatbot_reply_policy_store as policy_store  # noqa: E402
import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import chatbot_tu_dong  # noqa: E402,F401
import conversations  # noqa: E402

failed_labels = []


def expect(label, passed, detail=''):
    shown = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failed_labels.append(label)


DEFAULT_ANSWER = 'Dạ, để em hướng dẫn nhé.'
engine_calls = []
history_rollbacks = []
next_answer = {'text': DEFAULT_ANSWER}


async def fake_engine(text, meta, progress, *, channel='', bot=None, **kw):
    engine_calls.append({'text': text, 'meta': dict(meta or {}), 'bot': dict(bot or {}), 'kw': kw})
    answer = next_answer['text']
    if isinstance(answer, str) and answer.startswith('ERR:'):
        return answer
    return {'text': answer, 'files': []}


brain_dir = Path(tempfile.mkdtemp(prefix='brain-try-'))
(brain_dir / 'cai-dat.md').write_text(
    '# Hướng dẫn cài đặt Naota\n\n'
    '## Lỗi cổng 7777 đang được dùng\n\n'
    'Nếu Naota báo lỗi cổng 7777 đang được dùng, '
    'hãy tắt tiến trình Naota cũ rồi khởi động lại bằng file start-naota.bat.\n',
    encoding='utf-8',
)


def all_documents():
    """An Agent Documents list naming every .md in the test brain.

    A bot only reads what its Agent lists. Grounding still filters out operating folders and
    scoped files, so listing everything keeps this test checking what it always checked.
    """
    paths = sorted(md.relative_to(brain_dir).as_posix() for md in brain_dir.rglob('*.md'))
    return {'assets': {'files': [{'id': str(i), 'path': path} for i, path in enumerate(paths)]}}


def wire_runtime(agent_extra, probe, undo):
    chatbot_runtime.wire(
        answer=fake_engine,
        brain_root=lambda brain: str(brain_dir),
        read_agent=lambda brain, slug: ({**all_documents(), **agent_extra}, 'Trả lời ngắn gọn.'),
        session_probe=probe,
        session_undo=undo,
    )


wire_runtime(
    {'name': 'Lan', 'role': 'Trợ lý cài đặt Naota'},
    lambda key: ('sid-1', 3),
    lambda key, keep: history_rollbacks.append((key, keep)),
)


class FakeJudge:
    """Stands in for the reply-policy model; only the plain verdict calls are counted."""

    def __init__(self):
        self.verdict = 'silent'
        self.calls = 0

    async def __call__(self, prompt, purpose=''):
        if purpose == 'profile':
            return 'Đảm nhiệm:\n- cài đặt Naota\nKhông đảm nhiệm:\n- chuyện riêng'
        if purpose == 'bootstrap':
            sample = {
                'text': 'naota lỗi cổng thì làm sao',
                'verdict': 'reply',
                'reason': 'đúng ngành',
            }
            return json.dumps([sample])
        if purpose == 'teach':
            return json.dumps({'is_teaching': False})
        self.calls += 1
        if self.verdict != 'reply':
            silent = {
                'verdict': 'silent',
                'score': 0.2,
                'reason': 'chuyện phiếm, không phải việc của bot',
            }
            return json.dumps(silent)
        return json.dumps({'verdict': 'reply', 'score': 0.92, 'reason': 'câu hỏi đúng chuyên môn'})


judge = FakeJudge()
reply_policy.wire(ask=judge)


def try_it(*args, **kwargs):
    return asyncio.run(chatbot_runtime.try_message(*args, **kwargs))


def last_call():
    return engine_calls[-1] if engine_calls else {}


bot_id, create_error = chatbot_store.create_bot(
    {
        'name': 'Naota An',
        'agent_slug': 'lan',
        'brain': 'b',
        'muc_quyen': 'suggest',
        'reply_when': 'mention',
        'groups': [],
    }
)
expect('(setup) bot created', bool(bot_id) and not create_error, create_error)
chatbot_store.update_bot(bot_id, {'muc_quyen': 'full', 'xac_nhan_rui_ro': True})
expect(
    '(setup) bot is set to full permission',
    chatbot_store.get_bot(bot_id).get('muc_quyen') == 'full',
)

# Part 1: a private message gets an answer, read-only, and the session stays clean.
outcome = try_it(bot_id, 'Naota báo lỗi cổng 7777 thì làm sao?')
expect(
    'private: ok and would reply',
    outcome.get('ok') and outcome.get('would_reply') is True and outcome.get('stage') == 'answered',
    outcome,
)
expect("private: returns the Agent's answer", outcome.get('text') == next_answer['text'], outcome)
found = outcome.get('sources') or []
expect('private: lists the documents it found', any('cai-dat' in str(src) for src in found), found)
expect('engine ran once', len(engine_calls) == 1, engine_calls)
first_level = engine_calls and engine_calls[0]['bot'].get('muc_quyen')
expect(
    'engine ran READ-ONLY although the bot is set to full',
    engine_calls and engine_calls[0]['bot'].get('muc_quyen') == 'suggest',
    first_level,
)
notes = outcome.get('notes') or []
expect(
    'result says tools were limited to read-only', 'readonly_tools' in notes, outcome.get('notes')
)
first_kwargs = engine_calls and engine_calls[0]['kw']
expect(
    'engine ran in draft mode (no session store write)',
    engine_calls
    and engine_calls[0]['kw'].get('ghi_kho') is False
    and engine_calls[0]['kw'].get('phien_kho') == 'sid-1',
    first_kwargs,
)
expect(
    'RAM history undone after the turn',
    len(history_rollbacks) == 1 and history_rollbacks[0][1] == 3,
    history_rollbacks,
)
expect(
    'the real bot record was not changed', chatbot_store.get_bot(bot_id).get('muc_quyen') == 'full'
)

# Part 2: in a group, in mention mode, a message that does not call the bot stops at the gate.
engine_calls.clear()
outcome = try_it(bot_id, 'hôm nay trời đẹp ghê', chat_type='group', mentioned=False)
stopped_at_gate = (
    outcome.get('ok')
    and outcome.get('would_reply') is False
    and outcome.get('stage') == 'gate'
    and outcome.get('code') == 'khong_goi_ten'
)
expect('group, not called, mention mode: would stay silent at the gate', stopped_at_gate, outcome)
expect('gate result has a readable reason', bool(outcome.get('reason')), outcome)
expect('gate: engine not called', engine_calls == [])
expect(
    'group with no allowed group: assumed allowed, and the result says so',
    'group_assumed_allowed' in (outcome.get('notes') or []),
    outcome.get('notes'),
)

# Part 3: tagging the bot in the group gets an answer.
outcome = try_it(bot_id, '@Naota An lỗi cổng 7777 xử lý sao', chat_type='group', mentioned=True)
expect(
    'group, tagged: answered',
    outcome.get('would_reply') is True
    and outcome.get('stage') == 'answered'
    and len(engine_calls) == 1,
    outcome,
)
expect(
    'group: the engine sees who is speaking like a real group turn',
    engine_calls and last_call()['meta'].get('chat_type') == 'group',
    engine_calls and last_call()['meta'],
)

# Part 4: in auto mode the reply judge decides, and nothing it decides is logged.
chatbot_store.update_bot(bot_id, {'reply_when': 'auto'})
engine_calls.clear()
judge.verdict = 'silent'
question = 'Naota báo lỗi cổng 7777 thì làm sao ạ?'
outcome = try_it(bot_id, question, chat_type='group', mentioned=False)
expect(
    'auto, judge says silent: would stay silent, stage judge',
    outcome.get('would_reply') is False
    and outcome.get('stage') == 'judge'
    and outcome.get('code') in ('judge_silent', 'below_threshold'),
    outcome,
)
expect(
    "judge result carries the judge's reason and score",
    'chuyện phiếm' in str(outcome.get('reason')) and outcome.get('score') == 0.2,
    outcome,
)
expect(
    'judge asked once, engine not called',
    judge.calls == 1 and engine_calls == [],
    (judge.calls, engine_calls),
)
judge.verdict = 'reply'
outcome = try_it(bot_id, question, chat_type='group', mentioned=False)
expect(
    "auto, judge says reply: answered with the Agent's text",
    outcome.get('would_reply') is True
    and outcome.get('stage') == 'answered'
    and outcome.get('text') == next_answer['text'],
    outcome,
)
expect("answered result keeps the judge's score", outcome.get('score') == 0.92, outcome)

# Part 5: the Agent choosing silence, and the engine failing.
next_answer['text'] = chatbot_runtime.IM_LANG
outcome = try_it(bot_id, 'chào cả nhà', chat_type='private')
expect(
    'Agent writes the silence marker: would stay silent, stage agent_silent',
    outcome.get('ok')
    and outcome.get('would_reply') is False
    and outcome.get('stage') == 'agent_silent',
    outcome,
)
next_answer['text'] = 'ERR: engine is down'
outcome = try_it(bot_id, 'chào cả nhà', chat_type='private')
expect(
    'engine failure: not ok, code engine, reason kept for the owner',
    not outcome.get('ok')
    and outcome.get('code') == 'engine'
    and 'engine is down' in str(outcome.get('error')),
    outcome,
)
next_answer['text'] = DEFAULT_ANSWER

# Part 6: input checks.
expect('unknown bot: no_bot', try_it('khong-co', 'xin chào').get('code') == 'no_bot')
expect('empty message: no_message', try_it(bot_id, '   ').get('code') == 'no_message')
outcome = try_it(bot_id, 'x' * 5000)
expect('very long message is cut, not rejected', outcome.get('ok'), outcome)
expect(
    'engine got at most 2000 characters',
    engine_calls and len(last_call()['text']) <= 2100,
    engine_calls and len(last_call()['text']),
)

# Part 7: no trace was left anywhere.
logged = policy_store.recent_decisions(bot_id) if policy_store.db_path().exists() else []
expect('reply judge logged NO decision for any try', logged == [], logged)
expect('bot log has no entry', chatbot_log.doc(bot_id) == [], chatbot_log.doc(bot_id))
inbox = conversations.danh_sach(bot_id=bot_id)
if isinstance(inbox, dict):
    inbox = inbox.get('items', inbox)
expect('Inbox has no conversation for this bot', not inbox, inbox)

# Part 8: the Telegram privacy hint, a pure helper.
TELEGRAM_BOT = {'accounts': [{'id': 'a1', 'channel': 'telegram'}]}
PRIVACY_ON = {'da_hoi_telegram': True, 'doc_moi_tin_nhom': False}
PRIVACY_OFF = {'da_hoi_telegram': True, 'doc_moi_tin_nhom': True}


def warns(bot, message, privacy):
    return 'telegram_privacy' in chatbot_runtime.try_notes(bot, message, privacy)


expect(
    'Telegram, privacy on, group message not addressed to the bot -> warn',
    warns(TELEGRAM_BOT, {'chat_type': 'group'}, PRIVACY_ON),
)
expect(
    'Telegram, privacy off -> no warning',
    not warns(TELEGRAM_BOT, {'chat_type': 'group'}, PRIVACY_OFF),
)
expect(
    'Telegram, a reply to the bot always arrives -> no warning',
    not warns(TELEGRAM_BOT, {'chat_type': 'group', 'reply_to_bot': True}, PRIVACY_ON),
)
expect(
    'Zalo bot -> never a Telegram warning',
    not warns(
        {'accounts': [{'id': 'z', 'channel': 'zalo_personal'}]}, {'chat_type': 'group'}, PRIVACY_ON
    ),
)

# Part 9: the HTTP route.
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

wire_runtime({'name': 'Lan'}, lambda key: ('', 0), lambda key, keep: None)
http = TestClient(main.app)
response = http.post(
    f'/chatbots/{bot_id}/try',
    data={'text': '@Naota An chào em', 'chat_type': 'group', 'mentioned': '1'},
)
expect(
    'POST /chatbots/{id}/try answers',
    response.status_code == 200 and response.json().get('would_reply') is True,
    response.text,
)
expect(
    'POST unknown bot -> 404',
    http.post('/chatbots/khong-co/try', data={'text': 'hi'}).status_code == 404,
)

# Part 10: the dashboard side.
try_js = (ROOT / 'dashboard' / 'chatbots-try.js').read_text(encoding='utf-8')
index_html = (ROOT / 'dashboard' / 'index.html').read_text(encoding='utf-8')
bots_js = (ROOT / 'dashboard' / 'chatbots.js').read_text(encoding='utf-8')
expect('UI file is loaded by the page', '/static/chatbots-try.js' in index_html)
expect(
    'bot card has a Try button wired to the panel', 'cb-try' in bots_js and 'NaotaTryBot' in bots_js
)
expect('UI posts to the try route', '/try' in try_js and 'FormData' in try_js)
expect('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())

print()
if failed_labels:
    print(f'{len(failed_labels)} FAILED: ' + ', '.join(failed_labels))
    sys.exit(1)
print('All try_bot tests passed.')
