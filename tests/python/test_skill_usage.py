"""Skill telemetry sidecar (skill_usage). Run by hand or in CI:

    python tests/run.py skill_usage

No pytest, no network. Everything lives in temp folders; nothing is left outside them.
Covers: bump counts correctly, atomic writes, missing file, corrupt JSON, an unwritable brain
root, concurrent calls (no lost bumps), and is_stale (pinned / used / too young / old enough).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import ast
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-usagetest-'))

import git_brain  # noqa: E402
import mcp_hub  # noqa: E402
import skill_usage  # noqa: E402

_fails = []
DAY = 86400
SIDECAR_REL = 'Naota/skill-usage.json'
GITIGNORE_COMMIT = 'chore: cập nhật .gitignore brain'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def check_no_raise(name, action):
    """Run `action`; a raise becomes a FAIL that names the exception instead of crashing."""
    try:
        action()
        check(name, True)
    except Exception as error:
        check(f'{name} (raised {error!r})', False)


def scratch(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix))


def use_count(root, slug):
    return skill_usage.read_usage(root).get(slug, {}).get('use_count')


# ---- Missing file ----
brain = scratch('naota-usagebrain-')
check('brain chưa có sidecar → read_usage trả {}', skill_usage.read_usage(brain) == {})

# ---- bump ----
skill_usage.bump(brain, 'viet-email')
first = skill_usage.read_usage(brain)
email_record = first.get('viet-email', {})
check('bump lần 1 tạo bản ghi', 'viet-email' in first)
check('bump lần 1 → use_count = 1', email_record.get('use_count') == 1)
check('bump lần 1 đặt created_at', email_record.get('created_at'))
check('bump lần 1 đặt first_used_at', email_record.get('first_used_at'))

skill_usage.bump(brain, 'viet-email')
check('bump lần 2 → use_count = 2', use_count(brain, 'viet-email') == 2)

skill_usage.bump(brain, 'skill-khac')
check('bump slug khác không đè slug cũ', use_count(brain, 'viet-email') == 2)
check('bump slug khác tạo bản ghi riêng', use_count(brain, 'skill-khac') == 1)

# ---- Location ----
check(
    'sidecar nằm ở Naota/skill-usage.json',
    skill_usage.usage_path(brain) == brain / 'Naota' / 'skill-usage.json',
)
check('sidecar thật sự tồn tại trên đĩa', skill_usage.usage_path(brain).is_file())

# ---- A corrupt file must NOT break anything ----
skill_usage.usage_path(brain).write_text('{ day khong phai json', encoding='utf-8')
check('sidecar hỏng → read_usage trả {} chứ không raise', skill_usage.read_usage(brain) == {})
check_no_raise('sidecar hỏng → bump không raise', lambda: skill_usage.bump(brain, 'viet-email'))

# ---- An unwritable brain root still does not raise ----
# Trick: pass an ordinary FILE as the brain root. _write_atomic then does mkdir("<file>/Naota")
# and the OS raises NotADirectoryError/FileExistsError on EVERY platform. Do NOT use a path like
# "/khong/ton/tai": on Windows "/" resolves to the current drive, so mkdir SUCCEEDS, the except
# branch never runs (a fake test) and junk lands on the real disk. CI here is win32, so this is a
# real failure, not a theoretical one.
handle, bogus_path = tempfile.mkstemp(prefix='naota-usagebogus-')
os.close(handle)
file_as_root = Path(bogus_path)
check_no_raise(
    'brain root không ghi được → bump nuốt lỗi, không raise',
    lambda: skill_usage.bump(file_as_root, 'x'),
)
check('brain root không ghi được → read_usage trả {}', skill_usage.read_usage(file_as_root) == {})
check(
    'brain root không ghi được → không có gì được tạo dưới file đó',
    file_as_root.is_file() and not (file_as_root / 'Naota').exists(),
)
os.unlink(bogus_path)

# ---- Concurrent calls: _LOCK must serialize read-modify-write, losing no bump ----
# The assertion is EXACTLY 80, not a range. bump runs in one process and _LOCK wraps the whole
# read-modify-write, so 80 is the only correct result. A range (0 < n <= 80) would stay green
# with _LOCK removed even though bumps were lost to the race, proving only "it did not crash",
# which this test is not here to prove.
THREADS, BUMPS_EACH = 4, 20
race_brain = scratch('naota-usagepar-')


def hammer():
    for _ in range(BUMPS_EACH):
        skill_usage.bump(race_brain, 'dua-xe')


workers = [threading.Thread(target=hammer) for _ in range(THREADS)]
for worker in workers:
    worker.start()
for worker in workers:
    worker.join()
raced = use_count(race_brain, 'dua-xe') or 0
check(f'4 luồng x 20 bump → không mất bump nào, use_count={raced} (phải đúng 80)', raced == 80)

# ---- is_stale ----
now = time.time()
long_ago = now - 40 * DAY
recently = now - 3 * DAY


def record(count, created, pinned=False):
    return {'use_count': count, 'created_at': created, 'pinned': pinned}


# (label, usage record, file mtime, expected)
STALENESS_CASES = [
    ('pinned → không bao giờ stale', record(0, long_ago, pinned=True), None, False),
    ('có use_count > 0 → không bao giờ stale', record(5, long_ago), None, False),
    ('use=0 nhưng mới tạo → chưa stale', record(0, recently), None, False),
    ('use=0 + đủ già → stale', record(0, long_ago), None, True),
    ('không có bản ghi + mtime cũ → stale (fallback mtime)', {}, long_ago, True),
    ('không có bản ghi + mtime mới → chưa stale', {}, recently, False),
    ('không có bản ghi + không có mtime → không stale (không đủ căn cứ)', {}, None, False),
    # A HAND-CORRUPTED sidecar: is_stale must not raise or take down the Studio page. (Final
    # pre-release review: main.py:2166 and skill_usage.py once did a bare int(...) with no type
    # guard, so {"slug": "hello"} or {"slug": {"use_count": "abc"}} raised, GET /skills
    # returned 500, and bump swallowed the error and left the bad record there forever.)
    # Case A: the slug's record is a STRING instead of a dict (e.g. '{"demo": "hello"}').
    (
        'is_stale: bản ghi là CHUỖI thay vì dict -> không raise, coi như chưa đủ căn cứ',
        'hello',
        None,
        False,
    ),
    (
        'is_stale: bản ghi là CHUỖI + có mtime cũ -> fallback tính theo mtime, không sập',
        'hello',
        long_ago,
        True,
    ),
    # Case B: a dict whose use_count is a NON-NUMERIC string (e.g. '{"use_count": "abc"}').
    (
        'is_stale: use_count là chuỗi không-phải-số -> không raise, coi như 0 rồi xét tuổi',
        record('abc', long_ago),
        None,
        True,
    ),
    (
        'is_stale: use_count là chuỗi không-phải-số + bản ghi mới tạo -> không raise, chưa stale',
        record('abc', recently),
        None,
        False,
    ),
]
for label, usage_record, mtime, expected in STALENESS_CASES:
    check(label, skill_usage.is_stale(usage_record, mtime, now) is expected)

# ---- bump: a corrupt record must HEAL on the next bump instead of staying stuck ----
healing_brain = scratch('naota-usagecorrupt-')
healing_sidecar = skill_usage.usage_path(healing_brain)
healing_sidecar.parent.mkdir(parents=True, exist_ok=True)


def plant_sidecar(content):
    healing_sidecar.write_text(json.dumps(content, ensure_ascii=False), encoding='utf-8')


def bump_demo():
    skill_usage.bump(healing_brain, 'demo')


# Case A: bump('demo') while demo's record is a STRING instead of a dict.
plant_sidecar({'demo': 'hello'})
check_no_raise('bump: bản ghi slug là CHUỖI thay vì dict -> không raise', bump_demo)
healed = skill_usage.read_usage(healing_brain)
check(
    'bump: bản ghi chuỗi hỏng -> tự lành thành dict, use_count=1',
    isinstance(healed.get('demo'), dict) and healed.get('demo', {}).get('use_count') == 1,
)

# Case B: bump('demo') while the record is a dict whose use_count is a NON-NUMERIC string.
plant_sidecar({'demo': {'use_count': 'abc'}})
check_no_raise('bump: use_count là chuỗi không-phải-số -> không raise', bump_demo)
check(
    'bump: use_count hỏng -> tự lành thành 1 (coi hỏng như 0 rồi +1), KHÔNG kẹt mãi mãi',
    use_count(healing_brain, 'demo') == 1,
)

# One more bump: the record REALLY healed (not dodged once and broke again), so the next bump
# adds up normally instead of re-healing every time (which would stay stuck at 1).
bump_demo()
check(
    'bump: sau khi lành, lần bump tiếp theo cộng dồn bình thường (use_count=2)',
    use_count(healing_brain, 'demo') == 2,
)


# ---- naota_use_skill (mcp_hub): the bump happens at the single choke point ----
# REAL behaviour through the handler (route["naota_use_skill"]["call"]), not a source scan: a
# string scan cannot tell live code from comments or dead code.
def make_skill_brain(prefix, slug, content):
    root = scratch(prefix)
    skill_dir = root / 'skills' / slug
    skill_dir.mkdir(parents=True)
    (skill_dir / 'SKILL.md').write_text(content, encoding='utf-8')
    return root


def use_skill_handler(root):
    _tools, route = mcp_hub._builtin_tools('auto', str(root))
    return route


HUB_SLUG = 'skill-that-ban-dung-thu'
HUB_CONTENT = (
    '---\nname: Demo\ndescription: skill demo cho test hub\ngroup: Test\n---\n'
    'Noi dung that cua skill, dung de doi chieu return value.'
)
hub_brain = make_skill_brain('naota-hubtest-', HUB_SLUG, HUB_CONTENT)
hub_route = use_skill_handler(hub_brain)
check(
    '_builtin_tools đăng ký naota_use_skill khi có vault_root thật', 'naota_use_skill' in hub_route
)
use_skill = hub_route['naota_use_skill']['call']

loaded = asyncio.run(use_skill({'name': HUB_SLUG}))
check(
    'handler trả đúng nội dung SKILL.md thật (bump không nuốt/đổi kết quả trả về)',
    loaded == HUB_CONTENT,
)
check('gọi naota_use_skill lần 1 → use_count = 1', use_count(hub_brain, HUB_SLUG) == 1)

asyncio.run(use_skill({'name': HUB_SLUG}))
check('gọi naota_use_skill lần 2 → use_count = 2', use_count(hub_brain, HUB_SLUG) == 2)

# A mistyped slug must NOT be counted and must NOT create a junk record.
typo_reply = asyncio.run(use_skill({'name': 'slug-khong-ton-tai'}))
check('slug sai → trả lỗi rõ ràng (bắt đầu bằng ERROR)', typo_reply.startswith('ERROR'))
check(
    'slug sai → KHÔNG tạo bản ghi rác cho slug đó',
    'slug-khong-ton-tai' not in skill_usage.read_usage(hub_brain),
)
check(
    'slug sai → không đếm nhầm sang skill khác (use_count không đổi)',
    use_count(hub_brain, HUB_SLUG) == 2,
)

# A broken sidecar (Naota/ occupied by a plain FILE, so bump's mkdir fails) must not break
# loading the skill. This is skill_usage.bump's core fault-tolerance contract.
BROKEN_SLUG = 'skill-sidecar-hong'
BROKEN_CONTENT = '---\nname: Demo2\ndescription: skill sidecar hong\ngroup: Test\n---\nNoi dung 2.'
broken_brain = make_skill_brain('naota-hubtest-broken-', BROKEN_SLUG, BROKEN_CONTENT)
(broken_brain / 'Naota').write_text('chiem cho, khong phai thu muc', encoding='utf-8')
use_broken_skill = use_skill_handler(broken_brain)['naota_use_skill']['call']
try:
    broken_reply = asyncio.run(use_broken_skill({'name': BROKEN_SLUG}))
    check(
        'sidecar hỏng (Naota/ bị file chiếm chỗ) → handler vẫn trả nội dung thật, không raise',
        broken_reply == BROKEN_CONTENT,
    )
except Exception as error:
    check(f'sidecar hỏng → handler không raise (raised {error!r})', False)

shutil.rmtree(hub_brain, ignore_errors=True)
shutil.rmtree(broken_brain, ignore_errors=True)

# ---- GET /skills exposes usage: STRUCTURE checked through AST (not a raw string scan) ----
# Testing the endpoint's behaviour would mean importing the real main.py and building the whole
# FastAPI app (heavy, with import side effects), which this suite deliberately avoids (settled in
# the brief). read_usage/is_stale themselves are covered by the behaviour tests above (sidecar
# read/write, every is_stale branch). What remains, accepted as enough: prove GET /skills is
# REALLY wired to both functions, via AST rather than string matching, which cannot tell live
# code from comments or dead code (lesson from test_skill_caps.py, see its notes).
#
# Limits, stated plainly: this is still STATIC analysis and does not run the endpoint. It proves
# skills_index CALLS skill_usage.read_usage/is_stale and assigns is_stale(...) DIRECTLY to the
# "stale" key of the returned dict. It does not prove the real HTTP response carries the right
# value at runtime (a skill_router or FastAPI serialisation bug, say), and it is not immune to
# every form of dead code (ast.walk still sees code inside "if False:"); it is one notch stronger
# than a raw string scan.
main_tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))


def find_function(name):
    return next(
        (
            node
            for node in ast.walk(main_tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        ),
        None,
    )


def _is_call_to(node, module, attr):
    """True when `node` is a call `<module>.<attr>(...)` (an AST Call, not a string or comment)."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == attr
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == module
    )


# Building the index moved out of the handler into the plain function `skills_index`, so
# Telegram can call it without invoking a route handler as a function. The handler is now a thin
# HTTP shell an AST scan would find nothing in, so the function carrying the behaviour is
# inspected rather than the old name.
skills_index = find_function('skills_index')
check(
    'tìm thấy hàm skills_index (lõi của GET /skills) trong main.py (AST)', skills_index is not None
)

# And the handler must really use that core rather than rebuild another path.
route_handler = find_function('list_skills')
check(
    'handler GET /skills gọi skills_index (không tự dựng lại)',
    route_handler is not None
    and any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == 'skills_index'
        for node in ast.walk(route_handler)
    ),
)


def returned_dict_keys(function):
    """Constant keys of every dict literal in `function`, with the value node of each."""
    for node in ast.walk(function):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant):
                    yield key.value, value


if skills_index is not None:
    read_usage_assigned = any(
        isinstance(node, ast.Assign) and _is_call_to(node.value, 'skill_usage', 'read_usage')
        for node in ast.walk(skills_index)
    )
    check('skills_index gọi skill_usage.read_usage(...) và gán vào biến (AST)', read_usage_assigned)
    check(
        'skills_index gọi skill_usage.is_stale(...) (AST)',
        any(_is_call_to(node, 'skill_usage', 'is_stale') for node in ast.walk(skills_index)),
    )
    dict_entries = list(returned_dict_keys(skills_index))
    keys_seen = {key for key, _value in dict_entries}
    stale_wired = any(
        key == 'stale' and _is_call_to(value, 'skill_usage', 'is_stale')
        for key, value in dict_entries
    )
    check(
        "key 'stale' trong dict trả về được gán TRỰC TIẾP từ skill_usage.is_stale(...) "
        '(AST - chặn kiểu gọi rồi vứt kết quả, không nối vào response)',
        stale_wired,
    )
    check("dict trả về của GET /skills có key 'use_count'", 'use_count' in keys_seen)
    check("dict trả về của GET /skills có key 'last_used_at'", 'last_used_at' in keys_seen)

# ---- The sidecar is runtime state: gitignored and kept out of the backup mirror ----
check('_GITIGNORE có Naota/skill-usage.json', SIDECAR_REL in git_brain._GITIGNORE)
check('_backup_skip bỏ qua sidecar', git_brain._backup_skip(f'brain/{SIDECAR_REL}') is True)
check(
    '_backup_skip KHÔNG bỏ nhầm skill thật',
    git_brain._backup_skip('brain/skills/viet-email/SKILL.md') is False,
)

# Reconciling an old brain: an existing .gitignore missing the new line gets it APPENDED, not
# overwritten.
old_brain = scratch('naota-gitest-')
gitignore = old_brain / '.gitignore'
gitignore.write_text('# cua toi\nrieng-cua-toi/\n', encoding='utf-8')
reconciled = git_brain._ensure_gitignore_lines(old_brain)
gitignore_text = gitignore.read_text(encoding='utf-8')
check('reconcile báo có thay đổi', reconciled is True)
check('reconcile GIỮ dòng user tự thêm', 'rieng-cua-toi/' in gitignore_text)
check('reconcile thêm dòng sidecar', SIDECAR_REL in gitignore_text)
check('reconcile lần 2 là no-op', git_brain._ensure_gitignore_lines(old_brain) is False)

# The bytes on disk must be LF: write_text without newline="\n" turns \n into os.linesep (CRLF on
# Windows). That is harmless today only thanks to core.autocrlf=true; a deploy with
# autocrlf=false would turn a merge onto the committed LF .gitignore into a WHOLE-FILE line-ending
# diff. Read BINARY, not text (read_text maps CRLF back to \n and would never see it).
check('reconcile ghi LF thuần, không CRLF (đọc nhị phân)', b'\r\n' not in gitignore.read_bytes())

fresh_brain = scratch('naota-gifresh-')
git_brain._ensure_gitignore_lines(fresh_brain)
check(
    'file .gitignore dựng mới cũng LF thuần',
    b'\r\n' not in (fresh_brain / '.gitignore').read_bytes(),
)


# ---- The .gitignore fix-up commit MUST take BrainLock ----
# Why it matters: commit_paths runs `git commit`, which commits the WHOLE INDEX. If a learn or
# curator run has just `git add`ed its file, the 'chore:' commit would sweep that knowledge into
# a commit that never shows in the Review UI and that revert_last_learn cannot undo. Behaviour
# test: hold BrainLock (as if learn were writing), call ensure_git_repo, and expect NO new commit.
# Everything runs in a temp folder, never in the real repo or real brains.
def git(root, *args):
    return subprocess.run(
        ['git', '-C', str(root), *args],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )


def commit_count(root):
    return len(git(root, 'log', '--oneline').stdout.strip().splitlines())


def make_old_brain_repo():
    """An OLD brain: already a repo whose .gitignore lacks the sidecar line (like brains/Brain Default)."""
    root = scratch('naota-gilock-')
    (root / '.gitignore').write_text('Naota/learn-log/\n', encoding='utf-8', newline='\n')
    git(root, 'init')
    git(root, 'config', 'user.email', 'test@localhost')
    git(root, 'config', 'user.name', 'Test')
    git(root, 'add', '.gitignore')
    git(root, 'commit', '-m', 'chore: baseline')
    return root


if not git_brain.has_git():
    # Deliberately a FAIL, not a silent skip: a silently skipped test is an always-green test,
    # the trap this file already fell into once (see the exactly-80 note above). git is a hard
    # dependency of the feature under test; without git, git_brain is meaningless.
    check('máy không có git → KHÔNG kiểm được khoá lúc commit (cần git dựng repo tạm)', False)
else:
    repo = make_old_brain_repo()
    commits_before = commit_count(repo)

    held_lock = git_brain.BrainLock(str(repo), timeout=1)
    check(
        'dựng được cảnh: giành BrainLock trước (giả lập learn đang ghi)',
        held_lock.acquire() is True,
    )
    started = time.time()
    try:
        locked_result = git_brain.ensure_git_repo(str(repo))
    finally:
        held_lock.release()
    blocked_for = time.time() - started

    check(
        'kẹt khoá → ensure_git_repo vẫn trả ok (không gãy luồng bật học)',
        locked_result.get('ok') is True and locked_result.get('created') is False,
    )
    check(
        'kẹt khoá → KHÔNG sinh commit nào (không cuốn index của learn đang chạy)',
        commit_count(repo) == commits_before,
    )
    check(
        'kẹt khoá → .gitignore trên đĩa VẪN được vá (git đọc ignore từ working tree)',
        SIDECAR_REL in (repo / '.gitignore').read_text(encoding='utf-8'),
    )
    # ensure_git_repo is called DIRECTLY (not via asyncio.to_thread) from two async handlers, and
    # BrainLock.acquire() waits with a BLOCKING time.sleep, so a long wait freezes the WHOLE
    # event loop. It must fail fast (timeout=1.0), not use the 30 s default. The 10 s threshold
    # is generous for slow CI yet still catches a return to 30 s. It times the locked call above,
    # so it costs no extra run time.
    check(
        f'kẹt khoá → fail nhanh, không treo event loop (chặn {blocked_for:.2f}s, phải < 10s)',
        blocked_for < 10,
    )

    # With the lock free, the next call commits normally, with the chore: prefix.
    git_brain.ensure_git_repo(str(repo))
    free_log = git(repo, 'log', '--oneline').stdout
    check(
        'thả khoá → lần gọi sau commit được đúng 1 commit vá .gitignore',
        len(free_log.strip().splitlines()) == commits_before + 1,
    )
    check(
        "commit vá .gitignore mang prefix 'chore:' (không lọt Review UI / không bị undo)",
        GITIGNORE_COMMIT in free_log,
    )
    check(
        'commit vá .gitignore KHÔNG khớp LEARN_COMMIT_PREFIXES',
        not any(GITIGNORE_COMMIT.startswith(prefix) for prefix in git_brain.LEARN_COMMIT_PREFIXES),
    )
    check(
        'sau khi commit xong, working tree sạch (.gitignore không còn dirty)',
        not git_brain.working_tree_dirty(str(repo)),
    )

if _fails:
    print(f'\nFAIL - test_skill_usage: {len(_fails)} lỗi: {_fails}')
    sys.exit(1)
print('\nOK - test_skill_usage: tất cả pass')
