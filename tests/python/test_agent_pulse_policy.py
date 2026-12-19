"""Adaptive pulse policy `pulse.v1` (T3; design 5.2-5.4, 6.1-6.4; GOAL 12 cases 6, 9, 16, 22).

Run with `python tests/run.py agent_pulse_policy -v`.

A real but temporary resonance.sqlite3, a FAKE clock (every call takes `at`) and no model. All
numeric vectors of table 5.3 are pinned with exact values: the personalisation factor k, the u of
each scenario, the tier steps of the silence timeline (day 2 B4, day 8 B5, day 22 B6, day 50 B7,
day 110 hibernation), six "wrong facts" reactions, seen-but-ignored proactive messages, correct
silence not being punished, a direct call while hibernating, replacing or voiding a signal, clock
skew and max_tier.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pulse-policy-')
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
WORK_ROOT = Path(tempfile.mkdtemp(prefix='naota-pulse-policy-w-'))

import agent_pulse as AP  # noqa: E402
import resonance_store as RS  # noqa: E402

failed_labels = []
DAY = 86400.0
# The fake clock starts after every real timestamp, so the real resumed_at written when the agent
# is switched on can never fall inside a scenario.
START = 2_000_000_000.0


def check(label, passed, detail=''):
    """Print one ok/FAIL line; the detail is only shown when the check fails."""
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  {str(detail)[:400]}'
    print(line)
    if not passed:
        failed_labels.append(label)


def close_to(actual, expected, tolerance):
    return abs(float(actual) - float(expected)) <= tolerance


def check_k(label, samples, mine, expected):
    value = AP.compute_k(samples, mine)
    check(label, close_to(value, expected, 5e-5), value)


def check_raises(label, error, action):
    try:
        action()
    except error:
        check(label, True)
    else:
        check(label, False)


class PulseWorld:
    """A fresh store with agent `viet` switched on and one pulse row for its context."""

    created = 0

    def __init__(self, ctx_kind='dm'):
        PulseWorld.created += 1
        folder = WORK_ROOT / f'{PulseWorld.created:02d}'
        folder.mkdir()
        self.store = RS.GoalStore(folder / 'resonance.sqlite3')
        owner = RS.Principal('owner', 'owner', str(folder))
        self.key = self.store.agent_set_enabled(owner, 'viet', True)['agent_key']
        AP.ensure(self.store)
        AP.set_state(self.store, self.key, '*', 'on', at=START)
        self.ctx = f'dm:{self.key}' if ctx_kind == 'dm' else 'team:tm_a'
        AP.ensure_row(self.store, self.key, self.ctx, at=START)

    def react(self, number, at, value='love', reasons=(), reactor='owner'):
        return AP.record_reaction(
            self.store,
            source_ref=f'rx:dm:{number}',
            agent_key=self.key,
            context_ref=self.ctx,
            value=value,
            reasons=list(reasons),
            reactor=reactor,
            at=at,
        )

    def evaluate(self, at, **extra):
        return AP.evaluate(self.store, self.key, self.ctx, at=at, **extra)

    def row(self):
        return AP.row(self.store, self.key, self.ctx)

    def signals(self, **filters):
        return AP.signals(self.store, self.key, self.ctx, **filters)

    def wake(self, cause, at):
        return AP.wake(self.store, self.key, self.ctx, cause, at=at)

    def force_tier(self, tier, state=None):
        """Write the tier (and optionally the state) straight into the pulse row."""
        if state is None:
            sql, params = 'UPDATE agent_pulse SET tier=?', (tier,)
        else:
            sql, params = 'UPDATE agent_pulse SET tier=?, state=?', (tier, state)
        with self.store._Tx(self.store) as conn:
            conn.execute(
                sql + ' WHERE agent_key=? AND context_ref=?', params + (self.key, self.ctx)
            )

    def k_table(self, groups, at):
        with closing(self.store._conn()) as conn:
            return AP._k_table(conn, groups, at)

    def follow_schedule(self, until, start=None, opportunity=None, feed=None):
        """Evaluate the way the host does: next run = this run + the interval of the current tier.

        `feed` is a list of (at, number, value) reactions, each recorded only once the fake clock
        has reached it, never ahead of time. Returns (day, tier before, tier after, reason, u)
        for every run.
        """
        moment = start if start is not None else START + AP.TIERS[AP.INIT_TIER]
        upcoming = sorted(feed or [])
        history = []
        while moment <= until:
            while upcoming and upcoming[0][0] <= moment:
                at, number, value = upcoming.pop(0)
                self.react(number, at, value=value)
            has_chance = bool(opportunity and opportunity(moment))
            result = self.evaluate(moment, has_opportunity=has_chance)
            day = (moment - START) / DAY
            history.append(
                (day, result['tier_before'], result['tier'], result['reason'], result['u'])
            )
            step = AP.interval(result['tier'])
            if step is None:
                break
            moment += step
        return history


def tier_moves(history):
    return [entry for entry in history if entry[1] != entry[2]]


def k_grid():
    """k over a coarse grid of (samples, uses of this emoji) pairs."""
    values = []
    for samples in range(0, 400, 7):
        stride = max(1, samples // 9 or 1)
        for mine in range(0, samples + 1, stride):
            values.append(AP.compute_k(samples, mine))
    return values


def section_pure_functions():
    check_k('k: 1 ❤️ (n=1) ≈ 1.00 (0,9962)', 1, 1, 0.99624)
    check_k('k: 2 ❤️ (n=2) ≈ 0.99 (0,9864)', 2, 2, 0.98636)
    check_k('k: 5 ❤️ (n=5) ≈ 0.935', 5, 5, 0.93478)
    check_k('k: 10 ❤️ (n=10) ≈ 0.82', 10, 10, 0.82143)
    check_k('k dùng lẫn (n=5): ❤️ = 😮 ≈ 0.997', 5, 1, 0.99739)
    check_k('k dùng lẫn (n=5): 👍 ×3 ≈ 0.966', 5, 3, 0.96609)
    check_k('k dùng lẫn (n=5): emoji chưa dùng ≈ 1.013', 5, 0, 1.01304)
    check('k: không mẫu thì đúng 1', AP.compute_k(0, 0) == 1.0)
    grid = k_grid()
    check(
        'k luôn trong 0.75-1.25 (người dùng nhất quán không trôi về âm)',
        min(grid) >= 0.75 and max(grid) <= 1.25,
        (min(grid), max(grid)),
    )
    check('k: người chỉ dùng ❤️ rất lâu vẫn ≥ 0.75', AP.compute_k(10000, 10000) == 0.75)
    check('k: emoji hiếm tối đa 1.25', AP.compute_k(10000, 0) <= 1.25)

    signal = AP.reaction_signal
    check(
        'tín hiệu 6.1: ❤️ +0.8 w1, 😮 +0.6 w1, 👍 +0.4 w1 (cá nhân hoá)',
        signal('love') == ('reaction', 0.8, 1.0, True)
        and signal('wow')[1:3] == (0.6, 1.0)
        and signal('like')[1:3] == (0.4, 1.0),
    )
    check(
        'tín hiệu 6.1: 😂 +0.2 w0.5; 😢 -0.2 w0.4; 😡 -0.4 w0.4',
        signal('haha')[1:3] == (0.2, 0.5)
        and signal('sad')[1:3] == (-0.2, 0.4)
        and signal('angry')[1:3] == (-0.4, 0.4),
    )
    check(
        "lý do thắng emoji: ❤️ kèm 'sai dữ kiện' là -0.6 w1, không cá nhân hoá",
        signal('love', ['wrong_facts']) == ('reaction_reason', -0.6, 1.0, False),
    )
    check(
        'lý do: đúng ý +0.8; quá dài -0.3; nhiều lý do lấy trung bình',
        signal(None, ['on_point'])[1] == 0.8
        and signal(None, ['too_long'])[1] == -0.3
        and close_to(signal(None, ['on_point', 'too_long'])[1], 0.25, 1e-12),
    )
    check(
        'trục nói/im và góp ý chữ không vào ước lượng (không tín hiệu)',
        signal(None, []) is None and signal('', ['should_speak']) is None,
    )
    weighted = [*AP.EMOJI_SIGNAL.values(), *AP.HOST_EVENT.values(), AP.SEEN_IGNORED]
    check(
        '|w·v| ≤ 1 cho mọi nguồn của bảng',
        all(abs(value * weight) <= 1 for value, weight in weighted),
    )
    check(
        'lệch đồng hồ: tuổi âm kẹp về 0',
        AP.decay(-5 * DAY) == 1.0 and close_to(AP.decay(21 * DAY), 0.5, 1e-12),
    )
    states = {tier: AP.state_for_tier(tier) for tier in (2, 3, 4, 5, 8)}
    check(
        'thang bậc: B0 15 phút ... B7 1 tháng, trên B7 ngủ đông',
        AP.TIERS == (900, 3600, 14400, 86400, 259200, 604800, 1209600, 2592000)
        and AP.interval(8) is None
        and states[8] == 'hibernating'
        and states[2] == 'active'
        and states[3] == 'awake'
        and states[4] == 'awake'
        and states[5] == 'slowed',
    )


def section_hearts_from_b3():
    # One heart, then two hearts: both stay at B3.
    world = PulseWorld()
    world.react(1, START + 3600)
    result = world.evaluate(START + 3600)
    check('1 ❤️: u ≈ 0.05 (0,0531)', close_to(result['u'], 0.0531, 5e-4), result)
    history = world.follow_schedule(START + 3 * DAY)
    check(
        '1 ❤️: giữ B3 qua dwell (bằng chứng mới < 1.0)',
        all(entry[2] == 3 for entry in history[:2]),
        history,
    )
    world = PulseWorld()
    world.react(1, START + 3600)
    world.react(2, START + 3600)
    result = world.evaluate(START + 3600)
    check('2 ❤️: u ≈ 0.13 (0,1315)', close_to(result['u'], 0.1315, 5e-4), result)
    result = world.evaluate(START + 2 * DAY)
    check(
        '2 ❤️: giữ B3 sau dwell (u < 0.25)',
        result['tier'] == 3 and result['reason'] == 'hold',
        result,
    )

    # Five hearts over three days (mean age 1.5 days when judged on day 3): exactly one step up.
    world = PulseWorld()
    for number, day in enumerate((0.5, 1.0)):
        world.react(number, START + day * DAY)
    day_one = world.evaluate(START + 1 * DAY)
    for number, day in enumerate((1.5, 2.0), start=2):
        world.react(number, START + day * DAY)
    day_two = world.evaluate(START + 2 * DAY)
    world.react(4, START + 2.5 * DAY)
    day_three = world.evaluate(START + 3 * DAY)
    check(
        '5 ❤️/3 ngày: ngày 1 giữ (dwell), ngày 2 giữ (4 ❤️, u = 0,2494 < 0.25)',
        day_one['tier'] == 3
        and day_one['reason'] == 'dwell'
        and day_two['tier'] == 3
        and close_to(day_two['u'], 0.2494, 5e-4),
        (day_one, day_two),
    )
    check(
        '5 ❤️/3 ngày: k ≈ 0.935, u ≈ 0.28 (0,2861) ở ngày 3, lên B2',
        day_three['tier'] == 2
        and close_to(day_three['u'], 0.2861, 5e-4)
        and day_three['reason'] == 'helpful',
        day_three,
    )
    history = world.follow_schedule(START + 6 * DAY, start=START + 3 * DAY + AP.TIERS[2])
    check(
        '5 ❤️/3 ngày: không lên tiếp khi không có bằng chứng mới (không B1)',
        all(entry[2] >= 2 for entry in history),
        history,
    )
    changes = AP.events(world.store, world.key, world.ctx, kinds=('tier_change',))
    ups = [event for event in changes if event['after']['tier'] < event['before']['tier']]
    check(
        '5 ❤️/3 ngày: đúng một lần lên bậc, có trước/sau, u, new, lý do, phiên bản chính sách',
        len(ups) == 1
        and ups[0]['before']['tier'] == 3
        and ups[0]['after']['tier'] == 2
        and ups[0]['reason'] == 'helpful'
        and ups[0]['policy_version'] == 'pulse.v1'
        and ups[0]['u'] is not None
        and ups[0]['new'] >= 1.0,
        ups,
    )


def section_spread_hearts():
    # Five hearts spread over two weeks sit just under the threshold and keep B3. Pinned times:
    # hearts at H + 0, 3.5, 7, 10.5 and 14 days; one evaluation a day at H + n days + 8 hours.
    world = PulseWorld()
    anchor = START + 0.1 * DAY
    feed = [(anchor + day * DAY, n, 'love') for n, day in enumerate((0.0, 3.5, 7.0, 10.5, 14.0))]
    tiers = []
    u_by_day = {}
    for day in range(0, 21):
        moment = anchor + day * DAY + DAY / 3
        while feed and feed[0][0] <= moment:
            at, number, value = feed.pop(0)
            world.react(number, at, value=value)
        result = world.evaluate(moment)
        tiers.append(result['tier'])
        u_by_day[day] = result['u']
    check(
        '5 ❤️ rải 2 tuần: u ≈ 0.248 (0,2481) ở ngày 14 + 8 giờ',
        close_to(u_by_day[14], 0.2481, 3e-4),
        u_by_day[14],
    )
    highest = max(u_by_day.values())
    check('5 ❤️ rải 2 tuần: u lớn nhất cả dải vẫn < 0.25', highest < 0.25, highest)
    check(
        '5 ❤️ rải 2 tuần: giữ B3 suốt đợt (không bao giờ lên), chỉ chậm lại khi im quá 4 ngày sau ❤️ cuối',
        min(tiers) == 3 and set(tiers[:18]) == {3},
        tiers,
    )

    # Ten hearts in one minute: at most one step and nothing more on the next run. Ten more
    # spread over two weeks then reach B1 (the default max_tier) and never B0.
    world = PulseWorld()
    for number in range(10):
        world.react(number, anchor + number * 6)
    result = world.evaluate(anchor + 61)
    check('10 ❤️/1 phút: k ≈ 0.82, u ≈ 0.39 (0,3912)', close_to(result['u'], 0.3912, 5e-4), result)
    result = world.evaluate(START + 2 * DAY)
    check(
        '10 ❤️/1 phút: lên đúng một bậc (B2) ở kỳ sau dwell',
        result['tier'] == 2 and result['reason'] == 'helpful',
        result,
    )
    result = world.evaluate(START + 2 * DAY + AP.TIERS[2])
    check('10 ❤️/1 phút: kỳ sau không lên nữa (không bằng chứng mới)', result['tier'] == 2, result)
    later_hearts = [(START + (2.5 + 1.4 * n) * DAY, 100 + n, 'love') for n in range(10)]
    history = world.follow_schedule(
        START + 40 * DAY, start=START + 2 * DAY + 2 * AP.TIERS[2], feed=later_hearts
    )
    check(
        'thêm 10 ❤️ rải 2 tuần: lên B1 (= max_tier)',
        any(entry[2] == 1 for entry in history),
        history[:40],
    )
    fastest = min(entry[2] for entry in history)
    check('không bao giờ B0 khi max_tier mặc định B1', fastest == 1, fastest)
    moves = tier_moves(history)
    check(
        'mọi lần lên bậc đều cách nhau ít nhất một dwell (không nhảy liên tục)',
        all(later[0] - earlier[0] >= 1.0 - 1e-9 for earlier, later in zip(moves, moves[1:])),
    )
    check('im lâu sau đợt cuối thì chậm dần lại (low_demand)', history[-1][2] >= 3, history[-6:])


def section_mixed_emoji():
    # The owner mixes 3 likes, 1 heart and 1 wow (n = 5); k comes from the history in the store.
    world = PulseWorld()
    mixed = (('like', 0.2), ('like', 0.9), ('love', 1.3), ('like', 1.8), ('wow', 2.4))
    for number, (value, day) in enumerate(mixed):
        world.react(number, START + day * DAY, value=value)
    table = world.k_table([('owner', 'dm')], START + 3 * DAY)
    samples, counts = table[('owner', 'dm')]
    check(
        'dùng lẫn: kho đếm n = 5 (3 👍, 1 ❤️, 1 😮)',
        samples == 5 and counts == {'like': 3, 'love': 1, 'wow': 1},
        table,
    )
    check(
        'dùng lẫn: k(❤️) = k(😮) ≈ 0.997, k(👍) ≈ 0.966, chưa dùng ≈ 1.013',
        close_to(AP.compute_k(samples, counts['love']), 0.997, 5e-4)
        and close_to(AP.compute_k(samples, counts['wow']), 0.997, 5e-4)
        and close_to(AP.compute_k(samples, counts['like']), 0.966, 5e-4)
        and close_to(AP.compute_k(samples, counts.get('sad', 0)), 1.013, 5e-4),
    )
    # Same reactor, but a team reaction must not move the k of the DM context.
    world.react(50, START + 2.5 * DAY, value='love')
    AP.record_reaction(
        world.store,
        source_ref='rx:team:9',
        agent_key=world.key,
        context_ref='team:tm_x',
        value='angry',
        at=START + 2.6 * DAY,
    )
    table = world.k_table([('owner', 'dm'), ('owner', 'team')], START + 3 * DAY)
    check(
        'k theo người VÀ loại ngữ cảnh: reaction ở nhóm không vào k của chat riêng',
        table[('owner', 'dm')][0] == 6 and table[('owner', 'team')] == (1, {'angry': 1}),
        table,
    )

    # k is recomputed every run: the same old heart weighs differently once history grows.
    world = PulseWorld()
    world.react(1, START + 100)
    single_u = world.evaluate(START + 200)['u']
    for offset in range(9):
        world.react(10 + offset, START + 150 + offset)
    crowded = world.evaluate(START + 200)
    expected = (10 * 0.8 * AP.compute_k(10, 10) * AP.decay(60)) / (10 * AP.decay(60) + 2)
    check(
        'k tính lại mỗi kỳ từ lịch sử hiện tại (không đóng băng lúc ghi)',
        close_to(crowded['estimate'], expected, 2e-3) and close_to(single_u, 0.0531, 1e-3),
        (single_u, crowded['estimate'], expected),
    )


def section_silence_timeline():
    # Total silence from B3: day 2 B4, day 8 B5, day 22 B6, day 50 B7, day 110 hibernation.
    world = PulseWorld()
    history = world.follow_schedule(START + 200 * DAY)
    steps = [(round(entry[0], 3), entry[2]) for entry in tier_moves(history)]
    check(
        'im lặng: đổi bậc đúng ngày 2 (B4), 8 (B5), 22 (B6), 50 (B7), 110 (ngủ đông)',
        steps == [(2.0, 4), (8.0, 5), (22.0, 6), (50.0, 7), (110.0, 8)],
        steps,
    )
    check(
        'im lặng: mọi lần xuống là low_demand (không ghi là agent sai)',
        all(entry[3] == 'low_demand' for entry in tier_moves(history)),
        history,
    )

    def tier_on(day):
        tier = 3
        for since, new_tier in steps:
            if since <= day:
                tier = new_tier
        return tier

    check(
        'im lặng: ngày 30 ở B6, ngày 90 ở B7, ngày 180 đang ngủ đông',
        tier_on(30) == 6 and tier_on(90) == 7 and tier_on(180) == 8,
    )
    row = world.row()
    check(
        'ngủ đông: không có lịch chủ động, trạng thái hibernating',
        row['state'] == 'hibernating' and row['next_due_at'] is None,
        row,
    )
    estimate_asleep = row['estimate']
    check(
        'chủ gọi trực tiếp lúc ngủ đông: về B3 ngay',
        world.wake('direct_call', START + 181 * DAY),
    )
    row = world.row()
    check(
        'thức lại: B3, awake, có lịch, giữ ước lượng',
        row['tier'] == 3
        and row['state'] == 'awake'
        and row['next_due_at'] == START + 182 * DAY
        and row['estimate'] == estimate_asleep,
        row,
    )


def send_and_view(world, message_ids):
    """Record proactive messages at day 0.1 and mark them seen at day 0.2."""
    for message_id in message_ids:
        AP.record_proactive(
            world.store, world.key, world.ctx, 's1', message_id, at=START + 0.1 * DAY
        )
    AP.mark_seen(world.store, world.ctx, message_ids, agent_key=world.key, at=START + 0.2 * DAY)


def never_engaged(pulse_row):
    return False


def section_seen_ignored():
    # Three seen-but-ignored proactive messages: u about -0.02, never `unhelpful`, only
    # low_demand when nothing else is going on.
    world = PulseWorld()
    for message_id in (11, 12, 13):
        AP.record_proactive(
            world.store, world.key, world.ctx, 's1', message_id, at=START + 0.1 * DAY
        )
    # Message 14 is sent but there is no evidence anyone saw it.
    AP.record_proactive(world.store, world.key, world.ctx, 's1', 14, at=START + 0.1 * DAY)
    AP.mark_seen(world.store, world.ctx, [11, 12, 13], agent_key=world.key, at=START + 0.2 * DAY)
    too_soon = AP.sweep_seen_ignored(world.store, never_engaged, at=START + 1.1 * DAY)
    check('tin đã xem chưa đủ 24 giờ: chưa tạo tín hiệu', too_soon == [], too_soon)
    swept = AP.sweep_seen_ignored(world.store, never_engaged, at=START + 1.3 * DAY)
    check(
        'qua 24 giờ không tương tác: 3 tín hiệu seen_ignored (-0.15, w 0.6), tin chưa xem không có',
        sorted(swept) == [f'seen:{world.ctx}:{n}' for n in (11, 12, 13)],
        swept,
    )
    live = world.signals(status='live')
    check(
        'seen_ignored mang đúng giá trị và độ tin',
        all(s['value'] == -0.15 and s['w'] == 0.6 for s in live if s['kind'] == 'seen_ignored'),
        live,
    )
    result = world.evaluate(START + 1.3 * DAY)
    check('3 tin bị bỏ qua: u ≈ -0.02 (-0,0221)', close_to(result['u'], -0.0221, 5e-4), result)
    result = world.evaluate(START + 2 * DAY)
    check(
        '3 tin bị bỏ qua: không xuống vì unhelpful; low_demand vì không có gì khác',
        result['tier'] == 4 and result['reason'] == 'low_demand',
        result,
    )

    with_chance = PulseWorld()
    send_and_view(with_chance, [11, 12, 13])
    AP.sweep_seen_ignored(with_chance.store, never_engaged, at=START + 1.3 * DAY)
    result = with_chance.evaluate(START + 2 * DAY, has_opportunity=True)
    check(
        '3 tin bị bỏ qua nhưng có cơ hội: giữ (không unhelpful, không low_demand)',
        result['tier'] == 3,
        result,
    )

    engaged = PulseWorld()
    send_and_view(engaged, [21])
    check(
        'tin đã xem nhưng chủ có tương tác: không tín hiệu',
        AP.sweep_seen_ignored(engaged.store, lambda pulse_row: True, at=START + 2 * DAY) == [],
    )


def section_wrong_facts_and_silence():
    # Five "wrong facts" reactions hold the tier; the sixth drops one step after the dwell.
    for bad_count, tier_wanted, u_wanted in ((5, 3, -0.2378), (6, 4, -0.2697)):
        world = PulseWorld()
        for number in range(bad_count):
            world.react(number, START + 2 * DAY - 3600, value='sad', reasons=['wrong_facts'])
        result = world.evaluate(START + 2 * DAY)
        reason_wanted = 'hold' if bad_count == 5 else 'unhelpful'
        check(
            f"{bad_count} reaction 'sai dữ kiện': u ≈ {u_wanted}, bậc B{tier_wanted}",
            close_to(result['u'], u_wanted, 5e-4)
            and result['tier'] == tier_wanted
            and result['reason'] == reason_wanted,
            result,
        )

    # Correct silence (no signal; an opportunity existed but the judge chose silence) is not
    # punished, and is not low_demand while the opportunity is fresh.
    world = PulseWorld()
    with_chance = world.evaluate(START + 2 * DAY, has_opportunity=True)
    next_day = world.evaluate(START + 3 * DAY, has_opportunity=False)
    day_after = world.evaluate(START + 4 * DAY, has_opportunity=False)
    check(
        'im lặng đúng: kỳ có cơ hội giữ B3; ước lượng 0 (không phạt)',
        with_chance['tier'] == 3 and with_chance['estimate'] == 0.0,
        with_chance,
    )
    check(
        'cơ hội đã tiêu thụ không giữ mãi: kỳ sau còn trong hai lần khoảng thì giữ, quá thì low_demand',
        next_day['tier'] == 3 and day_after['tier'] == 4 and day_after['reason'] == 'low_demand',
        (next_day, day_after),
    )
    check('im lặng đúng không tạo tín hiệu âm nào', world.signals() == [])


def section_replace_and_void():
    world = PulseWorld()
    world.react(1, START + 100, value='love')
    check(
        'ghi lại cùng nguồn: idempotent (False, không thêm dòng)',
        world.react(1, START + 100) is False and len(world.signals()) == 1,
    )
    AP.supersede_signal(world.store, 'rx:dm:1', 'rx:dm:2')
    world.react(2, START + 200, value='sad')
    live = world.signals(status='live')
    replaced = next(s for s in world.signals() if s['source_ref'] == 'rx:dm:1')
    check(
        'thay reaction: dòng cũ superseded_by dòng mới, chỉ một dòng sống (không cộng dồn)',
        [s['source_ref'] for s in live] == ['rx:dm:2']
        and replaced['status'] == 'superseded'
        and replaced['superseded_by'] == 'rx:dm:2',
        (live, replaced),
    )
    AP.void_signal(world.store, 'rx:dm:2')
    result = world.evaluate(START + 300)
    check(
        'xoá nguồn: void, ước lượng về 0',
        world.signals(status='live') == [] and result['estimate'] == 0.0,
        result,
    )
    check(
        'reaction của agent không bao giờ thành tín hiệu',
        world.react(3, START + 400, reactor='agent:ag_x') is False
        and world.signals(status='live') == [],
    )
    check_raises(
        '|w·v| > 1 bị từ chối',
        ValueError,
        lambda: AP.record_signal(
            world.store,
            source_ref='x:1',
            agent_key=world.key,
            context_ref=world.ctx,
            kind='host_event',
            value=1.0,
            w=1.5,
        ),
    )

    # One source shared by several agents: each uses w * share in the numerator and in n_eff.
    world = PulseWorld()
    AP.record_signal(
        world.store,
        source_ref='rx:team:5',
        agent_key=world.key,
        context_ref=world.ctx,
        kind='reaction_reason',
        value=0.8,
        w=1.0,
        share=0.5,
        at=START + 100,
        personalize=False,
    )
    result = world.evaluate(START + 100)
    check(
        'share 0.5: n_eff = 0.5, estimate = 0.4/2.5',
        close_to(result['n_eff'], 0.5, 1e-9) and close_to(result['estimate'], 0.16, 1e-9),
        result,
    )

    # Clock skew: a "future" signal has age 0, and a next_due far in the past runs once only.
    world = PulseWorld()
    world.react(1, START + 10 * DAY)
    result = world.evaluate(START + 1 * DAY)
    check(
        "lệch đồng hồ: tín hiệu ghi 'tương lai' tính tuổi 0 (decay 1)",
        close_to(result['n_eff'], 1.0, 1e-12),
        result,
    )
    much_later = START + 400 * DAY
    world.evaluate(much_later)
    row = world.row()
    check(
        'next_due_at quá khứ xa: sau một lần chạy, lịch tính lại từ bây giờ (không chạy bù)',
        row['last_eval_at'] == much_later,
        row,
    )


def section_decide_and_max_tier():
    # Hysteresis (direction flips only after at least one hold) and max_tier, on the pure function.
    state = {
        'tier': 3,
        'max_tier': 1,
        'last_change_at': START,
        'resumed_at': START,
        'last_change_dir': +1,
        'holds': 0,
    }
    worse = {'u': -0.3, 'new': 2.0, 'engagement_new': 2, 'last_engagement_at': START + DAY}
    better = {'u': 0.4, 'new': 3.0, 'engagement_new': 3, 'last_engagement_at': START + DAY}
    judged_at = START + 3 * DAY
    check(
        'hysteresis: vừa lên bậc thì chưa xuống ngay (cần một kỳ giữ)',
        AP.decide(state, worse, judged_at)['reason'] == 'hysteresis',
    )
    check(
        'hysteresis: sau một kỳ giữ thì được đổi chiều',
        AP.decide(dict(state, holds=1), worse, judged_at)
        == {'tier': 4, 'dir': -1, 'reason': 'unhelpful'},
    )
    at_b1 = dict(state, tier=1, last_change_dir=0)
    check(
        'max_tier B1: ở B1 không lên B0',
        AP.decide(at_b1, better, judged_at) == {'tier': 1, 'dir': 0, 'reason': 'max_tier'},
    )
    check(
        'chủ cấp B0: lên được B0',
        AP.decide(dict(at_b1, max_tier=0), better, judged_at)['tier'] == 0,
    )
    late_worse = dict(worse, last_engagement_at=START + 90 * DAY - 3600)
    check(
        "từ B7 'unhelpful' không đưa vào ngủ đông",
        AP.decide(dict(state, tier=7, last_change_dir=0), late_worse, START + 90 * DAY)['reason']
        == 'hold',
    )

    world = PulseWorld()
    for who in ('leader', 'agent:ag_x', 'full_authority'):
        check_raises(
            f"max_tier: '{who}' không nâng được",
            PermissionError,
            lambda: AP.set_max_tier(world.store, world.key, 0, by=who),
        )
    AP.set_max_tier(world.store, world.key, 0, by='owner', at=START + 10)
    check(
        'max_tier: chủ cấp B0 cho mọi ngữ cảnh',
        all(row['max_tier'] == 0 for row in AP.rows(world.store, world.key)),
    )
    AP.set_max_tier(world.store, world.key, 4, by='owner', at=START + 20)
    check('max_tier chậm hơn bậc hiện tại: bậc chậm lại tới trần', world.row()['tier'] == 4)


def section_wake_pause_resume():
    # Waking goes to min(tier, B3); paused or off never wakes; switching back on returns to B3,
    # keeps the estimate and writes resumed_at on every context.
    world = PulseWorld()
    world.force_tier(2, 'active')
    world.wake('reaction', START + 50)
    check('thức lại khi đang nhanh hơn B3: giữ bậc', world.row()['tier'] == 2)
    world.force_tier(6, 'slowed')
    world.wake('new_job', START + 60)
    check('thức lại từ B6: về B3', world.row()['tier'] == 3)
    AP.set_state(world.store, world.key, world.ctx, 'paused', at=START + 70)
    check(
        'tạm dừng: thức lại không đổi gì',
        world.wake('reaction', START + 80) is False and world.row()['state'] == 'paused',
    )
    AP.set_state(world.store, world.key, world.ctx, 'resume', at=START + 90)
    row = world.row()
    check(
        'tiếp: về trạng thái theo bậc, có lịch',
        row['state'] == 'awake' and row['next_due_at'] == START + 90 + DAY,
    )
    AP.set_state(world.store, world.key, world.ctx, 'waiting_owner', at=START + 100)
    check(
        'chờ chủ: reaction không gỡ, chủ nhắn thì gỡ',
        world.wake('reaction', START + 110) is False
        and world.wake('owner_message', START + 120)
        and world.row()['state'] == 'awake',
    )
    world.react(1, START + 130)
    world.evaluate(START + 140)
    estimate_on = world.row()['estimate']
    AP.set_state(world.store, world.key, '*', 'off', at=START + 150)
    check(
        'tắt Cộng hưởng: mọi ngữ cảnh off, không lịch',
        all(
            row['state'] == 'off' and row['next_due_at'] is None
            for row in AP.rows(world.store, world.key)
        ),
    )
    check('tắt: thức lại không đổi gì', world.wake('direct_call', START + 160) is False)
    world.force_tier(6)
    AP.set_state(world.store, world.key, '*', 'on', at=START + 170)
    row = world.row()
    check(
        'bật lại: về B3, giữ ước lượng cũ, resumed_at = lúc bật ở mọi ngữ cảnh',
        row['tier'] == 3
        and row['state'] == 'awake'
        and row['estimate'] == estimate_on
        and all(r['resumed_at'] == START + 170 for r in AP.rows(world.store, world.key)),
        row,
    )
    result = world.evaluate(START + 180)
    check('bật lại: phản hồi trước mốc không còn là bằng chứng mới', result['new'] == 0.0, result)


def section_new_context_and_revert():
    # A new context starts from 0.5 x the aggregate, which is not counted as new evidence.
    world = PulseWorld()
    for number in range(6):
        world.react(number, START + 100 + number)
    aggregate = AP.view(world.store, world.key, at=START + 200)['aggregate']
    AP.ensure_row(world.store, world.key, 'team:tm_new', at=START + 200)
    seeded = [
        s for s in AP.signals(world.store, world.key, 'team:tm_new') if s['kind'] == 'context_init'
    ]
    result = AP.evaluate(world.store, world.key, 'team:tm_new', at=START + 200)
    check(
        'ngữ cảnh mới: tín hiệu khởi tạo mang ước lượng tổng hợp, độ tin = min(1, 0.5 x n_eff tổng hợp)',
        len(seeded) == 1
        and close_to(seeded[0]['value'], aggregate['estimate'], 1e-9)
        and close_to(seeded[0]['w'], 1.0, 1e-9),
        (seeded, aggregate),
    )
    check(
        'ngữ cảnh mới: ước lượng dương nhưng không có bằng chứng mới (không tự lên bậc)',
        result['estimate'] > 0 and result['new'] == 0.0 and result['tier'] == 3,
        result,
    )
    listed = {
        entry['context_ref']
        for entry in AP.view(world.store, world.key, at=START + 200)['contexts']
    }
    check(
        "view: mỗi ngữ cảnh một dòng, tổng hợp '*' tách riêng",
        listed == {world.ctx, 'team:tm_new'},
        listed,
    )

    # Reverting one tier change, then resetting the context.
    world = PulseWorld()
    world.follow_schedule(START + 2 * DAY)
    change = AP.events(world.store, world.key, world.ctx, kinds=('tier_change',))[0]
    reverted = AP.revert(world.store, world.key, change['id'], at=START + 2 * DAY + 10)
    check(
        'quay lại đổi bậc: về bậc trước, ghi sự kiện revert',
        reverted and reverted['tier'] == 3 and world.row()['tier'] == 3,
        reverted,
    )
    check(
        'quay lại lần hai: không làm gì',
        AP.revert(world.store, world.key, change['id'], at=START + 2 * DAY + 20) is None,
    )
    AP.reset(world.store, world.key, world.ctx, at=START + 2 * DAY + 30)
    row = world.row()
    check(
        'đặt lại ngữ cảnh: B3, resumed_at = lúc đặt lại',
        row['tier'] == 3 and row['resumed_at'] == START + 2 * DAY + 30,
        row,
    )


def section_policy_changes():
    # Policy changes get an observation window and revert themselves when the estimate drops by
    # more than 0.3 (confidence at least 0.5).
    world = PulseWorld()
    for number in range(6):
        world.react(number, START + 100 + number)
    reverted_ids = []
    AP.register_policy_reverter('offset_set', lambda change: reverted_ids.append(change['id']))

    def apply_change(change, at):
        return AP.apply_policy_change(world.store, world.key, world.ctx, change, at=at)

    first_id = apply_change(
        {
            'kind': 'offset_set',
            'before': {'offset': 0},
            'after': {'offset': 0.1},
            'source': 'self_review',
        },
        START + 200,
    )
    check(
        'thay đổi chính sách: chưa đủ cửa sổ thì không tuyên bố gì',
        AP.observe_policy_changes(world.store, at=START + 300) == [],
    )
    for number in range(6):
        AP.supersede_signal(world.store, f'rx:dm:{number}', f'rx:dm:{100 + number}')
        world.react(100 + number, START + 400 + number, value='angry', reasons=['wrong_facts'])
    decisions = AP.observe_policy_changes(world.store, at=START + 500)
    check(
        'ước lượng giảm quá 0.3 (≥ 5 tín hiệu mới): tự quay lại, gọi hàm quay lại của phần sở hữu',
        decisions == [{'change_id': first_id, 'decision': 'reverted', 'reason': 'estimate_down'}]
        and reverted_ids == [first_id],
        decisions,
    )
    second_id = apply_change({'kind': 'offset_set', 'before': {}, 'after': {}}, START + 600)
    decisions = AP.observe_policy_changes(world.store, at=START + 600 + AP.POLICY_WINDOW_S)
    check(
        'hết 14 ngày không xấu đi: giữ (kept)',
        decisions == [{'change_id': second_id, 'decision': 'kept', 'reason': 'window_ok'}],
        decisions,
    )
    third_id = apply_change(
        {'kind': 'offset_set', 'before': {}, 'after': {}, 'base_error_rate': 0.1}, START + 700
    )
    AP.record_policy_labels(world.store, third_id, 6, 2)
    decisions = AP.observe_policy_changes(world.store, at=START + 800)
    check(
        'tỷ lệ lỗi phán xử tăng quá 0.15 (≥ 6 nhãn): tự quay lại',
        decisions == [{'change_id': third_id, 'decision': 'reverted', 'reason': 'judge_error_up'}],
        decisions,
    )


def section_upgrade_from_t2():
    # A store written by T2 (old agent_pulse rows) opened by T3 code: enabled agents go to B3 with
    # resumed_at = upgrade time, disabled agents stay off.
    folder = WORK_ROOT / 'upgrade'
    folder.mkdir()
    store = RS.GoalStore(folder / 'resonance.sqlite3')
    owner = RS.Principal('owner', 'owner', str(folder))
    enabled_key = store.agent_set_enabled(owner, 'on', True)['agent_key']
    disabled_key = store.agent_register(owner, 'off')['agent_key']
    with store._Tx(store) as conn:
        conn.execute(
            'UPDATE agent_pulse SET tier=6, resumed_at=1 WHERE agent_key=?', (enabled_key,)
        )
        conn.execute(
            'INSERT OR IGNORE INTO agent_pulse(agent_key, context_ref, state, updated_at) VALUES(?,?,?,?)',
            (disabled_key, '*', 'off', 1),
        )
    # Drop the T3 upgrade mark so the store looks like it was last opened by T2.
    with store._Tx(store) as conn:
        conn.execute('DELETE FROM pulse_meta WHERE name=?', (AP.UPGRADE_MARK,))
    upgrade_started = time.time()
    AP.ensure(store, force=True)
    enabled_row = AP.row(store, enabled_key, '*')
    disabled_row = AP.row(store, disabled_key, '*')
    check(
        'nâng cấp: agent bật về B3, resumed_at = lúc nâng cấp',
        enabled_row['tier'] == 3
        and enabled_row['resumed_at'] >= upgrade_started
        and enabled_row['state'] == 'awake',
        enabled_row,
    )
    check('nâng cấp: agent tắt ở off', disabled_row['state'] == 'off', disabled_row)
    with closing(store._conn()) as conn:
        signal_count = conn.execute('SELECT COUNT(*) FROM pulse_signals').fetchone()[0]
    check('nâng cấp: không backfill tín hiệu từ reaction cũ', signal_count == 0)
    with store._Tx(store) as conn:
        conn.execute('UPDATE agent_pulse SET tier=5 WHERE agent_key=?', (enabled_key,))
    RS.GoalStore(folder / 'resonance.sqlite3')
    check(
        'nâng cấp chỉ một lần (mở lại không đặt lại bậc)',
        AP.row(store, enabled_key, '*')['tier'] == 5,
    )


def main():
    section_pure_functions()
    section_hearts_from_b3()
    section_spread_hearts()
    section_mixed_emoji()
    section_silence_timeline()
    section_seen_ignored()
    section_wrong_facts_and_silence()
    section_replace_and_void()
    section_decide_and_max_tier()
    section_wake_pause_resume()
    section_new_context_and_revert()
    section_policy_changes()
    section_upgrade_from_t2()
    print(f'\n{len(failed_labels)} FAIL' if failed_labels else '\nALL OK')
    sys.exit(1 if failed_labels else 0)


if __name__ == '__main__':
    main()
