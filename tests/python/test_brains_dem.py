"""GET /brains counts notes with a CAP, off the event loop, and ignores system folders.

    python tests/run.py brains_dem     (offline)

Why: list_brains() ran `p.rglob("*.md")` on EVERY brain, walking each whole tree with no limit and
on the event loop. That cost 136 ms per request for 4 brains / 837 files, grew with the vault, and
the dashboard calls it while BOOTING. The same problem had already been found for /viec/all and
written up in a comment in main.py, yet /brains had stayed as it was.

The check that matters most is "the event loop keeps breathing": its failure is what made the VPS
return 404 for the entire site (one heavy request starved the healthcheck, Docker flagged the
container unhealthy and Traefik dropped the route)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-braindem-'))
TEMP_BRAINS = tempfile.mkdtemp(prefix='naota-braindem-brains-')
os.environ['BRAINS_DIR'] = TEMP_BRAINS

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402

failures = []


def record(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


BRAINS_ROOT = Path(main.BRAINS_DIR)

# SAFETY STOP, keep it. This file CREATES fake brains, so with BRAINS_DIR pointing anywhere but a
# temp folder it would litter the user's REAL brains. It happened once: a misspelled variable
# (NAOTA_BRAINS_DIR instead of BRAINS_DIR) left 3019 junk files in the real brains/. Stopping at
# once is better than writing to the wrong place.
if BRAINS_ROOT.resolve() != Path(TEMP_BRAINS).resolve():
    print(
        f'FAIL BRAINS_DIR không trỏ vào thư mục tạm: {BRAINS_ROOT}\n'
        f'     (mong đợi {TEMP_BRAINS}). DỪNG để khỏi ghi rác vào brain thật.'
    )
    sys.exit(1)

BRAINS_ROOT.mkdir(parents=True, exist_ok=True)


def build_brain(name, notes, mirrored_skills=0, buried_depth=0):
    """Create a brain with `notes` notes, optional skill mirror files and one deeply buried note."""
    brain_dir = BRAINS_ROOT / name
    notes_dir = brain_dir / 'notes'
    notes_dir.mkdir(parents=True, exist_ok=True)
    for index in range(notes):
        (notes_dir / f'note-{index}.md').write_text(f'# ghi chú {index}\n', encoding='utf-8')
    for index in range(mirrored_skills):
        # .claude/skills is a copy Naota writes itself, not something the user wrote.
        skill_dir = brain_dir / '.claude' / 'skills' / f'sk-{index}'
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / 'SKILL.md').write_text('---\nname: x\n---\n', encoding='utf-8')
    if buried_depth:
        deep_dir = brain_dir.joinpath(*(f'tang{level}' for level in range(buried_depth)))
        deep_dir.mkdir(parents=True, exist_ok=True)
        (deep_dir / 'that-sau.md').write_text('sâu\n', encoding='utf-8')
    return brain_dir


build_brain('Brain A', 12, mirrored_skills=5)
build_brain('Brain B', 3, buried_depth=12)
(BRAINS_ROOT / '.an-di').mkdir(exist_ok=True)


def fetch_brains():
    return asyncio.run(main.list_brains())


def by_name(result):
    return {row['name']: row for row in result['brains']}


def note_count_of(result, name):
    return by_name(result)[name]['notes']


def clear_count_memory():
    remembered = getattr(main, '_brain_note_counts', None)
    if remembered is not None:
        remembered.clear()


# 1. Markdown inside system folders is not counted (.claude/skills is Naota's own mirror).
listing = fetch_brains()
brains = by_name(listing)
record(
    f'lists the 2 new brains plus the auto-made Brain Default, hidden folders skipped ({sorted(brains)})',
    sorted(brains) == ['Brain A', 'Brain B', 'Brain Default'],
)
record("the hidden folder '.an-di' does NOT show up as a brain", '.an-di' not in brains)
record(
    'exactly one brain is marked as the default',
    sum(1 for row in listing['brains'] if row['is_default']) == 1,
)
record(
    f"Brain A counts 12 notes, NOT adding the 5 files in .claude (got {brains['Brain A']['notes']})",
    brains['Brain A']['notes'] == 12,
)
every_md = len(list((BRAINS_ROOT / 'Brain A').rglob('*.md')))
record(
    f'cross-check: a full rglob finds {every_md}, so exactly the 5 system files were left out',
    every_md == 17,
)

# 2. Depth is capped: a note buried too deep is left out without breaking the count.
record(
    f"Brain B counts 3 notes, the file 12 levels down is past the depth cap (got {brains['Brain B']['notes']})",
    brains['Brain B']['notes'] == 3,
)

# 3. The count itself is capped and flagged with notes_capped.
original_cap = main._BRAINS_MD_CAP
try:
    main._BRAINS_MD_CAP = 5
    capped = by_name(fetch_brains())
    brain_a, brain_b = capped['Brain A'], capped['Brain B']
    record(
        f"hitting the cap stops right at the cap (got {brain_a['notes']}, cap 5)",
        brain_a['notes'] == 5,
    )
    record('hitting the cap sets notes_capped=True', brain_a['notes_capped'] is True)
    record('below the cap notes_capped=False', brain_b['notes_capped'] is False)
finally:
    main._BRAINS_MD_CAP = original_cap

# 4. The event loop keeps breathing during the scan (the cause of that site-wide VPS 404).
# Counting is made SLOW by wrapping _count_md rather than by writing thousands of real files:
#  - the first attempt created 3000 files to make the work heavy and spent 27 s on setup alone;
#  - with 800 files BOTH paths were quick (15 and 16 ms), so the numbers proved nothing: it passed
#    because the load was light, not because the code was right.
# What this really guards against is a slow disk: a large vault, a network share, a VPS whose I/O
# stalls.
real_count_md = main._count_md
SLOW_COUNT_S = 0.15


def slow_count(scan_root, cap):
    time.sleep(SLOW_COUNT_S)
    return real_count_md(scan_root, cap)


async def worst_heartbeat_ms(work):
    """Run `work` next to a 5 ms heartbeat and return the longest gap the heartbeat saw."""
    gaps = []

    async def heartbeat():
        while True:
            started = time.perf_counter()
            await asyncio.sleep(0.005)
            gaps.append((time.perf_counter() - started) * 1000)

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.05)
    await work()

    # Give the loop a turn BEFORE cancelling the heartbeat. A synchronous call has no await inside,
    # so `await work()` runs inline: the heartbeat is stuck throughout and can only write down its
    # delay once the loop runs again. Cancelling straight away loses exactly that sample, which is
    # how an earlier version reported 16 ms for both paths and measured nothing.
    await asyncio.sleep(0.02)
    beat.cancel()
    try:
        await beat
    except asyncio.CancelledError:
        pass
    return max(gaps) if gaps else 0.0


async def through_endpoint():
    return await main.list_brains()


# This one calls the synchronous version directly on the loop on purpose: it is the pre-fix behaviour.
async def blocking_on_loop():
    return main._list_brains_sync()


try:
    main._count_md = slow_count
    clear_count_memory()
    endpoint_gap = asyncio.run(worst_heartbeat_ms(through_endpoint))
    clear_count_memory()
    blocking_gap = asyncio.run(worst_heartbeat_ms(blocking_on_loop))
finally:
    main._count_md = real_count_md

slow_ms = SLOW_COUNT_S * 1000
print(
    f'     (each brain count takes {slow_ms:.0f} ms | heartbeat delay: via to_thread '
    f'{endpoint_gap:.0f} ms, called on the loop {blocking_gap:.0f} ms)'
)
# The control comes first: without it, the next check could pass simply because the work was too
# light. Called directly on the loop, the synchronous path MUST hold the loop for at least one count.
record(
    f'the measurement has teeth: calling on the loop blocks it >= {slow_ms:.0f} ms ({blocking_gap:.0f} ms)',
    blocking_gap >= slow_ms,
)
record(
    f'the real path does NOT block the loop although each count takes {slow_ms:.0f} ms ({endpoint_gap:.0f} ms)',
    endpoint_gap < slow_ms / 2,
)


# 5. A single broken brain does not take down the list.
def count_fails_for_a(scan_root, cap):
    if 'Brain A' in str(scan_root):
        raise OSError('giả lập ổ đĩa lỗi')
    return real_count_md(scan_root, cap)


try:
    main._count_md = count_fails_for_a
    clear_count_memory()
    survived = by_name(fetch_brains())
    record(
        'a brain whose count fails is still listed (notes=0)',
        'Brain A' in survived and survived['Brain A']['notes'] == 0,
    )
    record('the other brains are counted as usual', survived['Brain B']['notes'] == 3)
finally:
    main._count_md = real_count_md

# 6. Counts are remembered so a second read skips the disk walk. Measured on a real machine:
# /brains took 302 ms (p95 519 ms) because each call recounted every brain, and the dashboard calls
# it twice while opening. This counts CALLS rather than time, so a busy CI box cannot flip it.
counted_roots = []


def counting_spy(scan_root, cap):
    counted_roots.append(str(scan_root))
    return real_count_md(scan_root, cap)


def count_always_fails(scan_root, cap):
    raise OSError('disk hiccup')


try:
    main._count_md = counting_spy
    clear_count_memory()
    first = fetch_brains()
    first_calls = len(counted_roots)
    record(
        f"a first read counts every brain once ({first_calls} counts for {len(first['brains'])} brains)",
        first_calls == len(first['brains']),
    )
    second = fetch_brains()
    record(
        f'a second read within the fresh window counts nothing ({len(counted_roots) - first_calls} more counts)',
        len(counted_roots) == first_calls,
    )
    record(
        'and returns the same numbers',
        [row['notes'] for row in second['brains']] == [row['notes'] for row in first['brains']],
    )

    # A brand-new brain is counted right away, and only that one.
    build_brain('Brain C', 4)
    calls_before = len(counted_roots)
    third = fetch_brains()
    record(
        'a brain that just appeared is listed with its real count',
        note_count_of(third, 'Brain C') == 4,
    )
    record(
        f'and only that one was counted ({len(counted_roots) - calls_before} counts)',
        len(counted_roots) - calls_before == 1,
    )

    # A note added to a known brain appears once the fresh window is over, never later than that.
    (BRAINS_ROOT / 'Brain C' / 'notes' / 'extra.md').write_text('# new\n', encoding='utf-8')
    record(
        'inside the window the kept number is served',
        note_count_of(fetch_brains(), 'Brain C') == 4,
    )
    ttl_seconds = getattr(main, '_BRAIN_NOTE_COUNT_TTL_S', None)
    record(
        f'the window is at most one minute ({ttl_seconds})',
        isinstance(ttl_seconds, (int, float)) and 0 < ttl_seconds <= 60,
    )
    real_monotonic = time.monotonic
    try:
        main.time.monotonic = lambda: real_monotonic() + float(ttl_seconds or 0) + 1
        record(
            'after the window the brain is counted again and shows the new note',
            note_count_of(fetch_brains(), 'Brain C') == 5,
        )
    finally:
        main.time.monotonic = real_monotonic

    # A failed count is not kept, so the next read retries instead of showing 0 for a minute.
    clear_count_memory()
    main._count_md = count_always_fails
    record('a failed count lists the brain with 0', note_count_of(fetch_brains(), 'Brain A') == 0)
    main._count_md = counting_spy
    record('and the next read counts it for real', note_count_of(fetch_brains(), 'Brain A') == 12)

    # The memory holds one number per existing brain: deleting a brain leaves nothing behind.
    shutil.rmtree(BRAINS_ROOT / 'Brain C')
    fetch_brains()
    remembered_paths = {key[0] for key in getattr(main, '_brain_note_counts', {})}
    record(
        'a deleted brain is dropped from the count memory',
        str(BRAINS_ROOT / 'Brain C') not in remembered_paths,
    )
finally:
    main._count_md = real_count_md

print()
if failures:
    print(f'FAIL {len(failures)} test: ' + ', '.join(failures))
    sys.exit(1)
print('TẤT CẢ PASS')
