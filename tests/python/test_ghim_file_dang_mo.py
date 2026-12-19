"""Regression: file đang mở trong trình sửa tự trở thành đầu vào của cuộc trò chuyện.

Giống Obsidian/Claudian: bấm vào một file .md thì file đó được ghim lên khung chat, bấm file khác
thì nó thế chỗ. Ghim không giống đính kèm ở hai chỗ mà lần sửa code sau rất dễ làm vỡ:
  1. Chỉ giữ MỘT ghim: vẽ lại là thay thế, không cộng thêm.
  2. Gửi xong, clearAttachments() KHÔNG được dọn ghim. Đính kèm chỉ dùng cho một lượt, còn ghim là
     ngữ cảnh nền suốt cuộc trò chuyện.

Chạy:
    .venv/Scripts/python.exe tests/python/test_ghim_file_dang_mo.py
"""

import re

from _paths import ROOT, SERVER  # noqa: E402,F401  - đưa server/ vào sys.path


def read(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


APP = read('dashboard', 'app.js')
CONSOLE = read('dashboard', 'console.js')
STYLE = read('dashboard', 'style.css')
MAIN = read('server', 'main.py')
CLAUDE_MD = read('CLAUDE.md')
DOC05 = read('docs', '05-quan-ly-tep-tin.md')
DOC02 = read('docs', '02-tro-chuyen-va-giong-noi.md')

errors = []


def check(name: str, condition: bool) -> None:
    print(f"{'PASS' if condition else 'FAIL'}: {name}")
    if not condition:
        errors.append(name)


def between(text, start, stop):
    """Phần chữ nằm sau `start` lần đầu và trước `stop` lần đầu kế tiếp."""
    return text.split(start, 1)[1].split(stop, 1)[0]


def found(pattern, text, flags=0):
    return re.search(pattern, text, flags) is not None


# === Server: /files/read trả về đường dẫn thật ===
# Phía trình duyệt không tự ghép được: `path` đi theo trần duyệt, còn engine cần đường dẫn của hệ
# thống, và hai thứ này lệch nhau khi trần cao hơn gốc brain.
files_read = between(MAIN, 'def files_read(', '\n@app.')
check("/files/read có thêm khoá 'abs' trong câu trả", '"abs": str(target)' in files_read)


# === app.js: giữ trạng thái ghim ===
check(
    'ghim có biến riêng pinnedNote, không gộp vào pendingAttachments',
    found(r'^let pinnedDoc = null;', APP, re.M),
)
check(
    'console.js gọi được qua API NaotaPin',
    'window.NaotaPin = NaotaPin;' in APP
    and found(r'const NaotaPin = \{[\s\S]*?get\(\)[\s\S]*?set\(noteEl\)[\s\S]*?clear\(\)', APP),
)

# Một ghim duy nhất: set() gán thẳng, không đẩy thêm vào mảng.
pin_set = between(APP, 'set(noteEl) {', 'clear()')
check(
    'set() ghi đè (chỉ một ghim), không dùng push',
    'pinnedDoc = {' in pin_set and '.push(' not in pin_set,
)

# Khi chỉ có ghim mà chưa đính kèm gì, thanh chip vẫn phải mở ra. Thiếu vế này thì .attach-bar
# không có .has-items, cao bằng 0, và ghim biến mất khỏi mắt.
check(
    'chỉ có ghim thì thanh chip vẫn mở ra',
    "attachBar.classList.toggle(\n\t\t'has-items',\n\t\tqueuedFiles.length > 0 || !!pinnedDoc"
    in APP,
)
check('chip ghim được vẽ với class .pinned của riêng nó', "'attach-chip pinned'" in APP)
check(
    'chip ghim có nút bỏ ghim của riêng nó',
    'data-unpin="1"' in APP and 'if (node.dataset.unpin) NaotaPin.clear();' in APP,
)

# === Bấm chip là quay lại sửa file ===
# Khi trình sửa đã đóng, chip là đường quay lại duy nhất. Không có nó thì phải lục lại file trong
# cây vault, đúng việc mà ghim được làm ra để tránh.
chips = between(APP, 'function drawChips()', '\n}')
check(
    'chip ghim bấm được, cả bằng bàn phím (role và tabIndex)',
    "chipEl.setAttribute('role', 'button')" in chips and 'chipEl.tabIndex = 0' in chips,
)
check('bấm chip thì file được mở lại', 'reopenPinnedDoc()' in chips)
check('bấm nút X chỉ bỏ ghim, không mở lại file', "ev.target.closest('.chip-x')) return;" in chips)
check('phím Enter hoặc Space cũng mở lại được', "ev.key !== 'Enter' && ev.key !== ' '" in chips)
check('chip có hình cây bút để thấy ngay là bấm được', 'chip-edit' in chips)

reopen = between(APP, 'function reopenPinnedDoc()', '\n}')
check(
    'mở lại thì dùng trình sửa đính sẵn',
    'window.NaotaOpenNoteAt(relPath, pinnedDoc.name)' in reopen,
)
check(
    'màn hình hẹp hoặc console chưa nạp thì dùng khung sửa bung giữa màn',
    'window.NaotaEditFile(relPath)' in reopen and 'window.NaotaOpenFiles(relPath)' in reopen,
)
check(
    'mở lại theo rel (đường dẫn theo trần), không theo abs của máy',
    'pinnedDoc.rel' in reopen and 'pinnedDoc.abs' not in reopen,
)

# Gửi xong vẫn còn ghim: clearAttachments chỉ dọn pendingAttachments.
check(
    'clearAttachments() để yên ghim',
    'pinnedDoc' not in between(APP, 'function dropAttachments()', '\n}'),
)

# Khối ngữ cảnh đứng trước câu người dùng gõ và mang đường dẫn thật. Phần bọc nằm ở wrapContext,
# dùng chung với file dán vào giữa cuộc gọi Live.
send = between(APP, 'function sendMessage(', '\nfunction ')
wrap = between(APP, 'function wrapContext(', '\nfunction ')
check('sendMessage bọc tin nhắn qua wrapContext', 'outgoing = wrapContext(outgoing,' in send)
check(
    'tin gửi đi có khối FILE ĐANG MỞ',
    '[FILE ĐANG MỞ trong trình sửa của Naota: ${pinnedDoc.abs}' in wrap,
)
check(
    'khối ghim nằm trước, câu người dùng gõ nối ở sau cùng',
    found(
        r'const pinHeader = `\[FILE ĐANG MỞ[\s\S]{0,900}?'
        r'outgoing = `\$\{pinHeader\}\$\{pinRule\}\\n\\n\$\{outgoing\}`;',
        wrap,
    ),
)
check(
    'bong bóng chat chỉ hiện câu gốc, không lẫn khối ghim', 'appendUserMessage(note, files)' in send
)

# Bấm F5 vẫn còn ghim, cùng lý do với việc khôi phục hội thoại.
check('ghim được lưu vào localStorage', "const PINNED_NOTE_KEY = 'naota.pinnedNote'" in APP)
check('lúc khởi động ghim được khôi phục', 'restorePinState();' in APP)
check('khôi phục thì bỏ ghim thuộc brain khác', 'prog.brain === currentBrainPath()' in APP)


# === console.js: trình sửa nối với ghim ===
open_note = between(CONSOLE, 'async function openNote(', '\n\tfunction ')
# Nhóm 1 là câu trả của server, nhóm 2 là mục trên cây; tên biến lấy theo code.
pin_call = re.search(
    r'window\.NaotaPin\.set\(\{ name: (\w+)\.name \|\| (\w+)\.name \|\| rel, rel, abs: \1\.abs \}\)',
    open_note,
)
check('openNote ghim luôn file vừa mở', pin_call is not None)
check(
    'abs của ghim lấy từ server, không tự ghép đường dẫn',
    pin_call is not None
    and found(r'\b%s = await \w+\.json\(' % pin_call.group(1), open_note)
    and '_vtHome +' not in open_note,
)

# Cửa mở lại của console.js nhận đường dẫn THEO TRẦN DUYỆT, đúng dạng ghim đang giữ. Nếu đi qua
# NaotaOpenNote thì tiền tố trần bị ghép thêm lần nữa, và file mở trượt khi trần cao hơn gốc brain.
head = re.search(r'window\.NaotaOpenNoteAt = function \((\w+), (\w+)\) \{', CONSOLE)
check('console.js có cửa NaotaOpenNoteAt cho chip ghim', head is not None)
open_at = CONSOLE[head.end() :].split('\n\t\t};', 1)[0]
rel_name = head.group(1)  # tham số đường dẫn theo trần, tên gì cũng được
check(
    'màn hình hẹp thì trả false để bên gọi tự xoay xở', 'if (isNarrow()) return false;' in open_at
)
same_file = '_neOpenRel === ' + rel_name
check(
    'file đã mở sẵn thì không nạp lại, giữ phần đang gõ dở',
    same_file in open_at and 'openNote(' + rel_name in open_at.split(same_file, 1)[1],
)
check(
    'mở lại ở trang Trò chuyện thì trình sửa thế chỗ khung chat', '_borrowNoteEditor();' in open_at
)
check('openNote ghi nhớ file đang mở để so sánh', '_neOpenRel = rel' in CONSOLE)
check('đóng trình sửa thì xoá nhớ file đang mở', found(r"""_neOpenRel = (''|"");""", CONSOLE))

check(
    'chuyển brain thì bỏ ghim vì file thuộc brain cũ',
    found(r'_vtCache\.clear\(\);[\s\S]{0,400}?window\.NaotaPin\.clear\(\)', CONSOLE),
)
delete_fn = between(CONSOLE, 'async function _neDeleteCur(', '\n\tfunction ')
deleted = re.match(r'(\w+)', delete_fn).group(1)  # tham số đầu: đường dẫn bị xoá
check(
    'xoá đúng file đang ghim thì bỏ ghim',
    found(r'if \((\w+) && \1\.rel === %s\) window\.NaotaPin\.clear\(\)' % deleted, delete_fn),
)


# === Giao diện và tài liệu ===
check('chip ghim có kiểu riêng, nhìn khác đính kèm', '.attach-chip.pinned {' in STYLE)
check(
    'chip ghim trông bấm được: con trỏ bàn tay, viền nổi khi rê chuột',
    all(
        rule in STYLE
        for rule in (
            '.attach-chip.pinned { cursor: pointer; }',
            '.attach-chip.pinned:hover {',
            '.attach-chip.pinned .chip-edit {',
        )
    ),
)
check(
    'system prompt dạy Naota cách xử lý khối FILE ĐANG MỞ',
    '## The open file (the FILE ĐANG MỞ block)' in CLAUDE_MD
    and 'write straight into this file' in CLAUDE_MD,
)
check('tài liệu Quản lý tệp tin có nói về ghim', 'đang mở - bấm để sửa tiếp' in DOC05)
check(
    'tài liệu Quản lý tệp tin chỉ cách bấm thẻ để sửa tiếp',
    'Bấm vào thẻ là quay lại sửa file đó' in DOC05,
)
check('tài liệu Trò chuyện nói ghim còn nguyên sau khi gửi', 'không mất sau khi gửi' in DOC02)
check('tài liệu Trò chuyện nói thẻ ghim là đường về trình sửa', 'lối quay lại' in DOC02)


if errors:
    raise SystemExit(f'\nFAIL - test_ghim_file_dang_mo: {len(errors)} lỗi')
print('\nOK - test_ghim_file_dang_mo: tất cả pass')
