"""Giữ giao diện sau đợt gộp ba trang Tổng quan, Cài đặt và Cập nhật.

Chạy riêng: python tests/run.py settings_consolidation

Chỉ đọc mã nguồn dashboard (console.js, console.css, style.css, mobile-chat.js), không chạy
server.
"""

from _paths import ROOT  # noqa: E402
import re

DASHBOARD = ROOT / 'dashboard'


def source(name):
    return (DASHBOARD / name).read_text(encoding='utf-8')


CONSOLE = source('console.js')
CONSOLE_CSS = source('console.css')
STYLE = source('style.css')
MOBILE = source('mobile-chat.js')

failed = []


def check(label, ok):
    print(f'{"PASS" if ok else "FAIL"}: {label}')
    if not ok:
        failed.append(label)


def between(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


rail_items = between(CONSOLE, 'const RAIL_ITEMS = [', '];')
# VIEW_META giờ được dựng từ một danh sách id (nhãn đọc từ từ điển i18n), không còn là một object
# viết tay từng trang. Điều cần giữ, không còn trang Tổng quan, vẫn kiểm được trên danh sách id đó.
view_ids = between(CONSOLE, 'const VIEW_META = Object.fromEntries(', ']));')
page_router = between(CONSOLE, 'async function renderPage(', 'function renderStudioPage(')
OVERVIEW = r"""['"]overview['"]"""

check('rail không còn tab Tổng quan', not re.search(OVERVIEW, rail_items))
check('metadata không còn trang Tổng quan', not re.search(OVERVIEW, view_ids))
check('router không còn render Tổng quan', not re.search(r'\w+ === ' + OVERVIEW, page_router))
boot_code = CONSOLE.split('function boot()', 1)[1]
# Mở app là vào màn Naota, ở mọi cỡ màn hình. Từng có bản cho chế độ nhẹ và điện thoại tự chuyển
# sang Trò chuyện, nhưng dùng thật thì khó theo (mỗi lần tải lại rơi vào một trang khác) nên đã
# bỏ. Không còn chỗ nào dẫn về trang Tổng quan cũ.
starts_home = re.search(r"""active: ['"]home['"]""", CONSOLE) is not None
jumps_to_chat = re.search(r"""navigateTo\(['"]chat['"]\)""", boot_code) is not None
goes_overview = re.search(r'navigateTo\(' + OVERVIEW + r'\)', CONSOLE) is not None
check(
    'mở app là vào màn Naota, không tự nhảy trang khác',
    starts_home and not jumps_to_chat and not goes_overview,
)
# Thứ cần giữ là link #open=... vẫn được xử lý sau khi vào màn Naota, không phải tên hàm nó gọi.
# Hiện nó gọi openVaultPath: file sửa được thì mở luôn trình sửa, còn thư mục thì sang trang Tệp
# tin. Trước kia mọi thứ đều rơi vào thư mục, nên cùng một file .html bấm trong chat thì sửa
# được, mở bằng tab mới thì không.
DEEP_LINK = (
    r'const (\w+) = /\^#open=\(\.\+\)\$/\.exec\(\w+\);\s*'
    r'if \(\1\) openVaultPath\(decodeURIComponent\(\1\[1\]\)\)'
)
check(
    'deep-link file vẫn được ưu tiên sau khi vào Naota', re.search(DEEP_LINK, boot_code) is not None
)
# Tìm "wireUpdateManager(el" mà không kèm dấu đóng ngoặc: cái cần biết là trang Cập nhật có dùng
# bộ máy đó, không phải số tham số. Nếu khoá cả dấu ")" thì chỉ thêm một tham số là test báo đỏ dù
# không có gì hỏng, đúng như lần nút "Kiểm tra lại" cần thêm hàm tải lại danh sách.
check(
    'Cập nhật sở hữu khung kiểm tra phiên bản',
    'id="updVerUpdate"' in CONSOLE and 'wireUpdateManager(el' in CONSOLE,
)
check(
    'Nhật ký không còn chỉ người dùng sang Tổng quan',
    'Cập nhật ở mục <b>Tổng quan</b>' not in CONSOLE,
)
check(
    'Cài đặt có khung đọc giới hạn chiều rộng',
    '.settings-page { width: min(100%, 960px)' in CONSOLE_CSS,
)
check('Cài đặt chung có nhóm gập mở', CONSOLE.count('class="settings-group"') >= 3)
check('Trạng thái hệ thống đã vào Cài đặt', 'class="settings-status-grid"' in CONSOLE)
check(
    'Cài đặt có lối tắt Models và Kênh',
    all(f'data-settings-go="{target}"' in CONSOLE for target in ('models', 'channels')),
)
# Khối cài đặt nhanh xếp thành một cột. Lưới hai cột cũ làm ô ngắn bị ô dài bên cạnh kéo cao theo
# (thẻ giọng nói khoảng 1200px đứng cạnh thẻ ảnh đại diện khoảng 150px), để lại một khoảng trống
# gần bằng cả màn hình.
two_columns = re.search(r'\.settings-page \.quick-set-body \{[^}]*grid-template-columns', STYLE)
check(
    'quick settings xếp một cột, không còn lưới hai cột',
    '.settings-page .quick-set-body' in STYLE and two_columns is None,
)
narrow_stack = re.search(
    r'@media \(max-width: 700px\) \{\s*\.qs-field \{[^}]*flex-direction: column', STYLE
)
check('hàng nhãn + ô chọn xoay thành cột ở màn hẹp', narrow_stack is not None)
check(
    'mobile không kéo nút cài đặt cũ vào drawer',
    re.search(r'getElementById\(\s*["\']settingsBtn["\']', MOBILE) is None,
)

if failed:
    raise SystemExit(f'\nFAIL - test_settings_consolidation: {len(failed)} lỗi')
print('\nOK - test_settings_consolidation: tất cả pass')
