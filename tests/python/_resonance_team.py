"""Shared helper for the Resonance A5 tests (a team with one maker agent and one reviewer agent).
It uses a real SQLite store, a FAKE engine that plays both roles (told apart by the system prompt
of the turn: a review turn uses `R.REVIEW_SYSTEM`) and a fake clock. Goals are created through the
real `form_goal` (the same path as the naota_goal tool and /goal-requests) and run through the real
`R.tick` and `R.advance`. No real model is ever called."""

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
MAKER, REVIEWER = 'nguoi-lam', 'nguoi-duyet'


def verdict(v='pass', oks=(True,), fixes=''):
    return json.dumps(
        {
            'verdict': v,
            'criteria': [{'index': i, 'ok': ok, 'reason': 'x'} for i, ok in enumerate(oks)],
            'fixes': fixes,
        },
        ensure_ascii=False,
    )


PASS = verdict('pass')
CHANGES = verdict('needs_changes', (False,), 'Thêm mục Kết luận rõ hơn')


class Clock:
    def __init__(self, start_time=1_800_000_000.0):
        self.t = start_time

    def __call__(self):
        return self.t


# Fake engine for one role. `script` is the list of replies in order (the last one repeats when it
# runs out). A dict {"error": ...} emits an error event; "raise" fails while building the engine.
class Engine:
    def __init__(self, *script):
        self.script, self.queries, self.prompts, self.max_wall_s = (
            list(script) or [GOOD],
            0,
            [],
            None,
        )
        self.available = True
        self.hook = None

    def is_available(self):
        return self.available

    async def query(self, prompt):
        scripted = self.script[min(self.queries, len(self.script) - 1)]
        self.queries += 1
        self.prompts.append(prompt)
        if self.hook is not None:
            hook_result = self.hook(self)
            if asyncio.iscoroutine(hook_result):
                await hook_result
        if isinstance(scripted, dict) and scripted.get('error'):
            yield {'type': 'error', 'content': scripted['error']}
            return
        yield {'type': 'final', 'content': scripted, 'tokens_in': 1, 'tokens_out': 1}


class Evidence:
    def __init__(self):
        self.items = {}
        self.fail = False

    def put(self, goal, label, text, meta):
        if self.fail:
            raise OSError('kho bằng chứng hỏng')
        event_id = f'ev_{len(self.items) + 1}'
        self.items[event_id] = {
            'text': text,
            'content_hash': hashlib.sha256(text.encode('utf-8')).hexdigest(),
        }
        return event_id

    def valid(self, event_id):
        return self.items.get(event_id)


async def _notes(goal, note_kind, text, card=''):
    return True


# One store, one brain, two enabled assistants, with the maker/reviewer pair the test picks.
class Team:
    def __init__(self, state: Path, member_name: str, pair: bool = True):
        self.brain = str(Path(tempfile.mkdtemp(prefix=f'brain-a5-{member_name}-')).resolve())
        (Path(self.brain) / 'Naota').mkdir(parents=True)
        self.state = state
        self.name = member_name
        self.store = store_mod.GoalStore(state / f'{member_name}.sqlite3')

        # Drops the fixed reviewer for NEW goals. These A5 tests rebuild old-style goals (with a team) so the
        # old review path stays covered; the old behaviour has its own test in test_review_removed_0142.py.
        self.store.attach_reviewer_teams = True
        self.maker = agent_helper.enable(self.store, self.brain, MAKER)
        self.reviewer = agent_helper.enable(self.store, self.brain, REVIEWER)
        self.owner = agent_helper.owner(self.brain)
        if pair:
            self.store.team_pair_set(
                self.owner, self.maker['agent_key'], self.reviewer['agent_key']
            )
        self.p = store_mod.Principal('agent', self.maker['agent_key'], self.brain)
        self.clock = Clock()
        self.work = Engine(GOOD)
        self.rev = Engine(PASS)
        self.ev = Evidence()
        self.mid = 0
        self.sid = f's-{member_name}'
        self.factory_raise = False

    def factory(self, system_prompt, tag):
        if system_prompt == resonance_mod.REVIEW_SYSTEM:
            if self.factory_raise:
                raise RuntimeError('không dựng được engine review')
            return self.rev, {'provider': 'fake', 'model': 'fake-1', 'text_only': True}
        return self.work, {'provider': 'fake', 'model': 'fake-1', 'text_only': True}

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

    # Reopens the store, which simulates a process restart.
    def reopen(self):
        self.store = store_mod.GoalStore(self.state / f'{self.name}.sqlite3')
        self.store.attach_reviewer_teams = True
        return self.store

    def ag(self, slug=MAKER):
        return self.store.agent(self.brain, slug)

    def next(self):
        self.mid += 1
        return self.mid, resonance_mod.message_ref(self.sid, self.mid)

    def proposal(self, human=False, path=DELIV):
        criteria = [
            {
                'description': 'Có mục Kết luận',
                'evaluator': 'artifact_contract',
                'params': {'path': path, 'must_contain': ['Kết luận']},
            }
        ]
        if human:
            criteria.append(
                {'description': 'Anh thấy dùng được', 'evaluator': 'human_confirmation'}
            )
        return {
            'understanding': 'Bản tóm tắt cuộc họp',
            'relevant_quote': 'Em lo giúp anh bản tóm tắt cuộc họp',
            'criteria': criteria,
            'horizon': {'kind': 'review', 'at_iso': '2027-01-20T09:00:00+07:00'},
            'stage': 'delivery',
            'mode': 'achieve',
        }

    def create(self, message_id=None, ref=None, human=False, approve=True, slug=MAKER):
        if message_id is None:
            message_id, ref = self.next()
        deps_base = resonance_mod.GoalDeps(
            engine_factory=lambda s, start_time: (None, {}),
            budget=resonance_mod.CallBudget(0),
            store=self.store,
        )
        agent_row = self.ag(slug)
        g = asyncio.run(
            resonance_mod.form_goal(
                ref,
                {
                    'principal': store_mod.Principal('agent', agent_row['agent_key'], self.brain),
                    'brain_root': self.brain,
                    'session_id': self.sid,
                    'message_id': message_id,
                    'user_text': USER,
                    'constraints': [],
                    'budget_calls': 4,
                    'proposal': self.proposal(human),
                    'hold_until': None,
                    'authority_seq': self.store.authority_seq(),
                    'agent_key': agent_row['agent_key'],
                    'agent_version': agent_row['config_version'],
                },
                deps_base,
            )
        )
        if approve:
            agent_helper.approve(self.store, self.brain, g.id)
        return g

    # A chat turn of the maker agent through the real A4 path: edits the goal (new revision, with a
    # handoff), submits a deliverable, ends the turn, then does the end-of-turn handoff.
    def chat_update(self, g, content, understanding='Bản tóm tắt cuộc họp, bản sửa trong chat'):
        import turn_context

        message_id, ref = self.next()
        agent_row = self.ag()
        pa = store_mod.Principal('agent', agent_row['agent_key'], self.brain)
        with agent_helper.turn(
            agent_row, self.sid, message_id, USER, self.brain, slug=MAKER, store=self.store
        ):
            current = self.store.get(self.owner, g.id)
            g2 = resonance_mod.revise_goal(
                self.store,
                pa,
                g.id,
                current.revision,
                {
                    'understanding': understanding,
                    'relevant_quote': 'Em lo giúp anh bản tóm tắt cuộc họp',
                    'criteria': self.proposal()['criteria'],
                },
                {
                    'message_ref': ref,
                    'session_id': self.sid,
                    'message_id': message_id,
                    'user_text': USER,
                    'constraints': [],
                    'user_unsure': False,
                    'reason': 'góp ý',
                    'hold_until': self.clock() + resonance_mod.HANDOFF_HOLD_S,
                    'authority_seq': self.store.authority_seq(),
                    'agent_key': agent_row['agent_key'],
                    'agent_version': agent_row['config_version'],
                },
            )[0]
            sub = resonance_mod.submit_deliverable(
                turn_context.current(), {'path': DELIV, 'content': content}, self.deps()
            )
        ho = resonance_mod.handoff_after_turn(g.id, ref, self.deps())
        return g2, sub, ho

    def wake(self, g):
        return asyncio.run(resonance_mod.advance(g.id, {'kind': 'wake'}, self.deps()))

    def tick(self):
        return asyncio.run(resonance_mod.tick(self.store, self.clock(), lambda bid: self.deps()))

    # Wakes the scheduler until nothing is due (at most n times); `step` moves the clock each round
    # so retry backoff can elapse.
    def run(self, g, n=12, step=0.0):
        for _ in range(n):
            wake_list = [x for x in self.store.wakes(self.owner, g.id) if x['kind'] == 'work']
            if not wake_list or float(wake_list[0]['due_at']) > self.clock():
                if step and wake_list:
                    self.clock.t = max(self.clock.t, float(wake_list[0]['due_at']) + 1)
                else:
                    break
            self.wake(g)

    def g(self, g):
        return self.store.get(self.owner, g.id)

    def st(self, g):
        return self.store.run_state(self.owner, g.id) or {}

    def team(self, g):
        return self.store.goal_team(self.owner, g.id)

    def calls(self, g):
        start_time = self.team(g) or {'calls': {}}
        goal_view = self.g(g)
        return (
            start_time['calls'].get('maker', {}).get('used'),
            start_time['calls'].get('reviewer', {}).get('used'),
            goal_view.calls_used,
        )

    def reviews(self, g):
        return list(reversed(self.store.reviews(self.owner, g.id, limit=50)))

    def reasons(self, g, state='pending'):
        return [
            (reason_row['code'], reason_row['source_ref'])
            for reason_row in self.store.reasons(self.owner, g.id, state=state)
        ]

    def target(self):
        return Path(self.brain) / DELIV

    def actions(self, g, note_kind=None):
        return [
            agent_row
            for agent_row in self.store.actions(self.owner, g.id)
            if note_kind is None or agent_row['kind'] == note_kind
        ]

    def events(self, g, note_kind):
        return [
            event_row
            for event_row in self.store.events(self.owner, g.id)
            if event_row['kind'] == note_kind
        ]
