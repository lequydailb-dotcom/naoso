"""`file://` links in an answer must open when clicked, and file names with parentheses must
survive whole.

Run with `python tests/run.py link_file_uri`; needs no network and no sign-in.

The bug: clicking a wiki page just ingested through Antigravity opened the "file not found"
box for file:///brains/Brain Default/wiki/30 Ngày Học Antigravity (Khoá Mẫu).md. It had two
causes:

  1. Antigravity's harness tells the model to write markdown links with the file:// scheme,
     and the model percent-encodes spaces as %20. The server's link normaliser skipped every
     target containing "://", so the link went out untouched; the dashboard had no branch for
     `file:`, took it as a vault-relative path and asked the server for a file literally named
     "file:///...", which is a 404.
  2. The server's markdown link regex ended the target at the FIRST ")", so a name such as
     "(Khoá Mẫu).md" lost its tail: a correct link was reported missing and normalising
     produced a truncated path. The dashboard already accepted balanced parentheses, and both
     sides need the same rule.

Covered here: the server strips file:// in links, images, backticks and bare text; "not found"
is reported only where it should be; the regex accepts balanced parentheses; and the prompt
tells the model plainly not to use file://.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-fileuri-')

import channel_context  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:200] + ']'
    print(line)
    if not passed:
        failures.append(label)


MAIN_SOURCE = (_paths.SERVER / 'main.py').read_text(encoding='utf-8')
WIKI_NAME = '30 Ngày Học Antigravity (Khoá Mẫu).md'

BRAIN = Path(tempfile.mkdtemp(prefix='naota-brain-')).resolve()
for folder, name, content in (
    ('wiki', WIKI_NAME, 'x'),
    ('attachments', 'so do.png', b'\x89PNG'),
):
    (BRAIN / folder).mkdir()
    target = BRAIN / folder / name
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding='utf-8')
OUTSIDE = Path(tempfile.mkdtemp(prefix='naota-ngoai-')).resolve()
(OUTSIDE / 'lac.md').write_text('z', encoding='utf-8')
# Built with as_uri() so a Windows drive letter stays part of the path, not the host.
WIKI_URI_PATH = (BRAIN / 'wiki' / WIKI_NAME).as_uri().removeprefix('file://')
WIKI_LINK = f'[x](wiki/{WIKI_NAME})'


def normalize(text, extra=None):
    return main._chuan_hoa_link_file(str(BRAIN), text, extra)


def missing(text):
    return main._missing_file_links(str(BRAIN), text)


def expect_normalized(label, text, expected):
    result = normalize(text)
    check(label, result == expected, result)


def expect_missing(label, text, expected):
    result = missing(text)
    check(label, result == expected, result)


# Part 1: stripping the file:// scheme itself.
for label, uri, expected in (
    (
        '_go_file_uri: file:///a/b → /a/b (giải mã %xx)',
        'file:///brains/Brain%20Default/wiki/x.md',
        '/brains/Brain Default/wiki/x.md',
    ),
    ('_go_file_uri: file://localhost/a → /a', 'file://localhost/a/b.md', '/a/b.md'),
    ('_go_file_uri: file:/C:/x (Windows) → C:/x', 'file:///C:/x/y.md', 'C:/x/y.md'),
):
    check(label, main._go_file_uri(uri) == expected)
check(
    '_go_file_uri: không phải file URI → None',
    all(
        main._go_file_uri(text) is None for text in ('https://a.vn/b.md', 'wiki/a.md', 'file:a.md')
    ),
)

# Part 2: normalising, starting with the exact link from the bug report.
NORMALIZE_CASES = [
    (
        'CANARY: link file:// mã hoá %xx trỏ vào brain → tương đối theo gốc brain',
        f'[x](file://{WIKI_URI_PATH})',
        WIKI_LINK,
    ),
    (
        'file:// với khoảng trắng và ngoặc trần cũng ra đúng',
        f'[x](file://{BRAIN}/wiki/{WIKI_NAME})',
        WIKI_LINK,
    ),
    ('file://localhost/... cũng gỡ được', f'[x](file://localhost{WIKI_URI_PATH})', WIKI_LINK),
    (
        'file:///wiki/x.md (tương đối theo brain nhưng khoác giao thức) → mở được nếu file có thật',
        f'[x](file:///wiki/{quote(WIKI_NAME)})',
        WIKI_LINK,
    ),
    (
        'file:///wiki/khong-co.md → giữ nguyên (không bịa)',
        '[x](file:///wiki/khong-co.md)',
        '[x](file:///wiki/khong-co.md)',
    ),
    (
        'CANARY: file:// NGOÀI brain giữ nguyên (không bịa một đường vào brain)',
        f'[x](file://{OUTSIDE}/lac.md)',
        f'[x](file://{OUTSIDE}/lac.md)',
    ),
    (
        'ảnh markdown file:// cũng chuẩn hoá',
        f'![sơ đồ](file://{BRAIN}/attachments/so%20do.png)',
        '![sơ đồ](attachments/so do.png)',
    ),
    (
        'file:// trong backtick → backtick tương đối',
        f'Đã lưu `file://{WIKI_URI_PATH}`',
        f'Đã lưu `wiki/{WIKI_NAME}`',
    ),
    (
        'file:// TRẦN trong câu → bọc backtick tương đối',
        f'Đã lưu file://{WIKI_URI_PATH} nhé',
        f'Đã lưu `wiki/{WIKI_NAME}` nhé',
    ),
    (
        'file:// trần ngoài brain giữ nguyên',
        f'xem file://{OUTSIDE}/lac.md đi',
        f'xem file://{OUTSIDE}/lac.md đi',
    ),
    (
        'autolink <file:///...> không bị đụng',
        'xem <file:///x/y.md> nhé',
        'xem <file:///x/y.md> nhé',
    ),
    (
        'URL http có (ngoặc) trong query giữ nguyên',
        '[u](https://a.vn/x?y=(1))',
        '[u](https://a.vn/x?y=(1))',
    ),
]
for label, text, expected in NORMALIZE_CASES:
    expect_normalized(label, text, expected)

# Part 3: "file not found" fires for a file:// link to nothing, never for a real file.
missing_outside = OUTSIDE / 'khong-co.md'
MISSING_CASES = [
    ('file:// trỏ đúng file trong brain → không báo', f'[x](file://{WIKI_URI_PATH})', []),
    (
        'file:// to a real file outside the brain → not reported',
        f'[x]({(OUTSIDE / "lac.md").as_uri()})',
        [],
    ),
    (
        'file:// outside the brain to no file → reported by its path without the scheme',
        f'[x]({missing_outside.as_uri()})',
        [missing_outside.as_posix()],
    ),
    ('file:///wiki/khong-co.md → báo', '[x](file:///wiki/khong-co.md)', ['/wiki/khong-co.md']),
]
for label, text, expected in MISSING_CASES:
    expect_missing(label, text, expected)

# Part 4: the markdown link regex keeps balanced parentheses inside a file name.
sample = f'{WIKI_LINK} ![a](b.png) [c](<d e.md>) [t](a.md "tiêu đề") [k](a(b)c.md)'
targets = [match['raw'] for match in channel_context.markdown_targets(sample)]
check(
    'CANARY: tên file có (ngoặc) không bị cắt ở dấu ) đầu tiên',
    targets[0] == f'wiki/{WIKI_NAME}',
    targets,
)
check(
    'các dạng khác vẫn đúng: ảnh, <...>, có title, ngoặc giữa tên',
    targets[1:] == ['b.png', 'd e.md', 'a.md', 'a(b)c.md'],
    targets,
)
check("link đúng có (ngoặc) KHÔNG còn bị báo 'không thấy file'", missing(WIKI_LINK) == [])
expect_normalized(
    'chuẩn hoá tuyệt đối có (ngoặc) ra đủ đuôi .md', f'[x]({BRAIN}/wiki/{WIKI_NAME})', WIKI_LINK
)

# Part 4b: an IDE line suffix such as `agents/x.md#L66-L75` still names agents/x.md.
(BRAIN / 'agents').mkdir()
(BRAIN / 'agents' / 'x.md').write_text('x', encoding='utf-8')
(BRAIN / 'ghi-chu.md').write_text('x', encoding='utf-8')
expect_missing(
    'CANARY: [x](agents/x.md#L66-L75) is not reported missing when agents/x.md exists',
    '[x.md](agents/x.md#L66-L75)',
    [],
)
for suffix in ('#L66', '#l66-l75', '#L66-75', '#L66C3', '#L66C3-L70C1'):
    expect_missing(
        f'line suffix {suffix} is cut before the existence check', f'[x](agents/x.md{suffix})', []
    )
expect_missing(
    'a file at the brain root with a line suffix still counts as a file link, and exists',
    '[x](ghi-chu.md#L5)',
    [],
)
expect_missing(
    'file:// link with a line suffix inside the brain is not reported',
    f'[x](file://{BRAIN}/agents/x.md#L3-L9)',
    [],
)
expect_missing(
    'a missing file with a line suffix is still reported, as written',
    '[x](agents/khong-co.md#L5)',
    ['agents/khong-co.md#L5'],
)


def strip_line_suffix(path):
    return main._LINE_SUFFIX_RE.sub('', path)


anchors = ('agents/x.md#lien-he', 'agents/x.md#L5-intro', 'agents/x.md#Lab')
check(
    'a heading anchor is not a line suffix',
    all(strip_line_suffix(anchor) == anchor for anchor in anchors),
)
check('only a TRAILING suffix is cut', strip_line_suffix('a#L5/x.md') == 'a#L5/x.md')

# Part 5: the prompt itself tells the model not to write file:// links.
agentic_block = main.main_prompt_rendering.render_agentic_paths(
    str(BRAIN), BRAIN / 'agents', BRAIN / 'workflows', BRAIN / 'Naota/loops', BRAIN / 'skills'
)
check(
    'production nối đúng renderer LỚP AGENTIC dùng chung',
    'prompt += main_prompt_rendering.render_agentic_paths(' in MAIN_SOURCE,
)
check(
    'LỚP AGENTIC dặn KHÔNG dùng giao thức file:// và không mã hoá %20',
    'do NOT use the `file://` scheme and do not encode %20' in agentic_block,
)
check('không em dash trong đoạn dặn', '\u2014' not in agentic_block)

print('')
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test link_file_uri đã qua.')
