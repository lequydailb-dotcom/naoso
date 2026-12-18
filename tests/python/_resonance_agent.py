"""Shared helper for the Resonance tests from A1 on: it turns Resonance on PER AGENT instead of with
the brain-wide switch.

The M1 to M5 tests used to enable it through `<brain>/Naota/resonance.json`. Since A1 that switch
does nothing; Resonance runs only for a brain that has an enabled agent. The helpers below do what
a user does through the host (create the agent, enable it, hand over a goal, switch it off), so the
old tests keep checking exactly what they checked before."""

from __future__ import annotations

import contextlib
from pathlib import Path

import luot_dang_chay
import resonance_store as store_mod
import turn_context

SLUG = 'tro-ly-thu'


def owner(brain) -> store_mod.Principal:
    return store_mod.Principal('owner', 'owner', str(Path(brain).resolve()))


# Creates the agent file if missing and switches Resonance on for it the way a user would.
def enable(store, brain, slug: str = SLUG) -> dict:
    agents_dir = Path(brain) / 'agents'
    agents_dir.mkdir(parents=True, exist_ok=True)
    agent_file = agents_dir / f'{slug}.md'
    if not agent_file.exists():
        agent_file.write_text(
            f'---\nname: {slug}\n---\nTrợ lý thử {slug}\n', encoding='utf-8', newline='\n'
        )
    return store.agent_set_enabled(owner(brain), slug, True)


def disable(store, brain, slug: str = SLUG):
    return store.agent_set_enabled(owner(brain), slug, False)


# Assigns an unassigned goal to an agent, the user's path (compare-and-set on the current revision).
def assign(store, brain, goal_id: str, agent_key: str):
    g = store.get(owner(brain), goal_id)
    return store.assign_goal(owner(brain), goal_id, agent_key, g.revision)


# Context that lets form_goal/revise_goal attach a goal to the agent.
def ctx(agent: dict) -> dict:
    return {'agent_key': agent['agent_key'], 'agent_version': agent['config_version']}


# One chat turn of an agent as run_turn builds it: the turn context carries the agent and the turn
# ledger holds the user's words.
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
    # A4: like main.run_turn, an assistant turn snapshots the store's permission order BEFORE the engine runs.
    if seq is None:
        seq = (store or store_mod.GoalStore()).authority_seq()
    ctx_token = turn_context.bind(
        turn_context.make(
            'dashboard',
            chat_id=session_id,
            la_chu=True,
            session_id=session_id,
            message_id=message_id,
            agent={
                'key': agent['agent_key'],
                'slug': slug,
                'config_version': agent['config_version'],
            },
            authority_seq=seq,
        )
    )
    k = luot_dang_chay.bat_dau(f'web:{session_id}', brain, msg_id=message_id, user_text=user_text)
    try:
        yield
    finally:
        luot_dang_chay.ket_thuc(k)
        turn_context.reset(ctx_token)


# Current code and version of the assistant, as the host pins them to an action intent or an
# experiment. Every begin_action/begin_experiment of an assistant's goal must carry them.
def pin(store, brain, slug: str = SLUG) -> dict:
    agent_row = store.agent(str(Path(brain).resolve()), slug) or store.agent(str(brain), slug)
    return {
        'agent_key': agent_row['agent_key'],
        'agent_config_version': agent_row['config_version'],
    }


# The user presses Allow on the card for the goal's pending scope request (with the newest draft if
# any), through the same host command. Nothing happens when no request is pending.
def approve(store, brain, goal_id: str) -> dict:
    import resonance as resonance_mod

    principal = owner(brain)
    scope = store.scope_state(principal, goal_id)
    request = scope.get('request') or {}
    if scope.get('state') != 'pending' or not request:
        return {}
    g = store.get(principal, goal_id)
    drafted = store.submissions(
        principal, goal_id, limit=1, statuses=('awaiting_scope',), revision=g.revision
    )
    body = {'request_id': request['id'], 'path': resonance_mod._deliverable_rel(g)}
    if drafted:
        body.update(submission_id=drafted[0]['id'], sha256=drafted[0]['sha256'])
    return resonance_mod.apply_command(
        store, principal, goal_id, 'approve_scope', body, str(Path(brain).resolve())
    )


# Tests written before A4 assume a goal's deliverable path is workable immediately. Since A4 a new
# path waits for the user to allow it (D1), so this helper plays the user pressing Allow right after
# every create, revise or assign, in every store of the test process, including reopened ones. The
# chat turn that creates a goal still gets no new permission (its root appears after the turn's
# snapshot), which keeps the permission-order rule honest.
def preapprove():
    if getattr(store_mod.GoalStore, '_preapproved', False):
        return
    for name in ('create', 'revise', 'assign_goal', 'drop_directive'):
        original = getattr(store_mod.GoalStore, name)

        def wrapped(self, p, *agent_row, _orig=original, _name=name, **kw):
            result = _orig(self, p, *agent_row, **kw)
            g = result[0] if _name == 'create' else result
            try:
                approve(self, p.brain_id, g.id)
            except Exception:  # noqa: BLE001
                pass
            return result

        setattr(store_mod.GoalStore, name, wrapped)
    store_mod.GoalStore._preapproved = True
