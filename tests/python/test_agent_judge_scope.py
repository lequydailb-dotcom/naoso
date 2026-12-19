"""T3 part J: the judge keeps every context apart (design 2: content from one context never enters
another context's prompt; design 7.1: raw cases come only from the same context; GOAL 8.1, 12
case 1).

    python tests/run.py agent_judge_scope -v

One agent sits in two teams, A and B, and also has a private chat with the owner. Cases, offsets,
decisions and history from team A must never reach the prompt or the threshold of team B or of
the private chat, and the same holds in the other direction.
"""

import asyncio
import json
import os

os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

from _judge_world import World, batch, check, finish, keys_in  # noqa: E402
import agent_judge as AJ  # noqa: E402
import team_store  # noqa: E402

SECRET = 'BIMATNHOMA'
TEAM_A_NAME = 'Đội vận hành'

world = World(
    'scope', roles={'lan': 'Điều phối', 'minh': 'Quảng cáo', 'hoa': 'Kho hàng'}, enabled=('minh',)
)
minh = world.k('minh')
team_a, ctx_a = world.team_id, world.ctx
dm_ctx = f'dm:{minh}'


def open_second_team():
    """Team B: same three members and the same leader as team A, in its own chat session."""
    new_id = team_store.new_team_id()
    chat = world.ss.create_session(brain=str(world.dir), channel=f'team:{new_id}')
    world.tm.create_team(str(world.dir), 'Đội B', '', chat, team_id=new_id)
    for slug in ('lan', 'minh', 'hoa'):
        world.tm.add_member(new_id, world.k(slug), slug)
    world.tm.set_leader(new_id, world.k('lan'))
    return new_id


def switch_to(team_id):
    world.team_id = team_id
    world.ctx = f'team:{team_id}'


def only_minh_speaks(prompt):
    verdicts = {key: ('silent', 0.1) for key in keys_in(prompt)}
    if minh in verdicts:
        verdicts[minh] = ('speak', 0.9)
    return batch(**verdicts)


team_b = open_second_team()
ctx_b = f'team:{team_b}'

# Team A: Minh volunteers on a message carrying the secret, and the owner marks that as wrong.
world.now[0] += 5
world.jeng.decide = only_minh_speaks
switch_to(team_a)
world.send(SECRET + ': mọi người ơi ngân sách ads quý này chốt bao nhiêu?')
volunteered = next(d for d in world.decisions('minh', 'message') if d['volunteer'])
world.judge.label(volunteered['id'], 'should_silent', 'owner', at=world.now[0] + 1)

# Team B: a fresh question must be judged without anything learned in team A.
world.jeng.prompts.clear()
switch_to(team_b)
world.send('Mọi người ơi đơn hàng hôm nay ra sao?')
team_b_prompt = world.jeng.prompts[-1]
check(
    'prompt lô nhóm B không chứa ca hay lịch sử của nhóm A',
    SECRET not in team_b_prompt,
    team_b_prompt[:400],
)
check('prompt lô nhóm B không nhắc tên nhóm A', TEAM_A_NAME not in team_b_prompt)
team_b_rows = world.js.decisions(minh, ctx_b, 50)
check(
    'ngưỡng của Minh ở nhóm B không bị nhãn ở nhóm A làm đổi (0.60)',
    team_b_rows and team_b_rows[0]['threshold'] == 0.6,
    team_b_rows,
)
contexts = world.judge.view(minh)['contexts']
check(
    'ngưỡng của Minh ở nhóm A đã đổi (0.72)',
    contexts and any(c['context_ref'] == ctx_a and c['threshold'] == 0.72 for c in contexts),
)
check(
    'ca của nhóm A chỉ đọc được trong nhóm A',
    world.js.cases(minh, ctx_b) == [] and len(world.js.cases(minh, ctx_a)) == 1,
)
check(
    'quyết định theo ngữ cảnh: lịch sử nhóm B không có quyết định của nhóm A',
    all(d['context_ref'] == ctx_b for d in world.judge.decisions(minh, ctx_b)),
)

# Private chat: a proactive draft is judged with the private history only.
captured = {}


async def capture_prompt(prompt, purpose, started):
    started()
    captured['prompt'] = prompt
    return json.dumps({'verdict': 'silent', 'score': 0.1, 'reason': 'x'})


def history_for(context_ref):
    if not context_ref.startswith('team:'):
        return [{'who': 'Chủ', 'text': 'chuyện riêng'}]
    return world.runner._judge_history(world.tm.get(context_ref.split(':', 1)[1]))


world.judge.history = history_for
asyncio.run(
    world.judge.judge_proactive(
        agent_key=minh,
        context_ref=dm_ctx,
        draft='Nháp riêng',
        source_event='scan:dm1',
        engine=AJ.mark_test_fake(capture_prompt),
    )
)
dm_prompt = captured['prompt']
check(
    'prompt chat riêng không chứa ca/lịch sử của nhóm nào',
    SECRET not in dm_prompt and 'đơn hàng hôm nay' not in dm_prompt and 'chuyện riêng' in dm_prompt,
    dm_prompt[:300],
)
check(
    'ngưỡng chat riêng không bị nhãn nhóm làm đổi',
    world.js.decisions(minh, dm_ctx, 5)[0]['threshold'] == 0.6,
)
label_time = world.now[0] + 2
world.judge.label(
    world.js.decisions(minh, dm_ctx, 5)[0]['id'], 'should_speak', 'owner', at=label_time
)
check(
    'nhãn ở chat riêng không đổi ngưỡng ở nhóm',
    world.js.get_offset(minh, ctx_b, label_time) == 0.0
    and abs(world.js.get_offset(minh, ctx_a, label_time) - 0.12) < 1e-6,
)

# The history fed into a team prompt belongs to that team's own session only.
switch_to(team_a)
history_a = world.runner._judge_history(world.tm.get(team_a))
history_b = world.runner._judge_history(world.tm.get(team_b))


def mentions_secret(history):
    return any(SECRET in entry['text'] for entry in history)


check(
    'lịch sử phán xử theo nhóm: A có tin A, B không có tin A',
    mentions_secret(history_a) and not mentions_secret(history_b),
)
split_view = world.judge.view(
    minh,
    [{'context_ref': ctx_a, 'label': TEAM_A_NAME}, {'context_ref': ctx_b, 'label': 'Đội B'}],
)
check(
    'khung nhìn phán xử tách quyết định theo từng ngữ cảnh',
    all(
        d['context_ref'] == c['context_ref'] for c in split_view['contexts'] for d in c['decisions']
    ),
)

finish()
