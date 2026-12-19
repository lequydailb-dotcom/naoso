"""Seed files of a new brain, in the user's language.

A new brain starts with a few files meant to be READ: the Dashboard, the memory index, the README
of the orchestration layer and four wiki navigation files. They used to be Vietnamese only, so an
English-speaking user opened their very first brain and found it all in Vietnamese.

Deliberately NOT here: the brain's `CLAUDE.md` / `AGENTS.md`. Those instruct the AI, and the repo
rule is that prompts are not translated (them-mot-ngon-ngu, section "Những gì không phải làm").

Two ways in:
  - `chon(goc)`: when a file is CREATED. With a request (a brain made from the dashboard) it
    follows the calling device.
  - `doi_ngon_ngu(root, ma)`: when the user SETTLES the interface language. The default brain is
    made as the server starts, before any browser has visited, so it always comes out in
    Vietnamese; this rewrites the seed files that are still UNTOUCHED (exactly equal to one of the
    seed versions) in the chosen language. A file the user changed, even by one character, is
    never touched."""

from __future__ import annotations

import re
from pathlib import Path

import lang_registry
import localefmt


def _text(*lines: str) -> str:
    """Join lines with newlines; every line passed here ends with one."""
    return ''.join(lines)


# The seed versions: key = seed name, one text per language. The Vietnamese text MUST match the
# original constant in main.py / meta_tools.py character for character, since that is how
# `doi_ngon_ngu` tells an untouched file; test_brain_seed_ngon_ngu.py guards it.
def _task_query(*rules: str) -> str:
    return '```tasks\nnot done\n' + ''.join(rule + '\n' for rule in rules) + '```\n'


_OVERDUE = _task_query('due before today', 'sort by due', 'limit 20') + '\n'
_TODAY = _task_query('due today') + '\n'
_UPCOMING = _task_query('due after today', 'sort by due', 'limit 20') + '\n'
_UNDATED = _task_query('no due date', 'limit 20')


def _dashboard(overdue: str, today: str, upcoming: str, undated: str) -> str:
    sections = zip(
        (f'🔴 {overdue}', f'🟡 {today}', f'🟢 {upcoming}', f'📥 {undated}'),
        (_OVERDUE, _TODAY, _UPCOMING, _UNDATED),
    )
    return '# Dashboard\n\n' + ''.join(f'## {title}\n\n{query}' for title, query in sections)


_HANDOFF_HEAD = '---\ntype: session-handoff\nstatus: clear\nupdated:\n---\n\n# Session Handoff\n\n'


def _versions(vi: str, en: str) -> dict:
    return {'vi': vi, 'en': en}


def _checklist(*labels: str) -> str:
    return ''.join(f'- **{label}:**\n' for label in labels)


HAT_GIONG = dict(
    dashboard=_versions(
        vi=_dashboard('Nhiệm vụ quá hạn', 'Nhiệm vụ hôm nay', 'Sắp tới', 'Chưa có hạn'),
        en=_dashboard('Overdue', 'Due today', 'Coming up', 'No due date'),
    ),
    memory=_versions(
        vi=_text(
            '# Bộ nhớ Naota - Index\n\n',
            '> Chỉ mục bộ nhớ dài hạn của Naota. Mỗi dòng = 1 ký ức, trỏ tới file trong `facts/`.\n',
            '> Nội dung file này được nạp vào đầu mỗi câu hỏi để Naota nhớ ngữ cảnh.\n\n',
            '_(Chưa có ký ức nào. Naota sẽ học dần sau mỗi hội thoại.)_\n',
        ),
        en=_text(
            '# Naota Memory - Index\n\n',
            "> Index of Naota's long-term memory. One line = one memory, pointing to a file in `facts/`.\n",
            '> This file is loaded at the start of every question so Naota remembers the context.\n\n',
            '_(No memories yet. Naota learns a little after every conversation.)_\n',
        ),
    ),
    naota_readme=_versions(
        vi=_text(
            '# Naota\n\n',
            'Lớp điều phối của NAOTA trong vault này.\n\n',
            '- `agents/` - các Agent (vai trò + skills + bộ nhớ riêng)\n',
            '- `workflows/` - quy trình nhiều agent (status active/off)\n',
            '- Skills dùng chung ở `skills/` (tự mirror sang `.claude/skills` cho Claude Code native)\n',
        ),
        en=_text(
            '# Naota\n\n',
            'The NAOTA orchestration layer of this vault.\n\n',
            '- `agents/` - Agents (role + skills + their own memory)\n',
            '- `workflows/` - multi-agent workflows (status active/off)\n',
            '- Shared skills live in `skills/` (mirrored to `.claude/skills` for native Claude Code)\n',
        ),
    ),
    wiki_index=_versions(
        vi=_text(
            '# Wiki Index\n\n',
            'Catalog nội dung wiki (cập nhật mỗi lần INGEST). ',
            'Đọc file này trước khi trả lời câu hỏi.\n\n',
            '_(Chưa có trang wiki nào. Thả source vào `sources/` rồi bảo Naota ',
            '"tiêu hoá giúp tôi" để bắt đầu tích luỹ tri thức.)_\n',
        ),
        en=_text(
            '# Wiki Index\n\n',
            "Catalogue of the wiki's content (updated on every INGEST). ",
            'Read this file before answering a question.\n\n',
            '_(No wiki pages yet. Drop a source into `sources/` and ask Naota ',
            'to "digest it" to start building up knowledge.)_\n',
        ),
    ),
    wiki_log=_versions(
        vi=_text(
            '# Wiki Log\n\n',
            'Nhật ký thời gian (append-only). Mỗi entry: `## [YYYY-MM-DD] loại | tiêu đề` ',
            '(loại: init/ingest/update/query/lint/migrate).\n',
        ),
        en=_text(
            '# Wiki Log\n\n',
            'Time-ordered log (append-only). Each entry: `## [YYYY-MM-DD] kind | title` ',
            '(kind: init/ingest/update/query/lint/migrate).\n',
        ),
    ),
    open_questions=_versions(
        vi=_text(
            '# Open Questions\n\n',
            'Câu hỏi wiki chưa trả lời đủ. Format mỗi dòng:\n',
            '- [ ] (YYYY-MM-DD) [[Chủ đề]]: câu hỏi/khoảng trống - status: open\n',
        ),
        en=_text(
            '# Open Questions\n\n',
            'Questions the wiki cannot fully answer yet. One per line:\n',
            '- [ ] (YYYY-MM-DD) [[Topic]]: question or gap - status: open\n',
        ),
    ),
    session_handoff=_versions(
        vi=_text(
            _HANDOFF_HEAD,
            'Trạng thái phiên hiện hành để chuyển giữa các AI/model mà không mất mạch. ',
            'Cập nhật khi chuẩn bị đổi model hoặc dừng giữa việc dài.\n\n',
            _checklist(
                'Mục tiêu',
                'Đã hoàn thành',
                'Đang làm',
                'Quyết định đã chốt',
                'Chưa xác minh',
                'Bước tiếp theo',
                'File liên quan',
            ),
        ),
        en=_text(
            _HANDOFF_HEAD,
            'Current session state, so work can move between AIs/models without losing the thread. ',
            'Update it before switching models or pausing a long job.\n\n',
            _checklist(
                'Goal',
                'Done',
                'In progress',
                'Decisions made',
                'Not yet verified',
                'Next step',
                'Related files',
            ),
        ),
    ),
)

# The memory index placeholder, in EVERY language. learn.py swaps it for the first memory, so it
# must spot the English one too, or an English brain would keep "No memories yet" next to real
# memories forever.
GIU_CHO_BO_NHO = re.compile(r'_\((?:Chưa có ký ức|No memories yet).*?\)_', re.DOTALL)

_SEED_BY_VIETNAMESE = {versions['vi']: name for name, versions in HAT_GIONG.items()}


def _language(code: str | None = None) -> str:
    return lang_registry.chuan_hoa(code or '') or localefmt.ngon_ngu_giao_dien()


def ban(ten: str, ma: str | None = None) -> str:
    """Seed `ten` in language `ma` (by default, the current interface language)."""
    return lang_registry.chon_ban_dich(_language(ma), HAT_GIONG[ten])


def chon(goc: str, ma: str | None = None) -> str:
    """Given the exact Vietnamese seed constant, return the version in the right language. Any
    other string comes back as it is, so wrapping a constant not registered here does no harm."""
    seed = _SEED_BY_VIETNAMESE.get(goc)
    return ban(seed, ma) if seed else goc


def _subfolder(root: Path, pattern: str, fallback: str) -> Path:
    """The first folder of `root` (by name) matching `pattern`, else `root / fallback`."""
    try:
        folders = [entry for entry in sorted(root.iterdir()) if entry.is_dir()]
    except OSError:
        folders = []
    matches = (entry for entry in folders if re.match(pattern, entry.name, re.I))
    return next(matches, root / fallback)


def _vi_tri(root: Path) -> dict:
    """Where each seed file of the brain `root` lives."""
    wiki = _subfolder(root, r'^(\d+\s*[-_.]\s*)?wiki$', 'wiki')
    dashboard = _subfolder(root, r'^(\d+\s*[-_.]\s*)?dashboard$', '00 - Dashboard')
    return dict(
        dashboard=dashboard / 'Dashboard.md',
        memory=root / 'memory' / 'MEMORY.md',
        naota_readme=root / 'Naota' / 'README.md',
        wiki_index=wiki / 'index.md',
        wiki_log=wiki / 'log.md',
        open_questions=wiki / '_open-questions.md',
        session_handoff=wiki / '_session-handoff.md',
    )


def _retranslate(name: str, path: Path, code: str) -> bool:
    """Rewrite one seed file if it is still untouched; True when its text changed."""
    if not path.is_file():
        return False
    current = path.read_text(encoding='utf-8')
    # Not equal to any seed version: the user edited it, so leave it alone.
    if current not in HAT_GIONG[name].values():
        return False
    wanted = ban(name, code)
    if wanted == current:
        return False
    path.write_text(wanted, encoding='utf-8')
    return True


def doi_ngon_ngu(root, ma: str) -> list:
    """Rewrite the still UNTOUCHED seed files of brain `root` in language `ma`.

    "Untouched" means the text equals one of the seed versions, in any language. Returns the
    names of the seeds that changed. Never raises: this is a side job of saving the settings."""
    code = lang_registry.chuan_hoa(ma or '')
    changed = []
    for name, path in _vi_tri(Path(root)).items() if code else ():
        try:
            if _retranslate(name, path, code):
                changed.append(name)
        except Exception:  # noqa: BLE001
            pass
    return changed
