"""T3 part J: waiting and releasing a wait inside a team (design 7.4; GOAL 8.1 "a wait decision
needs a way out", 12 case 27).

    python tests/run.py agent_judge_waits -v

Real temp SQLite stores, the real team runner, a fake engine. A wait is released by a new owner
message in the team, by the current speaker finishing a turn (`_settle_reply_out`), by a related
job changing state, or by the 30 minute cap (checked by the 5 second tick). A release records a
`wait_unblocked` reason; each (agent, root message) is judged again at most once; on expiry the
agent either goes silent with a reason or sends one follow-up question to the leader or owner.
"""

import os

os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

from _judge_world import World, batch, check, finish, keys_in  # noqa: E402

ROLES = {'lan': 'Điều phối', 'minh': 'Quảng cáo', 'hoa': 'Kho hàng'}
OPENING = 'Mọi người ơi tuần này ưu tiên gì?'
THIRTY_MINUTES = 1800


def verdicts_for(prompt, minh_key, minh_outcome):
    """Every listed member stays silent except Minh, who gets `minh_outcome`."""
    outcomes = {key: ('silent', 0.1) for key in keys_in(prompt)}
    if minh_key in outcomes:
        outcomes[minh_key] = minh_outcome
    return batch(**outcomes)


def first_waits(world, kinds, clarify=''):
    """The first batch has Minh wait on `kinds`; every later batch (rejudge, next message) has
    Minh speak."""
    batches_seen = [0]

    def decide(prompt):
        batches_seen[0] += 1
        if batches_seen[0] == 1:
            return verdicts_for(prompt, world.k('minh'), ('wait', 0.7, kinds, clarify))
        return verdicts_for(prompt, world.k('minh'), ('speak', 0.9))

    return decide


def waiting_world(label, kinds, clarify=''):
    world = World(label, roles=ROLES)
    world.jeng.decide = first_waits(world, kinds, clarify)
    return world


def minh_waits(world):
    return world.js.waits_of(world.k('minh'))


def volunteers(world):
    return world.eng.roles('member_volunteer')


def released_by(waits, event):
    return waits[0]['status'] == 'rejudged' and waits[0]['release_event'] == event


def speaker_finishing_releases_wait():
    world = waiting_world('speaker-done', ['speaker_done'])
    world.send(OPENING)
    waits = minh_waits(world)
    capped = waits and abs(waits[0]['until_ts'] - world.now[0] - THIRTY_MINUTES) < 1
    check(
        'Minh chọn chờ: một lần chờ đang mở, tối đa 30 phút',
        len(waits) == 1 and waits[0]['status'] == 'waiting' and capped,
        waits,
    )
    check('chờ không phải nói: chưa có lượt tự lên tiếng', volunteers(world) == [])
    world.now[0] += 30
    world.send('Lan ơi cho ý kiến', mentions=['lan'])
    waits = minh_waits(world)
    check(
        'Lan (người đang nói) chốt lượt: lần chờ được gỡ rồi xét lại (rejudged)',
        released_by(waits, 'speaker_done'),
        waits,
    )
    reasons = world.wake.reasons(agent_key=world.k('minh'), code='wait_unblocked')
    check(
        'gỡ chờ tạo đúng một lý do wait_unblocked, khép sau lô xét lại',
        len(reasons) == 1 and reasons[0]['status'] == 'served',
        reasons,
    )
    rejudged = [d for d in world.decisions('minh') if d['kind'] == 'wait']
    check(
        'xét lại: quyết định loại wait, chọn nói thì tự lên tiếng trả lời tin gốc',
        rejudged
        and rejudged[0]['volunteer']
        and [call['agent'] for call in volunteers(world)] == [world.k('minh')],
        rejudged,
    )


def owner_message_releases_wait():
    world = waiting_world('owner-msg', ['owner_message'])
    world.send(OPENING)
    world.now[0] += 30
    world.send('Bổ sung: ngân sách còn 5 triệu.')
    waits = minh_waits(world)
    check('tin mới của chủ gỡ lần chờ owner_message', released_by(waits, 'owner_message'), waits)


def related_job_change_releases_wait():
    world = World('job-change', roles=ROLES)
    job_id, _ = world.ts.enqueue_team(
        str(world.dir),
        world.team_id,
        'Ads tuần này',
        'Chạy ads tuần này',
        source_ref='manual:1',
        assignee_key=world.k('minh'),
        coordinator_key=world.k('lan'),
        chat_id=f'team:{world.team_id}',
    )
    world.jeng.decide = first_waits(world, ['job_change'])
    world.send('Mọi người ơi ads tuần này thế nào?')
    waits = minh_waits(world)
    check(
        'lần chờ job_change mang việc mở của agent', waits and job_id in waits[0]['job_refs'], waits
    )
    world.now[0] += 30
    world.do(world.runner._judge_job_changed, 'tk_khac', world.team_id)
    check('việc KHÁC đổi trạng thái không gỡ chờ', minh_waits(world)[0]['status'] == 'waiting')
    world.do(world.runner._block, job_id, 'failed', 'lỗi thử')
    waits = minh_waits(world)
    check(
        'việc liên quan bị chặn: gỡ chờ job_change và xét lại',
        released_by(waits, 'job_change'),
        waits,
    )


def abandoned_release_is_picked_up_by_tick():
    world = waiting_world('stale-released', ['owner_message'])
    world.send(OPENING)
    world.now[0] += 30
    # Released outside the event loop, so nothing rejudges it straight away.
    released = world.judge.release_waits(world.ctx, {'kind': 'owner_message'})
    check(
        'gỡ chờ mà chưa xét lại: lần chờ nằm released',
        released and minh_waits(world)[0]['status'] == 'released',
    )
    world.now[0] += 121
    world.do(world.runner.judge_tick)
    check(
        'quá 120 giây: vòng tick xét lại lần chờ bỏ dở (đúng một lần)',
        minh_waits(world)[0]['status'] == 'rejudged' and len(volunteers(world)) == 1,
    )


def rejudge_happens_only_once():
    world = World('rejudge-once', roles=ROLES)
    world.jeng.decide = lambda prompt: verdicts_for(
        prompt, world.k('minh'), ('wait', 0.7, ['owner_message'])
    )
    world.send(OPENING)
    world.now[0] += 30
    world.send('Thêm thông tin nè.')
    limited = [d for d in world.decisions('minh') if d['silence_code'] == 'rejudge_limit']
    same_root = []
    if limited:
        same_root = [w for w in minh_waits(world) if w['root_ref'] == limited[0]['root_ref']]
    check(
        'xét lại mà vẫn chọn chờ: im/rejudge_limit, không mở lần chờ thứ hai cho cùng tin gốc',
        limited and len(same_root) == 1,
        [(w['root_ref'], w['status']) for w in minh_waits(world)],
    )


def expiry_asks_one_follow_up():
    question = 'Anh muốn ưu tiên ads hay kho?'
    world = waiting_world('expire', ['speaker_done'], clarify=question)
    world.send(OPENING)
    world.now[0] += THIRTY_MINUTES + 1
    items = world.do(world.runner.judge_tick)
    check(
        'quá 30 phút: vòng 5 giây đánh hết hạn',
        len(items) == 1 and items[0]['action'] == 'expired',
        items,
    )
    clarifies = [d for d in world.decisions('minh') if d['kind'] == 'clarify']
    turns = volunteers(world)
    check(
        'hết hạn có ask_clarify: đúng MỘT câu hỏi lại qua lượt của chính agent (agent tự viết)',
        len(clarifies) == 1
        and len(turns) == 1
        and question in turns[0]['prompt']
        and 'ĐÚNG MỘT câu' in turns[0]['prompt'],
        (clarifies, turns),
    )
    world.now[0] += THIRTY_MINUTES + 1
    check(
        'không hỏi lại lần hai',
        world.do(world.runner.judge_tick) == [] and len(volunteers(world)) == 1,
    )


def expiry_without_question_stays_silent():
    world = waiting_world('expire-silent', ['speaker_done'])
    world.send(OPENING)
    world.now[0] += THIRTY_MINUTES + 1
    world.do(world.runner.judge_tick)
    expired = [d for d in world.decisions('minh') if d['silence_code'] == 'wait_expired']
    check(
        'hết hạn không câu hỏi lại: im/wait_expired có lý do, không tin nào',
        expired and volunteers(world) == [],
        expired,
    )


speaker_finishing_releases_wait()
owner_message_releases_wait()
related_job_change_releases_wait()
abandoned_release_is_picked_up_by_tick()
rejudge_happens_only_once()
expiry_asks_one_follow_up()
expiry_without_question_stays_silent()
finish()
