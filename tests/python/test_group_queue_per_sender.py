"""A customer bot busy in a group keeps each sender's waiting messages in a turn of their own.

    python tests/run.py group_queue_per_sender      (no network, a fake transport)

Before, messages that arrived while the bot was answering were merged into ONE next turn per chat, run with the
last sender's meta: two customers writing in a group were answered as if one person had said both. Checks:
  1. two senders queued behind a busy turn become two turns, in arrival order, each with its own sender's meta;
  2. one sender's burst still merges into one turn (in a group and in a private chat);
  3. a message whose channel does not say who sent it joins the head batch, as before;
  4. the number of waiting senders is capped (the queue is open to strangers);
  5. /stop drops every waiting batch, and a queue cleared by the channel never resurrects an old batch.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import bot_gateway  # noqa: E402

_fails = []


def check(name, cond, detail=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(detail) + ']') if detail and not cond else '')
    )
    if not cond:
        _fails.append(name)


class FakeBot(bot_gateway.HangLuot):
    def __init__(self, customer=True):
        self.command_fn = None
        self.precheck_fn = None
        self.giau_trang_thai = customer
        self._current, self._cho, self._stop = {}, {}, False
        self.turns, self.sent = [], []
        self.gate = asyncio.Event()

    async def _send(self, client, chat, text, *a, **k):
        self.sent.append(text)

    async def _handle_turn(self, client, chat, text, meta=None):
        self.turns.append((chat, text, (meta or {}).get('user_id')))
        await self.gate.wait()


def m(user, kind='group'):
    return {'chat_type': kind, 'user_id': user}


async def settle(bot, rounds=10):
    bot.gate.set()
    for _ in range(rounds):
        await asyncio.sleep(0.01)


async def two_senders():
    bot = FakeBot()
    await bot._dispatch(None, 'g1', 'Shop ơi còn áo đỏ không', m('an'))
    await asyncio.sleep(0.01)
    await bot._dispatch(None, 'g1', 'Cho mình hỏi giá ship', m('binh'))
    await bot._dispatch(None, 'g1', 'Size L nhé', m('an'))
    await bot._dispatch(None, 'g1', 'Ship Hà Nội', m('binh'))
    await settle(bot)
    return bot.turns


turns = asyncio.run(two_senders())
check(
    'the first message is answered at once',
    turns[:1] == [('g1', 'Shop ơi còn áo đỏ không', 'an')],
    turns,
)
check(
    'two senders waiting become two turns, each with its own meta, in arrival order',
    turns[1:] == [('g1', 'Cho mình hỏi giá ship\nShip Hà Nội', 'binh'), ('g1', 'Size L nhé', 'an')],
    turns,
)


async def one_sender(kind):
    bot = FakeBot()
    await bot._dispatch(None, 'c1', 'alo', m('an', kind))
    await asyncio.sleep(0.01)
    for t in ('a', 'b', 'c'):
        await bot._dispatch(None, 'c1', t, m('an', kind))
    await settle(bot)
    return bot.turns


for kind in ('group', 'private'):
    t = asyncio.run(one_sender(kind))
    check(
        f"one sender's burst still merges into one turn ({kind})",
        t == [('c1', 'alo', 'an'), ('c1', 'a\nb\nc', 'an')],
        t,
    )


async def unknown_sender():
    bot = FakeBot()
    await bot._dispatch(None, 'c2', 'alo', {'chat_type': 'group'})
    await asyncio.sleep(0.01)
    await bot._dispatch(None, 'c2', 'x', m('an'))
    await bot._dispatch(None, 'c2', 'y', {'chat_type': 'group'})
    await settle(bot)
    return bot.turns


t = asyncio.run(unknown_sender())
check(
    'a message with no sender joins the head batch, as before', [x[1] for x in t[1:]] == ['x\ny'], t
)


async def many_senders():
    bot = FakeBot()
    await bot._dispatch(None, 'g2', 'alo', m('u0'))
    await asyncio.sleep(0.01)
    for i in range(1, 12):
        await bot._dispatch(None, 'g2', f'tin {i}', m(f'u{i}'))
    waiting = 1 + len(bot._queued_others.get('g2', []))
    await settle(bot, 30)
    return waiting, bot.turns


waiting, t = asyncio.run(many_senders())
check(
    'at most QUEUE_MAX_SENDERS senders wait at once',
    waiting == bot_gateway.QUEUE_MAX_SENDERS,
    waiting,
)
check(
    'the senders kept are answered one turn each, in arrival order',
    [x[2] for x in t[1:]] == [f'u{i}' for i in range(1, bot_gateway.QUEUE_MAX_SENDERS + 1)],
    t,
)


async def stop_drops_all():
    bot = FakeBot()
    await bot._dispatch(None, 'g3', 'alo', m('an'))
    await asyncio.sleep(0.01)
    await bot._dispatch(None, 'g3', 'x', m('an'))
    await bot._dispatch(None, 'g3', 'y', m('binh'))
    await bot._dispatch(None, 'g3', '/stop', m('an'))
    await settle(bot)
    return bot.turns, bot._cho, bot._queued_others


t, cho, rest = asyncio.run(stop_drops_all())
check(
    '/stop drops every waiting batch',
    t == [('g3', 'alo', 'an')] and not cho and not rest,
    (t, cho, rest),
)


async def cleared_queue():
    bot = FakeBot()
    await bot._dispatch(None, 'g4', 'alo', m('an'))
    await asyncio.sleep(0.01)
    await bot._dispatch(None, 'g4', 'x', m('an'))
    await bot._dispatch(None, 'g4', 'old', m('binh'))
    bot._cho.clear()  # what a channel's stop() does
    await bot._dispatch(None, 'g4', 'new', m('chi'))
    await settle(bot)
    return bot.turns


t = asyncio.run(cleared_queue())
check('a cleared queue never brings back an old batch', t[1:] == [('g4', 'new', 'chi')], t)

src = (SERVER / 'bot_gateway.py').read_text(encoding='utf-8')
check('source credited', 'Adapted from Hermes Agent (MIT, Nous Research)' in src)
check('no em dash in this file', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if _fails:
    print(f'\n{len(_fails)} FAIL')
    sys.exit(1)
print('\nPASS')
