"""Context blocks the dashboard adds on its own must never show where the owner reads.

Run with `python tests/run.py khoi_ngu_canh` (offline).

The bug: in a long chat, the conversation marks bar showed twenty identical lines, each one
starting "[FILE ĐANG MỞ trong trình sửa của Naota: ...", so no message could be told from
another. Only the last line, the message just typed, was readable.

That "only the last one" detail points straight at the cause. While typing, app.js builds the
bubble from the clean text and adds the context block only to the copy it SENDS. Reopening an
old chat (F5, or a click in History) builds bubbles from the text the SERVER stored, which
already has the block. The "open file" block is sent again on EVERY turn, so the longer the
chat, the more clutter.

One bug on two layers, and the second is a REPEAT:

1. **Dashboard**: the bubble, the marks bar and the resend / edit buttons, which all read the
   same `dataset.text`.
2. **Server**: the chat title. `title_from_message` had been fixed for exactly this with the
   "File đính kèm" block, but the "FILE ĐANG MỞ" block came later and slipped through another
   way. Pinning is far more common than attaching, because it is resent each turn.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import re
import shutil
import subprocess
import sys

import sessions  # noqa: E402

failures = []


def check(name, cond, detail=''):
    note = ('  [' + str(detail) + ']') if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


# The two blocks app.js adds, as it writes them (shortened from dashboard/app.js).
OPEN_FILE_BLOCK = (
    '[FILE ĐANG MỞ trong trình sửa của Naota: /home/user/brain/Wiki/checkout.md\n'
    'Đây là file người dùng ĐANG LÀM VIỆC TRÊN ĐÓ - coi như đầu vào của cuộc trò chuyện '
    'này. Đọc nó trước khi trả lời.]\n\n'
)
ATTACHMENT_BLOCK = (
    '[File đính kèm để ĐỌC (đường dẫn):\n- /home/user/brain/sources/bao-gia.pdf\n'
    'Mặc định: chỉ đọc file rồi trả lời, KHÔNG tự lưu đi đâu.]\n\n'
)
# Built by chat-slash.js when the owner types a "/" command.
SKILL_BLOCK = (
    '[SKILL: viet-bai-trang-chu-igaming\n'
    'Người dùng có nhắc tên skill này trong câu. Dùng nó nếu phù hợp, còn lại cứ làm '
    'đúng yêu cầu bên dưới.]\n\n'
)
AUTO_PROMPT = 'Hãy đọc (các) file trên và phản hồi / tóm tắt nội dung chính.'
OWNER_QUESTION = 'kiểm tra bên webcake xem liệu có thể là 2 trang checkout không'
SKILL_REQUEST = (
    'vậy hãy tạo cho tôi 1 workflow riêng. Skill viet-bai-trang-chu-igaming sẽ là skill chính.'
)
APP_JS = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')


def top_level_function(source, header):
    """The text of one top-level JS function, from `header` up to the next `function`."""
    body = source[source.index(header) :]
    return body[: body.index('\nfunction ', 1)]


def chat_titles():
    title = sessions.title_from_message
    check(
        'CANARY: ghim file + câu hỏi -> tên là CÂU HỎI, không phải khối ghim',
        title(OPEN_FILE_BLOCK + OWNER_QUESTION).startswith('kiểm tra bên webcake'),
        title(OPEN_FILE_BLOCK + OWNER_QUESTION),
    )
    stacked = OPEN_FILE_BLOCK + ATTACHMENT_BLOCK
    check(
        'hai khối lồng nhau vẫn bóc hết',
        title(stacked + 'tóm tắt giúp anh') == 'tóm tắt giúp anh',
        title(stacked + 'tóm tắt giúp anh'),
    )
    # The first fix broke here: both patterns were anchored with `^`, so with the pin block in
    # front the attachment pattern missed, and a "just send a file" chat lost its title instead
    # of being named after the file.
    check(
        'CANARY: ghim + chỉ gửi file (không gõ chữ) -> vẫn lấy được TÊN FILE',
        title(stacked + AUTO_PROMPT) == 'bao-gia.pdf',
        title(stacked + AUTO_PROMPT),
    )
    check(
        'không có khối nào thì giữ nguyên như cũ',
        title('doanh thu hôm nay bao nhiêu?') == 'doanh thu hôm nay bao nhiêu?',
    )
    check(
        'chỉ đính kèm (đường cũ) vẫn chạy y như trước',
        title(ATTACHMENT_BLOCK + 'đọc giúp em') == 'đọc giúp em',
    )
    check('tin rỗng -> tên rỗng, không nổ', title('') == '')
    for prefix in (OPEN_FILE_BLOCK, ATTACHMENT_BLOCK, stacked):
        titled = title(prefix + OWNER_QUESTION)
        check(
            'CANARY: KHÔNG có tên hội thoại nào bắt đầu bằng dấu ngoặc của khối',
            not titled.startswith('['),
            titled,
        )

    sessions_py = (SERVER / 'sessions.py').read_text(encoding='utf-8')
    check('có mẫu riêng cho khối ghim', '_KHOI_GHIM' in sessions_py)
    peel = sessions_py.split('def _peel_prefix_blocks')[1][:1600]
    titler = sessions_py.split('def title_from_message')[1][:1600]
    check(
        'CANARY: bóc LẶP chứ không phải count=1 một lần (hai khối lồng nhau)',
        'for _round in range(4):' in peel and '_peel_prefix_blocks(' in titler,
    )


def dashboard_source_contract():
    check('có hàm gỡ khối ngữ cảnh', 'function chuNguoiGo(' in APP_JS)
    # Strip at the ONE place that builds an owner bubble. Stripping at each caller means a
    # fourth caller added later forgets, the very trap the pin block fell into on the server.
    append = top_level_function(APP_JS, 'function appendUserMessage(')
    cleaned = re.search(r'(\w+) = chuNguoiGo\(\1\);', append)
    check(
        'CANARY: gỡ ngay đầu appendUserMessage - cửa duy nhất dựng bong bóng người dùng',
        cleaned is not None and cleaned.start() < append.index('dataset.text'),
    )
    check(
        'CANARY: dataset.text cũng sạch - thanh mốc, gửi lại, sửa câu hỏi đều đọc ké nó',
        cleaned is not None
        and re.search(r'\w+\.dataset\.text = ' + cleaned.group(1) + r'\b', append) is not None,
    )
    # veTinDaLuu rebuilds one stored message and returns its convo entry. Opening a chat and
    # scrolling up for older messages both use it, so checking it covers both paths.
    check(
        'lượt nạp hội thoại cũ ghi bản SẠCH vào convo (localStorage), không để lỗi sống qua F5',
        re.search(r"(\w+) = chuNguoiGo\(msg\.content \|\| ''\)", APP_JS) is not None
        and re.search(r"return \{\s*role: 'user',\s*text: cleanText,", APP_JS) is not None
        and "const cleanText = chuNguoiGo(msg.content || '');" in APP_JS,
    )
    check(
        'nhận cả hai loại khối',
        '[FILE ĐANG MỞ trong trình sửa của Naota:' in APP_JS
        and ('"[File đính kèm"' in APP_JS or "'[File đính kèm'" in APP_JS),
    )


def strip_with_node(samples):
    """Run the real chuNguoiGo from app.js over `samples` in node and return its outputs."""
    start = APP_JS.index('const CONTEXT_BLOCKS')
    stop = APP_JS.index('window.NaotaChuNguoiGo')
    script = (
        APP_JS[start:stop] + '\nconst ca = JSON.parse(process.argv[1]);'
        '\nconsole.log(JSON.stringify(ca.map(chuNguoiGo)));'
    )
    run = subprocess.run(
        ['node', '-e', script, json.dumps(samples)], capture_output=True, text=True, timeout=30
    )
    return json.loads(run.stdout)


def stripping_behaviour():
    # The real function when node is around; without node the source contract above suffices.
    if not shutil.which('node'):
        print('bỏ qua  chạy thật bằng node (máy này không có node)')
        return
    # The SKILL block: an older template put the owner's words in the middle of a machine
    # sentence and the server stored the result as the OWNER's message, so a reopened chat
    # showed a sentence they never typed. It is a context block now, and must be stripped
    # before the bubble is drawn.
    (
        pinned,
        pinned_and_attached,
        attached,
        plain,
        unclosed,
        own_brackets,
        empty,
        skill,
        pinned_and_skill,
    ) = strip_with_node(
        [
            OPEN_FILE_BLOCK + OWNER_QUESTION,
            OPEN_FILE_BLOCK + ATTACHMENT_BLOCK + 'tóm tắt giúp anh',
            ATTACHMENT_BLOCK + 'đọc giúp em',
            'chào em',
            '[FILE ĐANG MỞ trong trình sửa của Naota: a.md chưa đóng khối',
            '[ghi chú] nhớ mua sữa',
            '',
            SKILL_BLOCK + SKILL_REQUEST,
            OPEN_FILE_BLOCK + SKILL_BLOCK + 'viết tiếp giúp anh',
        ]
    )
    check('ghim -> còn đúng câu hỏi', pinned == OWNER_QUESTION, pinned)
    check(
        'ghim + đính kèm -> còn đúng câu hỏi',
        pinned_and_attached == 'tóm tắt giúp anh',
        pinned_and_attached,
    )
    check('chỉ đính kèm -> còn đúng câu hỏi', attached == 'đọc giúp em', attached)
    check('chữ sạch giữ NGUYÊN, không đụng vào', plain == 'chào em')
    # Fail open: with a broken block, showing too much beats cutting off the owner's question.
    check(
        'CANARY: khối thiếu chỗ kết -> KHÔNG cắt bừa',
        unclosed.startswith('[FILE ĐANG MỞ'),
        unclosed,
    )
    check(
        'CANARY: câu người dùng tự gõ mở bằng ngoặc vuông KHÔNG bị đụng',
        own_brackets == '[ghi chú] nhớ mua sữa',
        own_brackets,
    )
    check('rỗng -> rỗng', empty == '')
    check('khối SKILL -> còn đúng câu người dùng gõ', skill == SKILL_REQUEST, skill)
    check(
        'ghim + SKILL chồng nhau -> vẫn còn đúng câu hỏi',
        pinned_and_skill == 'viết tiếp giúp anh',
        pinned_and_skill,
    )


def marks_bar_reads_dataset_text():
    # The marks bar reads dataset.text, so it was fixed along with it; keep that path in place.
    marks_js = (ROOT / 'dashboard' / 'chat-marks.js').read_text(encoding='utf-8')
    check(
        'CANARY: thanh mốc vẫn lấy nhãn từ dataset.text (đường được sửa lây)',
        'dataset.text' in marks_js,
    )


chat_titles()
dashboard_source_contract()
stripping_behaviour()
marks_bar_reads_dataset_text()

print()
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test khoi_ngu_canh_lo_ra đã qua.')
