"""mirror_skills copies whole skill trees into .claude/skills behind a stat-signature gate.

Run by hand or in CI:

    python tests/run.py system_sync

No pytest, no network; every brain is a throwaway folder. Covered here:
- nested folders (references/, scripts/) and binary files copy over byte for byte;
- a changed sibling file is picked up even when SKILL.md stays the same (a real past bug);
- skills under .disabled are skipped, and the mirror is add-only (foreign files survive);
- an unchanged tree is neither copied again nor read and hashed again;
- concurrency, forced with Events instead of sleeps, split into two separate claims: the
  re-check inside the lock (a late thread does not repeat finished work) and the lock itself
  (two threads never copy over each other; this check goes red when the lock is removed);
- three traps of the signature cache: a source edited mid-copy, a copy that fails once, and a
  skill that always fails and must not drag the whole brain into a full copy each turn.

The end of the file guards sync_brain against a deadlock. The module `_LOCK` is a plain,
non-reentrant Lock that sync_brain holds while calling mirror_skills, so mirror_skills taking
it again would hang forever. The real sync_brain runs on a daemon thread with a bounded join,
which turns a hang into a named FAIL. A separate static AST scan backs it up.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import ast
import os
import shutil
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-synctest-'))

import system_sync  # noqa: E402

_fails = []
_scratch_roots = []

PNG_V1 = b'\x89PNG\r\n\x1a\n binary'
PNG_V2 = b'\x89PNG\r\n\x1a\n DOI ROI'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def scratch_root(prefix):
    root = Path(tempfile.mkdtemp(prefix=prefix))
    _scratch_roots.append(root)
    return root


def write_utf8(path, text):
    path.write_text(text, encoding='utf-8')


def one_file_skill(prefix, slug, description):
    """A brain holding a single skill whose folder is just SKILL.md."""
    root = scratch_root(prefix)
    skill_dir = root / 'skills' / slug
    skill_dir.mkdir(parents=True)
    write_utf8(
        skill_dir / 'SKILL.md', f'---\nname: Chỉ 1 file\ndescription: {description}\n---\nthân\n'
    )
    return root


def build_tree_brain(prefix):
    """One skill with nested folders plus one disabled skill. Returns (root, skill, mirror)."""
    root = scratch_root(prefix)
    skill_dir = root / 'skills' / 'co-tai-lieu'
    for sub in ('references', 'scripts'):
        (skill_dir / sub).mkdir(parents=True)
    write_utf8(
        skill_dir / 'SKILL.md', '---\nname: Có tài liệu\ndescription: Thử cây con.\n---\nthân\n'
    )
    write_utf8(skill_dir / 'references' / 'chi-tiet.md', 'chi tiết v1\n')
    write_utf8(skill_dir / 'scripts' / 'chay.py', "print('hi')\n")
    (skill_dir / 'anh.png').write_bytes(PNG_V1)
    disabled_dir = root / 'skills' / '.disabled' / 'da-tat'
    disabled_dir.mkdir(parents=True)
    write_utf8(disabled_dir / 'SKILL.md', '---\nname: Đã tắt\n---\nx\n')
    return root, skill_dir, root / '.claude' / 'skills' / 'co-tai-lieu'


@contextmanager
def wrapped_copy2(make_wrapper):
    """Swap shutil.copy2 for make_wrapper(real_copy2) for the duration of the block."""
    real_copy2 = shutil.copy2
    shutil.copy2 = make_wrapper(real_copy2)
    try:
        yield
    finally:
        shutil.copy2 = real_copy2


def counting_copy2(sink):
    """copy2 wrapper factory that records each destination in `sink`."""

    def factory(real_copy2):
        def spy(src, dst, *args, **kwargs):
            sink.append(str(dst))
            return real_copy2(src, dst, *args, **kwargs)

        return spy

    return factory


def check_mirror_file(name, path, expected, binary=False):
    """The mirror copy must exist and hold `expected`; a missing file is a FAIL."""
    try:
        actual = path.read_bytes() if binary else path.read_text(encoding='utf-8')
    except FileNotFoundError:
        check(name, False)
        return
    check(name, actual == expected)


# ---- Recursive copy ----
TREE_ROOT, TREE_SKILL, TREE_MIRROR = build_tree_brain('naota-mirror-')
system_sync.mirror_skills(TREE_ROOT)
check('mirror có SKILL.md', (TREE_MIRROR / 'SKILL.md').is_file())
check('mirror có references/chi-tiet.md', (TREE_MIRROR / 'references' / 'chi-tiet.md').is_file())
check('mirror có scripts/chay.py', (TREE_MIRROR / 'scripts' / 'chay.py').is_file())
mirrored_png = TREE_MIRROR / 'anh.png'
check(
    'mirror giữ nguyên byte của file nhị phân',
    mirrored_png.is_file() and mirrored_png.read_bytes() == PNG_V1,
)
check('KHÔNG mirror skill đã tắt', not (TREE_ROOT / '.claude' / 'skills' / 'da-tat').exists())

# ---- A file under references/ changes, SKILL.md does not: the mirror must follow ----
write_utf8(TREE_SKILL / 'references' / 'chi-tiet.md', 'chi tiết v2\n')
system_sync.mirror_skills(TREE_ROOT)
check_mirror_file(
    'đổi references/ (SKILL.md không đổi) -> mirror nhận bản mới',
    TREE_MIRROR / 'references' / 'chi-tiet.md',
    'chi tiết v2\n',
)

# ---- A sibling file next to SKILL.md changes: the mirror must follow too ----
(TREE_SKILL / 'anh.png').write_bytes(PNG_V2)
system_sync.mirror_skills(TREE_ROOT)
check_mirror_file(
    'đổi file phụ ngang hàng (SKILL.md không đổi) -> mirror nhận bản mới',
    mirrored_png,
    PNG_V2,
    binary=True,
)

# ---- Add-only: a file the user dropped into the mirror stays ----
write_utf8(TREE_MIRROR / 'nguoi-dung-them.md', 'giữ tôi lại\n')
write_utf8(
    TREE_SKILL / 'SKILL.md', '---\nname: Có tài liệu\ndescription: Đổi để ép copy.\n---\nthân 2\n'
)
system_sync.mirror_skills(TREE_ROOT)
check('add-only: không xoá file lạ ở mirror', (TREE_MIRROR / 'nguoi-dung-them.md').is_file())

# ---- Nothing changed: no copy at all ----
# Comparing mtimes proves nothing: copy2 carries the SOURCE mtime over, so the target looks the
# same whether or not it was copied again. Counting real copy2 calls is the only honest test.
idle_copies = []
with wrapped_copy2(counting_copy2(idle_copies)):
    system_sync.mirror_skills(TREE_ROOT)
    system_sync.mirror_skills(TREE_ROOT)
check(
    f'không đổi gì -> KHÔNG copy lại lần nào (đếm được {len(idle_copies)})', len(idle_copies) == 0
)

# ---- Nothing changed: SKILL.md is no longer read and hashed ----
# What this proves: the old path read SKILL.md with Path.read_text to hash it, twice per skill
# (source and mirror) on every call, about 52 ms. The spy shows that path is gone.
# What it does NOT prove: that no file is read. copy2 uses open(), not Path.read_text, so a
# copy that still ran would slip past this spy. The copy counter above covers that; the two
# checks complement each other and should stay separate.
path_reads = []
real_read_text = Path.read_text
real_read_bytes = Path.read_bytes


def spy_read_text(self, *args, **kwargs):
    path_reads.append(str(self))
    return real_read_text(self, *args, **kwargs)


def spy_read_bytes(self, *args, **kwargs):
    path_reads.append(str(self))
    return real_read_bytes(self, *args, **kwargs)


Path.read_text = spy_read_text
Path.read_bytes = spy_read_bytes
try:
    system_sync.mirror_skills(TREE_ROOT)
finally:
    Path.read_text = real_read_text
    Path.read_bytes = real_read_bytes
check(
    f'không đổi gì -> KHÔNG còn đọc-và-băm SKILL.md (đếm được {len(path_reads)} lượt read_text/read_bytes)',
    len(path_reads) == 0,
)

# ---- Four threads on one root: none hangs ----
PARALLEL_ROOT, _, PARALLEL_MIRROR = build_tree_brain('naota-mirrorpar-')
finished_threads = []


def mirror_and_mark():
    system_sync.mirror_skills(PARALLEL_ROOT)
    finished_threads.append(1)


workers = [threading.Thread(target=mirror_and_mark) for _ in range(4)]
for worker in workers:
    worker.start()
for worker in workers:
    worker.join(timeout=20)
check('4 luồng đồng thời -> không treo, cả 4 xong', len(finished_threads) == 4)
check(
    '4 luồng đồng thời -> mirror vẫn đúng',
    (PARALLEL_MIRROR / 'references' / 'chi-tiet.md').is_file(),
)

# ---- Re-check inside the lock: a thread arriving after the first one finished copies nothing ----
# This covers the SECOND test of double-checked locking, not the lock itself: removing the lock
# but keeping the re-check still passes here (tried). The next section is what proves the lock.
# The forced gap: T2 reads the signature (tree changed, cache stale), then stalls before taking
# the lock. Meanwhile T1 copies, updates the cache and releases. T2 then gets a free lock; without
# a fresh signature check it would copy everything a second time for nothing.
# Ordering uses Events only. The brain is fresh so the cache is empty for every thread. T2 is held
# inside a patched _mirror_lock until T1 has really been joined. The skill has one file, so the
# copy2 count equals the number of copy passes: 1 is right, 2 is the bug.
RECHECK_ROOT = one_file_skill('naota-mirrorrace-', 'chi-1-file', 'Test đua khoá.')
t2_at_lock = threading.Event()  # T2 saw a stale signature and reached _mirror_lock
t1_joined = threading.Event()  # T1 is fully done: copied and released the lock
real_mirror_lock = system_sync._mirror_lock


def hold_t2_at_lock(key):
    if threading.current_thread().name == 'T2':
        t2_at_lock.set()
        if not t1_joined.wait(timeout=10):
            print('CẢNH BÁO: T1 không xong trong 10s - test đua có thể treo')
    return real_mirror_lock(key)


recheck_copies = []
system_sync._mirror_lock = hold_t2_at_lock
try:
    with wrapped_copy2(counting_copy2(recheck_copies)):
        late_thread = threading.Thread(
            target=lambda: system_sync.mirror_skills(RECHECK_ROOT), name='T2'
        )
        late_thread.start()
        t2_at_lock.wait(timeout=10)  # T2 now waits right at the lock door

        first_thread = threading.Thread(
            target=lambda: system_sync.mirror_skills(RECHECK_ROOT), name='T1'
        )
        first_thread.start()
        first_thread.join(timeout=10)  # T1 runs freely, copies and releases the lock
        t1_joined.set()  # only now may T2 ask for the (certainly free) lock

        late_thread.join(timeout=10)
finally:
    system_sync._mirror_lock = real_mirror_lock

# If T2 died before the hook, the count would still be 1 and prove nothing, so the gap itself
# has to be confirmed.
check('T2 đã tới cửa xin khoá (khe hở được ép thật)', t2_at_lock.is_set())
check(
    f're-check trong khoá: luồng tới sau khi luồng trước XONG -> không copy lặp '
    f'(đếm được {len(recheck_copies)})',
    len(recheck_copies) == 1,
)

# ---- The lock itself: two threads never copy2 onto the same target at once ----
# This is the check that goes red without the lock (verified: with it B copies 0 times, without
# it once). The lock exists because two concurrent copy2 calls on one file can tear it.
# A is parked INSIDE the copy loop (its copy2 hook waits), so A certainly holds the lock; then B
# runs. With the lock, B's acquire(blocking=False) fails and B returns having copied nothing.
# Without it, B's re-check still sees the stale cache (A has not written it yet) and B copies
# over A. Events only, no sleeps.
LOCK_ROOT = one_file_skill('naota-mirrorlock-', 'chi-1-file', 'Test khoá.')
a_inside_copy = threading.Event()  # A is inside the copy loop, holding the lock
b_done = threading.Event()  # B ran to the end
copies_by_thread = {'A': 0, 'B': 0}
a_paused_once = {'done': False}


def park_a_inside_copy(real_copy2):
    def spy(src, dst, *args, **kwargs):
        thread_name = threading.current_thread().name
        if thread_name in copies_by_thread:
            copies_by_thread[thread_name] += 1
        if thread_name == 'A' and not a_paused_once['done']:
            a_paused_once['done'] = True
            a_inside_copy.set()
            if not b_done.wait(timeout=10):
                print('CẢNH BÁO: B không xong trong 10s - test khoá có thể treo')
        return real_copy2(src, dst, *args, **kwargs)

    return spy


b_returned = []


def run_b():
    system_sync.mirror_skills(LOCK_ROOT)
    b_returned.append(1)  # only reached when mirror_skills really returned


with wrapped_copy2(park_a_inside_copy):
    thread_a = threading.Thread(target=lambda: system_sync.mirror_skills(LOCK_ROOT), name='A')
    thread_a.start()
    a_reached_copy = a_inside_copy.wait(timeout=10)

    thread_b = threading.Thread(target=run_b, name='B')
    thread_b.start()
    thread_b.join(timeout=10)  # B runs to completion while A is still stuck mid-copy
    b_done.set()
    thread_a.join(timeout=10)

check('A đã kẹt trong vòng copy (khe hở được ép thật)', a_reached_copy)
# Mirror of the T2 guard: "B copied 0 times" is also true when B never ran (empty target, join
# timeout), which would prove nothing. B must be shown to have finished.
check('B đã chạy trọn vẹn (khe hở được ép thật)', len(b_returned) == 1)
check(
    f"khoá: B KHÔNG copy đè khi A đang copy dở (B copy {copies_by_thread['B']} lần)",
    copies_by_thread['B'] == 0,
)

# ---- Source edited mid-copy: the update must not be lost ----
# The cache must store the signature of the snapshot the copy was based on, not one recomputed
# afterwards. POST /skills writing a skill mid-session really hits this path. Recomputing would
# record the NEW signature for OLD content, the fast path would skip forever, and the mirror
# would stay stale. The copy2 hook overwrites the source right after the first file is copied.
MIDCOPY_ROOT = scratch_root('naota-mirrormid-')
midcopy_skill = MIDCOPY_ROOT / 'skills' / 'skill-x'
midcopy_skill.mkdir(parents=True)
midcopy_source = midcopy_skill / 'SKILL.md'
write_utf8(midcopy_source, 'v1')
midcopy_mirror = MIDCOPY_ROOT / '.claude' / 'skills' / 'skill-x' / 'SKILL.md'
midcopy_edit = {'done': False}


def edit_source_after_first_copy(real_copy2):
    def spy(src, dst, *args, **kwargs):
        copied = real_copy2(src, dst, *args, **kwargs)
        if not midcopy_edit['done']:  # an outside write landing between copies
            midcopy_edit['done'] = True
            write_utf8(midcopy_source, 'v2-bản-mới')
            os.utime(midcopy_source, (1, 1))  # a clearly different mtime so the signature moves
        return copied

    return spy


with wrapped_copy2(edit_source_after_first_copy):
    system_sync.mirror_skills(MIDCOPY_ROOT)  # pass 1 copies v1, then the source jumps to v2

system_sync.mirror_skills(MIDCOPY_ROOT)  # pass 2 must notice the newer source and copy again
check(
    'nguồn đổi GIỮA CHỪNG lượt copy -> lượt sau vẫn bắt kịp, không mất cập nhật',
    midcopy_mirror.is_file() and midcopy_mirror.read_text(encoding='utf-8') == 'v2-bản-mới',
)

# ---- A copy that fails once is retried on the next pass ----
# A transient error (antivirus scan, open handle on Windows, the hazard _mirror_signature itself
# warns about) must not leave the skill missing until the process restarts.
RETRY_ROOT = scratch_root('naota-mirrorerr-')
for slug in ('skill-a', 'skill-b'):
    slug_dir = RETRY_ROOT / 'skills' / slug
    slug_dir.mkdir(parents=True)
    write_utf8(slug_dir / 'SKILL.md', f'nội dung {slug}')
retry_mirror = RETRY_ROOT / '.claude' / 'skills'
one_failure = {'fired': False}


def fail_skill_a_once(real_copy2):
    def spy(src, dst, *args, **kwargs):
        if not one_failure['fired'] and 'skill-a' in str(src):
            one_failure['fired'] = True
            raise PermissionError('giả lập AV quét đang giữ file')
        return real_copy2(src, dst, *args, **kwargs)

    return spy


with wrapped_copy2(fail_skill_a_once):
    system_sync.mirror_skills(RETRY_ROOT)  # pass 1: skill-a fails, skill-b still goes through

check('1 skill lỗi KHÔNG chặn skill khác', (retry_mirror / 'skill-b' / 'SKILL.md').is_file())
system_sync.mirror_skills(RETRY_ROOT)  # pass 2: the error is gone, skill-a must be retried
check(
    'skill copy lỗi -> lượt sau THỬ LẠI (không bị cache là đã xong)',
    (retry_mirror / 'skill-a' / 'SKILL.md').is_file(),
)

# ---- A permanently broken skill: only it is retried, healthy ones are left alone ----
# Permanent failures (MAX_PATH on deep references/, ACLs, a file locked by another process) do
# not heal. "Skip the cache on any error" would mean a full rglob plus copy of the WHOLE brain on
# every chat turn: measured at 161 ms per turn on a 27-skill, 135-file brain (18 ms with the fast
# path), worse than the 52 ms this cache was built to remove. The right shape: keep caching the
# signature but remember which slugs failed and retry only those.
BROKEN_ROOT = scratch_root('naota-mirrorperm-')
for slug in ('skill-hong', 'skill-lanh'):
    slug_dir = BROKEN_ROOT / 'skills' / slug
    (slug_dir / 'references').mkdir(parents=True)
    write_utf8(slug_dir / 'SKILL.md', f'nội dung {slug}')
    write_utf8(slug_dir / 'references' / 'phu.md', f'phụ {slug}')

copied_sources = []


def always_fail_broken_skill(real_copy2):
    def spy(src, dst, *args, **kwargs):
        copied_sources.append(str(src))
        if 'skill-hong' in str(src):
            raise PermissionError('hỏng VĨNH VIỄN, không bao giờ tự khỏi')
        return real_copy2(src, dst, *args, **kwargs)

    return spy


with wrapped_copy2(always_fail_broken_skill):
    system_sync.mirror_skills(BROKEN_ROOT)  # pass 1 copies everything, skill-hong fails
    copied_sources.clear()  # only the later passes matter
    system_sync.mirror_skills(BROKEN_ROOT)
    system_sync.mirror_skills(BROKEN_ROOT)

healthy_recopies = [src for src in copied_sources if 'skill-lanh' in src]
broken_retries = [src for src in copied_sources if 'skill-hong' in src]
check(
    f'skill hỏng vĩnh viễn: skill LÀNH không bị chép lại mỗi lượt (chép lại {len(healthy_recopies)} lần)',
    len(healthy_recopies) == 0,
)
check(
    f'skill hỏng vĩnh viễn: vẫn được thử lại đều (thử {len(broken_retries)} lần / 2 lượt)',
    len(broken_retries) > 0,
)

# ---- CRITICAL 1: disabling then re-enabling a skill must not lose its mirror for good ----
# This replays the exact steps of the /skills/toggle endpoint in server/main.py:
#   disable: rename skills/<slug> into skills/.disabled/<slug>, rmtree the mirror, then call
#            mirror_skills(root) right there (the line added to fix CRITICAL 1);
#   enable:  rename back, then call mirror_skills(root) (unchanged).
# Why the disable branch needs that call: rename keeps st_mtime_ns and st_size, so without it the
# enable branch computes the very signature the cache remembered from before the disable. The
# fast path then believes nothing changed and never recreates the mirror deleted on disable,
# until the process restarts. Set DISABLE_CALLS_MIRROR = False to watch this go red as it did
# before the fix (checked by hand, see b4-final-fix-report.md).
DISABLE_CALLS_MIRROR = True  # patched main.py: the disable branch does call mirror_skills

TOGGLE_ROOT = Path(tempfile.mkdtemp(prefix='naota-mirrortoggle-'))
TOGGLE_SLUG = 'bat-tat'
toggle_skill = TOGGLE_ROOT / 'skills' / TOGGLE_SLUG
toggle_skill.mkdir(parents=True)
write_utf8(toggle_skill / 'SKILL.md', '---\nname: Bật tắt\ndescription: Test toggle.\n---\nthân\n')
toggle_disabled = TOGGLE_ROOT / 'skills' / '.disabled' / TOGGLE_SLUG
toggle_mirror = TOGGLE_ROOT / '.claude' / 'skills' / TOGGLE_SLUG / 'SKILL.md'

system_sync.mirror_skills(TOGGLE_ROOT)  # first mirror, as the first chat's build_system_prompt does
check('toggle: sau mirror đầu tiên -> có mirror', toggle_mirror.is_file())

# Disable, as main.py does: move into .disabled, then delete the mirror.
toggle_disabled.parent.mkdir(parents=True, exist_ok=True)
toggle_skill.rename(toggle_disabled)
if toggle_mirror.parent.is_dir():
    shutil.rmtree(toggle_mirror.parent)
if DISABLE_CALLS_MIRROR:
    system_sync.mirror_skills(TOGGLE_ROOT)  # the CRITICAL 1 fix in the disable branch
check('toggle: sau TẮT -> mirror đã gỡ', not toggle_mirror.is_file())

# Enable again, as main.py does: move back, then mirror.
toggle_disabled.rename(toggle_skill)
system_sync.mirror_skills(TOGGLE_ROOT)
check('toggle: TẮT rồi BẬT lại -> mirror PHẢI được tạo lại (CRITICAL 1)', toggle_mirror.is_file())

shutil.rmtree(TOGGLE_ROOT, ignore_errors=True)


# ---- Regression guard: sync_brain must not deadlock ----
# Do not drop this as a duplicate of the AST scan below. `_LOCK` in system_sync.py is a plain
# threading.Lock, not an RLock. sync_brain holds it (`with _LOCK:`) and calls mirror_skills(root)
# inside that block. mirror_skills was deliberately given its own lock (_MIRROR_LOCKS, guarded by
# _MIRROR_LOCKS_GUARD) so it never touches _LOCK; see mirror-skills-tree, "Sáu blocker cũ...",
# blocker 3. Review only confirmed that by eye once. Nothing stops a later edit from acquiring
# _LOCK inside mirror_skills/_mirror_lock/_mirror_signature, and then the thread holding it asks
# for it again and hangs forever: no exception, no log. sync_brain runs on the hot path
# (build_system_prompt for every dashboard, Telegram, Kanban, loop and reminder turn), so the
# hang would hit the first chat of every brain, and before this guard no test called sync_brain
# or ensure_synced at all.
#
# Testing a hang without hanging: calling sync_brain on the main thread would block CI for many
# minutes with no useful signal. Instead it runs on a daemon thread joined with a deadline; a
# thread still alive afterwards becomes a clearly named FAIL at once, never a silent pass.
# daemon=True lets the process exit even if the thread is truly stuck.
#
# The real path, not a simulation: system_sync.sync_brain(root) directly. ensure_synced memoizes
# per root in _SYNCED_ROOTS, and the lock is taken inside sync_brain anyway. The root is an empty
# temp brain; sync_brain installs this repo's real system skills into it, like the first sync of
# a new brain in production.
#
# The premise has to be asserted, not assumed (review lesson, nearly shipped): "no hang" only
# means something if the deadlock window really opened. mirror_skills returns at once when
# <root>/skills is missing (system_sync.py:263-264), and that folder only appears because
# _system_items() (:143-161) reads skills from THIS repo's .claude/skills and system/loops. If
# that source is empty, nothing installs, mirror_skills exits early, and the timing check says
# "ok" in about 0.5 s with the deadlock still in the code (reproduced: live mutation plus empty
# source is a false green). A repo reorg, sparse checkout or moved .claude/skills would quietly
# defuse the guard. (The repo ships no system loops any more; system skills keep the window open.)
# So after sync_brain returns, at least one system skill must exist under BOTH
# <root>/skills/*/SKILL.md and <root>/.claude/skills/*/SKILL.md. On a fresh temp brain nothing
# else creates .claude/skills (migrate_brain moves the other way), so a slug on both sides can
# only come from the copy loop.
def check_sync_brain_does_not_deadlock():
    root = Path(tempfile.mkdtemp(prefix='naota-syncbrain-deadlock-'))
    outcome = {}

    def run_sync():
        try:
            outcome['r'] = system_sync.sync_brain(root)
        except Exception as error:  # noqa: BLE001 - every error should surface, odd ones too
            outcome['loi'] = error

    probe = threading.Thread(target=run_sync, name='sync_brain_deadlock_probe', daemon=True)
    probe.start()
    probe.join(timeout=15)
    still_running = probe.is_alive()
    check(
        "REGRESSION mirror_skills/_mirror_lock/_mirror_signature lấy lại _LOCK (không "
        "reentrant) trong lúc sync_brain đang giữ -> treo production ngay lượt chat đầu "
        f"(đã chờ 15s, luồng {'CÒN SỐNG - TREO THẬT' if still_running else 'đã xong'})",
        not still_running,
    )
    if still_running:
        # Leave the folder: the stuck daemon may still hold file handles in it (Windows above
        # all). The process exit cleans up, which is exactly why the thread is a daemon.
        return

    def slugs_with_skill(base: Path) -> set:
        try:
            return {p.parent.name for p in base.glob('*/SKILL.md') if p.is_file()}
        except OSError:
            return set()

    installed = slugs_with_skill(root / 'skills')
    mirrored = slugs_with_skill(root / '.claude' / 'skills')
    copied_by_mirror = installed & mirrored
    # Red here means the premise of the deadlock check collapsed (the guard defused itself), not
    # that mirror_skills broke: look at the system skill sources after a repo reorg. result["ok"]
    # cannot stand in for this: it only reflects per-item manifest errors (system_sync.py:494-496),
    # while an exception in mirror_skills is caught and printed to stderr (:503-506), ok stays True.
    check(
        'TIỀN ĐỀ cho check deadlock ở trên: sync_brain phải cài skill hệ thống THẬT rồi '
        'mirror_skills phải CHÉP sang .claude/skills - rỗng = cửa sổ deadlock chưa từng mở '
        "ra, 'không treo' vô nghĩa, guard đã tự tháo ngòi (repo reorg / sparse checkout / "
        f'.claude/skills dời chỗ?), KHÔNG phải mirror hỏng (nguồn {sorted(installed)}, '
        f'mirror {sorted(mirrored)})',
        bool(copied_by_mirror),
    )
    check(
        'sync_brain (đường thật, không giả lập) chạy xong không lỗi và trả ok=True',
        'loi' not in outcome
        and isinstance(outcome.get('r'), dict)
        and outcome['r'].get('ok') is True,
    )
    shutil.rmtree(root, ignore_errors=True)


check_sync_brain_does_not_deadlock()


# ---- Static AST scan: none of the three functions names _LOCK ----
# It fails for different reasons than the runtime check above, so both stay:
#   - the runtime check only goes red when the deadlock really happens; strongest evidence (real
#     path) but it costs a 15 s wait whenever someone does introduce one;
#   - this scan is instant (tokens only) and also catches edits the runtime check might not
#     execute, such as _LOCK inside a rarely taken branch or aliased to another name and acquired.
#     It cannot judge behaviour: turning _LOCK into an RLock removes the deadlock but the name
#     still shows up here, and then the runtime check is the right referee.
#
# Known blind spots, so nobody drops the runtime check for being "slow": only a direct `_LOCK`
# name inside exactly these three bodies is seen. It misses
#   - indirection through a helper (`with _LOCK:` moved into another function called from
#     _mirror_lock; a reviewer tried it, the scan said `phạm: []` while the deadlock was real);
#   - dynamic lookups such as globals()["_LOCK"] or getattr(system_sync, "_LOCK").
# Closing those would need interprocedural analysis, too costly and brittle for a test; that is
# precisely why the runtime check exists and walks the real path.
def check_mirror_functions_never_name_lock():
    module_file = system_sync.__file__
    tree = ast.parse(Path(module_file).read_text(encoding='utf-8'), filename=module_file)
    watched = {'mirror_skills', '_mirror_lock', '_mirror_signature'}
    offenders = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name in watched):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Name) and inner.id == '_LOCK':
                offenders.append(f'{node.name}:{inner.lineno}')
    check(
        f'AST tĩnh: mirror_skills/_mirror_lock/_mirror_signature không nhắc tên _LOCK '
        f'(phạm: {offenders})',
        not offenders,
    )


check_mirror_functions_never_name_lock()

# ---- Cleanup ----
for scratch in _scratch_roots:
    shutil.rmtree(scratch, ignore_errors=True)

if _fails:
    print(f'\nFAIL - test_system_sync: {len(_fails)} lỗi: {_fails}')
    sys.exit(1)
print('\nOK - test_system_sync: tất cả pass')
