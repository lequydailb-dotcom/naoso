"""A conversation's title comes from what was asked, not from the attachment instructions block.

    python tests/python/test_dat_ten_hoi_thoai.py

Plain script: no pytest, no network, no database (pure function under test).

The reported defect: in the History list every conversation with an attached file carried the
same name, "[File đính kèm để ĐỌC (đườn…", so they could not be told apart. The title was the
first 48 characters of the raw message, and when a file is attached the dashboard (app.js) puts a
long instructions block IN FRONT of the question.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import sys

from sessions import TITLE_MAX, title_from_message as title_of

failures = []


def check(label, passed, detail=''):
    note = '  [' + repr(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


READ_BLOCK_TAIL = (
    'Mặc định: chỉ đọc file rồi trả lời, KHÔNG tự lưu đi đâu.\n'
    'CHỈ khi user yêu cầu rõ (vd "lưu vào source", "ingest", "ghi vào second brain") thì mới: '
    'chuyển thành .md (ảnh thì đọc hiểu + mô tả) lưu vào Sources="/b/06 - Sources" '
    '(ảnh gốc chuyển vào Attachments="/b/attachments"), kèm frontmatter source.]'
)
DEFAULT_QUESTION = 'Hãy đọc (các) file trên và phản hồi / tóm tắt nội dung chính.'


def read_attachment_message(paths, question=''):
    """The exact text app.js builds for the 'attached to READ' case."""
    file_lines = ''.join('- ' + path + '\n' for path in paths)
    header = '[File đính kèm để ĐỌC (đường dẫn):\n' + file_lines
    return header + READ_BLOCK_TAIL + '\n\n' + (question or DEFAULT_QUESTION)


def check_title(label, message, expected):
    title = title_of(message)
    check(label, title == expected, title)


# Part 1: the reported case, a file plus a question -> the question wins.
reported = read_attachment_message(
    ['/data/state/.staging/naota-hoi-thao-mau_2.html'],
    'nhóm zalo cho cái này nên để là gì nhỉ, hiện tại anh đang để là nhóm học ai, '
    'có nên đổi thành câu lạc bộ ai không nhỉ?',
)
reported_title = title_of(reported)
check(
    "CANARY: a conversation with a file no longer gets the 'File đính kèm...' name",
    not reported_title.startswith('[File đính kèm'),
    reported_title,
)
check('the sentence the user typed is used', reported_title.startswith('nhóm zalo'), reported_title)
check(
    'no path leaks into the title',
    '/' not in reported_title and '.html' not in reported_title,
    reported_title,
)

# Part 2: no attachment -> the old behaviour stays.
plain = 'kiểm tra mcp workspace xem có chạy không'
check('an ordinary sentence is kept as is', title_of(plain) == plain)
repeated = 'a ' * 60
check('a long sentence is cut and ends with …', title_of(repeated).endswith('…'))
check(
    'after cutting it is not over the limit',
    len(title_of(repeated)) <= TITLE_MAX + 1,
    title_of(repeated),
)

# The cut must fall on a WORD boundary, never in the middle of a word.
long_question = 'Tìm record mới nhất hôm nay lúc mấy giờ và cho anh biết nội dung của nó luôn nhé'
long_title = title_of(long_question)
check(
    'cut at a word boundary, no half word at the end',
    long_title.rstrip('…').split()[-1] in long_question.split(),
    long_title,
)

# Part 3: attachment only, nothing typed -> the FILE NAME.
check_title(
    'one file -> its name',
    read_attachment_message(['/x/bao-cao-thang-6.pdf']),
    'bao-cao-thang-6.pdf',
)
check_title(
    'several files -> first name plus a count',
    read_attachment_message(['/x/a.png', '/x/b.png', '/x/c.png']),
    'a.png +2 file',
)
check_title(
    'a Windows path also gives the right name',
    read_attachment_message([r'C:\Users\Lan\bao-cao.xlsx']),
    'bao-cao.xlsx',
)

# Part 4: the second block shape (a skill command, with Sources= and Attachments=).
# This block closes RIGHT after the last path and carries two configured folders. Both used to
# break the title: it came out as "anh-san-pham.png]" or as "My +4 file" (the same in every chat).
skill_block = (
    '[File đính kèm (đường dẫn), Sources="/brains/My BJ/06 - Sources", '
    'Attachments="/brains/My BJ/attachments":\n- /tmp/anh-san-pham.png]\n\n'
)
check_title(
    'CANARY: the Sources/Attachments folders do NOT leak into the title',
    skill_block,
    'anh-san-pham.png',
)
with_command = skill_block.rstrip() + '/notes lưu giúp anh'
check(
    'with a skill command the command is used',
    title_of(with_command).startswith('/notes'),
    title_of(with_command),
)

# Part 5: the user's own square brackets are not stripped.
# People may open with "[gấp]"; stripping every leading [..] would drop the most important part.
check_title(
    "CANARY: the user's '[gấp] ...' is NOT stripped",
    '[gấp] xem giúp anh cái này với',
    '[gấp] xem giúp anh cái này với',
)
check(
    "CANARY: '[quan trọng] ...' is NOT stripped",
    title_of('[quan trọng] doanh thu hôm nay bao nhiêu').startswith('[quan trọng]'),
)

# Part 6: empty or junk input.
for blank in ('', '   ', '\n\n', None):
    check_title('input ' + repr(blank) + ' -> empty (no made-up title)', blank, '')
check_title(
    'attached but no readable file name -> still a generic title',
    '[File đính kèm để ĐỌC (đường dẫn):\nkhông có dòng file nào]\n\n',
    'File đính kèm',
)

# Part 7: short and multi-sentence input.
check('a very short sentence is kept', title_of('Ok?') == 'Ok?')
# No split on full stops: Vietnamese uses many, and the title would shrink to "Chào em".
two_sentences = 'Chào em. Hôm nay doanh thu bao nhiêu?'
check_title('CANARY: no cut at a full stop inside the text', two_sentences, two_sentences)
check_title(
    'several lines -> the first line',
    'làm giúp anh việc này\nchi tiết ở dưới\nnhiều lắm',
    'làm giúp anh việc này',
)

# Part 8: every title works as a label.
LABEL_SAMPLES = (
    reported,
    read_attachment_message(['/x/a.pdf']),
    'câu thường',
    skill_block,
    repeated,
)
for message in LABEL_SAMPLES:
    title = title_of(message)
    check('title has no line break: ' + repr(title[:20]), '\n' not in title, title)
    check('title is within the limit: ' + repr(title[:20]), len(title) <= TITLE_MAX + 1, title)

if failures:
    print('\nFAIL - test_dat_ten_hoi_thoai: %d failed: %s' % (len(failures), ', '.join(failures)))
    sys.exit(1)
print('\nOK - test_dat_ten_hoi_thoai: all passed')
