"""Team members keep it short, and the Team screen stays tidy on a phone.

    python tests/run.py team_ngan_gon_0358

The request: in a team, members answer briefly instead of laying things out at length, and the
phone layout of the Team section must be compact. The brevity rule lives in the note appended to
EVERY team turn (INTERNAL_GROUP_NOTE), so replies, planning, work and synthesis all receive it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ngan-gon-'))

import team_runner as TR  # noqa: E402

failures = []

EM_DASH = '\u2014'
EN_DASH = '\u2013'
PHONE_BLOCK_MARKER = '/* a calmer Team chat on a phone'


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if not cond and extra else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


# The rules every team turn is given.
group_note = '\n'.join(TR.INTERNAL_GROUP_NOTE)
check(
    'mọi lượt nhóm nhận luật NÓI NGẮN như nhắn tin',
    'NÓI NGẮN' in group_note and '1 đến 3 câu' in group_note,
)
banned_habits = ('không chào hỏi', 'không nhắc lại câu hỏi', 'không tiêu đề', 'không bảng')
check(
    'không chào hỏi, không nhắc lại câu hỏi, không tiêu đề, không bảng',
    all(phrase in group_note for phrase in banned_habits),
)
check(
    'sản phẩm dài ghi vào file, trong nhóm chỉ báo file và ý chính',
    'ghi vào file' in group_note and '1 đến 2 dòng chính' in group_note,
)
check(
    'khối điều khiển NAOTA_TEAM không bị luật độ dài cắt',
    'NAOTA_TEAM' in group_note and 'không tính vào độ dài' in group_note,
)
check('không em dash trong lời nhắc', EM_DASH not in group_note and EN_DASH not in group_note)
check('lượt làm việc có công cụ cũng trả lời NGẮN', 'Trả lời trong nhóm NGẮN' in TR.WORK_TOOLS_NOTE)

# The turn prompts themselves. Since 18/11/2026 the reply prompt is in English like the other
# model prompts (see docs/quy-uoc-dev.md).
runner_source = (SERVER / 'team_runner.py').read_text(encoding='utf-8')
check(
    'lượt trả lời tin của chủ: 1 đến 3 câu',
    'Answer briefly (1 to 3 sentences), in your own role in the team.' in runner_source,
)
check(
    'bước tổng hợp: kết quả cuối NGẮN, không kể lại từng bước',
    'thành một kết quả cuối NGẮN cho chủ nhóm' in runner_source
    and 'Không kể lại từng bước.' in runner_source,
)

# The phone stylesheet block.
stylesheet = (ROOT / 'dashboard' / 'console.css').read_text(encoding='utf-8')
block_start = stylesheet.find(PHONE_BLOCK_MARKER)
phone_css = stylesheet[block_start:]
check(
    'CSS điện thoại có mặt, trong khung 760px',
    block_start > 0 and '@media (max-width: 760px)' in phone_css[:400],
)
check(
    'đầu khung chat: nút biểu tượng không viền hộp',
    '.tm-chat-head .ws-btn.tm-icon, .tm-chat-head .tm-back { border-color: transparent;'
    in phone_css,
)
check(
    'tiêu đề trong tin cùng cỡ chữ, bảng cuộn ngang',
    '.tm-bubble h1' in phone_css and 'overflow-x: auto' in phone_css,
)
check(
    'ngăn bên: một cỡ chữ 16px, tiêu đề mục không viết hoa',
    '.tm-side .tm-qhead { font-size: 16px; text-transform: none;' in phone_css,
)
font_sizes = [int(px) for px in re.findall(r'font-size:\s*(\d+)px', phone_css)]
check('không chữ nào dưới 16px trong khối mới', font_sizes and min(font_sizes) >= 16, font_sizes)

print()
if failures:
    print('FAILED: ' + ', '.join(failures))
    sys.exit(1)
print('All passed')
