"""Resonance A5: performance of the maker/reviewer team (A5 design, section 14).

    python tests/run.py resonance_a5_perf -v

No model calls: throwaway data and a fake engine.

1. goal_view over 200 goals WITH a team, against 200 goals without one on the same machine. The
   team part (one goal_team query, team_calls, reviews by goal_id) must not slow a card noticeably.
   The comparison is relative, so the speed of the CI machine does not matter.
2. A review pass does not block the event loop: its before and after steps (SQLite, snapshot
   hashing, an evidence store made to take 0.2 s) run off the loop, so a 10 ms timer stays on time.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import time
from pathlib import Path

STATE_DIR = Path(tempfile.mkdtemp(prefix='naota-res-a5perf-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE_DIR)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

import resonance as R  # noqa: E402
import _resonance_team as T  # noqa: E402

GOAL_COUNT = 200
failed_names = []


def check(name, passed, detail=None):
    note = f'  ({detail})' if not passed and detail is not None else ''
    print(('ok   ' if passed else 'FAIL ') + name + note)
    if not passed:
        failed_names.append(name)


def make_goals(fixture, count, tag):
    """Create `count` goals in the fixture's store, each from its own intent."""
    goal_ids = []
    for index in range(count):
        ref = f'{tag}:{index}'
        intent = fixture.store.add_intent(fixture.owner, fixture.sid, 1000 + index, T.USER)
        frame = R.validate_proposal(fixture.proposal(), T.USER, source_ref=ref)
        goal, _ = fixture.store.create(
            fixture.p,
            intent['id'],
            frame,
            ref,
            budget_calls=4,
            agent_key=fixture.maker['agent_key'],
            agent_version=fixture.maker['config_version'],
        )
        goal_ids.append(goal.id)
    return goal_ids


def time_views(fixture, goal_ids):
    started = time.perf_counter()
    for goal_id in goal_ids:
        assert R.goal_view(fixture.store, fixture.owner, goal_id, fixture.brain) is not None
    return time.perf_counter() - started


def best_of_two(fixture, goal_ids):
    return min(time_views(fixture, goal_ids) for _ in range(2))


# Part 1: card rendering cost with and without a team.
solo = T.Team(STATE_DIR, 'plain', pair=False)
paired = T.Team(STATE_DIR, 'team')
solo_goals = make_goals(solo, GOAL_COUNT, 'p')
paired_goals = make_goals(paired, GOAL_COUNT, 't')
check(
    '200 mục tiêu có đội đã gắn đội',
    all(paired.store.goal_team(paired.owner, goal_id) for goal_id in paired_goals[:5]),
)
# Warm both stores before timing.
time_views(solo, solo_goals[:10])
time_views(paired, paired_goals[:10])
solo_seconds = best_of_two(solo, solo_goals)
paired_seconds = best_of_two(paired, paired_goals)
check(
    f'1 goal_view 200 mục tiêu có đội không chậm hơn đáng kể (có đội {paired_seconds:.2f}s, '
    f'không đội {solo_seconds:.2f}s; '
    'ngưỡng 2 lần + 0,5 giây)',
    paired_seconds <= solo_seconds * 2 + 0.5,
    (round(paired_seconds, 3), round(solo_seconds, 3)),
)
# A card without a team already takes about 50 ms on a dev machine; that baseline comes from
# A1 to A4, not A5, so only the extra cost of the team part is held to a limit here.
extra_per_card = (paired_seconds - solo_seconds) / GOAL_COUNT
check(
    '1 phần đội thêm dưới 25 ms mỗi thẻ',
    extra_per_card < 0.025,
    round(extra_per_card * 1000, 1),
)

# Part 2: the event loop keeps ticking while a review runs.
loop_fixture = T.Team(STATE_DIR, 'loop')
goal = loop_fixture.create()
loop_fixture.wake(goal)  # first draft, which schedules a review
store_evidence = loop_fixture.ev.put


def sluggish_put(goal, label, text, meta):
    time.sleep(0.2)  # a blocking, slow disk write of the evidence
    return store_evidence(goal, label, text, meta)


loop_fixture.ev.put = sluggish_put


async def measure_timer_lag():
    lags = []
    done = asyncio.Event()

    async def tick_every_10ms():
        while not done.is_set():
            started = time.perf_counter()
            await asyncio.sleep(0.01)
            lags.append(time.perf_counter() - started - 0.01)

    ticker = asyncio.create_task(tick_every_10ms())
    await asyncio.sleep(0.03)
    await R.advance(goal.id, {'kind': 'wake'}, loop_fixture.deps())
    done.set()
    await ticker
    return lags


lags = asyncio.run(measure_timer_lag())
reviews = loop_fixture.reviews(goal)
check('2 lượt review chạy xong (pass được ghi)', reviews and reviews[0]['verdict'] == 'pass')
check(
    '2 timer 10 ms đúng giờ trong lúc review lưu bằng chứng chậm 0,2 giây (trễ tối đa < 0,1 giây, có mẫu đo)',
    len(lags) >= 5 and max(lags) < 0.1,
    (len(lags), round(max(lags) if lags else -1, 3)),
)

if failed_names:
    print(f'\n{len(failed_names)} FAIL:', failed_names)
    raise SystemExit(1)
print('\nOK')
