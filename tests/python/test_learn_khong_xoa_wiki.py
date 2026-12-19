"""A self-learning pass must never delete a wiki page.

Run with `python tests/run.py learn_khong_xoa_wiki` (no network; real git in a temp folder).

What happened: the bot said the wiki page [[Quy Trình Đóng Gói Theo Ảnh Chủ Gửi]] made a moment
earlier was gone, while `_open-questions.md` still had a "conflict" line about it. The path:
  1. Chat wrote the page into `wiki/` (lower case, as in every new brain) and did not commit it,
     so git had never seen the page.
  2. The learning pass found a conflict, added a `## Mâu thuẫn` section to the page and a line
     to `_open-questions.md`.
  3. The scope guard only allowed the capitalised "Wiki" prefix, so every `wiki/...` path
     counted as out of scope.
  4. `hard_reset_paths` ran `git checkout HEAD -- <the whole batch>` (which failed outright,
     since the page was not in HEAD) and then `git clean -fd`: the page was wiped while the
     open-question line stayed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-learnwiki-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import git_brain  # noqa: E402
from learn import LearnDeps, LearnFeature  # noqa: E402

# main supplies the real case-insensitive subfolder lookup, which was half of the bug.
import main  # noqa: E402

failures = []


def check(name, cond, detail=''):
    note = ('  [' + str(detail) + ']') if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True)


def put(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def commit_all(root, message):
    git(root, 'add', '-A')
    git(root, 'commit', '-qm', message)


def new_brain(wiki_folder='wiki'):
    """A git-tracked brain with an empty open-questions page, a wiki index and a memory index."""
    root = Path(tempfile.mkdtemp(prefix='naota-brain-'))
    git(root, 'init', '-q')
    git(root, 'config', 'user.email', 't@t')
    git(root, 'config', 'user.name', 't')
    put(root / wiki_folder / '_open-questions.md', '# Open Questions\n')
    put(root / wiki_folder / 'index.md', '# Index\n')
    put(root / 'memory' / 'MEMORY.md', '# Memory\n')
    commit_all(root, 'seed')
    return root


def learner_for(root):
    return LearnFeature(
        LearnDeps(
            build_system_prompt=lambda brain: '',
            brain_root=lambda brain: str(root),
            brain_memory_dir=lambda brain: root / 'memory',
            resolve_subfolder=main._resolve_subfolder,
            aux_model=lambda: None,
            atomic_write_text=put,
            sessions_store=None,
            state_dir=Path(tempfile.mkdtemp(prefix='naota-learnstate-')),
            readonly_tools=['Read'],
        )
    )


# Only wiki writing is switched on for these passes.
WIKI_ONLY = {
    'memory': False,
    'wiki': True,
    'skill': False,
    'task': False,
    'agent': False,
    'workflow': False,
}
PAGE_TITLE = 'Quy Trình Đóng Gói Theo Ảnh Chủ Gửi'
CHAT_PAGE = '---\ntype: wiki\n---\n# Bố trí nguồn laser\n\nĐầu SMA chỉ đi vào bộ Q, không vào cái nào khác.\n'


def promote(root, *wiki_notes):
    learner = learner_for(root)
    return learner._promote_sync(
        'brain', {'wiki': list(wiki_notes)}, learner.read_config(), WIKI_ONLY, allow_write=True
    )


def wiki_note(title, body, **extra):
    return {'title': title, 'body': body, 'density': 3, 'provenance': 'user', **extra}


def owner_case_conflict_on_an_uncommitted_page():
    for folder in ('wiki', '07 - Wiki'):
        root = new_brain(folder)
        page = root / folder / f'{PAGE_TITLE}.md'
        put(page, CHAT_PAGE)  # written by chat, never committed
        report = promote(
            root,
            wiki_note('Laser UV', 'Quan điểm khác: đầu SMA đi cả bộ R.', conflict_with=PAGE_TITLE),
        )
        still_there = page.exists()
        check(
            f'[{folder}] trang chat vừa tạo KHÔNG bị xoá sau lượt học báo mâu thuẫn',
            still_there,
            report.get('blocked'),
        )
        content = page.read_text(encoding='utf-8') if still_there else ''
        check(f'[{folder}] nội dung chat còn nguyên', 'Đầu SMA chỉ đi vào bộ Q' in content)
        check(
            f'[{folder}] và có thêm mục Mâu thuẫn', '## Mâu thuẫn' in content and 'bộ R' in content
        )
        questions = (root / folder / '_open-questions.md').read_text(encoding='utf-8')
        check(
            f'[{folder}] câu hỏi mở trỏ đúng trang',
            f'[[{PAGE_TITLE}]]: mâu thuẫn' in questions,
            questions,
        )
        check(
            f'[{folder}] không path nào bị coi là ngoài phạm vi',
            not any('ngoài scope' in reason for reason in report.get('blocked', [])),
            report.get('blocked'),
        )
        check(
            f'[{folder}] lượt học được commit (có thể hoàn tác như mọi lượt học)',
            bool(report.get('commit')),
            report,
        )


def new_page_in_lower_case_wiki_survives():
    root = new_brain('wiki')
    report = promote(root, wiki_note('Đầu nối SMA', 'Đầu SMA nối bộ Q với nguồn laser.'))
    check(
        'trang lượt học vừa tạo trong wiki/ thường còn trên đĩa',
        (root / 'wiki' / 'Đầu nối SMA.md').exists(),
        report,
    )
    last_commit = git(root, '-c', 'core.quotepath=false', 'show', '--name-only', 'HEAD').stdout
    check('và đã commit', 'Đầu nối SMA.md' in last_commit)


def open_question_uses_the_real_page_name():
    root = new_brain('wiki')
    put(root / 'wiki' / 'Phễu bán hàng 8 + 2.md', '---\ntype: wiki\n---\nPhễu.\n')
    commit_all(root, 'phễu')
    promote(root, wiki_note('Phễu', 'Ý khác về phễu.', conflict_with='phễu bán hàng 8+2'))
    questions = (root / 'wiki' / '_open-questions.md').read_text(encoding='utf-8')
    check(
        'câu hỏi mở ghi tên trang thật, không phải chuỗi model đưa',
        '[[Phễu bán hàng 8 + 2]]' in questions,
        questions,
    )


def hard_reset_keeps_untracked_files():
    root = new_brain('wiki')
    put(root / 'ngoai' / 'moi.md', 'file chưa theo dõi\n')
    put(root / 'wiki' / 'index.md', '# Index\nđã sửa\n')
    restored = git_brain.hard_reset_paths(str(root), ['ngoai/moi.md', 'wiki/index.md'])
    check('file chưa có trong git: để nguyên trên đĩa', (root / 'ngoai' / 'moi.md').exists())
    check(
        'file đã có trong git vẫn được đưa về HEAD, dù cùng lô có file chưa theo dõi',
        (root / 'wiki' / 'index.md').read_text(encoding='utf-8') == '# Index\n'
        and restored == ['wiki/index.md'],
        restored,
    )


def scope_uses_the_real_folders():
    root = new_brain('wiki')
    scope = LearnFeature._scope_cho_phep(str(root), root / 'memory', root / 'wiki', None)
    check('phạm vi có wiki/ thường của brain này', 'wiki' in scope and 'memory' in scope, scope)
    outside = LearnFeature._scope_cho_phep(str(root), Path(tempfile.gettempdir()))
    check('thư mục ngoài brain không được thêm vào phạm vi', 'tmp' not in ' '.join(outside), scope)


owner_case_conflict_on_an_uncommitted_page()
new_page_in_lower_case_wiki_survives()
open_question_uses_the_real_page_name()
hard_reset_keeps_untracked_files()
scope_uses_the_real_folders()

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_learn_khong_xoa_wiki: all pass')
