"""Helpers for Resonance tests from A1 onward: switch Resonance on for ONE AGENT, not the brain.

Before A1 the M1 to M5 tests turned it on with `<brain>/Naota/resonance.json`. That file no longer
does anything: Resonance only runs for a brain that has an enabled agent. These helpers walk the
same steps a user takes through the host (create the agent, enable it, give it a goal, turn it
off), so the older tests still assert exactly what they asserted before.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

import luot_dang_chay
import resonance_store as store_mod
import turn_context

SLUG = 'tro-ly-thu'

_GOAL_WRITERS = ('create', 'revise', 'assign_goal', 'drop_directive')


def _brain_id(brain) -> str:
    return str(Path(brain).resolve())


def owner(brain) -> store_mod.Principal:
    return store_mod.Principal('owner', 'owner', _brain_id(brain))


def enable(store, brain, slug: str = SLUG) -> dict:
    """Make sure `agents/<slug>.md` exists, then switch Resonance on for it as a user would."""
    profile = Path(brain) / 'agents' / f'{slug}.md'
    profile.parent.mkdir(parents=True, exist_ok=True)
    if not profile.exists():
        body = f'---\nname: {slug}\n---\nTrợ lý thử {slug}\n'
        profile.write_text(body, encoding='utf-8', newline='\n')
    return store.agent_set_enabled(owner(brain), slug, True)


def disable(store, brain, slug: str = SLUG):
    principal = owner(brain)
    return store.agent_set_enabled(principal, slug, False)


def assign(store, brain, goal_id: str, agent_key: str):
    """Give an unassigned goal to an agent the way the user does: compare-and-set against the
    goal's current revision."""
    principal = owner(brain)
    current = store.get(principal, goal_id)
    return store.assign_goal(principal, goal_id, agent_key, current.revision)


def ctx(agent: dict) -> dict:
    """The context form_goal / revise_goal need to tie a goal to `agent`."""
    return {'agent_key': agent['agent_key'], 'agent_version': agent['config_version']}


@contextlib.contextmanager
def turn(
    agent: dict,
    session_id: str,
    message_id: int,
    user_text: str,
    brain,
    slug: str = SLUG,
    store=None,
    seq=None,
):
    """Stand in for one chat turn of `agent`, built the way run_turn builds it: the turn context
    names the agent and the running-turn ledger holds what the user said."""
    if seq is None:
        # A4: as in main.run_turn, an assistant turn takes the store's permission sequence
        # BEFORE the engine starts.
        seq = (store or store_mod.GoalStore()).authority_seq()
    identity = {'key': agent['agent_key'], 'slug': slug, 'config_version': agent['config_version']}
    context = turn_context.make(
        'dashboard',
        chat_id=session_id,
        la_chu=True,
        session_id=session_id,
        message_id=message_id,
        agent=identity,
        authority_seq=seq,
    )
    binding = turn_context.bind(context)
    running = luot_dang_chay.bat_dau(
        f'web:{session_id}', brain, msg_id=message_id, user_text=user_text
    )
    try:
        yield
    finally:
        luot_dang_chay.ket_thuc(running)
        turn_context.reset(binding)


def pin(store, brain, slug: str = SLUG) -> dict:
    """The assistant's current key and config version, as the host stamps them on an action
    intent or experiment. Every begin_action / begin_experiment of its goals must carry these."""
    record = store.agent(_brain_id(brain), slug) or store.agent(str(brain), slug)
    return {'agent_key': record['agent_key'], 'agent_config_version': record['config_version']}


def approve(store, brain, goal_id: str) -> dict:
    """Press Allow on the goal's pending scope card through the host command, attaching the newest
    awaiting draft if there is one. Returns {} when nothing is pending."""
    import resonance as resonance_mod

    principal = owner(brain)
    scope = store.scope_state(principal, goal_id)
    pending = scope.get('request') or {}
    if not pending or scope.get('state') != 'pending':
        return {}
    goal = store.get(principal, goal_id)
    drafts = store.submissions(
        principal, goal_id, limit=1, statuses=('awaiting_scope',), revision=goal.revision
    )
    command = {'request_id': pending['id'], 'path': resonance_mod._deliverable_rel(goal)}
    if drafts:
        newest = drafts[0]
        command.update(submission_id=newest['id'], sha256=newest['sha256'])
    return resonance_mod.apply_command(
        store, principal, goal_id, 'approve_scope', command, _brain_id(brain)
    )


def _auto_approving(method, method_name):
    def wrapper(self, p, *args, **kw):
        result = method(self, p, *args, **kw)
        goal = result[0] if method_name == 'create' else result
        with contextlib.suppress(Exception):
            approve(self, p.brain_id, goal.id)
        return result

    return wrapper


def preapprove():
    """Make every goal path usable straight away, as tests written before A4 expect.

    Since A4 a new deliverable path waits until the user allows it (D1). This patches GoalStore so
    the user "presses Allow" right after each create, revise, assign or directive drop, in every
    store of the process, reopened ones included. The chat turn that creates a goal still gains no
    permission, because the new root shows up after that turn's snapshot, so the permission-order
    rule is still exercised honestly.
    """
    goal_store = store_mod.GoalStore
    if getattr(goal_store, '_preapproved', False):
        return
    for method_name in _GOAL_WRITERS:
        setattr(
            goal_store, method_name, _auto_approving(getattr(goal_store, method_name), method_name)
        )
    goal_store._preapproved = True
