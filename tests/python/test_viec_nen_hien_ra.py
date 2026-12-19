"""Regression: background work has to SHOW, and an empty promise has to be corrected.

The real report, from the chat box: with super saving mode on, Naota often answered with a
promise and then never reported back. With an agent running in the background there was no way
to tell whether it was really running. Claude shows background work at the top of the
conversation; here nothing showed, and nothing ran either.

What Naota had said: "Em đang dò code để xem trong nhóm bot có lọc tin nhắn (theo mention,
reply, hay AI tự quyết định) trước khi trả lời hay không, có kết quả em báo ngay." Then silence.

Three root causes, all guarded here:

  1. **Nobody caught the empty promise.** The old rule banned one sample sentence ("em sẽ đợi
     các agent chạy xong rồi tổng hợp"), so "working on it, will report" slipped straight
     through. The server now spots promises, compares them with REAL background work, and when
     there is none it adds a correction right under the answer.

  2. **Nothing visible was running.** The chat box said not a word about background work. There
     is now a `/background` endpoint and a status strip in the chat box.

  3. **Nothing ran.** Kanban orchestration defaults to `off`, so work handed out from chat sat
     still forever. The `naota-task` plugin had a warning line for this, but its gate was wrong
     (`not view.get("orchestration")`, while the value is the string "off", always truthy), so
     it NEVER printed, and `op=add` even promised "Việc chạy nền. Kết quả tự về".

Run:
    python tests/python/test_viec_nen_hien_ra.py
"""

import json
import os
import re
import tempfile

from _paths import ROOT, SERVER, DASHBOARD, SYSTEM  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-bgstatus-test-'))

import background_status as bg  # noqa: E402
import channel_context  # noqa: E402

fails = []
CHAT = 'web:s1'


def check(name: str, condition: bool) -> None:
    if condition:
        print('PASS: ' + name)
    else:
        print('FAIL: ' + name)
        fails.append(name)


def view(tasks=(), loops=(), reminders=(), mode='off', **extra):
    return bg.active_view(
        list(tasks), list(loops), list(reminders), chat_id=CHAT, orchestration=mode, **extra
    )


def read(folder, *parts):
    return folder.joinpath(*parts).read_text(encoding='utf-8')


# --- 1. catching the "will report when done" promise ---
# The REAL sentence from the report, word for word: this one must be caught, no slipping.
REAL_SENTENCE = (
    'Em đang dò code để xem trong nhóm bot có lọc tin nhắn (theo mention, reply, hay '
    'AI tự quyết định) trước khi trả lời hay không, có kết quả em báo ngay.'
)
check('catches EXACTLY the sentence of the real case', bool(bg.detect_promise(REAL_SENTENCE)))

PROMISES = [
    'Ok anh, em sẽ báo lại ngay khi xong nhé.',
    'Anh chờ em một chút, em kiểm tra rồi nói anh.',
    'Em đang kiểm tra lại cấu hình, xong em báo anh.',
    'Em sẽ đợi các agent chạy nền hoàn tất rồi tổng hợp cho anh.',
    'Để em chạy thử rồi cập nhật cho anh sau.',
    "I'll get back to you once the check finishes.",
]
for sentence in PROMISES:
    check(f'catches a promise: {sentence[:44]}…', bool(bg.detect_promise(sentence)))

# No false catches. A needless warning under a correct answer teaches the user to distrust the
# warning itself, which is worse than missing one.
NOT_PROMISES = [
    'Doanh thu tuần này 42 triệu, tăng 12% so với tuần trước. Anh nên tăng ngân sách quảng cáo.',
    'Em đã báo kết quả ở trên rồi ạ.',
    'Em đã giao 3 việc nền, kết quả sẽ tự hiện ở đây khi xong.',
    'Anh báo em biết khi nào cần chạy lại nhé.',
    'Nhóm bot lọc tin nhắn theo mention, code nằm ở telegram_bot.py dòng 240.',
    'Em không kiểm tra được vì chưa đấu MCP Gmail.',
]
for sentence in NOT_PROMISES:
    check(f'NO false catch: {sentence[:44]}…', not bg.detect_promise(sentence))

quoted = "Đoạn cũ ghi vậy:\n```\nreply = 'xong em báo anh'\n```\nEm đã sửa rồi."
check(
    'a promise inside a code block is ignored (the model pasted code, it did not promise)',
    not bg.detect_promise(quoted),
)
check(
    'Vietnamese marks do not make the pattern miss (đ/Đ mapped by hand, NFKD does not split it)',
    bool(bg.detect_promise('em đang dò lại rồi báo anh')),
)


# --- 2. compared with REAL background work ---
RUNNING = {'id': 't_1', 'title': 'So sánh skill', 'status': 'running', 'chat_id': CHAT}
QUEUED = {'id': 't_2', 'title': 'Rà log', 'status': 'triage', 'chat_id': CHAT}
LOOP = {'slug': 'canh-doanh-thu', 'name': 'Canh doanh thu', 'enabled': True, 'owner_chat': CHAT}
REMINDER = {'id': 'r_1', 'label': 'Uống thuốc', 'chat_id': CHAT, 'due_at': 100.0}

nothing = view()
check('no work at all -> count 0', nothing['count'] == 0)
check('no work at all -> it really is an empty promise', not bg.has_pending_work(nothing))

running = view([RUNNING], mode='auto')
check('work running -> count 1', running['count'] == 1 and running['running_count'] == 1)
check('work running -> NO empty-promise warning', bg.has_pending_work(running))
check('work with a matching chat_id is marked mine', running['items'][0]['mine'] is True)

elsewhere = view([{**RUNNING, 'chat_id': 'web:s9'}], mode='auto')
check(
    'work of ANOTHER conversation still shows, just not as mine',
    elsewhere['count'] == 1 and elsewhere['mine_count'] == 0,
)

# The costliest case of this release: work handed out, queued, with orchestration off.
stuck = view([QUEUED])
check('orchestration OFF: queued work counts as STANDING STILL', stuck['stalled_count'] == 1)
check(
    'orchestration OFF: queued work does NOT rescue the promise (it will not run)',
    not bg.has_pending_work(stuck),
)
moving = view([QUEUED], mode='auto')
check('orchestration AUTO: queued work does run', bg.has_pending_work(moving))
check('orchestration AUTO: no longer counted as standing still', moving['stalled_count'] == 0)

# Loops and reminders run on their own scheduler, independent of Kanban orchestration.
check(
    'an enabled loop counts as background work even with orchestration off',
    bg.has_pending_work(view(loops=[LOOP])),
)
check('a reminder waiting for its time counts too', bg.has_pending_work(view(reminders=[REMINDER])))
check(
    'a DISABLED loop does not count',
    not bg.has_pending_work(view(loops=[{**LOOP, 'enabled': False}])),
)

mixed = view([QUEUED, RUNNING], [LOOP], [REMINDER], mode='auto')
check(
    "this conversation's work comes first, running before waiting",
    mixed['items'][0]['status'] == 'running',
)


# --- 2b. the strip level: only CUT INTO the chat box when it is worth it ---
# The next bug: the strip showed 9 background jobs and the user did not want it cutting into the
# chat. Those nine were nine REMINDERS waiting for their time: not running, not broken, needing
# nobody. The strip answers "is anything running for me right now"; a waiting reminder answers
# "no", and "no" has to stay quiet.
nine_reminders = [
    {'id': f'r_{n}', 'label': f'Nhắc {n}', 'chat_id': CHAT, 'due_at': 1e9} for n in range(9)
]
waiting = view(reminders=nine_reminders)
check('9 reminders waiting -> level idle (strip fully hidden)', waiting['level'] == 'idle')
check('the 9 reminders are still counted, just not shown', waiting['count'] == 9)
check('an enabled loop not yet due is idle too', view(loops=[LOOP])['level'] == 'idle')
check('work running -> level run', running['level'] == 'run')
check('work just handed out with orchestration off -> level stall', stuck['level'] == 'stall')
check('with orchestration auto, queued work is no longer stall', moving['level'] == 'idle')

# An old backlog must NOT paint the chat box yellow forever: a strip that always shows becomes a
# strip nobody reads, and then a real failure goes unseen too.
FORGOTTEN = {
    'id': 't_cu',
    'title': 'Việc để quên',
    'status': 'todo',
    'chat_id': CHAT,
    'created_at': 1_000.0,
    'updated_at': 1_000.0,
}
NOW = 1_000_000.0
old = view([FORGOTTEN], now=NOW)
check('work queued long ago no longer counts as standing still', old['stalled_count'] == 0)
check('work queued long ago -> strip hidden', old['level'] == 'idle')
fresh = view([{**FORGOTTEN, 'created_at': 999_000.0, 'updated_at': 999_000.0}], now=NOW)
check(
    'work handed out today still reports as standing still',
    fresh['stalled_count'] == 1 and fresh['level'] == 'stall',
)
check(
    'standing-still entries come pre-marked so the strip need not guess the rule',
    fresh['items'][0]['stalled'] is True and waiting['items'][0]['stalled'] is False,
)

note = bg.promise_note('off')
check('the correction says plainly there is NO background work', 'KHÔNG đặt việc nền nào' in note)
check(
    'the correction also names orchestration being off', 'trang Nhiệm vụ' in note
)  # the Tasks page
check('the correction has no em dash (CLAUDE.md rule)', '\u2014' not in note)
check(
    'with orchestration auto, promise_note does not blame orchestration',
    'trang Việc' not in bg.promise_note('auto'),
)
# This line is read mid-chat so it must be SHORT: the old three-paragraph version lost readers.
# The ceiling stays so a later edit that pads the sentence gets stopped here.
check('the correction is short and clear', len(bg.promise_note('auto')) <= 260)
check(
    'the correction still points at what to do next', 'làm luôn' in note and 'giao việc nền' in note
)


# --- 3. server: endpoint and hooks ---
MAIN = read(SERVER, 'main.py')
check('main.py has the /background endpoint', '@app.get("/background")' in MAIN)
check(
    '/background takes chat_id to mark the work of the right chat box',
    re.search(r'def background_active\(.*?chat_id: str = Query', MAIN, re.S) is not None,
)
check(
    'dashboard: when a turn ends the promise is checked and the correction goes to the right session',
    '_canh_bao_hua_suong(' in MAIN and 'await push_to_chat(t.sid, warning)' in MAIN,
)
TELEGRAM_HOOK = (
    '_append_note(out, await _canh_bao_hua_suong(brain, str(chat_id or ""), '
    'out.get("text") or "", runtime_trace))'
)
check('telegram: the correction is appended to the message (not yet sent)', TELEGRAM_HOOK in MAIN)
check(
    'dedicated bots do NOT get the internal correction pasted on',
    'if not bot and isinstance(out, dict):' in MAIN,
)
check(
    'if the task store cannot be read it stays quiet instead of warning at random',
    re.search(r'except Exception:\s*\n\s*return \"\"\s*# không đọc được kho việc', MAIN),
)


# --- 4. prompt: empty promises are banned on EVERY channel ---
blocks = {
    'web': channel_context.build_channel_block('dashboard', {'session_id': 's1'}),
    'telegram': channel_context.build_channel_block('telegram', {'chat_id': '42'}),
    'cli': channel_context.build_channel_block('cli', {}),
}
for channel, text in blocks.items():
    # The prompt has been English since 2026-11-15 with English sample promises; the rule says it
    # covers every language and form of address, and section 1's detector still catches em/anh/chị/tôi.
    check(
        f"{channel}: prompt bans 'I'll report as soon as I have the result'",
        "I'll report as soon as I have the result" in text
        and 'DO NOT PROMISE WHAT YOU CANNOT DO' in text,
    )
    check(
        f'{channel}: prompt says the rule covers EVERY form of address',
        'in any language and any form of address' in text,
    )
    check(
        f'{channel}: prompt requires relaying the tool result when orchestration is off',
        'says orchestration is OFF' in text,
    )
check(
    'web: prompt says the server checks promises itself',
    'the server paste a correction line' in blocks['web'],
)


# --- 5. naota-task plugin: the orchestration gate must be RIGHT ---
PLUGIN = read(SYSTEM, 'plugins', 'naota-task', 'plugin.py')
check(
    'the wrong gate `not view.get("orchestration")` is gone (the string \'off\' is always truthy)',
    'not view.get("orchestration")' not in PLUGIN,
)
check("the new gate compares with 'auto'", '== "auto"' in PLUGIN)
check(
    "op=add only promises 'kết quả tự về' when orchestration REALLY runs",
    re.search(r'if _dieu_phoi_chay\(muc\):\s*\n\s*ra\.append\(\"Việc chạy nền', PLUGIN) is not None,
)
check('op=add warns when orchestration is off', '_CANH_BAO_DIEU_PHOI.format(muc=muc)' in PLUGIN)
check(
    'the warning tells the model not to promise the work is running',
    'đừng hứa là việc đang chạy' in PLUGIN,
)


# --- 6. dashboard: the status strip ---
HTML = read(DASHBOARD, 'index.html')
STRIP = read(DASHBOARD, 'background-strip.js')
APPJS = read(DASHBOARD, 'app.js')
CONSOLE = read(DASHBOARD, 'console.js')
CSS = read(DASHBOARD, 'style.css')
# The strip's Vietnamese sentences moved into the i18n dictionary and the .js only calls keys,
# so both halves are checked: the strip calls the right key, and that key in vi.json says it.
VI = json.loads(read(DASHBOARD, 'i18n', 'vi.json'))

check(
    'index.html has the background strip slot, hidden by default',
    'id="bgStrip"' in HTML and re.search(r'id="bgStrip"[^>]*hidden', HTML) is not None,
)
check(
    'index.html loads background-strip.js AFTER app.js',
    HTML.index('background-strip.js') > HTML.index('app.js?v='),
)
# The strip sits in the header status line on every page, so the chat page no longer borrows it.
check(
    'the strip sits in the top status line, visible on every page',
    re.search(r'id="statusLine"[\s\S]{0,300}id="bgStrip"', HTML) is not None
    and '"bgStrip"' not in CONSOLE,
)
strip_pins = [
    ('the strip asks /background with brain + chat_id', ["'/background?brain='", 'chat_id=']),
    ('the strip uses the web: prefix just as _notify_owner expects', ["'web:' + session"]),
    ('the strip hides fully when there is no work', ['return clearStrip();', 'box.hidden = true']),
    (
        'the strip also hides when only work waiting for its time is left (level idle)',
        [
            "const visibleLevel = level === 'run' || level === 'stall';",
            '!items.length || !visibleLevel',
        ],
    ),
    (
        'the strip draws only the work behind that level, not the whole queue',
        ["isRun ? item.status === 'running' : !!item.stalled"],
    ),
    ('the strip has a chip ceiling', ['MAX_CHIP']),
    (
        'the deciding part is a pure function, testable in node (tests/js/test_dai_viec_nen.js)',
        ['module.exports = { quyetDinh: quyetDinh'],
    ),
]
for label, needles in strip_pins:
    check(label, all(n in STRIP for n in needles))
check(
    'the strip says plainly when work will NOT run by itself',
    'bgs.dau_stall' in STRIP
    and 'KHÔNG tự chạy' in VI.get('bgs.dau_stall', '')
    and 'bgs.warn_xep_hang' in STRIP
    and 'AI tự vận hành' in VI.get('bgs.warn_xep_hang', ''),
)
check(
    'the strip does not redraw the DOM when nothing changed (less flicker)',
    'lastKey' in STRIP and 'if (stateKey === lastKey) return refreshAges();' in STRIP,
)
check(
    'app.js refreshes the strip when a turn ends and when background work reports',
    APPJS.count('window.NaotaBackground.refresh()') >= 2,
)
check(
    'app.js clears the strip when switching or opening another conversation',
    APPJS.count('window.NaotaBackground.reset()') >= 2,
)
check('CSS has the two tones run/stall', '.bg-run' in CSS and '.bg-stall' in CSS)


if fails:
    raise SystemExit(f'\nFAIL - test_viec_nen_hien_ra: {len(fails)} lỗi')
print('\nOK - test_viec_nen_hien_ra: tất cả pass')
