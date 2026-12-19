"""Bilingual documentation, wave 5 of the multi-language layer.

    python tests/run.py tai_lieu_song_ngu

The docs are translated BY HAND, with no dictionary behind them, so nothing falls back when a
translation drifts from its source. The drift is silent: an English reader trusts a page nobody
re-read, and the Vietnamese author never learns the other copy just went wrong.

This test guards the breakages a human reviewer misses:
  - internal links pointing at nothing (relative paths change depth inside docs/en/);
  - a missing language-switch line, so both copies exist but neither leads to the other;
  - provider / rail-group counts that disagree between the two languages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import pathlib
import re
import sys

_loi = []


def check(ten, dieu_kien):
    mark = 'ok  ' if dieu_kien else 'FAIL'
    print(f'       {mark} {ten}')
    if not dieu_kien:
        _loi.append(ten)


R = pathlib.Path(ROOT)


def text(rel):
    return (R / rel).read_text(encoding='utf-8')


# Top-level pages: (Vietnamese source, English copy). NAOTA 1.0.0 made README.md a short
# Vietnamese landing page; the full English one is README.en.md and the full Vietnamese one
# lives in docs/i18n/vi/. CONTRIBUTING.md is English at the root (GitHub links to it itself),
# with its Vietnamese copy under docs/i18n/vi/ as well.
_TOP = (
    ('docs/i18n/vi/README.md', 'README.en.md'),
    ('QUICKSTART.md', 'QUICKSTART.en.md'),
    ('docs/i18n/vi/CONTRIBUTING.md', 'CONTRIBUTING.md'),
    ('DEPLOY.md', 'DEPLOY.en.md'),
    ('docs/README.md', 'docs/en/README.md'),
)
# Guide chapters: Vietnamese stem under docs/ -> English stem under docs/en/. Translating one
# more page means adding one entry here.
_CHAPTERS = {
    '01-bat-dau-thiet-lap': '01-getting-started',
    '02-tro-chuyen-va-giong-noi': '02-chat-and-voice',
    '03-do-thi-tri-thuc': '03-knowledge-graph',
    '04-phien-hoi-thoai': '04-sessions',
    '05-quan-ly-tep-tin': '05-file-manager',
    '06-skills': '06-skills',
    '07-agents-va-workflows': '07-agents-and-workflows',
    '08-viec-dinh-ky': '08-recurring-jobs',
    '09-mcp-va-so-lieu': '09-connections-and-business-data',
    '10-models-va-engine': '10-models-and-engines',
    '11-telegram': '11-telegram',
    '12-zalo': '12-zalo-agent-mcp',
    '13-second-brain-bo-nho-wiki': '13-second-brain',
    '14-bao-mat-tai-khoan': '14-security-and-accounts',
    '15-thuong-hieu-ten-mien': '15-branding-and-domains',
    '16-cau-hinh-env': '16-env-configuration',
    '17-khac-phuc-su-co': '17-troubleshooting',
    '18-sao-luu-github': '18-github-backup',
    '19-task-va-dataview': '19-tasks-and-dataview',
    '20-plugins': '20-plugins',
    '21-viec-kanban': '21-kanban-work',
    '22-tu-hoc': '22-self-learning',
    '23-muc-dung-token': '23-usage-and-cost',
    '24-cli-terminal': '24-cli',
    '28-hoi-thoai-khach': '28-customer-conversations',
    '25-chatbot': '25-chatbots',
    '26-kenh-zalo-bot': '26-zalo-bot-channel',
    '27-tab-code-terminal': '27-code-terminal',
    '29-slack-whatsapp': '29-slack-whatsapp',
    '34-github-trong-chat': '34-github-in-chat',
    '31-messenger-tung-buoc': '31-messenger-step-by-step',
}
CAP = list(_TOP) + [(f'docs/{v}.md', f'docs/en/{e}.md') for v, e in _CHAPTERS.items()]


def rel_link(target, source):
    """Relative path from the folder holding `source` to `target`, always with forward slashes."""
    return os.path.relpath(target, source.parent).replace(os.sep, '/')


# ---- 1. Both copies exist and LEAD TO EACH OTHER ----
for vi, en in CAP:
    src, dst = R / vi, R / en
    check(f'{en} tồn tại', dst.is_file())
    if not src.is_file() or not dst.is_file():
        continue
    body_vi = src.read_text(encoding='utf-8')
    body_en = dst.read_text(encoding='utf-8')
    check(f'{vi} có link sang bản tiếng Anh', f'({rel_link(dst, src)})' in body_vi)
    check(f'{en} có link về bản tiếng Việt', f'({rel_link(src, dst)})' in body_en)


# ---- 2. No internal link may point at nothing ----
# The MOST COMMON translation slip: the copy sits one level deeper (docs/en/), so every relative
# link must climb one more step, and markdown never complains about a dead link.
_LINK = re.compile(r'\[[^\]]*\]\(([^)]+)\)')
# Code blocks and backtick spans are stripped BEFORE scanning: docs often illustrate markdown
# with `![mô tả](attachments/ten-anh.png)`, an example of HOW TO WRITE, not a link that must
# exist. Left in, every such sample becomes a false alarm, and enough false alarms teach people
# to ignore the real dead links too.
_CODE = re.compile(r'```.*?```|`[^`\n]*`', re.DOTALL)
_SKIP = ('http://', 'https://', 'mailto:', '#')
_quet = [R / name for pair in CAP for name in pair]


def dead_links(page):
    found = []
    for match in _LINK.finditer(_CODE.sub(' ', page.read_text(encoding='utf-8'))):
        dest = match.group(1).split('#')[0].strip()
        if dest and not dest.startswith(_SKIP) and not (page.parent / dest).exists():
            found.append(f'{page.relative_to(R).as_posix()} -> {dest}')
    return found


_hong = [hit for page in _quet if page.is_file() for hit in dead_links(page)]
check('mọi link nội bộ trong tài liệu song ngữ đều tồn tại', not _hong)
if _hong:
    print('              ' + '; '.join(_hong[:5]))


# ---- 3. The copies must agree on every COUNTABLE number ----
# Provider and rail-group counts come straight from the source code, never copied into the
# test: a copy here would be a third place to drift.
def block(src, opener, closer):
    tail = src[src.find(opener) :]
    return tail[: tail.find(closer)]


_defs = block(text('server/main.py'), 'PROVIDER_DEFS = [', '\n]')
# One row per `_provider_card(...)` call (older code used dict literals `{"id": ...}`).
_so_provider = len(re.findall(r'^\s*(?:\{"id":|_provider_card\()', _defs, re.MULTILINE))
check(f'đọc được số nhà cung cấp từ mã nguồn ({_so_provider})', _so_provider >= 8)

_groups = block(text('dashboard/console.js'), 'const RAIL_GROUPS = [', '\n\t];')
_so_nhom = len(re.findall(r'\bids:\s*\[', _groups))
check(f'đọc được số nhóm rail từ mã nguồn ({_so_nhom})', _so_nhom >= 5)

_readme_vi = text('docs/i18n/vi/README.md')
_readme_en = text('README.en.md')
# README.md is the short Vietnamese landing page: it must point at both full copies.
_landing = text('README.md')
check(
    'README.md (trang đầu) dẫn tới bản đầy đủ tiếng Việt và tiếng Anh',
    all(link in _landing for link in ('(README.en.md)', '(docs/i18n/vi/README.md)')),
)
check(
    'README.en.md (tiếng Anh) không còn câu tiếng Việt nào ngoài tên riêng',
    not any(phrase in _readme_en for phrase in ('Cài đặt', 'nhà cung cấp')),
)
for lang, page, phrase in (
    ('vi', _readme_vi, f'{_so_provider} nhà cung cấp'),
    ('en', _readme_en, f'{_so_provider} providers'),
):
    check(f'README ({lang}) nói đúng {_so_provider} nhà cung cấp', phrase in page)
for lang, page, phrase in (
    ('vi', _readme_vi, f'**{_so_nhom} nhóm**'),
    ('en', _readme_en, f'**{_so_nhom} groups**'),
):
    check(f'README ({lang}) nói đúng {_so_nhom} nhóm rail', phrase in page)


# ---- 4. No long dash anywhere in the docs ----
# Repo rule (CLAUDE.md): the em dash makes the TTS voice stumble. The English copies are where
# it slips in most easily, since it is ordinary punctuation in English.
_LONG_DASH = '\u2014'
_co_em_dash = [
    page.relative_to(R).as_posix()
    for page in _quet
    if page.is_file() and _LONG_DASH in page.read_text(encoding='utf-8')
]
check('không file tài liệu nào dùng em dash', not _co_em_dash)
if _co_em_dash:
    print('              ' + ', '.join(_co_em_dash))

print()
if _loi:
    print(f'ĐỎ {len(_loi)} mục: ' + '; '.join(_loi[:4]))
    sys.exit(1)
print('Tất cả xanh.')
