"""New Claude Code chats share one byte-identical system prompt, so the cache gets read, not rewritten.

    python tests/run.py stable_prompt_cache      (no network)

Observed in real use: a fresh Claude Code chat read about 9k tokens from the prompt cache but
WROTE 48-57k, roughly 30% of a day's usage. Naota's prompt reaches Claude Code through
`--append-system-prompt-file` and is cached as ONE block, so changing a single character rewrites
the whole thing. That block used to carry the clock (to the minute), today's token usage, the
dashboard session id and the most recent workflow run.

With `stable=True` (the Claude Code dashboard lane) those four move out of the system prompt into
`_turn_facts_header`, placed in front of the user message. Pinned here:
1. two chats with different session ids, times, usage and workflow runs get the SAME prompt;
2. the model still sees those facts, in the header;
3. every other lane (stable=False) keeps clock, usage, session id and last run in the prompt;
4. the Claude Code lane really asks for the stable prompt and adds the header.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

SANDBOX = Path(tempfile.mkdtemp(prefix='naota-stable-prompt-'))
ENV_FOLDERS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
)
for variable, leaf in ENV_FOLDERS:
    os.environ[variable] = str(SANDBOX / leaf)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_context  # noqa: E402
import context_compiler  # noqa: E402
import main  # noqa: E402
import usage_store  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


# The moving parts the prompt used to embed; each test step changes them.
moving = {
    'clock': 'Bây giờ là 09:01 Thứ Hai 02/11/2026.',
    'usage': 1000,
    'run': 'Lần chạy quy trình gần nhất: A lúc 09:00 02/11 (xong).',
}


def fake_usage_summary(*_args, **_kwargs):
    return {'today': {'total': {'in': moving['usage'], 'out': 50, 'turns': 3}}}


context_compiler.dong_ho = lambda now=None, lang='': moving['clock']
main._dong_lan_chay_gan_nhat = lambda brain: moving['run']
usage_store.summary = fake_usage_summary


def dashboard_prompt(session_id, stable):
    """The Claude Code dashboard lane's prompt: system prompt plus the dashboard channel block."""
    system_part = main.build_system_prompt('brain', session_id=session_id, stable=stable)
    channel_part = channel_context.build_channel_block(
        'dashboard',
        {'session_id': session_id},
        port=7777,
        brain_root='/brains/brain',
        session_in_turn=stable,
    )
    return system_part + channel_part


def first_difference(left, right):
    for index in range(min(len(left), len(right))):
        if left[index] != right[index]:
            return f'first diff at {index}: {left[index:index+60]!r} vs {right[index:index+60]!r}'
    return 'length'


# ---- 1. stable prompt does not move with chat, time, usage or run ----
morning = dashboard_prompt('sess-aaa111', True)
moving['clock'] = 'Bây giờ là 23:59 Chủ Nhật 08/11/2026.'
moving['usage'] = 987654
moving['run'] = 'Lần chạy quy trình gần nhất: B lúc 23:00 08/11 (lỗi).'
night = dashboard_prompt('sess-bbb222', True)
check(
    'stable prompt is byte-identical across two new chats',
    morning == night,
    first_difference(morning, night),
)
check(
    'no session id in the stable prompt',
    'sess-aaa111' not in morning and 'sess-bbb222' not in night,
)
check('no clock text in the stable prompt', '09:01' not in morning and '23:59' not in night)
check(
    'no usage block in the stable prompt',
    'MỨC DÙNG HÔM NAY' not in morning and '987,654' not in night,
)
check('no latest workflow run in the stable prompt', 'Lần chạy quy trình gần nhất' not in morning)
check(
    'the clock heading stays and points at the message header',
    all(marker in morning for marker in ('# === BÂY GIỜ ===', '[Giờ gửi tin này: ...]')),
)
session_rules = ('[Phiên chat: web:<id>]', '"chat_id":"web:<id>"', 'owner_chat: "web:<id>"')
check(
    'the chat_id rule now points at the session line',
    all(rule in morning for rule in session_rules),
)
clock_at = morning.index('# === BÂY GIỜ ===')
channel_at = morning.index('# === KÊNH HỘI THOẠI HIỆN TẠI')
check('the clock block still comes before the channel block', clock_at < channel_at)

# ---- 2. those facts now ride in the message header ----
moving['usage'] = 1234
opening = main._turn_facts_header('brain', 'sess-aaa111', 'vi', first=True)
check('header has the send time', opening.startswith('[Giờ gửi tin này:'), opening)
check(
    'header has the session id as web:<id>',
    '[Phiên chat: web:sess-aaa111]' in opening,
    opening,
)
check(
    'first turn header has the latest workflow run',
    'Lần chạy quy trình gần nhất: B' in opening,
    opening,
)
check("first turn header has today's usage", '1,234 token vào' in opening, opening)
resumed = main._turn_facts_header('brain', 'sess-aaa111', 'vi', first=False)
check(
    'resumed turn header keeps time and session id',
    '[Giờ gửi tin này:' in resumed and 'web:sess-aaa111' in resumed,
    resumed,
)
check(
    'resumed turn header drops run and usage',
    'Lần chạy' not in resumed and 'token vào' not in resumed,
    resumed,
)
check('header uses no em dash', '\u2014' not in opening)
english = main._turn_facts_header('brain', '', 'en')
check(
    'English header label follows the language',
    english.startswith('[This message was sent at'),
)

# ---- 3. lanes without stable=True keep everything in the prompt ----
other_lane = dashboard_prompt('sess-ccc333', False)
check('default prompt still has the clock', moving['clock'] in other_lane)
check('default prompt still has the usage block', 'MỨC DÙNG HÔM NAY' in other_lane)
check(
    'default prompt still has the latest workflow run',
    'Lần chạy quy trình gần nhất: B' in other_lane,
)
check(
    'default channel block still names the session id',
    'Current chat session id: `sess-ccc333`' in other_lane and 'web:sess-ccc333' in other_lane,
)

# ---- 4. the Claude Code lane in main.py is wired to it ----
main_source = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
stable_call = '"cli", cli.model or t.mcfg.get("claude_model") or "mặc định", t.kind, stable=stable)'
check('Claude Code lane asks for the stable prompt', stable_call in main_source)
header_call = '_turn_facts_header(t.brain, t.sid or "", t.lang.lang, first=not cli.session_id)'
check('Claude Code lane prefixes the turn facts header', header_call in main_source)
check('agent DMs keep their own prompt', 'stable = not t.persona' in main_source)
other_engines = ('codex', 'grok-cli', 'antigravity-cli')
check(
    'Codex, Grok and Antigravity lanes are untouched',
    all(f't.subscription_prompt("{engine}"' in main_source for engine in other_engines)
    and main_source.count('t.kind, stable=stable)') == 2,
)

print()
if failures:
    print(f'FAIL: {len(failures)} check(s)')
    sys.exit(1)
print('All checks passed.')
