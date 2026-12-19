"""Feedback projector: the outbox of reactions (T2). Design sections 3.3, 3.5 and 4.3.

Writing a reaction (to its own store: `conversations.db` for private chats, `team.sqlite3` for
teams) leaves the journal row with `effect_state = 'pending'`. This module carries the effect over
to `resonance.sqlite3`; there is no transaction spanning both stores, so the design leans on:

- Idempotence by `source_ref` (`rx:dm:<log_id>`, `rx:team:<log_id>`): UNIQUE in
  `agent_wake_sources`, INSERT OR IGNORE in the A2 `wake_reasons`. Rerunning after a crash halfway
  never doubles an effect.
- Each (message, responder) pair is projected in journal-id order. When a `pending` row already
  has a newer row of the same pair, only the NET STATE of the newest row is applied and the older
  rows are marked `superseded`. Changing or clearing a reaction pulls the old sources out of any
  reason still waiting.
- Routing (3.3): a reaction on a message tied to a goal only creates the goal's A2 `feedback`
  reason; on any other message it creates a layer-3 `reaction_review` reason (context `team:<id>`
  or `dm:<agent_key>`). That happens only when the authoring agent has Resonance on and the event
  is after `resumed_at`; with Resonance off the reaction is `stored_only`. Answers on the main Chat
  page (no agent) become `received`. Reactions made BY agents (leader, members) never create a
  reason and never feed the usefulness estimate.
- The status shown on a reaction is written back here from the reason state (`refresh`).
- Projection runs right after the write (errors are swallowed and logged, the row stays
  `pending`), on every tick, and at startup for every row still waiting.

An emoji is a feeling: the projector never marks work as passed, never reorders priority, never
grants rights, and never changes the state of a task or goal.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import reaction_values as RV

log = logging.getLogger('naota.feedback_projector')

REVIEW_CODE = 'reaction_review'
A2_CODE = 'feedback'
OPEN_STATUSES = ('pending_review', 'reviewing')
FEEDBACK_LIMIT = 5
FEEDBACK_DAYS = 30
FEEDBACK_EXCERPT = 160
# The note that follows the feedback block of a private chat. It goes to the model and is never
# translated; it says the same as the team block's FEEDBACK_NOTE.
DM_FEEDBACK_NOTE = (
    'Emoji là cảm xúc của chủ, có thể về sự việc được kể; đừng coi là chấm điểm hay mệnh lệnh. '
    'Chỉ điều chỉnh theo lý do chất lượng, trục nói/im và góp ý chữ. Chưa rõ thì giữ cách làm.'
)

_SOURCE_PATTERN = re.compile(r'^rx:(dm|team):(\d+)$')
_SPACES = re.compile(r'\s+')
_SECONDS_PER_DAY = 86400
# How many idle pair locks may pile up before a sweep, and how many one sweep drops.
_LOCK_CAP = 5000
_LOCK_SWEEP = 2500


def _contained(work, fallback, message, *context, with_type=False):
    """Run `work()`; on any failure log `message` with `context` (plus the error type when asked
    and the error itself) and return `fallback`. Pulse and judge bookkeeping is a side effect of
    a reaction or an owner action, so it must never break the action that triggered it."""
    try:
        return work()
    except Exception as err:  # noqa: BLE001
        details = list(context)
        if with_type:
            details.append(type(err).__name__)
        details.append(err)
        log.warning(message, *details)
        return fallback


def _localized(vi, en):
    """The status line in the owner's interface language; Vietnamese when localefmt fails."""
    try:
        import localefmt

        text = localefmt.chu(vi, en)
    except Exception:  # noqa: BLE001
        text = vi
    return text


def _pulse():
    """agent_pulse, imported when first needed (it is heavy and imports the stores)."""
    import agent_pulse

    return agent_pulse


def _wake_reasons(resonance):
    from agent_ledger import WakeReasons

    return WakeReasons(resonance)


# pair key -> [Lock, number of threads holding it or waiting for it]
_LOCKS: dict = {}
_REGISTRY_LOCK = threading.Lock()


def _sweep_idle_locks():
    """Drop up to _LOCK_SWEEP locks that nobody holds or waits for. Caller holds the registry."""
    idle = [name for name, (_lock, users) in _LOCKS.items() if users == 0]
    for name in idle[:_LOCK_SWEEP]:
        _LOCKS.pop(name, None)


class _pair_lock:
    """Process-local lock for one (message, responder) pair, counted by its users.

    The sweep only removes a lock with no holder and no waiter, so a thread can never pick up a
    lock that is thrown away before it acquires it; otherwise two projections of the same pair
    could run at once (second T2 review)."""

    def __init__(self, key):
        self._name = key

    def __enter__(self):
        with _REGISTRY_LOCK:
            slot = _LOCKS.get(self._name)
            if slot is None:
                if len(_LOCKS) > _LOCK_CAP:
                    _sweep_idle_locks()
                slot = _LOCKS[self._name] = [threading.Lock(), 0]
            slot[1] += 1
        slot[0].acquire()
        self._slot = slot
        return self

    def __exit__(self, exc_type, exc, tb):
        slot = self._slot
        slot[0].release()
        with _REGISTRY_LOCK:
            slot[1] -= 1
        return False


def source_ref(kind, log_id):
    return 'rx:%s:%d' % (kind, int(log_id))


def group_ref(kind, session_id, message_id, reactor):
    return ':'.join((kind, f'{session_id}', str(int(message_id)), f'{reactor}'))


def _parse_source(src):
    found = _SOURCE_PATTERN.match(str(src or ''))
    if found is None:
        return None
    return found.group(1), int(found.group(2))


def _pair_key(kind, log_row):
    return group_ref(kind, log_row['session_id'], log_row['message_id'], log_row['reactor'])


def _owner_made(log_row):
    return str(log_row.get('source_kind') or 'owner') == 'owner'


def _resonance_on(agent):
    return bool(agent and agent.get('status') == 'active' and agent.get('enabled'))


class FeedbackProjector:
    """`resonance`, `sessions` and `teams` are callables returning a store (or None while that
    store does not exist yet). `team_view(team_id, session_id, mid)` returns a team message with
    its reactions attached, for the `team_message` WS packet. Every method returns the list of WS
    packets to push; pushing them is the caller's job."""

    def __init__(
        self,
        *,
        resonance,
        sessions=None,
        teams=None,
        team_view=None,
        clock=time.time,
        judge_label=None,
    ):
        self.clock = clock
        self._resonance_source = resonance
        self._session_source = sessions or (lambda: None)
        self._team_source = teams or (lambda: None)
        self._render_team_message = team_view
        # T3 part J: `agent_judge.label`, so the speak/stay-quiet axis of a reaction teaches the
        # judge. Without it the reaction is only stored, as in T2.
        self._label_judge = judge_label

    # ---- hooks for T3 ----

    def record_pulse_signal(self, kind, log_row, agent_key, context_ref):
        """T3 (design 6.1, 6.3, 6.5): record the usefulness signal (`pulse_signals`, UNIQUE on
        `(source_ref, agent_key)`) of a VALID owner reaction (Resonance on, after `resumed_at`;
        the projector filters before calling) and wake the agent's pulse in that context
        (`min(level, B3)`). A quality reason beats the emoji; a reaction carrying only the
        speak/quiet axis or only a comment gives no signal but still wakes. A reaction on the
        SYNTHESIS of a team task is shared out over the inputs the host recorded for that step
        (`team_steps.input_refs`); the synthesis author gets no extra direct signal. Idempotent.
        A pulse store failure never breaks the projection (swallowed, logged). Returns
        {"signal": bool, "alloc": {...}} or None."""
        return _contained(
            lambda: self._record_pulse_signal(kind, log_row, agent_key, context_ref),
            None,
            'pulse signal %s %s: %s: %s',
            kind,
            log_row.get('id'),
            with_type=True,
        )

    def _record_pulse_signal(self, kind, log_row, agent_key, context_ref):
        resonance = self._resonance_source()
        if resonance is None or not agent_key or not _owner_made(log_row):
            return None
        AP = _pulse()
        state = self._next_state(kind, log_row)
        if state is None:
            return None
        src = source_ref(kind, log_row['id'])
        value = state.get('value')
        reasons = list(state.get('reasons') or [])
        signal = AP.reaction_signal(value, reasons)
        at = float(log_row.get('created_at') or self.clock())
        common = dict(
            context_ref=context_ref,
            value=value,
            reasons=reasons,
            reactor=str(log_row.get('reactor') or 'owner'),
            at=at,
            subject_ref='%s:%s:%d' % (kind, log_row['session_id'], int(log_row['message_id'])),
        )
        outcome = {'signal': False, 'alloc': {}}
        if signal is not None:
            synthesis = self._synthesis_inputs(log_row) if kind == 'team' else None
            if synthesis is None:
                outcome['signal'] = AP.record_reaction(
                    resonance, source_ref=src, agent_key=agent_key, **common
                )
                outcome['alloc'] = {agent_key: 1.0}
            else:
                result_ref, inputs = synthesis
                outcome['alloc'] = AP.record_contrib(
                    resonance,
                    source_ref=src,
                    result_ref=result_ref,
                    synth=agent_key,
                    inputs=inputs,
                    signal=signal,
                    **common,
                )
                outcome['signal'] = bool(outcome['alloc'])
        AP.wake(resonance, agent_key, context_ref, 'reaction', at=at)
        return outcome

    def _synthesis_inputs(self, log_row):
        """When the reacted message is the result of a `synthesize` step: (result_ref, [the agent
        of each item in the input set the host gave that step]). One level only: quoting,
        forwarding or multi-level synthesis do not multiply credit. Otherwise None."""
        teams = self._team_source()
        task_id = log_row.get('task_id')
        if teams is None or not task_id:
            return None
        steps = teams.steps(task_id)
        reacted = int(log_row['message_id'])
        synthesis_step = next(
            (
                step
                for step in steps
                if step.get('kind') == 'synthesize' and step.get('result_msg_id') == reacted
            ),
            None,
        )
        if synthesis_step is None:
            return None
        # Which step produced each result message (a later step with the same id wins).
        producer = {
            step.get('result_msg_id'): step
            for step in steps
            if step.get('result_msg_id') and step is not synthesis_step
        }
        contributors = [
            producer[ref]['agent_key']
            for ref in synthesis_step.get('input_refs') or []
            if ref in producer
        ]
        return f'step:{synthesis_step["step_id"]}', contributors

    def record_task_event(
        self, event, *, context_ref, agents, source_ref_, subject_ref='', wake_why=''
    ):
        """A signal from a host event of a task (proposal accepted, decision settled, request
        edited after the result, cancelled), only for agents with Resonance on. `agents` maps
        agent_key to share. A store failure never breaks the owner's action (swallowed, logged)."""

        def record():
            resonance = self._resonance_source()
            if resonance is None or not agents:
                return []
            AP = _pulse()
            eligible = {}
            for member, weight in agents.items():
                agent = resonance.agent_any(member) if member else None
                if _resonance_on(agent) and weight > 0:
                    eligible[member] = float(weight)
            if not eligible:
                return []
            whole = sum(eligible.values())
            shares = {member: part / whole for member, part in eligible.items()}
            recorded = AP.record_host_event(
                resonance,
                event=event,
                source_ref=source_ref_,
                agents=shares,
                context_ref=context_ref,
                subject_ref=subject_ref,
            )
            for member in shares if wake_why else ():
                AP.wake(resonance, member, context_ref, wake_why)
            return recorded

        return _contained(
            record, [], 'pulse task event %s %s: %s: %s', event, source_ref_, with_type=True
        )

    def pulse_wake(self, agent_key, context_ref, why):
        """Wake the layer-3 pulse again (5.2) when the owner calls an agent directly or hands it
        new work. A paused or switched-off pulse is left as it is. Errors are swallowed."""

        def wake():
            resonance = self._resonance_source()
            if resonance is None or not agent_key:
                return False
            AP = _pulse()
            return AP.wake(resonance, agent_key, context_ref, why)

        return _contained(wake, False, 'pulse wake %s %s: %s', agent_key, context_ref)

    def pulse_proposal_decided(self, context_ref, message_id, decision, task_id=''):
        """The owner decided, on the card itself, a team proposal card that a scan created:
        update the pulse's proposal book. No second signal is written, because the team card
        already recorded one under its own source."""

        def decide():
            resonance = self._resonance_source()
            if resonance is None:
                return
            AP = _pulse()
            found = AP.proposal(resonance, context_ref=context_ref, message_id=int(message_id))
            if found is not None and found['status'] == 'pending':
                AP.decide_proposal(
                    resonance, found['id'], decision, by='owner', task_id=task_id, signal=False
                )

        _contained(decide, None, 'pulse proposal %s %s: %s', context_ref, message_id)

    def void_task_event(self, source_ref_):
        """The owner withdrew a recorded event (unpinned a decision): that source's signal
        becomes `void`."""

        def void():
            resonance = self._resonance_source()
            if resonance is not None:
                AP = _pulse()
                AP.void_signal(resonance, source_ref_)

        _contained(void, None, 'pulse void %s: %s', source_ref_)

    def record_judge_label(self, kind, log_row, agent_key, axis):
        """T3 part J: the "should have spoken" / "should have stayed quiet" axis of an OWNER
        reaction on an agent's message goes to `agent_judge.label` (source `reaction`, timed at
        the moment of the reaction). An empty axis drops the label the reaction had set (a label
        the owner fixed in the decision history stays). The judge decides whether it counts: it
        only shifts thresholds with Resonance on and the label after `resumed_at`, and does
        nothing when no decision produced this message (a direct answer in a private chat)."""
        if self._label_judge is None or not agent_key:
            return None
        try:
            return self._label_judge(
                'msg:%d' % int(log_row['message_id']),
                axis or None,
                'owner',
                at=float(log_row.get('created_at') or self.clock()),
                source='reaction',
            )
        except Exception as err:  # noqa: BLE001 - a broken judge label must not break projection
            log.warning(
                'feedback projector judge label %s failed: %s: %s', kind, type(err).__name__, err
            )
            return None

    # ---- store access (private chat and team stores name things differently) ----

    def _store(self, kind):
        if kind == 'dm':
            return self._session_source()
        return self._team_source()

    def _chat_method(self, kind, dm_name, team_name, chat_store=None):
        """The method of the chat store for `kind`; the two stores name the same job differently."""
        if chat_store is None:
            chat_store = self._store(kind)
        return getattr(chat_store, dm_name if kind == 'dm' else team_name)

    def _log_row(self, kind, log_id):
        chat_store = self._store(kind)
        if chat_store is None:
            return None
        read = self._chat_method(kind, 'dm_reaction_log_row', 'reaction_log_row', chat_store)
        return read(log_id)

    def _pair(self, kind, log_row):
        read = self._chat_method(kind, 'dm_pair_logs', 'pair_logs')
        return read(log_row['session_id'], log_row['message_id'], log_row['reactor'])

    def _mark(self, kind, ids, state, refs=None):
        write = self._chat_method(kind, 'mark_dm_reaction_effects', 'mark_reaction_effects')
        write(ids, state, refs)

    def _reaction(self, kind, log_row):
        read = self._chat_method(kind, 'dm_reaction_of', 'reaction_of')
        return read(log_row['session_id'], log_row['message_id'], log_row['reactor'])

    def _set_status(self, kind, log_row, log_id, status, reason):
        write = self._chat_method(kind, 'set_dm_reaction_status', 'set_reaction_status')
        return write(
            log_row['session_id'], log_row['message_id'], log_row['reactor'], log_id, status, reason
        )

    def _event(self, kind, log_row):
        """The WS packet after the host changed a status: `chat_reaction` for private chats,
        `team_message` for teams."""
        if kind == 'dm':
            if log_row.get('reactor') != 'owner':
                return None
            sessions = self._session_source()
            current = None
            if sessions:
                current = sessions.dm_reaction_of(log_row['session_id'], log_row['message_id'])
            return {
                'type': 'chat_reaction',
                'session_id': log_row['session_id'],
                'message_id': int(log_row['message_id']),
                'reaction': RV.public(current),
            }
        if self._render_team_message is None:
            return None
        team_id = log_row.get('team_id') or ''
        message = self._render_team_message(
            team_id, log_row['session_id'], int(log_row['message_id'])
        )
        if not message:
            return None
        return {'type': 'team_message', 'team_id': team_id, 'message': message}

    def _pushable(self, kind, log_row):
        packet = self._event(kind, log_row)
        return [packet] if packet else []

    # ---- projection ----

    def project(self, kind, log_id):
        """Project ONE journal row (and every waiting row of the same pair). On error it logs and
        leaves the row `pending` for the next tick; it never raises, because the reaction is
        already saved and a failed effect must not fail the request."""
        return _contained(
            lambda: self._project(kind, int(log_id)),
            [],
            'feedback projector: %s log %s failed: %s: %s',
            kind,
            log_id,
            with_type=True,
        )

    def _project(self, kind, log_id):
        log_row = self._log_row(kind, log_id)
        if log_row is None:
            return []
        # One lock per (message, responder) pair in this process (T2 review P3): a request and a
        # tick, or two quick changes, must not interleave (reading the old pair, then adding the
        # old source AFTER the newer projection already removed it). The pair is reread INSIDE.
        with _pair_lock(_pair_key(kind, log_row)):
            return self._project_locked(kind, log_row)

    def _project_locked(self, kind, log_row):
        pair_rows = self._pair(kind, log_row)
        if not pair_rows:
            return []
        *earlier, newest = pair_rows
        stale = [entry['id'] for entry in earlier if entry.get('effect_state') == 'pending']
        if stale:
            self._mark(kind, stale, 'superseded', {'superseded_by': source_ref(kind, newest['id'])})
        if newest.get('effect_state') != 'pending':
            return []
        earlier_ids = [entry['id'] for entry in earlier]
        refs = self._apply(kind, newest, earlier_ids)
        # T3 (6.3): when a reaction is changed or cleared, the signals of the earlier changes of
        # the same pair move to `superseded_by` the newest one.
        self._supersede_signals(kind, newest, earlier_ids)
        # Old sources of the pair leave the waiting reasons only AFTER the new source is in, so a
        # reason is not closed as `superseded` halfway through having its source replaced.
        self._drop_old(kind, newest, earlier_ids)
        self._mark(kind, [newest['id']], 'done', refs)
        return self._pushable(kind, newest)

    def _next_state(self, kind, log_row):
        if kind == 'dm':
            return log_row.get('next')
        state = {
            'value': log_row.get('value'),
            'reasons': log_row.get('reasons') or [],
            'axis': log_row.get('axis') or '',
            'comment': log_row.get('comment') or '',
        }
        if RV.is_empty(state):
            return None
        return state

    def _context_of(self, kind, log_row, agent_key):
        if kind == 'team':
            return f'team:{log_row.get("team_id") or ""}'
        return 'dm:' + f'{agent_key}'

    def _brain_of(self, kind, log_row):
        if kind != 'team':
            return ''
        teams = self._team_source()
        team = None if teams is None else teams.get(log_row.get('team_id') or '')
        return (team or {}).get('brain_id') or ''

    def _apply(self, kind, log_row, earlier_ids):
        """Apply the net state of the newest row of a pair. Returns `effect_refs` (the evidence
        of what was done)."""
        src = source_ref(kind, log_row['id'])
        agent_key = str(log_row.get('agent_key') or '')
        goal_id = str(log_row.get('goal_id') or '') if kind == 'dm' else ''
        resonance = self._resonance_source() if (agent_key or goal_id) else None
        state = self._next_state(kind, log_row)
        owner_made = _owner_made(log_row)
        if owner_made and agent_key:
            self.record_judge_label(kind, log_row, agent_key, str((state or {}).get('axis') or ''))
        if state is None:
            return {
                'route': 'cleared',
                'source_ref': src,
                'removed': [source_ref(kind, older) for older in earlier_ids],
            }
        if not owner_made:
            # An agent's reaction is collaboration feedback: no reason, no usefulness estimate
            # (an agent must not reward itself).
            self._set_status(kind, log_row, log_row['id'], 'received', '')
            return {'route': 'agent_reaction', 'source_ref': src}
        if not agent_key:
            # Main Chat page (Naota is the author): stored and shown, but feeds no agent's
            # learning or judging.
            self._set_status(kind, log_row, log_row['id'], 'received', '')
            return {'route': 'none', 'source_ref': src}
        context = self._context_of(kind, log_row, agent_key)
        agent = None if resonance is None else resonance.agent_any(agent_key)
        switched_on = _resonance_on(agent)
        resumed = None
        if resonance is not None and switched_on:
            resumed = resonance.resumed_at(agent_key, context)
        before_resume = resumed is not None and float(log_row.get('created_at') or 0) < float(
            resumed
        )
        if not switched_on or before_resume:
            # The interface translates the "Received, stored only" label; the reason says WHY
            # (switched off, or sent before it was switched back on) instead of repeating it.
            if not switched_on:
                why = _localized(
                    'Cộng hưởng của trợ lý đang tắt', "The assistant's Resonance is off"
                )
            else:
                why = _localized(
                    'Phản hồi có trước lúc bật lại Cộng hưởng',
                    'Sent before Resonance was turned back on',
                )
            self._set_status(kind, log_row, log_row['id'], 'stored_only', why)
            return {'route': 'stored_only', 'source_ref': src, 'agent_key': agent_key}
        if goal_id:
            return self._apply_to_goal(kind, log_row, resonance, goal_id, agent_key, context, src)
        reason_id = _wake_reasons(resonance).add_source(
            agent_key, context, REVIEW_CODE, src, _pair_key(kind, log_row)
        )
        self.record_pulse_signal(kind, log_row, agent_key, context)
        refs = {
            'route': 'l3',
            'source_ref': src,
            'reason_id': reason_id,
            'context_ref': context,
            'agent_key': agent_key,
        }
        return self._with_status(kind, log_row, refs)

    def _apply_to_goal(self, kind, log_row, resonance, goal_id, agent_key, context, src):
        goal = resonance.goal_brain(goal_id)
        if goal is None or goal.get('status') != 'active':
            self._set_status(
                kind,
                log_row,
                log_row['id'],
                'no_change',
                _localized('Mục tiêu đã kết thúc', 'The goal has already ended'),
            )
            return {'route': 'a2_closed', 'source_ref': src, 'goal_id': goal_id}
        import resonance_store as RS

        actor = RS.Principal('agent', 'naota', goal['brain_id'])
        resonance.add_reason_event(actor, goal_id, A2_CODE, src)
        self.record_pulse_signal(kind, log_row, agent_key, context)
        refs = {'route': 'a2', 'source_ref': src, 'goal_id': goal_id, 'agent_key': agent_key}
        return self._with_status(kind, log_row, refs)

    def _with_status(self, kind, log_row, refs):
        """Show the status the new reason implies right away, then hand back the refs."""
        self._sync_one(kind, log_row, refs)
        return refs

    def _supersede_signals(self, kind, log_row, earlier_ids):
        if not earlier_ids:
            return

        def supersede():
            resonance = self._resonance_source()
            if resonance is None:
                return
            AP = _pulse()
            newest = source_ref(kind, log_row['id'])
            for older in earlier_ids:
                AP.supersede_signal(resonance, source_ref(kind, older), newest)

        _contained(supersede, None, 'pulse supersede %s %s: %s', kind, log_row.get('id'))

    def _drop_old(self, kind, log_row, earlier_ids):
        """Pull the sources of the pair's earlier changes out of waiting layer-3 reasons and
        waiting A2 `feedback` reasons."""
        if not earlier_ids:
            return []
        agent_key = str(log_row.get('agent_key') or '')
        goal_id = str(log_row.get('goal_id') or '') if kind == 'dm' else ''
        if not agent_key and not goal_id:
            return []
        resonance = self._resonance_source()
        if resonance is None:
            return []
        kept = source_ref(kind, log_row['id'])
        removed = _wake_reasons(resonance).remove_group(_pair_key(kind, log_row), keep=[kept])
        if goal_id:
            earlier = [source_ref(kind, older) for older in earlier_ids]
            resonance.supersede_reason_events(goal_id, A2_CODE, earlier)
        return removed

    # ---- the status shown on a reaction ----

    def _status_for(self, refs, prefetched=None):
        """(status, status_reason) from the real reason state, or None when nothing changes.
        `prefetched` maps source_ref to source, read in one batch (the tick's reconciliation); a
        source missing from it does not exist."""
        resonance = self._resonance_source()
        if resonance is None:
            return None
        route = refs.get('route')
        src = refs.get('source_ref') or ''
        if route == 'a2':
            goal_id = refs.get('goal_id') or ''
            return self._goal_status(resonance.reason_event_state(goal_id, A2_CODE, src))
        if route != 'l3':
            return None
        if prefetched is None:
            source = _wake_reasons(resonance).source(src)
        else:
            source = prefetched.get(src)
        if source is None or source.get('removed_at') is not None:
            return None
        return self._review_status(source)

    @staticmethod
    def _goal_status(state):
        if state == 'pending':
            return 'pending_review', ''
        if state == 'served':
            return 'no_change', _localized(
                'Mục tiêu đã đọc phản hồi ở lượt việc kế tiếp',
                'The goal read this feedback on its next work turn',
            )
        return None

    @staticmethod
    def _review_status(source):
        reason_state = source.get('reason_status')
        if reason_state == 'pending':
            return 'pending_review', ''
        if reason_state == 'claimed':
            return 'reviewing', ''
        if reason_state == 'failed':
            return 'pending_review', _localized(
                'Lượt xem xét lỗi nhiều lần, chờ bạn bấm thử lại',
                'The review failed several times and waits for you to retry',
            )
        if reason_state == 'served' and source.get('consumed_at') is not None:
            return 'no_change', ''
        return None

    def _sync_one(self, kind, log_row, refs, *, cur=None, prefetched=None):
        wanted = self._status_for(refs, prefetched)
        if wanted is None:
            return None
        current = self._reaction(kind, log_row) if cur is None else cur
        if current is None or int(current.get('log_id') or 0) != int(log_row['id']):
            return None
        shown = (current.get('status'), current.get('status_reason') or '')
        status, reason = wanted
        # A status written by a real review turn (T3: adjusted/no_change with a reason) is never
        # overwritten with the projector's default.
        if status == 'no_change' and shown[0] in ('adjusted', 'no_change') and not reason:
            return None
        if shown == wanted:
            return None
        return self._set_status(kind, log_row, log_row['id'], status, reason)

    def refresh(self, kind, log_ids):
        """Write reaction statuses back from the current reason states (called when a reason
        changes state)."""
        packets = []
        for log_id in log_ids or []:
            try:
                log_row = self._log_row(kind, int(log_id))
                if log_row is None or log_row.get('effect_state') != 'done':
                    continue
                if self._sync_one(kind, log_row, log_row.get('effect_refs') or {}) is not None:
                    packets.extend(self._pushable(kind, log_row))
            except Exception as err:  # noqa: BLE001
                log.warning('feedback projector refresh %s %s: %s', kind, log_id, err)
        return packets

    # ---- hooks for the reaction review turn (T3 part L, `agent_review`) ----

    def review_source(self, src):
        """One `rx:<kind>:<log_id>` source of a `reaction_review` reason, with what the prompt
        needs: the reacted message, the emoji, reasons, speak/quiet axis and comment. `current`
        tells whether this change is still the reaction's present state (a later change makes it
        False). None when the source cannot be read (store missing, row gone)."""
        parsed = _parse_source(src)
        if parsed is None:
            return None
        kind, log_id = parsed
        log_row = self._log_row(kind, log_id)
        if log_row is None:
            return None
        state = self._next_state(kind, log_row) or {}
        current = self._reaction(kind, log_row)
        message_text = ''
        sessions = self._session_source()
        if sessions is not None:
            mid = int(log_row['message_id'])
            if kind == 'dm':
                message = sessions.message_row(log_row['session_id'], mid)
            else:
                message = sessions.team_message(log_row['session_id'], mid)
            message_text = str((message or {}).get('content') or '')
        return {
            'source_ref': src,
            'kind': kind,
            'log_id': log_id,
            'session_id': log_row['session_id'],
            'message_id': int(log_row['message_id']),
            'reactor': log_row['reactor'],
            'team_id': log_row.get('team_id') or '',
            'agent_key': str(log_row.get('agent_key') or ''),
            'value': state.get('value'),
            'reasons': list(state.get('reasons') or []),
            'axis': state.get('axis') or '',
            'comment': state.get('comment') or '',
            'created_at': log_row.get('created_at'),
            'message_text': message_text,
            'current': bool(current and int(current.get('log_id') or 0) == log_id),
            'status': (current or {}).get('status') or '',
        }

    def set_review_status(self, src, status, reason=''):
        """The reaction review turn writes the status from the REAL HOST RESULT onto the
        source's reaction (only while the reaction is still at that very change). Returns the WS
        packets to push (`chat_reaction` / `team_message`)."""
        parsed = _parse_source(src)
        if parsed is None:
            return []
        kind, log_id = parsed
        log_row = self._log_row(kind, log_id)
        if log_row is None:
            return []
        if self._set_status(kind, log_row, log_id, status, reason) is None:
            return []
        return self._pushable(kind, log_row)

    def _refresh_open(self, kind, chat_store, limit):
        """Reconcile the statuses of waiting or in-review reactions IN BATCHES (T3 performance):
        one read for reactions, one for journal rows, one for reason sources, and writes ONLY for
        reactions whose reason state changed. Before this, every 30-second tick reread each row
        (three SQLite connections per row, up to 200 rows) even when nothing had changed. None
        when the store has no batch readers (the fake store of older tests): the caller falls
        back to the row-by-row path."""
        if kind == 'dm':
            read_open = getattr(chat_store, 'dm_open_reaction_rows', None)
            read_logs = getattr(chat_store, 'dm_reaction_log_rows', None)
        else:
            read_open = getattr(chat_store, 'open_reaction_rows', None)
            read_logs = getattr(chat_store, 'reaction_log_rows', None)
        if read_open is None or read_logs is None:
            return None
        resonance = self._resonance_source()
        if resonance is None:
            return []
        open_reactions = [r for r in read_open(OPEN_STATUSES, limit) if r.get('log_id') is not None]
        if not open_reactions:
            return []
        journal = read_logs([int(r['log_id']) for r in open_reactions])
        work = []
        for current in open_reactions:
            log_row = journal.get(int(current['log_id']))
            if log_row is not None and log_row.get('effect_state') == 'done':
                work.append((log_row, current, log_row.get('effect_refs') or {}))
        layer3 = [refs.get('source_ref') for _row, _cur, refs in work if refs.get('route') == 'l3']
        reasons = _wake_reasons(resonance)
        prefetched = reasons.sources_by_ref(layer3) if hasattr(reasons, 'sources_by_ref') else None
        packets = []
        for log_row, current, refs in work:
            try:
                changed = self._sync_one(kind, log_row, refs, cur=current, prefetched=prefetched)
                if changed is not None:
                    packets.extend(self._pushable(kind, log_row))
            except Exception as err:  # noqa: BLE001
                log.warning('feedback projector refresh %s %s: %s', kind, log_row.get('id'), err)
        return packets

    def project_pending(self, limit=200):
        """Tick and startup: project every row still `pending` (in journal-id order), then write
        back the status of reactions waiting for or under review. A store that does not exist
        yet is skipped."""
        packets: list = []
        for kind in ('dm', 'team'):
            try:
                chat_store = self._store(kind)
                if chat_store is None:
                    continue
                if kind == 'dm':
                    waiting = chat_store.pending_dm_reaction_logs(limit)
                else:
                    waiting = chat_store.pending_reaction_logs(limit)
                seen_pairs = set()
                for log_row in waiting:
                    pair_rows = (log_row['session_id'], log_row['message_id'], log_row['reactor'])
                    if pair_rows in seen_pairs:
                        continue
                    seen_pairs.add(pair_rows)
                    packets.extend(self.project(kind, log_row['id']))
                batched = self._refresh_open(kind, chat_store, limit)
                if batched is not None:
                    packets.extend(batched)
                    continue
                if kind == 'dm':
                    open_ids = chat_store.dm_open_reaction_logs(OPEN_STATUSES, limit)
                else:
                    open_ids = chat_store.open_reaction_logs(OPEN_STATUSES, limit)
                packets.extend(self.refresh(kind, open_ids))
            except Exception as err:  # noqa: BLE001
                log.warning('feedback projector pending %s: %s: %s', kind, type(err).__name__, err)
        return packets


# ---- the feedback block for a private chat turn ----


def _one_line(text):
    return _SPACES.sub(' ', str(text)).strip()


def _feedback_entry(item, message):
    snippet = _one_line(message.get('content') or '')
    if len(snippet) > FEEDBACK_EXCERPT:
        snippet = snippet[:FEEDBACK_EXCERPT] + '...'
    pieces = ['- [#%s] "%s"' % (item['message_id'], snippet)]
    value = item.get('value')
    if value:
        pieces.append('cảm xúc: %s (%s)' % (RV.REACTION_EMOJI.get(value, ''), value))
    if item.get('reasons'):
        labels = [RV.REASON_LABEL.get(code, code) for code in item['reasons']]
        pieces.append('lý do: ' + ', '.join(labels))
    axis = item.get('axis')
    if axis:
        pieces.append('nói/im: ' + RV.AXIS_LABEL.get(axis, axis))
    if item.get('comment'):
        pieces.append('góp ý: "%s"' % _one_line(item['comment']))
    return ' · '.join(pieces)


def dm_feedback_lines(sessions, agent_key, now=None, limit=FEEDBACK_LIMIT):
    """Recent OWNER feedback on THIS agent's answers in its private chat (context
    `dm:<agent_key>`): at most `limit` items from the last 30 days, each with the original emoji
    and its kind, reasons, speak/quiet axis, comment and an excerpt. A cleared reaction is gone
    from the store, so it drops out of the block by itself. Nothing from other contexts is read."""
    if sessions is None or not agent_key:
        return []
    moment = time.time() if now is None else float(now)
    since = moment - FEEDBACK_DAYS * _SECONDS_PER_DAY
    recent = sessions.recent_dm_feedback(agent_key, since, limit * 3)
    messages = sessions.messages_by_ids([item['message_id'] for item in recent])
    entries = []
    for item in recent:
        if len(entries) >= limit:
            break
        message = messages.get(int(item['message_id']))
        if message is None or message.get('session_id') != item['session_id']:
            continue
        entries.append(_feedback_entry(item, message))
    return entries


def dm_feedback_block(sessions, agent_key, now=None):
    entries = dm_feedback_lines(sessions, agent_key, now)
    if not entries:
        return ''
    heading = '## Phản hồi gần đây của chủ (về câu trả lời của bạn trong chat riêng)'
    return '\n\n' + heading + '\n' + '\n'.join(entries) + '\n' + DM_FEEDBACK_NOTE + '\n'
