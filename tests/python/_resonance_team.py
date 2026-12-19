"""Fixture for the Resonance A5 tests: one team made of a maker agent and a reviewer agent.

It runs on a real SQLite store with a fake clock and a FAKE engine that plays both parts; the
system prompt tells them apart (review turns use `R.REVIEW_SYSTEM`). Goals are made through the
real `form_goal`, the same path as the naota_goal tool and /goal-requests, and driven with the
real `R.tick` and `R.advance`. No real model is ever reached.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from pathlib import Path

import resonance as resonance_mod
import resonance_store as store_mod
import _resonance_agent as agent_helper

DELIV = 'Inbox/ban-tom-tat.md'
GOOD = '# Tóm tắt\n\nMột bản tóm tắt đủ dài để qua tiêu chí, có mục Kết luận.\n\n## Kết luận\n\nXong.\n'
BAD = '# Tóm tắt\n\nChưa có phần chốt.\n'
USER = (
    'Em lo giúp anh bản tóm tắt cuộc họp tới khi anh thấy dùng được. Ghi vào Inbox/ban-tom-tat.md.'
)
MAKER = 'nguoi-lam'
REVIEWER = 'nguoi-duyet'
QUOTE = 'Em lo giúp anh bản tóm tắt cuộc họp'
FAKE_ENGINE_INFO = {'provider': 'fake', 'model': 'fake-1', 'text_only': True}


def verdict(v='pass', oks=(True,), fixes=''):
    """A reviewer reply: overall verdict, one row per criterion, and the requested fixes."""
    rows = [{'index': position, 'ok': ok, 'reason': 'x'} for position, ok in enumerate(oks)]
    return json.dumps({'verdict': v, 'criteria': rows, 'fixes': fixes}, ensure_ascii=False)


PASS = verdict('pass')
CHANGES = verdict('needs_changes', (False,), 'Thêm mục Kết luận rõ hơn')


class Clock:
    """Hand-moved clock; tests change `t` directly."""

    def __init__(self, start_time=1_800_000_000.0):
        self.t = start_time

    def __call__(self):
        return self.t


class Engine:
    """Fake engine for one role, replying from `script` in order and repeating the last reply
    once the script runs out. A dict {"error": ...} produces an error event instead."""

    def __init__(self, *script):
        self.script = list(script) or [GOOD]
        self.queries = 0
        self.prompts = []
        self.max_wall_s = None
        self.available = True
        self.hook = None

    def is_available(self):
        return self.available

    async def query(self, prompt):
        reply = self.script[min(self.queries, len(self.script) - 1)]
        self.queries += 1
        self.prompts.append(prompt)
        if self.hook is not None:
            # A hook may be sync or async; it can inspect or tamper with the engine mid-turn.
            outcome = self.hook(self)
            if asyncio.iscoroutine(outcome):
                await outcome
        failure = reply.get('error') if isinstance(reply, dict) else None
        if failure:
            yield {'type': 'error', 'content': failure}
        else:
            yield {'type': 'final', 'content': reply, 'tokens_in': 1, 'tokens_out': 1}


class Evidence:
    """In-memory evidence store; flip `fail` to make every write raise."""

    def __init__(self):
        self.items = {}
        self.fail = False

    def put(self, goal, label, text, meta):
        if self.fail:
            raise OSError('kho bằng chứng hỏng')
        event_id = f'ev_{len(self.items) + 1}'
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        self.items[event_id] = {'text': text, 'content_hash': digest}
        return event_id

    def valid(self, event_id):
        return self.items.get(event_id)


async def _notes(goal, note_kind, text, card=''):
    return True


class Team:
    """One store and one brain with two enabled assistants, optionally paired as maker and
    reviewer."""

    def __init__(self, state: Path, member_name: str, pair: bool = True):
        folder = Path(tempfile.mkdtemp(prefix=f'brain-a5-{member_name}-')).resolve()
        (folder / 'Naota').mkdir(parents=True)
        self.brain = str(folder)
        self.state = state
        self.name = member_name
        self.store = self._open_store()
        self.maker = agent_helper.enable(self.store, self.brain, MAKER)
        self.reviewer = agent_helper.enable(self.store, self.brain, REVIEWER)
        self.owner = agent_helper.owner(self.brain)
        if pair:
            maker_key = self.maker['agent_key']
            self.store.team_pair_set(self.owner, maker_key, self.reviewer['agent_key'])
        self.p = store_mod.Principal('agent', self.maker['agent_key'], self.brain)
        self.clock = Clock()
        self.work = Engine(GOOD)
        self.rev = Engine(PASS)
        self.ev = Evidence()
        self.mid = 0
        self.sid = f's-{member_name}'
        self.factory_raise = False

    def _open_store(self):
        opened = store_mod.GoalStore(self.state / f'{self.name}.sqlite3')
        # New goals no longer get a fixed reviewer. These A5 tests build goals the old way, with a
        # team, so the old review path stays covered; test_review_removed_0142.py covers the new.
        opened.attach_reviewer_teams = True
        return opened

    def factory(self, system_prompt, tag):
        if system_prompt != resonance_mod.REVIEW_SYSTEM:
            return self.work, dict(FAKE_ENGINE_INFO)
        if self.factory_raise:
            raise RuntimeError('không dựng được engine review')
        return self.rev, dict(FAKE_ENGINE_INFO)

    def deps(self):
        return resonance_mod.GoalDeps(
            engine_factory=self.factory,
            budget=resonance_mod.CallBudget(0),
            clock=self.clock,
            store=self.store,
            principal=store_mod.Principal('agent', 'naota', self.brain),
            brain_root=self.brain,
            evidence=self.ev,
            notify=_notes,
        )

    def reopen(self):
        """Open the store file again, as a process restart would."""
        self.store = self._open_store()
        return self.store

    def ag(self, slug=MAKER):
        return self.store.agent(self.brain, slug)

    def next(self):
        self.mid += 1
        return self.mid, resonance_mod.message_ref(self.sid, self.mid)

    def _agent_principal(self, record):
        return store_mod.Principal('agent', record['agent_key'], self.brain)

    def proposal(self, human=False, path=DELIV):
        contract = {
            'description': 'Có mục Kết luận',
            'evaluator': 'artifact_contract',
            'params': {'path': path, 'must_contain': ['Kết luận']},
        }
        criteria = [contract]
        if human:
            criteria.append(
                {'description': 'Anh thấy dùng được', 'evaluator': 'human_confirmation'}
            )
        return {
            'understanding': 'Bản tóm tắt cuộc họp',
            'relevant_quote': QUOTE,
            'criteria': criteria,
            'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
            'stage': 'delivery',
            'mode': 'achieve',
        }

    def create(self, message_id=None, ref=None, human=False, approve=True, slug=MAKER):
        if message_id is None:
            message_id, ref = self.next()
        # Forming a goal never needs a model, so the factory here builds nothing.
        no_engine = resonance_mod.GoalDeps(
            engine_factory=lambda s, start_time: (None, {}),
            budget=resonance_mod.CallBudget(0),
            store=self.store,
        )
        record = self.ag(slug)
        request = {
            'principal': self._agent_principal(record),
            'brain_root': self.brain,
            'session_id': self.sid,
            'message_id': message_id,
            'user_text': USER,
            'constraints': [],
            'budget_calls': 4,
            'proposal': self.proposal(human),
            'hold_until': None,
            'authority_seq': self.store.authority_seq(),
            'agent_key': record['agent_key'],
            'agent_version': record['config_version'],
        }
        goal = asyncio.run(resonance_mod.form_goal(ref, request, no_engine))
        if approve:
            agent_helper.approve(self.store, self.brain, goal.id)
        return goal

    def chat_update(self, g, content, understanding='Bản tóm tắt cuộc họp, bản sửa trong chat'):
        """One maker chat turn along the real A4 path: revise the goal (new revision with a
        handoff), submit a deliverable, close the turn, then run the end-of-turn handoff."""
        import turn_context

        message_id, ref = self.next()
        record = self.ag()
        maker = self._agent_principal(record)
        changes = {
            'understanding': understanding,
            'relevant_quote': QUOTE,
            'criteria': self.proposal()['criteria'],
        }
        with agent_helper.turn(
            record, self.sid, message_id, USER, self.brain, slug=MAKER, store=self.store
        ):
            current = self.store.get(self.owner, g.id)
            context = {
                'message_ref': ref,
                'session_id': self.sid,
                'message_id': message_id,
                'user_text': USER,
                'constraints': [],
                'user_unsure': False,
                'reason': 'góp ý',
                'hold_until': self.clock() + resonance_mod.HANDOFF_HOLD_S,
                'authority_seq': self.store.authority_seq(),
                'agent_key': record['agent_key'],
                'agent_version': record['config_version'],
            }
            revised = resonance_mod.revise_goal(
                self.store, maker, g.id, current.revision, changes, context
            )[0]
            submitted = resonance_mod.submit_deliverable(
                turn_context.current(), {'path': DELIV, 'content': content}, self.deps()
            )
        handed_off = resonance_mod.handoff_after_turn(g.id, ref, self.deps())
        return revised, submitted, handed_off

    def wake(self, g):
        return asyncio.run(resonance_mod.advance(g.id, {'kind': 'wake'}, self.deps()))

    def tick(self):
        return asyncio.run(resonance_mod.tick(self.store, self.clock(), lambda bid: self.deps()))

    def _work_wakes(self, g):
        return [item for item in self.store.wakes(self.owner, g.id) if item['kind'] == 'work']

    def run(self, g, n=12, step=0.0):
        """Wake the goal until no work is due, at most `n` rounds. With `step`, a future wake is
        reached by moving the clock past it, so retry backoff can run out."""
        for _round in range(n):
            pending = self._work_wakes(g)
            due_now = bool(pending) and float(pending[0]['due_at']) <= self.clock()
            if not due_now:
                if not (step and pending):
                    break
                self.clock.t = max(self.clock.t, float(pending[0]['due_at']) + 1)
            self.wake(g)

    def g(self, g):
        return self.store.get(self.owner, g.id)

    def st(self, g):
        return self.store.run_state(self.owner, g.id) or {}

    def team(self, g):
        return self.store.goal_team(self.owner, g.id)

    def calls(self, g):
        """(maker calls used, reviewer calls used, goal calls used)."""
        per_role = (self.team(g) or {'calls': {}})['calls']
        return (
            per_role.get('maker', {}).get('used'),
            per_role.get('reviewer', {}).get('used'),
            self.g(g).calls_used,
        )

    def reviews(self, g):
        newest_first = self.store.reviews(self.owner, g.id, limit=50)
        return list(reversed(newest_first))

    def reasons(self, g, state='pending'):
        rows = self.store.reasons(self.owner, g.id, state=state)
        return [(row['code'], row['source_ref']) for row in rows]

    def target(self):
        return Path(self.brain) / DELIV

    def actions(self, g, note_kind=None):
        rows = self.store.actions(self.owner, g.id)
        return [row for row in rows if note_kind is None or row['kind'] == note_kind]

    def events(self, g, note_kind):
        return [row for row in self.store.events(self.owner, g.id) if row['kind'] == note_kind]
