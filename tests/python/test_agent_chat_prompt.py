"""Chatting with an assistant on the Team page: the system prompt is the assistant's own prompt,
not Naota's.

    python tests/run.py agent_chat_prompt

No engine runs. Two pure functions in main.py are checked directly, and a source read makes sure
the turn dispatcher branches on the persona at every place it picks a prompt.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile

# Both folders are temporary, so the real brains/ is never touched.
os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agchat-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-agchat-brains-')

import main  # noqa: E402
import agent_lessons  # noqa: E402

fails = []


def check(name, cond):
    print(f'{"ok  " if cond else "FAIL"} {name}')
    if not cond:
        fails.append(name)


AGENT = 'nguoi-viet'
LESSON = 'when: viết bài cho chủ | do: giữ câu ngắn | evidence: chủ cắt câu dài thành hai'

agents_dir = main._agents_dir('brain')
agents_dir.mkdir(parents=True, exist_ok=True)
(agents_dir / f'{AGENT}.md').write_text(
    '---\nname: Người viết\nrole: viết bài\nskills: [viet-email]\n---\nViết súc tích.\n',
    encoding='utf-8',
)


def has_all(text, *parts):
    return all(part in text for part in parts)


prompt = main._agent_chat_prompt('brain', AGENT)
check(
    'prompt la cua tro ly',
    has_all(prompt, 'Bạn là agent **Người viết**', 'Viết súc tích.', 'NAOTA_LESSON'),
)
check('prompt noi ro dang chat truc tiep', 'talking directly with your owner' in prompt)
check(
    'prompt KHONG keo CLAUDE.md cua Naota',
    not any(marker in prompt for marker in ('SWAPPABLE BRAIN', '# === LỚP AGENTIC')),
)
# A "Biên tập viên" agent once refused to push a file to Drive as "out of scope", then MADE UP a
# hand-off to an agent "dang_tai" and promised to report back. The agent prompt must say the role
# is expertise, not a tool fence; no invented hand-offs; no promises to report later.
check(
    'prompt agent noi ro co TOAN BO tool qua hub (khong tu choi viec ngoai vai)',
    has_all(prompt, 'naota_run_tool', 'naota_task', 'naota_connections', 'không phải hàng rào'),
)
check("prompt agent cam bia 'da giao cho agent khac'", 'không bịa tên agent' in prompt)
check(
    "prompt agent cam hen 'co ket qua em bao lai'",
    has_all(prompt, 'báo lại', 'KẾT THÚC khi bạn nói xong'),
)
missing_label = 'tro ly khong co -> FileNotFoundError'
try:
    main._agent_chat_prompt('brain', 'khong-co')
except FileNotFoundError:
    check(missing_label, True)
else:
    check(missing_label, False)

cleaned = main._ket_luot_agent('brain', AGENT, 'viết giúp', f'Bài đây.\nNAOTA_LESSON: {LESSON}')
check('ket luot boc NAOTA_LESSON', cleaned.strip() == 'Bài đây.')

# T3 part L (design 8.1): a private-chat lesson goes to the lesson store under scope
# dm:<agent_key>, no longer into MEMORY.md.
agent_key = main._dm_agent_key('brain', AGENT)
stored = []
if agent_key:
    rows = agent_lessons.lessons(main._resonance_store(), agent_key, scope=f'dm:{agent_key}')
    stored = [row['text'] for row in rows]
check('bai hoc vao kho bai hoc pham vi chat rieng cua tro ly', bool(agent_key) and LESSON in stored)
run_logs = sorted((main._brain_memory_dir('brain') / 'agents' / AGENT / 'runs').glob('*.md'))
check(
    'nhat ky run cua agent co dong',
    run_logs and 'viết giúp' in run_logs[0].read_text(encoding='utf-8'),
)

# Source guard: _do_turn branches on the persona wherever it picks a prompt.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
turn_code = main_source[
    main_source.index('class _TurnFrames:') : main_source.index('async def run_turn(')
]
check(
    '_do_turn doc persona tu phien',
    't.persona = workflow_chat.persona_cua_phien(t.row)' in turn_code,
)
check(
    '_legacy_system_prompt dung prompt tro ly',
    '_agent_chat_prompt(self.brain, slug, conv_sid=self.sid, skill_served=skill_served)'
    in turn_code,
)
SUBSCRIPTION_SKIP = (
    r'def subscription_prompt\(.*?\):\s*\"\"\".*?\"\"\"\s*if self\.persona:'
    r'\s*return self\.legacy_prompt\(\), None'
)
check(
    '_subscription_system_prompt bo qua nen ngu canh khi co persona',
    re.search(SUBSCRIPTION_SKIP, turn_code, re.S) is not None,
)
check(
    'nhanh phase8 API khong dung plan khi co persona',
    'action == "use" and not t.persona' in turn_code,
)
# The call passes `react_out` too (the emoji the assistant puts on the owner's message).
END_OF_TURN_CALL = '_ket_luot_agent(t.brain, t.persona[1], t.message, t.answer, conv_sid=t.sid,'
check('cuoi luot goi _ket_luot_agent', END_OF_TURN_CALL in turn_code)

# Fix round 1, item 1: the chat bubble must NOT show the NAOTA_LESSON line. Every engine branch
# has already sent the RAW "response" frame before _ket_luot_agent, so once the text is cleaned
# another "response" frame has to follow to make the browser redraw it (app.js: a frame with
# data.type === "response" replaces the bubble's content with data.content).
RESEND = (
    r'_ket_luot_agent\(t\.brain, t\.persona\[1\], t\.message, t\.answer, conv_sid=t\.sid,[^)]*\)'
    r'(.{0,1600}?)\"type\": \"response\"(.{0,200}?)\}\)'
)
resend = re.search(RESEND, turn_code, re.S)
check(
    'sau _ket_luot_agent co gui lai khung response de xoa NAOTA_LESSON tren bong bong',
    resend is not None,
)
# Fix round 2: the resent frame MUST carry "tts": False. Otherwise app.js calls voice.speak() a
# second time and reads it all again, because t.spoke is set only by the "stream" branch and not
# by the fallback speak() at the end of the "response" branch for read-once engines.
check(
    'khung gui lai co tts:false de khong doc lai lan hai',
    resend is not None and '"tts": False' in resend.group(2),
)

# Fix round 1, item 2: the "api" engine's canary cascade (Phase 9 write path, orchestrator,
# readonly, Fast Path) must NOT run when there is a persona; it would answer with its own prompt
# and drop the assistant's prompt for that turn. With a persona the whole cascade falls through
# to the final Phase 8 API/OAuth branch, which already knows about personas.
cascade = re.search(
    r'async def _turn_lane_api\(t\):(.*?)await _api_full_turn\(t\)', turn_code, re.S
)
cascade_body = cascade.group(1) if cascade else ''
check(
    'cascade api-key ton tai va bi gate boi not _persona',
    cascade is not None
    and has_all(
        cascade_body,
        'and not t.persona',
        'canaries and await _api_write_gate(t)',
        'canaries and await _api_read_gate(',
    ),
)

print('\nFAIL:' if fails else '\nOK - agent_chat_prompt', fails or '')
sys.exit(1 if fails else 0)
