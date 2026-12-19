"""Bộ icon Lucide: không cho icon vô hình lọt qua, không cho emoji quay lại giao diện.

Test này canh mấy lỗi mà đọc code bằng mắt gần như không thấy:

1. Gõ sai tên icon: ic() trả về dấu hỏi và chỉ cảnh báo trong console. Trên máy
   thật lỗi này lọt rất dễ, nên mọi tên gọi trong nguồn đều phải có trong bộ icon
   đã vendor.

2. Emoji quay lại. Dashboard đã bỏ hết emoji để icon tự đổi màu theo tông SÁNG/TỐI
   và vẽ như nhau trên mọi máy. Chỉ một lần thêm "canh bao ..." kèm emoji cho nhanh
   là mất thành quả đó, nên test quét thẳng vào nguồn.

3. Gán chuỗi icon vào .textContent. Emoji qua textContent vẫn hiện đúng, nhưng icon
   là thẻ <svg>, nên người dùng đọc nguyên mã nguồn trên màn hình. Đây là cái bẫy
   riêng của đợt chuyển sang icon: đổi nội dung mà quên đổi textContent thành
   innerHTML. Người review rất khó thấy, nên phải quét bằng test.

4. Bind giá trị icon bằng x-text của Alpine. Cùng bẫy với (3) nhưng đi qua HTML:
   x-text đổ vào textContent, nên icon (chuỗi <svg> hay TÊN icon như "brain") đều
   hiện thành chữ trên tiêu đề. Đây là đường lọt thứ tư của đợt chuyển: tiêu đề
   trang in "brain Tự học", "bot Agents" thay vì vẽ icon. Icon trong template Alpine
   phải bind bằng x-html (tên icon thì bọc qua ic()).
"""

import bisect
import json
import re

from _paths import ROOT  # noqa: E402,F401

DASH = ROOT / 'dashboard'


def read_dash(*parts):
    return DASH.joinpath(*parts).read_text(encoding='utf-8')


MANIFEST = json.loads(read_dash('icons.manifest.json'))
VENDOR = read_dash('vendor', 'lucide-icons.js')
VENDOR_CSS = read_dash('vendor', 'lucide-icons.css')
ICONS_JS = read_dash('icons.js')
INDEX = read_dash('index.html')
STYLE = read_dash('style.css')

failed = []


def check(name: str, condition: bool) -> None:
    print(('PASS: ' if condition else 'FAIL: ') + name)
    if not condition:
        failed.append(name)


def note(text):
    print('      ' + text)


# --- Những file cần quét: đúng các file dựng nên giao diện app. ---------------
# Không quét vendor/ (mã của người khác), docs/ và voice-test.html (trang lẻ đứng
# riêng, không thuộc giao diện Naota). icons.js là chính tầng icon nên cũng bỏ.
_candidates = sorted(DASH.glob('*.js')) + [
    DASH / name for name in ('index.html', 'style.css', 'console.css')
]
SCAN = [path for path in _candidates if path.is_file() and path.name != 'icons.js']

# Emoji màu và các ký hiệu đang đóng vai icon. Mũi tên "->" không tính, vì nó dùng
# trong câu văn ("Hostinger -> App terminal"), gạch đầu dòng cũng vậy.
EMOJI = re.compile(
    '['
    '\U0001f300-\U0001faff'  # emoji màu
    '\u2600-\u27bf'  # ký hiệu lặt vặt và dingbat
    '\u2b00-\u2bff'  # mũi tên, hình khối bổ sung
    '\u2300-\u23ff'  # ký hiệu kỹ thuật
    '\ufe0f'  # bộ chọn biến thể màu
    ']'
)

# Các ngoại lệ, mỗi cái đều có lý do. Danh sách phải NGẮN và không được dài thêm:
# thêm một dòng là thêm một chỗ giao diện vẽ khác nhau giữa các máy.
#
# Lý do thứ nhất: ký tự là ĐỊNH DẠNG DỮ LIỆU, không phải icon. task-suggest.js chèn
# các dấu này thẳng vào file .md theo cú pháp Obsidian Tasks; đổi đi thì Obsidian
# không đọc được nữa và test_dataview_tasks.py sẽ hỏng. Phần HIỂN THỊ của chính bảng
# đó đã dùng icon Lucide (trường menuIcon), hai việc tách riêng đúng như thiết kế.
OBSIDIAN_TASK_MARKS = (
    '\U0001f4c5',  # ngày hạn chót
    '\u23f3',  # ngày dự kiến
    '\U0001f6eb',  # ngày bắt đầu
    '\u23eb',  # ưu tiên cao
    '\U0001f53c',  # ưu tiên vừa
    '\U0001f53d',  # ưu tiên thấp
)
# Lý do thứ hai, cùng tinh thần "dữ liệu chứ không phải icon": sáu reaction của chat
# nhóm team (spec team-chat-design mục 14, mở sang chat riêng ở T2). Sáu emoji này là
# GIÁ TRỊ người dùng chọn và được lưu nguyên, đổi sang icon là đổi sản phẩm. Chỉ đúng
# sáu ký tự đó, chỉ trong bảng EMOJI của reactions.js (module chung của chat nhóm và
# chat riêng, hợp đồng team-chat-t2-contract mục 6). Mục 5b bên dưới kiểm sáu cái vẫn
# còn đủ và không lọt ra ngoài bảng. Mọi file khác (kể cả teams.js) vẫn không có emoji.
REACTION_GLYPHS = (
    '\U0001f44d',  # like
    '\u2764',  # love
    '\ufe0f',  # bộ chọn biến thể đi cùng tim (thành tim đỏ)
    '\U0001f602',  # haha
    '\U0001f62e',  # wow
    '\U0001f622',  # sad
    '\U0001f621',  # angry
)
ALLOW = {('task-suggest.js', glyph) for glyph in OBSIDIAN_TASK_MARKS}
ALLOW |= {('reactions.js', glyph) for glyph in REACTION_GLYPHS}
REACTION_EMOJI = [
    '\U0001f44d',
    '\u2764\ufe0f',
    '\U0001f602',
    '\U0001f62e',
    '\U0001f622',
    '\U0001f621',
]

# Chuỗi do tầng icon trả về: ic(...), Icons.msg/warn/ok và các hằng *_ICON dựng sẵn
# ở đầu console.js. Tất cả đều là HTML.
ICON_EXPR = re.compile(r'\bic\(|\bIcons\.(?:msg|warn|ok)\(|\b[A-Z][A-Z0-9_]*_ICON\b')
ASSIGN_TEXT = re.compile(r'\.textContent\s*\+?=\s*')
# Bắt buộc có khoảng trắng hai bên dấu "=" để không vớ phải thuộc tính HTML nằm
# trong chuỗi (vd rel="noopener"), loại này luôn viết liền.
ASSIGN_ANY = re.compile(r'\b([A-Za-z_$][\w$]*)\s\+?=\s[^=]')
BARE_VAR = re.compile(r'^([A-Za-z_$][\w$]*)$')
IDENTIFIER = re.compile(r'[A-Za-z_$][\w$]*')
QUOTES = '"\'`'
CLOSER = {'[': ']', '(': ')', '{': '}'}

# Rã mảng lấy tên ngay ở tham số callback: BTNS.forEach(([label, title]) => ...).
# Nhóm 1 là dấu "(" của .forEach, để còn khoanh được THÂN callback: tên kiểu
# label/title dùng lại khắp file, chỉ tính là icon bên trong đúng vòng lặp đó.
# Chưa canh dạng for (const [label] of BTNS), vì chưa file nào viết như vậy.
LOOP_DESTRUCTURE = (
    r'\.(?:forEach|map|flatMap|filter|some|every)\s*(\()\s*(?:async\s*)?\(?\s*\[([^\]]*)\]'
)

# Hai cách khai hàm dashboard đang dùng. Nhóm 2 là dấu "(" mở danh sách tham số.
FUNCTION_DECLS = [
    re.compile(r'\bfunction\s+([A-Za-z_$][\w$]*)\s*(\()'),
    re.compile(r'\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?(?:function\s*)?(\()'),
]

# Hàm CHỈ ĂN CHỮ THUẦN: đưa HTML vào là hỏng, theo hai kiểu khác nhau:
#   .textContent   -> thẻ <svg> hiện nguyên ra màn hình.
#   escape/render  -> markdownToHtml, escapeHtml, esc... escape dấu nhọn, nên icon
#                     cũng thành chữ, VÀ chữ đã escape sẵn bị escape lần hai
#                     (người dùng đọc ra "&quot;" giữa câu log).
ESCAPING_CALL = re.compile(
    r'\b(?:markdownToHtml|mdToHtml|escapeHtml|esc|escapeAttr)\s*\(\s*([A-Za-z_$][\w$]*)'
)


class QuoteTracker:
    """Theo dõi đang ở trong chuỗi hay không, kể cả dấu \\ thoát ký tự."""

    def __init__(self):
        self.quote = ''
        self.escaped = False

    def in_string(self, char):
        """True nếu char thuộc một chuỗi (kể cả dấu nháy mở và đóng)."""
        if self.escaped:
            # Ký tự ngay sau \ trong chuỗi bị nuốt, nếu không \" sẽ bị hiểu là đóng chuỗi.
            self.escaped = False
            return True
        if self.quote:
            if char == '\\':
                self.escaped = True
            elif char == self.quote:
                self.quote = ''
            return True
        if char in QUOTES:
            self.quote = char
            return True
        return False


def balanced_block(src, opening):
    """Cắt khối cân ngoặc bắt đầu ở src[opening] (mở bằng [ ( hoặc {).

    Ngoặc nằm trong chuỗi phải được BỎ QUA, vì bảng nút thật có dòng
    wrapTa("[", "](" + u + ")"): đếm thô là cắt cụt ngay giữa bảng.
    Trả về (nguyên văn khối, vị trí ngay sau dấu đóng).
    """
    open_char = src[opening]
    close_char = CLOSER[open_char]
    tracker = QuoteTracker()
    depth = 0
    position = opening
    while position < len(src):
        char = src[position]
        position += 1
        if tracker.in_string(char):
            continue
        if char == open_char:
            depth += 1
        elif char == close_char:
            depth -= 1
            if depth == 0:
                return src[opening:position], position
    return src[opening:], len(src)


def call_arguments(src, opening):
    """Tách đối số của một lời gọi; opening trỏ vào dấu '(' mở.

    Chỉ cắt ở dấu phẩy NGOÀI CÙNG, nên ic("check", {cls: "ic-ok"}) vẫn là một đối số
    chứ không bị xé đôi.
    """
    inner = balanced_block(src, opening)[0][1:-1]
    tracker = QuoteTracker()
    pieces = []
    current = []
    depth = 0
    for char in inner:
        if tracker.in_string(char):
            current.append(char)
            continue
        if char in '([{':
            depth += 1
        elif char in ')]}':
            depth -= 1
        if char == ',' and depth == 0:
            pieces.append(''.join(current))
            current = []
        else:
            current.append(char)
    tail = ''.join(current)
    if tail.strip():
        pieces.append(tail)
    return pieces


def statement_from(lines, index, start):
    """Câu lệnh bắt đầu từ cột start của dòng index, nối thêm tối đa 3 dòng nếu chưa có dấu ;."""
    statement = lines[index][start:]
    for following in lines[index + 1 : index + 4]:
        if ';' in statement:
            break
        statement = statement + ' ' + following
    return statement.split(';')[0]


def line_starts(lines):
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    return starts


def line_index(starts, offset):
    """Vị trí ký tự -> số dòng, đếm từ 0."""
    return bisect.bisect_right(starts, offset) - 1


def parameter_names(text, opening):
    names = []
    for argument in call_arguments(text, opening):
        found = IDENTIFIER.findall(argument)
        if found:
            names.append(found[0])
    return names


def plain_text_sinks(text):
    """Các hàm nhận tham số rồi đổ vào chỗ CHỈ ĂN CHỮ THUẦN -> {tên hàm: vị trí tham số}.

    Gọi những hàm này kèm chuỗi icon là icon hiện thành chữ, mà chỗ gán thật nằm ở
    file khác hoặc cách đó vài trăm dòng nên đọc code rất khó thấy. Hai đường đã lọt
    thật: showActivity() (textContent) và appendNaotaMessage() (markdownToHtml).
    """
    sinks = {}
    for declaration in FUNCTION_DECLS:
        for found in declaration.finditer(text):
            name, opening = found.group(1), found.start(2)
            params = parameter_names(text, opening)
            if not params:
                continue
            after_params = balanced_block(text, opening)[1]
            body_start = text.find('{', after_params)
            # Thân hàm phải đứng ngay sau danh sách tham số, để khỏi vớ nhầm khối khác.
            if body_start < 0 or body_start - after_params > 12:
                continue
            body = balanced_block(text, body_start)[0]
            for assignment in ASSIGN_TEXT.finditer(body):
                # Không đòi biến TRẦN, vì thực tế hay viết `= html || "Đang xử lý..."`.
                # Nới ở đây không gây báo nhầm, vì còn điều kiện thứ hai: phải có lời gọi
                # thật truyền chuỗi icon vào đúng tham số đó.
                value = body[assignment.end() :].split(';')[0].split('\n')[0]
                used = set(IDENTIFIER.findall(value))
                hit = next((param for param in params if param in used), None)
                if hit is not None:
                    sinks[name] = params.index(hit)
            for escaping in ESCAPING_CALL.finditer(body):
                if escaping.group(1) in params:
                    sinks[name] = params.index(escaping.group(1))
                    break
    return sinks


def icon_variables(lines):
    """Lượt 1: những biến từng được gán chuỗi icon."""
    names = set()
    for index, line in enumerate(lines):
        for assignment in ASSIGN_ANY.finditer(line):
            if ICON_EXPR.search(statement_from(lines, index, assignment.end() - 1)):
                names.add(assignment.group(1))
    return names


def icon_table_loops(text, starts):
    """Lượt 1b: bảng dữ liệu chứa icon -> (dòng đầu, dòng cuối, tên rã ra) của từng vòng lặp trên nó."""
    regions = []
    for table in re.finditer(r'\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*\[', text):
        if not ICON_EXPR.search(balanced_block(text, table.end() - 1)[0]):
            continue
        for loop in re.finditer(re.escape(table.group(1)) + LOOP_DESTRUCTURE, text):
            end = balanced_block(text, loop.start(1))[1]
            names = set(IDENTIFIER.findall(loop.group(2)))
            regions.append((line_index(starts, loop.start(1)), line_index(starts, end - 1), names))
    return regions


def scan_text_content():
    """Tìm chỗ gán HTML icon vào .textContent (lẽ ra phải là .innerHTML).

    Canh cả bốn đường lọt:
    - Icon nằm NGAY trong câu lệnh gán. Quét theo CÂU LỆNH chứ không theo dòng, vì
      nhiều chỗ viết ternary trải 3 dòng, icon nằm dưới dấu "=".
    - Icon nằm trong BIẾN dựng ở trên rồi mới gán (vd `line = ic(...)` ... rồi
      `st.textContent = line`). Đúng chỗ này đã lọt thật ở thẻ Telegram.
    - Icon nằm trong BẢNG DỮ LIỆU rồi rã mảng ra biến (vd `const BTNS = [[ic(..),
      ...]]` rồi `BTNS.forEach(([label]) => b.textContent = label)`). Đây là đường lọt
      thật của thanh công cụ sửa file .md: nhãn nút thành chuỗi <svg> mà lệnh gán vẫn
      là textContent, nên mã nguồn hiện ra giữa thanh công cụ. Tên rã ra chỉ tính
      TRONG THÂN callback đó, vì label/title là tên chung, chỗ khác dùng với chữ thuần
      là bình thường.
    - Icon truyền qua THAM SỐ của hàm phụ, hàm đó mới đổ vào textContent (vd
      `showActivity(ic(..) + " Nhận data")` trong app.js, chỗ gán nằm cách đó 300
      dòng). Đây là chip hoạt động trong khung chat: mỗi lượt chat lại in một khối
      <svg> ra giữa màn hình.

    Chưa canh được: hàm nhận HTML được gọi từ FILE KHÁC. Test quét từng file một, nên
    lời gọi chéo file phải tự nhớ.
    """
    hits = []
    for path in SCAN:
        if path.suffix != '.js':
            continue
        text = path.read_text(encoding='utf-8')
        lines = text.splitlines()
        starts = line_starts(lines)
        tainted = icon_variables(lines)
        regions = icon_table_loops(text, starts)

        # Lượt 2: chỗ gán vào textContent, icon trực tiếp hoặc qua biến ở trên.
        for index, line in enumerate(lines):
            assignment = ASSIGN_TEXT.search(line)
            if assignment is None:
                continue
            statement = statement_from(lines, index, assignment.end())
            bare = BARE_VAR.match(statement.strip())
            variable = bare.group(1) if bare else None
            from_table = variable and any(
                first <= index <= last and variable in names for first, last, names in regions
            )
            if ICON_EXPR.search(statement) or (variable and variable in tainted) or from_table:
                hits.append((path.name, index + 1, line.strip()[:90]))

        # Lượt 3: hàm nhận tham số rồi đổ vào textContent, soi mọi lời gọi tới nó.
        for function, position in plain_text_sinks(text).items():
            for call in re.finditer(r'(?<![.\w$])' + re.escape(function) + r'\s*(\()', text):
                if re.search(r'\bfunction\s+$', text[: call.start()]):
                    continue  # đây là chính chỗ khai hàm
                arguments = call_arguments(text, call.start(1))
                if len(arguments) > position and ICON_EXPR.search(arguments[position]):
                    row = line_index(starts, call.start())
                    hits.append((path.name, row + 1, lines[row].strip()[:90]))
    return hits


def numbered_lines():
    for path in SCAN:
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            yield path, number, line


def scan_x_text_icon():
    """Tìm binding x-text mà biểu thức đụng tới giá trị icon (phải là x-html).

    x-text đổ vào textContent, nên bind meta.icon / it.icon / collapseIcon... là icon
    hiện thành CHỮ: chuỗi <svg> in nguyên mã nguồn, còn tên icon như "brain" in nguyên
    tên lên tiêu đề trang, đúng lỗi đã lọt ở cview-title. Quét cả index.html lẫn các
    file .js (template Alpine dựng bằng chuỗi).
    """
    hits = []
    for path, number, line in numbered_lines():
        for binding in re.finditer(r'x-text="([^"]*)"', line):
            if re.search(r'icon', binding.group(1), re.I):
                hits.append((path.name, number, line.strip()[:90]))
    return hits


def scan_emoji():
    hits = []
    for path, number, line in numbered_lines():
        for glyph in EMOJI.findall(line):
            if (path.name, glyph) not in ALLOW:
                hits.append((path.name, number, glyph, line.strip()[:70]))
    return hits


def sources():
    for path in SCAN:
        yield path.read_text(encoding='utf-8')


# --- 1. Bộ icon đã vendor khớp với manifest ----------------------------------
wanted = sorted({icon for group in MANIFEST['groups'].values() for icon in group})
vendored = sorted(set(re.findall(r'^\s*"([a-z0-9-]+)":\s*"', VENDOR, re.M)))

check(f'manifest có icon ({len(wanted)} tên)', len(wanted) > 50)
check('vendor có đủ mọi icon trong manifest', set(wanted) <= set(vendored))
check('vendor không chứa icon thừa ngoài manifest', set(vendored) <= set(wanted))
check('vendor ghi rõ là file tự sinh', 'FILE TỰ SINH' in VENDOR)
check('vendor ghi rõ nguồn và giấy phép', 'lucide-static' in VENDOR and 'ISC' in VENDOR)

# --- 2. Tên icon nào gọi trong nguồn cũng phải có thật ----------------------
ICON_NAME_PATTERNS = (
    r'\bic\(\s*["\']([a-z0-9-]+)["\']',
    r'\bmsg\(\s*["\']([a-z0-9-]+)["\']',
    r'data-ic=["\']([a-z0-9-]+)["\']',
)
called = set()
for source in sources():
    for pattern in ICON_NAME_PATTERNS:
        called.update(re.findall(pattern, source))

missing_names = sorted(called - set(vendored))
check(
    f'mọi tên icon gọi trong nguồn đều có trong vendor (đang gọi {len(called)} tên)',
    not missing_names,
)
if missing_names:
    note('tên không có thật: ' + ', '.join(missing_names))

# --- 3. Tầng API dựng đúng ---------------------------------------------------
check('icons.js phơi hàm ic ra toàn cục', 'window.ic = ic' in ICONS_JS)
check(
    'icons.js có Icons.msg để escape chữ từ server',
    'function msg(' in ICONS_JS and 'esc(text)' in ICONS_JS,
)
check(
    'icons.js có render() thay data-ic trong HTML tĩnh',
    'function render(' in ICONS_JS and '[data-ic]' in ICONS_JS,
)
check('icon thiếu thì cảnh báo ra console chứ không im lặng', 'console.warn' in ICONS_JS)
check('icon mặc định ẩn khỏi trình đọc màn hình', 'aria-hidden="true"' in ICONS_JS)
check('icon dùng currentColor để tự đổi màu theo tông', 'stroke="currentColor"' in ICONS_JS)

# --- 4. Thứ tự nạp trong index.html -----------------------------------------
vendor_at = INDEX.find('vendor/lucide-icons.js')
api_at = INDEX.find('static/icons.js')
theme_at = INDEX.find('static/theme.js')
check('index.html nạp bộ icon', vendor_at > 0 and api_at > 0)
check('dữ liệu icon nạp trước tầng API', 0 < vendor_at < api_at)
check('bộ icon nạp trước mọi file dùng nó', 0 < api_at < theme_at)

# --- 5. CSS của icon --------------------------------------------------------
check('style.css có lớp .ic', '.ic {' in STYLE)
check('icon co theo cỡ chữ chứ không cứng px', 'width: 1em;' in STYLE and 'height: 1em;' in STYLE)
check('icon canh theo đường chân chữ', 'vertical-align: -0.14em;' in STYLE)
check('có lớp tô đặc cho đèn trạng thái', '.ic-fill { fill: currentColor; }' in STYLE)
reduced_motion = 'prefers-reduced-motion' in STYLE and '.ic-spin { animation: none; }' in STYLE
check('icon quay tôn trọng prefers-reduced-motion', reduced_motion)

# --- 5b. Icon ở chỗ chỉ CSS với tới (content của ::before) -------------------
# Không nhét được thẻ SVG vào content:, nên dùng mặt nạ cùng biến data URI.
declared_vars = set(re.findall(r'--ic-([a-z0-9-]+):', VENDOR_CSS))
# Quét cả nguồn JS: console.js cũng nhúng CSS lúc chạy và dùng những biến này.
used_vars = set()
for source in sources():
    used_vars.update(re.findall(r'var\(--ic-([a-z0-9-]+)\)', source))
check('file biến CSS được sinh ra', 'FILE TỰ SINH' in VENDOR_CSS and declared_vars)
check(
    f'mọi biến --ic-* dùng trong nguồn đều có thật (đang dùng {len(used_vars)})',
    used_vars <= declared_vars,
)
if used_vars - declared_vars:
    note('biến thiếu: ' + ', '.join(sorted(used_vars - declared_vars)))
check('mặt nạ giữ được currentColor thay vì màu cứng', 'background-color: currentColor;' in STYLE)
check(
    'có tiền tố -webkit- cho mask (Safari)',
    '-webkit-mask' in STYLE and STYLE.count('-webkit-mask') >= 2,
)
vendor_css_at = INDEX.find('vendor/lucide-icons.css')
style_at = INDEX.find('static/style.css')
check('biến CSS nạp TRƯỚC style.css (style.css tham chiếu chúng)', 0 < vendor_css_at < style_at)

# --- 5b. Sáu reaction (chat nhóm và chat riêng) còn đủ, chỉ nằm trong bảng EMOJI của reactions.js ---
REACT_JS = read_dash('reactions.js')
reaction_table = re.search(r'var EMOJI = \[(.*?)\];', REACT_JS, re.S)
check(
    'reactions.js giữ đủ sáu reaction chức năng 👍 ❤️ 😂 😮 😢 😡 (luật cấm emoji không được làm mất chúng)',
    bool(reaction_table) and all(emoji in reaction_table.group(1) for emoji in REACTION_EMOJI),
)
outside_table = REACT_JS.replace(reaction_table.group(0), '') if reaction_table else REACT_JS
bare_reactions = [emoji.rstrip('\ufe0f') for emoji in REACTION_EMOJI]
stray_lines = [
    line for line in outside_table.splitlines() if any(bare in line for bare in bare_reactions)
]
check(
    'emoji reaction chỉ xuất hiện trong bảng EMOJI, không dùng làm trang trí chỗ khác',
    not stray_lines,
)
for line in stray_lines:
    note(line.strip()[:90])
reaction_chars = ''.join(REACTION_EMOJI)
other_owners = sorted(
    {owner for owner, glyph in ALLOW if glyph in reaction_chars} - {'reactions.js'}
)
check(
    'ngoại lệ sáu reaction chỉ cấp cho reactions.js (teams.js, app.js, mobile-chat.js dùng module, không tự chứa emoji)',
    not other_owners,
)
for owner in other_owners:
    note(owner)

# --- 6. Emoji không được quay lại -------------------------------------------
emoji_hits = scan_emoji()
check(f'không còn emoji trong giao diện dashboard (thấy {len(emoji_hits)})', not emoji_hits)
grouped = {}
for filename, number, glyph, snippet in emoji_hits:
    grouped.setdefault(filename, []).append((number, glyph, snippet))
for filename in sorted(grouped, key=lambda name: -len(grouped[name])):
    entries = grouped[filename]
    note(f'{filename}: {len(entries)} chỗ')
    for number, glyph, snippet in entries[:4]:
        print(f'        {number}: {glyph} | {snippet}')
    if len(entries) > 4:
        print(f'        ... thêm {len(entries) - 4} chỗ')

# --- 7. Không đưa HTML icon vào chỗ chỉ ăn chữ thuần -------------------------
plain_hits = scan_text_content()
check(f'không đưa thẻ <svg> icon vào chỗ chỉ ăn chữ thuần (thấy {len(plain_hits)})', not plain_hits)
for filename, number, snippet in plain_hits:
    note(
        f'{filename}:{number} - dựng bằng .innerHTML, hoặc nếu là hàm escape/render '
        f'markdown thì gắn icon riêng đừng truyền vào | {snippet}'
    )

# --- 8. Không bind giá trị icon bằng x-text (Alpine) --------------------------
binding_hits = scan_x_text_icon()
check(f'không bind icon bằng x-text - phải là x-html (thấy {len(binding_hits)})', not binding_hits)
for filename, number, snippet in binding_hits:
    note(f'{filename}:{number} - đổi sang x-html (tên icon thì bọc ic()) | {snippet}')

if failed:
    raise SystemExit(f'\nFAIL - test_icons: {len(failed)} lỗi')
print('\nOK - test_icons: tất cả pass')
