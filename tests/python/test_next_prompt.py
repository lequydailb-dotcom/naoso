"""The suggested next message, shown once Naota has answered.

    python tests/run.py next_prompt

After it answers, Claude shows a likely next message in grey in the empty chat box, and Tab fills it
in; the owner asked "em xem có thêm được vào naota không?". Offline: the background brain
(`next_prompt._ASK`) and the quick API call are fakes. Pinned down: nothing is asked before Naota
has said something; the prompt carries the chat, newest last, without hidden NAOTA_* blocks, and
long replies are cut from the front (the end holds the question); the quick API key goes first and
the background brain is the fallback; an odd answer ("KHONG", a paragraph, a reply in Naota's voice
with a lead) gives no suggestion; the long dash never comes out; results are cached; the settings
switch turns it off; the routes never error; main.py runs it on the BACKGROUND model in the no-tool
sandbox.

2026-11-13, a user's wish passed on by the owner: "suy đoán tiếp nội dung gõ sau khi người dùng
muốn điều chỉnh, kiểu chức năng dự đoán thông minh trên iPhone". Pinned down for finishing a draft:
the prompt carries the chat, the draft and the suggestion that was showing; the answer is only what
comes AFTER the draft (the model returns the whole sentence and the typed part is cut off, marks
and case not counting); a reply that does not start with the draft gives nothing; the browser is
told how patiently to ask (often on an API key, slowly and a few times on the background brain);
and only one brain completion runs at a time.
"""

from _paths import SERVER  # noqa: E402

import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-next-prompt-'))

import main  # noqa: E402
import config as cfgmod  # noqa: E402
import next_prompt  # noqa: E402
import transcript_fix  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

EM_DASH = '\u2014'
EN_DASH = '\u2013'
NOTHING = {'text': '', 'source': ''}
GROQ_PICK = ('groq', 'k', 'm', 'u')
OFF = {'chat': {'suggest_next': False}}

http = TestClient(main.app, base_url='http://127.0.0.1')
failed = []


def check(label, passed):
    print(f'{"ok   " if passed else "FAIL "}{label}')
    if not passed:
        failed.append(label)


CHAT = [
    {'role': 'user', 'text': 'xem giúp anh 2 PR đang mở'},
    {
        'role': 'assistant',
        'text': (
            'Đề xuất: PR 1124 tạo nhánh thay thế, PR 1118 tách file test. '
            'Anh chọn hướng nào cho mỗi PR?<!-- NAOTA_ASK: {"question":"x"} -->'
        ),
    },
]
OWNER_ONLY = CHAT[:1]
SAID = 'ok làm theo đề xuất cho cả 2 PR đi'
calls = []  # (who, prompt) for every fake model call
originals = (next_prompt._ASK, next_prompt._ask_api, transcript_fix.pick_quick_api)


def answering_brain(reply):
    async def brain(prompt):
        calls.append(('brain', prompt))
        return reply

    return brain


def answering_api(reply):
    async def api(pick, prompt):
        calls.append(('api', prompt))
        return reply

    return api


async def broken(*args, **kwargs):
    raise RuntimeError('down')


def use_quick_api(pick):
    transcript_fix.pick_quick_api = lambda cfg: pick


def suggest(cfg, context):
    next_prompt._cache.clear()
    return asyncio.run(next_prompt.suggest(cfg, context))


def last_prompt():
    return calls[0][1] if calls else ''


def callers():
    return [who for who, _prompt in calls]


# The wiring in main.py.
check(
    'main.py wires the background brain into the suggestion', originals[0] is main._next_prompt_ask
)
main_text = (SERVER / 'main.py').read_text(encoding='utf-8')
ask_body = main_text[
    main_text.index('async def _next_prompt_ask') : main_text.index(
        'next_prompt.wire(ask=_next_prompt_ask)'
    )
]
check(
    'the suggestion runs on the BACKGROUND model (_aux_swap), not the main brain',
    '_aux_swap(' in ask_body and 'main_spec' not in ask_body,
)
check(
    'the suggestion runs in the no-tool sandbox, tools stripped',
    all(part in ask_body for part in ('_reply_policy_sandbox_engine(', 'aux_engine.strip_tools(')),
)

# The prompt.
next_prompt._ASK = answering_brain(SAID)
use_quick_api(None)
calls.clear()
check(
    'no API key: the background brain answers',
    suggest({}, CHAT) == {'text': SAID, 'source': 'brain'},
)
prompt = last_prompt()
check(
    'the prompt carries both sides of the chat, newest last',
    prompt.index('xem giúp anh') < prompt.index('Anh chọn hướng nào'),
)
check('hidden NAOTA_* blocks never reach the model', 'NAOTA_ASK' not in prompt)
check(
    "the prompt asks for the USER's words, short, and KHONG when unsure",
    'giọng của NGƯỜI DÙNG' in prompt and 'KHONG' in prompt,
)
long_reply = 'mở đầu ' + 'chữ ' * 2000 + 'câu hỏi cuối cùng?'
kept_text = next_prompt.shape_context([{'role': 'assistant', 'text': long_reply}])[0]['text']
check(
    'a long reply keeps its END (the question), not its start',
    kept_text.endswith('câu hỏi cuối cùng?') and 'mở đầu' not in kept_text,
)
twenty = [{'role': 'user', 'text': str(n)} for n in range(20)]
check('only the last 6 messages go', len(next_prompt.shape_context(twenty)) == 6)

# Nothing to suggest yet.
calls.clear()
check('empty chat: no suggestion, no call', suggest({}, []) == NOTHING and not calls)
check(
    'the owner spoke last (Naota has not answered): no call',
    suggest({}, OWNER_ONLY) == NOTHING and not calls,
)
check('odd context (not a list) is no context', suggest({}, 'x')['text'] == '')

# Order: the quick API first, the background brain as the fallback.
use_quick_api(GROQ_PICK)
next_prompt._ask_api = answering_api(f'"{SAID}"')
calls.clear()
check(
    'an API key on the machine goes first (fast), quotes stripped',
    suggest({}, CHAT) == {'text': SAID, 'source': 'groq'},
)
check('the brain is not called when the API answered', callers() == ['api'])
next_prompt._ask_api = broken
calls.clear()
fallback = suggest({}, CHAT)
check(
    'API fails: the background brain answers',
    (fallback['text'], fallback['source']) == (SAID, 'brain'),
)
next_prompt._ASK = broken
check('everything fails: an empty suggestion, never an error', suggest({}, CHAT)['text'] == '')
next_prompt._ask_api = originals[1]
use_quick_api(None)

# The cache.
next_prompt._ASK = answering_brain(SAID)
next_prompt._cache.clear()
calls.clear()
for _ in range(2):
    asyncio.run(next_prompt.suggest({}, CHAT))
check('the same chat is asked once (cached)', len(calls) == 1)

# Cleaning the answer.
clean = next_prompt.clean
check('KHONG gives nothing', clean('KHONG') == '' and clean('Không.') == '')
check('a lead is dropped', clean('Câu người dùng sẽ gõ tiếp theo: ' + SAID) == SAID)
check('only the first line', clean(SAID + '\nGiải thích: vì...') == SAID)
check('a paragraph is not a suggestion', clean('một ' * 40) == '')
check(
    'the long dash never comes out',
    EM_DASH not in clean(f'ok {EM_DASH} làm đi') and EN_DASH not in clean(f'ok {EN_DASH} làm đi'),
)
check('code fences are dropped', clean(f'```\n{SAID}\n```') == SAID)

# The switch.
calls.clear()
switched_off = suggest(OFF, CHAT)
check(
    'switched off: no suggestion and no call',
    switched_off.get('off') is True and switched_off['text'] == '' and not calls,
)
check('on by default', next_prompt.enabled({}) and next_prompt.enabled({'chat': {}}))

# 2026-11-13: finishing a draft the owner is typing.
DRAFT = 'ok làm PR 1124 tr'
FULL = 'ok làm PR 1124 trước, PR 1118 để sau'
REST = 'ước, PR 1118 để sau'
shape = next_prompt.shape_draft
cut = next_prompt.clean_completion
split = next_prompt.split_completion


def finish(cfg, context, draft, hint=''):
    next_prompt._cache.clear()
    return asyncio.run(next_prompt.complete(cfg, context, draft, hint))


check(
    'a draft keeps ONE trailing space (the last word is finished) and folds the rest',
    shape('ok   làm  ') == 'ok làm ' and shape('  ok làm') == 'ok làm',
)
check(
    'too short, several lines or very long: not a draft to finish',
    all(shape(odd) == '' for odd in ('a', ' ', 'dòng 1\ndòng 2', 'x' * 201, None)),
)
check('only what comes after the draft is returned', cut(FULL, DRAFT) == REST)
check(
    'a finished word: the rest starts with its space',
    cut('ok làm theo đề xuất', 'ok làm') == ' theo đề xuất',
)
check(
    'a draft ending in a space: the rest starts with the word',
    cut('ok làm theo đề xuất', 'ok làm ') == 'theo đề xuất',
)
check(
    'marks and case do not count when cutting the typed part off',
    cut('Em sửa kỹ năng code trước nhé', 'em sua ky nang code') == ' trước nhé',
)
check(
    "decomposed marks from the keyboard line up with the model's composed ones",
    cut('Em sửa kỹ năng code trước', 'Em su\u031b\u0309a') == ' kỹ năng code trước',
)
check(
    'an answer that does not start with the draft is a reply, not a continuation',
    cut('Được, em làm ngay', 'ok làm ') == '' and cut('trước, PR 1118 để sau', DRAFT) == '',
)
check(
    'nothing added, KHONG, or a paragraph: nothing',
    all(cut(reply, DRAFT) == '' for reply in (DRAFT, 'KHONG', DRAFT + ' và' * 40)),
)
check(
    'the long dash never comes out of a completion',
    EM_DASH not in cut(f'ok làm PR 1124 trước {EM_DASH} rồi báo anh', 'ok làm PR 1124'),
)
check(
    "the whole sentence comes back in the model's own spelling, next to the rest",
    split('Chỉ đánh dấu luật nền thôi nhé', 'chi danh dau luat n')
    == {'text': 'ền thôi nhé', 'full': 'Chỉ đánh dấu luật nền thôi nhé'},
)
check(
    'the whole sentence keeps one space where the draft ended in spaces',
    split('ok làm theo đề xuất ', 'ok   làm ')
    == {'text': 'theo đề xuất', 'full': 'ok làm theo đề xuất'},
)
check('not a continuation: no whole sentence either', split('Được ạ', 'ok làm') == {'text': ''})
check(
    'quotes, a lead and a second line are dropped before cutting',
    cut(f'Câu hoàn chỉnh: "{FULL}"\nGiải thích: vì...', DRAFT) == REST,
)

next_prompt._ASK = answering_brain(FULL)
use_quick_api(None)
calls.clear()
check(
    'no API key: the background brain finishes the draft',
    finish({}, CHAT, DRAFT, SAID) == {'text': REST, 'full': FULL, 'source': 'brain'},
)
prompt = last_prompt()
check(
    'the prompt asks for the WHOLE sentence starting with what was typed',
    'BẮT ĐẦU bằng đúng nguyên văn phần đã gõ' in prompt and f'<da_go>\n{DRAFT}\n</da_go>' in prompt,
)
check(
    'the prompt carries the chat and the suggestion that was showing',
    'Anh chọn hướng nào' in prompt
    and f'<goi_y_cu>\n{SAID}\n</goi_y_cu>' in prompt
    and prompt.index('<hoi_thoai>') < prompt.index('<goi_y_cu>') < prompt.index('<da_go>'),
)
check('hidden NAOTA_* blocks never reach the model here either', 'NAOTA_ASK' not in prompt)
calls.clear()
finish({}, CHAT, DRAFT)
check(
    'no suggestion was showing: the prompt has no such block',
    bool(calls) and '<goi_y_cu>' not in calls[0][1],
)
calls.clear()
check('too short a draft: nothing, no call', finish({}, CHAT, 'a') == NOTHING and not calls)
check(
    'the owner spoke last: nothing, no call', finish({}, OWNER_ONLY, DRAFT) == NOTHING and not calls
)
draft_off = finish(OFF, CHAT, DRAFT)
check(
    'switched off: no completion and no call',
    draft_off.get('off') is True and draft_off['text'] == '' and not calls,
)
next_prompt._cache.clear()
for _ in range(2):
    asyncio.run(next_prompt.complete({}, CHAT, DRAFT))
check('the same draft is asked once (cached)', len(calls) == 1)
asyncio.run(next_prompt.complete({}, CHAT, DRAFT + 'ước'))
check('a longer draft is a new question', len(calls) == 2)
use_quick_api(GROQ_PICK)
next_prompt._ask_api = answering_api(f'Câu hoàn chỉnh: "{FULL}"')
calls.clear()
by_api = finish({}, CHAT, DRAFT)
check(
    'an API key goes first for a draft too',
    (by_api['text'], by_api['source']) == (REST, 'groq') and callers() == ['api'],
)
next_prompt._ask_api = broken
by_brain = finish({}, CHAT, DRAFT)
check(
    'API fails: the background brain finishes it',
    (by_brain['text'], by_brain['source']) == (REST, 'brain'),
)
next_prompt._ASK = broken
check('everything fails: nothing, never an error', finish({}, CHAT, DRAFT)['text'] == '')
next_prompt._ask_api = originals[1]

# How patiently the browser asks.
check('an API key: asked often', next_prompt.live_policy({}) == next_prompt.LIVE_API)
use_quick_api(None)
slow, fast = next_prompt.LIVE_BRAIN, next_prompt.LIVE_API
check(
    'only the background brain: asked slowly and a few times per turn',
    next_prompt.live_policy({}) == slow
    and slow['wait_ms'] > fast['wait_ms']
    and slow['max'] < fast['max'],
)
check('switched off: never asked', next_prompt.live_policy(OFF) is None)
next_prompt._ASK = None
check('no key and no brain: never asked', next_prompt.live_policy({}) is None)


async def overlapping_completions():
    """One brain completion at a time: a CLI turn takes seconds, typing must not stack them."""
    release = asyncio.Event()
    begun = []

    async def held_brain(prompt):
        begun.append(prompt)
        await release.wait()
        return FULL

    next_prompt._ASK = held_brain
    next_prompt._cache.clear()
    first = asyncio.create_task(next_prompt.complete({}, CHAT, DRAFT))
    await asyncio.sleep(0)
    second = await next_prompt.complete({}, CHAT, DRAFT + 'ư')
    # The finished turn's own suggestion is not held back by the busy completion.
    turn = asyncio.create_task(next_prompt.suggest({}, CHAT))
    await asyncio.sleep(0)
    running = len(begun)
    release.set()
    first_done, turn_done = await first, await turn
    later = await next_prompt.complete({}, CHAT, DRAFT + 'ư')
    return first_done, second, turn_done, running, later


first, second, turn, running, later = asyncio.run(overlapping_completions())
check(
    'while one brain completion runs, the next answers busy at once',
    first['text'] == REST and second.get('busy') is True and second['text'] == '',
)
check(
    'the suggestion for a finished turn still runs next to it',
    running == 2 and turn['source'] == 'brain',
)
check(
    'a busy answer is not remembered: the same draft is finished later',
    (later['text'], later['source']) == (REST[1:], 'brain'),
)
check('the count is back to zero afterwards', next_prompt._brain_live[0] == 0)


async def failing_completion():
    next_prompt._ASK = broken
    next_prompt._cache.clear()
    await next_prompt.complete({}, CHAT, DRAFT)
    return next_prompt._brain_live[0]


check('a completion that fails gives the place back', asyncio.run(failing_completion()) == 0)
next_prompt._ASK = answering_brain(SAID)
next_prompt._cache.clear()


# The routes.
def suggest_route(**kwargs):
    return http.post('/chat/suggest', **kwargs)


def save_switch(on):
    flag = 'true' if on else 'false'
    return http.post('/settings', data={'section': 'chat', 'data': f'{{"suggest_next": {flag}}}'})


check(
    'GET /chat/suggest: on by default, with the pace for finishing drafts',
    http.get('/chat/suggest').json() == {'enabled': True, 'live': next_prompt.LIVE_BRAIN},
)
answer = suggest_route(json={'context': CHAT})
check(
    'POST /chat/suggest: the suggestion',
    answer.status_code == 200 and answer.json().get('text') == SAID,
)
check(
    'the suggestion answer carries the pace too (a key added later shows up without a reload)',
    answer.json().get('live') == next_prompt.LIVE_BRAIN,
)
next_prompt._ASK = answering_brain(FULL)
answer = suggest_route(json={'context': CHAT, 'draft': DRAFT, 'hint': SAID})
body = answer.json()
check(
    'POST /chat/suggest with a draft: the rest of the sentence, and the whole of it',
    answer.status_code == 200 and (body.get('text'), body.get('full')) == (REST, FULL),
)
answer = suggest_route(json={'context': CHAT, 'draft': 7})
check(
    "an odd draft is no draft: the turn's suggestion is asked instead",
    answer.status_code == 200 and 'live' in answer.json(),
)
answer = suggest_route(json=['not', 'a', 'dict'])
check(
    'POST /chat/suggest: an odd body still answers',
    answer.status_code == 200 and answer.json().get('text') == '',
)
next_prompt._ASK = answering_brain(SAID)
next_prompt._cache.clear()
answer = suggest_route(content=b'not json')
check(
    'POST /chat/suggest: bad JSON still answers',
    answer.status_code == 200 and answer.json().get('text') == '',
)
saved = save_switch(False)
check(
    'POST /settings section chat: saved',
    saved.status_code == 200 and saved.json().get('ok') is not False,
)
check(
    'the switch is stored in settings.chat.suggest_next',
    cfgmod.read_settings().get('chat', {}).get('suggest_next') is False,
)
check(
    'GET /chat/suggest: now off',
    http.get('/chat/suggest').json() == {'enabled': False, 'live': None},
)
for label, payload in (
    ('POST /chat/suggest while off: nothing', {'context': CHAT}),
    ('POST /chat/suggest with a draft while off: nothing', {'context': CHAT, 'draft': DRAFT}),
):
    reply = suggest_route(json=payload).json()
    check(label, reply.get('text') == '' and reply.get('off') is True)
save_switch(True)
check('switched back on', http.get('/chat/suggest').json().get('enabled') is True)

next_prompt._ASK = originals[0]
transcript_fix.pick_quick_api = originals[2]

if failed:
    print(f'\nFAIL - {len(failed)} check(s)')
    raise SystemExit(1)
print('\nOK - next_prompt: all pass')
