"""Background processing of received webhook events (platform spec sections 5 to 8, 11, 12, 13).

`WebhookWorker` is a mixin of webhook_triggers.WebhookFeature, which owns configuration, routes and
dependencies. All state lives in the store, so nothing is lost if a wake-up is missed: each pass
simply scans the database again.

Stages:
    triage     received events go through the hook's rules (plain code, no model) and end up
               ignored, quarantined, or queued with their business key and delivery rows, all in
               one transaction (webhook_store.triage_commit);
    run        a queued event is claimed under a lease; every delivery that is due is checked
               (same target as when the event arrived, current permission, secrets, approval, AI
               budget, circuit breaker, dependencies), marked dispatched, executed and recorded; a
               delivery that succeeded is never run again;
    retry      waits of 1, 5 and 30 minutes with +-20 % jitter, 4 calls in total; a valid
               Retry-After may lengthen a wait within the delivery's deadline (tests swap in a fake
               clock and RNG through `self.clock` and `self.rng`);
    notices    composed by code, stored durably in the outbox under a dedup key and sent by the
               sweep; a notice that fails is retried by itself, never the action behind it.

The only model calls are the hook's own AI action and, when the hook enables it, incident triage.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import sqlite3
import sys
import time
from typing import Optional

import localefmt
import webhook_actions
import webhook_auth
import webhook_rules
import webhook_store

WORKER_MAX = 4  # events in flight in this process, at most one per hook (spec 11)
TRIAGE_BATCH = 50
SWEEP_S = 30.0
RETRY_DELAYS_S = (60.0, 300.0, 1800.0)  # spec 7
RETRY_JITTER = 0.2
RETRY_DEADLINE_S = 24 * 3600.0
AI_PER_HOUR_DEFAULT = 30  # spec 11
AI_GLOBAL_PER_HOUR = 300
DIGEST_HOUR = 8
DIGEST_TRIES = 10
# errors_only: how often the same still-open incident may be reported again.
INCIDENT_REPEAT_S = 6 * 3600.0

dep_state = webhook_store.dep_state

_MASK = '••••'
_TROUBLE = ('failed', 'unknown', 'blocked')  # delivery states the owner has to look at
_SNAPSHOT_FIELDS = ('target', 'workflow', 'text', 'tool', 'tool_args')
# Outcome counts that make a daily digest worth sending.
_DIGEST_STATES = (
    'done',
    'silent',
    'failed',
    'dead',
    'unknown',
    'blocked',
    'filtered',
    'invalid',
    'duplicate',
    'waiting',
)


def _log(text: str) -> None:
    print(f'[webhooks] {text}', file=sys.stderr)


def _past_deadline(delivery: dict, now: float) -> bool:
    deadline = float(delivery.get('deadline') or 0)
    return bool(deadline) and now > deadline


async def _store_retry(label: str, fn, *args):
    """Run a blocking store call off the loop, retrying a fault up to five times with a doubling pause."""
    pause = 0.5
    attempts_left = 5
    while True:
        attempts_left -= 1
        try:
            return await asyncio.to_thread(fn, *args)
        except Exception as e:
            if not attempts_left:
                raise
            _log(f'{label} failed, retrying: {type(e).__name__}: {e}')
        await asyncio.sleep(pause)
        pause *= 2


def _failure_kind(text) -> str:
    """The KIND of a failure, ignoring its wording.

    Digits (order ids, 502 versus 504) and quoted values are blanked so that one receiver failing
    for six different orders is a single incident (spec 12).
    """
    shape = re.sub(r'\d+', '#', str(text or '').lower())
    shape = re.sub(r"\"[^\"]*\"|'[^']*'", '…', shape)
    return shape.split(':')[0][:40]


class _EventRun:
    """Everything the deliveries of one claimed event share while they run."""

    def __init__(self, **values):
        self.__dict__.update(values)
        self.ai_out = {'result': '', 'error': '', 'ran': False}
        self.sent: set = set()  # action ids whose dispatch is recorded: they may have acted


class WebhookWorker:
    """Mixin. The host provides self.deps, self.store(), self.vault, self.worker_id,
    self._find_hook(hid), self._secret(ref, name) and self._migrate_secrets()."""

    def _worker_init(self) -> None:
        self._pump: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._active: dict = {}  # event id -> run task
        self._ai_active: set = set()  # running event ids that belong to AI hooks
        self._ai_ids_last: list = []
        self._tasks: set = set()
        self._sweeper: Optional[asyncio.Task] = None
        self.clock = time.time
        self.rng = random.Random()

    # ------------------------------------------------------------------------------------ pump

    def _kick(self) -> None:
        """Wake the pump, starting it if it is not running. A no-op outside an event loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._wake is None:
            self._wake = asyncio.Event()
        self._wake.set()
        if self._pump is not None and not self._pump.done():
            return
        self._pump = loop.create_task(self._pump_loop())
        self._tasks.add(self._pump)
        self._pump.add_done_callback(self._tasks.discard)

    def _start_run(self, row: dict, ai_ids: list) -> None:
        event_id = row['id']
        task = asyncio.get_running_loop().create_task(self._run_claimed(row))
        self._active[event_id] = task
        self._tasks.add(task)
        if row['hook_id'] in ai_ids:
            self._ai_active.add(event_id)

        def finished(done_task, eid=event_id):
            self._active.pop(eid, None)
            self._ai_active.discard(eid)
            self._tasks.discard(done_task)
            if not done_task.cancelled() and done_task.exception() is not None:
                error = done_task.exception()
                _log(f'{eid} run crashed: {type(error).__name__}: {error}')
            self._kick()

        task.add_done_callback(finished)

    async def _pump_loop(self) -> None:
        """Triage new arrivals, then claim events while a slot is free.

        The wake flag is cleared BEFORE looking at the store and checked again before leaving, so a
        kick that arrives during a claim is never lost.
        """
        wake = self._wake
        while True:
            wake.clear()
            try:
                triaged = await self._triage_batch()
            except Exception as e:
                _log(f'triage failed: {type(e).__name__}: {e}')
                triaged = 0
            if len(self._active) >= WORKER_MAX:
                await asyncio.wait(list(self._active.values()), return_when=asyncio.FIRST_COMPLETED)
                continue
            try:
                ai_ids = await asyncio.to_thread(self._ai_hook_ids)
                self._ai_ids_last = ai_ids
            except Exception:
                ai_ids = self._ai_ids_last  # keep guarding the last slot with what we knew
            # Leave one slot for code-only hooks once AI hooks hold all the others.
            ai_slots_full = WORKER_MAX > 1 and len(self._ai_active) >= WORKER_MAX - 1
            try:
                row = await asyncio.to_thread(
                    self.store().claim, self.worker_id, None, ai_ids if ai_slots_full else None
                )
            except Exception as e:
                _log(f'claim failed: {type(e).__name__}: {e}')
                return
            if row is not None:
                self._start_run(row, ai_ids)
                continue
            if wake.is_set() or triaged >= TRIAGE_BATCH:
                continue
            if not self._active:
                return
            woken = asyncio.get_running_loop().create_task(wake.wait())
            await asyncio.wait(
                list(self._active.values()) + [woken], return_when=asyncio.FIRST_COMPLETED
            )
            woken.cancel()

    def _running(self) -> list:
        """The pump and runs that are still going.

        A finished task lingers in `_tasks` until its done callback removes it one loop pass later;
        it is not something to wait for.
        """
        return [task for task in self._tasks if task is not self._sweeper and not task.done()]

    async def wait_idle(self) -> None:
        """Return once nothing is due or running in this process (tests, shutdown).

        Only unfinished tasks are awaited. Awaiting every task in `_tasks` used to include ones that
        had just finished; since Python 3.12, gather() over finished tasks yields an already-done
        future and awaiting it never gives the loop a turn, so the done callback that would remove
        them never ran and this loop spun one core forever in silence (test_webhook_spec_matrix hit
        its 1200 s limit 6 times in about 830 CI runs). The store query below also yields a pass.
        """
        while True:
            still_running = self._running()
            if still_running:
                await asyncio.gather(*still_running, return_exceptions=True)
                continue
            if await asyncio.to_thread(self.store().has_claimable):
                self._kick()
                await asyncio.sleep(0)
                continue
            if self._running():
                continue  # a run ended during the query and restarted the pump: wait for it
            await self.deliver_notifications()
            return

    def start(self) -> None:
        if self._sweeper is not None and not self._sweeper.done():
            return
        self._sweeper = asyncio.get_running_loop().create_task(self._sweep_loop())

    async def stop(self) -> None:
        if self._sweeper:
            self._sweeper.cancel()
        await self.wait_idle()

    # ---------------------------------------------------------------------------------- triage

    def _revision_config(self, hid: str, rev: int, legacy_snapshot: str = '') -> Optional[dict]:
        """Configuration an event arrived under.

        Its stored revision first; for events written by an older build, the snapshot stored with
        the event; failing both, the hook as configured now (None if it was deleted).
        """
        st = self.store()
        if rev:
            stored = st.hook_revision(hid, rev)
            if stored is not None:
                return stored
        snapshot = webhook_store._loads(legacy_snapshot, {})
        if snapshot:
            return snapshot
        hook = self._find_hook(hid)
        if hook is None:
            return None
        return st._config_of(hook)

    def plan_deliveries(self, eid: str, cfg: dict, doc, received_at: float, gen: int = 1) -> list:
        """Delivery rows of an event under a configuration.

        Each action's `when` is decided now (a false condition cancels that delivery, saying why),
        dependencies are recorded and the deadline is fixed.
        """
        retry_cfg = cfg.get('retry') or {}
        hours = float(retry_cfg.get('deadline_h') or RETRY_DEADLINE_S / 3600)
        deadline = received_at + hours * 3600
        planned = []
        for action in webhook_actions.effective(cfg.get('actions'), cfg):
            row = {
                'action_id': action['id'],
                'kind': action['kind'],
                'delivery_id': webhook_actions.delivery_id(eid, action['id'], gen),
                'deadline': deadline,
                'depends': action.get('depends_on') or [],
            }
            condition = action.get('when')
            if condition:
                holds, code, err = webhook_rules.eval_condition(condition, doc)
                if not holds:
                    row['status'] = 'cancelled'
                    row['detail'] = f'condition not met ({err or code})'
            planned.append(row)
        return planned

    async def _quarantine_on_error(self, st, event_id: str, error: Exception) -> None:
        """Quarantine an event whose triage raised, naming the fault.

        The batch is oldest first, so an event that cannot be decided would otherwise fail again on
        every pass and hold back every later event of every hook.
        """
        reason = f'triage_error_{type(error).__name__}'[:60]
        decision = {'decision': 'invalid', 'reason': reason, 'reasons': [reason]}
        try:
            await asyncio.to_thread(st.triage_commit, event_id, decision, [])
        except Exception as e2:
            _log(f'could not quarantine {event_id}: {type(e2).__name__}')
            await asyncio.to_thread(st.triage_defer, event_id, 300, reason)

    async def _triage_batch(self) -> int:
        st = self.store()
        candidates = await asyncio.to_thread(st.triage_candidates, TRIAGE_BATCH)
        for row in candidates:
            try:
                await self._triage_one(st, row)
            except (webhook_store.Busy, sqlite3.Error, OSError) as e:
                # The store is busy or failing: a passing fault, never grounds for quarantine.
                _log(f'triage of {row["id"]} deferred: {type(e).__name__}: {e}')
                try:
                    await asyncio.to_thread(
                        st.triage_defer, row['id'], 30, f'store busy: {type(e).__name__}'
                    )
                except Exception:
                    pass
            except Exception as e:
                _log(f'triage of {row["id"]} failed: {type(e).__name__}: {e}')
                await self._quarantine_on_error(st, row['id'], e)
        return len(candidates)

    async def _triage_one(self, st, r: dict) -> None:
        event_id = r['id']
        try:
            cfg = await asyncio.to_thread(
                self._revision_config, r['hook_id'], int(r['hook_rev'] or 0)
            )
        except Exception as e:
            await asyncio.to_thread(
                st.triage_defer, event_id, 30, f'configuration unreadable: {type(e).__name__}'
            )
            return
        if cfg is None:
            # Hook deleted: the event will never run (forget_hook marks these as well; this
            # covers the race).
            gone = {'decision': 'invalid', 'reason': 'hook_deleted', 'reasons': ['hook_deleted']}
            await asyncio.to_thread(st.triage_commit, event_id, gone, [])
            return
        trace = webhook_store._loads(r.get('trace'), {})
        body = bytes(r.get('body') or b'')
        content_type = r.get('content_type') or ''
        rules = cfg.get('rules') or {}
        if not rules:
            verdict = {'decision': 'run', 'trace': {}, 'fields': {}, 'reasons': []}
        else:
            from webhook_triggers import evaluate_closed

            verdict = await asyncio.to_thread(
                evaluate_closed, rules, body, content_type, trace.get('event')
            )
        plan = []
        if verdict.get('decision') == 'run':
            doc = webhook_rules.parse_payload(body, content_type)[0]
            if trace.get('event') and isinstance(doc, dict):
                doc = dict(doc, _event=webhook_auth.run_event(trace['event'], doc))
            plan = self.plan_deliveries(event_id, cfg, doc, float(r['received_at']))
        outcome = await asyncio.to_thread(st.triage_commit, event_id, verdict, plan)
        if outcome != 'invalid':
            return
        # Quarantined: tell the owner (grouped under errors_only), from counts and reason codes only.
        stored = await asyncio.to_thread(st.get, event_id)
        if stored:
            await self._notify(stored)

    # ----------------------------------------------------------------------------------- sweep

    async def sweep(self) -> dict:
        """Periodic housekeeping, then run whatever is due.

        Recovers expired leases, re-queues notices a crash dropped, sends digests and space alerts,
        expires old events and flushes the outbox.
        """
        st = await asyncio.to_thread(self.store)
        recovered = await asyncio.to_thread(st.recover)
        for lost in await asyncio.to_thread(st.unnotified):
            stored = await asyncio.to_thread(st.get, lost['id'])
            await self._notify(dict(stored, fence=lost.get('fence')) if stored else lost)
        for step in (self._digest, self._space_alert, self._expire):
            try:
                await step()
            except Exception as e:
                _log(f'{step.__name__} failed: {type(e).__name__}: {e}')
        await self.deliver_notifications()
        self._kick()
        return recovered

    async def _prune_with_retention(self) -> None:
        hooks = await asyncio.to_thread(self.store().hooks_all)
        retention = {h['id']: int(h['retention_days']) for h in hooks if h.get('retention_days')}
        await asyncio.to_thread(self.store().prune, None, retention)

    async def _sweep_loop(self) -> None:
        try:
            moved = await asyncio.to_thread(self._migrate_secrets)
            if moved:
                _log(f'moved {moved} secret(s) into the encrypted vault')
        except Exception as e:
            _log(f'secret migration failed: {type(e).__name__}: {e}')
        passes = 0
        while True:
            try:
                await self.sweep()
                passes += 1
                if passes % 120 == 1:  # first pass, then about once an hour
                    await self._prune_with_retention()
            except Exception as e:
                _log(f'sweep failed: {type(e).__name__}: {e}')
            await asyncio.sleep(SWEEP_S)

    async def _expire(self) -> int:
        expired = 0
        for hook in await asyncio.to_thread(self.store().hooks_all):
            hours = int(hook.get('expire_after_h') or 0)
            if not hours:
                continue
            expired += await asyncio.to_thread(self.store().expire, hook['id'], hours * 3600.0)
        return expired

    async def _space_alert(self) -> None:
        """System alert when the event store nears its cap or the disk runs low.

        Spec 12: a system alert ignores a hook's `none` notification mode.
        """
        space = await asyncio.to_thread(self.store().space_state)
        level = space['level']
        if level == 'ok':
            return
        mib = webhook_store.MiB
        used_mb = space['used'] // mib
        free_mb = space['disk_free'] // mib
        cap_mb = space['cap'] // mib
        is_full = level == 'full'
        text = localefmt.chu(
            f'⚠ Kho sự kiện webhook {"đã đầy" if is_full else "sắp đầy"}: {used_mb} MB '
            f'(trần {cap_mb} MB), đĩa còn {free_mb} MB. Khi đầy, Naota trả lỗi tạm '
            'thời để bên gửi gửi lại sau, không mất sự kiện đã nhận. Xoá bớt nhật ký cũ hoặc tăng đĩa.',
            f'⚠ The webhook event store is {"full" if is_full else "nearly full"}: {used_mb} MB '
            f'(cap {cap_mb} MB), {free_mb} MB free on disk. When full, Naota answers '
            'a temporary error so senders retry later; no accepted event is lost. Clear old logs or '
            'add disk.',
        )
        day = time.strftime('%Y-%m-%d', time.gmtime(self.clock()))
        await asyncio.to_thread(
            self.store().notify_enqueue,
            f'whsys:space:{level}:{day}',
            'system',
            text,
            brain='brain',
            web=text[2:],
            viec={'kind': 'webhook', 'status': 'failed', 'title': 'webhook store', 'id': ''},
        )

    # ------------------------------------------------------------------------------------- run

    async def _heartbeat(self, eid: str, fence: int, run: Optional[asyncio.Task] = None) -> None:
        """Renew the lease; when it is lost, cancel the run so two workers never act on one event."""
        while True:
            await asyncio.sleep(webhook_store.HEARTBEAT_S)
            try:
                renewed = await asyncio.to_thread(self.store().heartbeat, eid, fence)
            except Exception as e:
                _log(f'{eid} heartbeat failed, retrying: {type(e).__name__}: {e}')
                continue
            if renewed:
                continue
            if run is not None and not run.done():
                _log(f'{eid}: lease lost, stopping this run')
                run.cancel()
            return

    def _ai_hook_ids(self) -> list:
        """Hooks with an AI action, whose runs can take long.

        At most WORKER_MAX - 1 of their events run together, so one slot always remains for
        code-only hooks (spec 11: a slow hook never starves the rest).
        """

        def uses_ai(action: dict) -> bool:
            kind = action.get('kind')
            return kind == 'ai' or (kind == 'plugin' and action.get('allow_ai') is True)

        return [
            hook['id']
            for hook in self.store().hooks_all()
            if any(uses_ai(a) for a in webhook_actions.effective(hook.get('actions'), hook))
        ]

    async def _run_claimed(self, row: dict) -> None:
        st = self.store()
        eid = row['id']
        fence = int(row['fence'])
        loop = asyncio.get_running_loop()
        run = loop.create_task(self._run_event(st, row, eid, fence))
        beat = loop.create_task(self._heartbeat(eid, fence, run))
        try:
            await run
        except asyncio.CancelledError:
            # Cancelled by the heartbeat after a lost lease: swallow. Cancelled from outside: re-raise.
            if not beat.done():
                raise
        finally:
            beat.cancel()

    def _backoff(
        self, tries: int, cfg: dict, retry_after: float, deadline: float, now: float
    ) -> float:
        """Time of the next attempt, or 0 once attempts run out or the deadline would be passed."""
        retry_cfg = cfg.get('retry') or {}
        delays = [float(d) for d in (retry_cfg.get('delays_s') or RETRY_DELAYS_S)]
        limit = int(retry_cfg.get('max_attempts') or webhook_actions.MAX_BRANCH_TRIES)
        if tries >= limit:
            return 0.0
        base = delays[min(tries - 1, len(delays) - 1)]
        jitter = retry_cfg.get('jitter_ratio')
        jitter = float(RETRY_JITTER if jitter is None else jitter)
        wait = base * (1 + self.rng.uniform(-jitter, jitter))
        if retry_after:
            wait = max(wait, retry_after)
        when = now + wait
        if deadline and when > deadline:
            return 0.0
        return when

    async def _ai_wait(self, cur: dict, hid: str) -> float:
        """0 if the AI budget allows one more run now; otherwise when a slot frees up (inf: budget 0)."""
        st = self.store()
        now = self.clock()
        per_hour = cur.get('ai_per_hour')
        hourly = AI_PER_HOUR_DEFAULT if per_hour is None else int(per_hour)
        if not hourly:
            return float('inf')

        async def used(scope: str, since: float) -> int:
            return await asyncio.to_thread(st.ai_runs_since, scope, since)

        async def hour_slot(scope: str) -> float:
            oldest = await asyncio.to_thread(st.ai_oldest_since, scope, now - 3600)
            return oldest + 3600.0

        if await used(hid, now - 3600) >= hourly:
            return await hour_slot(hid)
        per_day = int(cur.get('ai_per_day') or 0)
        if per_day:
            from webhook_triggers import _day_start

            day_began = _day_start(now)
            if await used(hid, day_began) >= per_day:
                return day_began + 86400.0 + 60.0
        if await used('', now - 3600) >= AI_GLOBAL_PER_HOUR:
            return await hour_slot('')
        return 0.0

    @staticmethod
    def _merge_with_current(actions: list, current: dict) -> list:
        """Actions as the event arrived, tightened by what the owner has configured since.

        Header values follow the current secrets when the target is unchanged; retry safety and a
        plugin's AI grant are the stricter of then and now.
        """
        merged = []
        for original in actions:
            action = json.loads(json.dumps(original))  # deep copy
            now_cfg = current.get(action['id'])
            if now_cfg is not None:
                if action.get('headers') and webhook_actions.same_target(action, now_cfg):
                    latest = now_cfg.get('headers') or {}
                    action['headers'] = {k: latest.get(k, v) for k, v in action['headers'].items()}
                if action['kind'] in webhook_actions.OUTSIDE + ('tool',):
                    # An owner who stopped trusting the receiver's dedup wins.
                    both_safe = webhook_actions.retry_safe(action) and webhook_actions.retry_safe(
                        now_cfg
                    )
                    if not both_safe:
                        action['retry_safety'], action['retry'] = 'manual_on_ambiguous', 'never'
                if action['kind'] == 'plugin':
                    # The AI grant is a permission: it must hold at arrival AND now (spec 3).
                    action['allow_ai'] = (
                        action.get('allow_ai') is True and now_cfg.get('allow_ai') is True
                    )
            merged.append(action)
        return merged

    async def _run_event(self, st, row: dict, eid: str, fence: int) -> None:
        hid = row['hook_id']
        try:
            cur = await asyncio.to_thread(self._find_hook, hid)
        except Exception as e:
            await asyncio.to_thread(
                st.requeue_before_dispatch, eid, fence, f'{type(e).__name__}: {e}'
            )
            return
        if cur is None:
            if await asyncio.to_thread(st.finish, eid, fence, 'cancelled', '', 'hook deleted'):
                await asyncio.to_thread(st.mark_notified, eid, fence)
            return
        try:
            snap = await asyncio.to_thread(
                self._revision_config,
                hid,
                int(row.get('hook_rev') or 0),
                row.get('hook_snapshot') or '',
            )
        except Exception as e:
            await asyncio.to_thread(
                st.requeue_before_dispatch, eid, fence, f'{type(e).__name__}: {e}'
            )
            return
        snap = snap or {}
        # Instruction, targets and rules come from the revision the event arrived under. The
        # permission level is the hook's level NOW (spec 3: permissions are checked before every
        # effect), so a right the owner withdrew is gone for queued events, and a level raised to
        # unblock a delivery applies to it.
        from webhook_triggers import DEFAULT_LEVEL, VALID_LEVELS

        hook = dict(cur)
        hook.update({k: snap[k] for k in _SNAPSHOT_FIELDS if snap.get(k) is not None})
        level = cur.get('level') if cur.get('level') in VALID_LEVELS else DEFAULT_LEVEL
        brain = cur.get('brain') or 'brain'
        current = {a['id']: a for a in webhook_actions.effective(cur.get('actions'), cur)}
        actions = self._merge_with_current(
            webhook_actions.effective(snap.get('actions'), hook), current
        )
        rows = await asyncio.to_thread(
            st.branches_init, eid, fence, actions, webhook_actions.delivery_id
        )
        if rows is None:
            return

        now = self.clock()
        body = bytes(row.get('body') or b'')
        content_type = row.get('content_type') or ''
        fields = webhook_store._loads(row.get('fields'), {})
        trace = webhook_store._loads(row.get('trace'), {})
        rows_by_action = {r['action_id']: r for r in rows}
        due, doomed = [], []
        for delivery in rows:
            waiting = float(delivery['next_at'] or 0) > now + 0.5
            if delivery['status'] not in ('pending', 'retry') or waiting:
                continue
            readiness = dep_state(delivery, rows_by_action)
            if readiness == 'ready':
                due.append(delivery)
            elif readiness == 'doomed':
                doomed.append(delivery)
        for delivery in doomed:
            await asyncio.to_thread(
                st.branch_finish,
                eid,
                fence,
                delivery['action_id'],
                'cancelled',
                webhook_store.DEP_CANCEL,
            )
        provider = (trace.get('event') or {}).get('provider', 'none')
        context = {
            'event_id': eid,
            'hook_id': hid,
            'received_at': float(row.get('received_at') or now),
            'brain': brain,
            'source': row.get('source') or 'http',
            'fields': fields,
            'body': body,
            'content_type': content_type,
            'payload': webhook_rules.parse_payload(body, content_type)[0],
            'generation': int(row.get('generation') or 1),
            'revision': int(row.get('hook_rev') or 0) or None,
            'business_key': row.get('biz_key') or '',
            'verified': {
                'provider': provider,
                'verified_at': row.get('verified_at') or 0,
                'key_version': row.get('key_version') or '',
            },
        }
        run = _EventRun(
            st=st,
            eid=eid,
            fence=fence,
            hid=hid,
            cur=cur,
            hook=hook,
            snap=snap,
            level=level,
            brain=brain,
            current=current,
            current_has_ai=any(a['kind'] == 'ai' for a in current.values()),
            by_action={a['id']: a for a in actions},
            base=context,
            body=body,
            content_type=content_type,
            fields=fields,
            now=now,
        )
        await asyncio.gather(*(self._guarded_delivery(run, d) for d in due))
        await self._conclude_event(run, actions)

    async def _guarded_delivery(self, run: _EventRun, delivery: dict) -> None:
        """Run one delivery; a fault inside Naota itself is recorded instead of propagated.

        After the dispatch was recorded the delivery may have acted, so the owner decides (unknown);
        before it nothing left, so it is retried shortly within its deadline. Sibling deliveries
        carry on under the heartbeat either way.
        """
        try:
            await self._run_delivery(run, delivery)
        except Exception as e:
            aid = delivery['action_id']
            name = type(e).__name__
            _log(f'{run.eid}/{aid} crashed: {name}: {e}')
            if aid in run.sent:
                state, detail, next_at = (
                    'unknown',
                    f'internal error while it ran ({name}): it may have acted',
                    0.0,
                )
            elif _past_deadline(delivery, run.now):
                state, detail, next_at = (
                    'failed',
                    f'not sent: internal error ({name}) until the deadline',
                    0.0,
                )
            else:
                state, detail, next_at = (
                    'retry',
                    f'not sent yet: internal error ({name})',
                    run.now + 60,
                )
            try:
                await asyncio.to_thread(
                    run.st.branch_finish, run.eid, run.fence, aid, state, detail, None, '', next_at
                )
            except Exception:
                pass

    async def _close_delivery(
        self, run: _EventRun, aid: str, status: str, detail: str, nxt: float = 0.0
    ):
        await asyncio.to_thread(
            run.st.branch_finish, run.eid, run.fence, aid, status, detail, None, '', nxt
        )

    async def _plugin_gate(self, run: _EventRun, action: dict, delivery: dict, ctx: dict):
        """Checks before calling a plugin. Returns (handler info, a closing (state, detail, next) or None)."""
        found = await asyncio.to_thread(
            self._plugin_handler, run.brain, action['plugin'], action['handler']
        )
        refusal = webhook_actions.plugin_precheck(action, found, run.level, ctx)
        if refusal:
            return found, (refusal.status, refusal.detail, 0.0)
        if webhook_actions.plugin_busy(delivery['delivery_id']):
            if _past_deadline(delivery, run.now):
                # The earlier call never returned and the deadline passed: tell the owner instead of
                # waiting silently. That call may still finish and act, so unknown, never resent.
                return found, (
                    'unknown',
                    "the plugin's earlier call of this delivery never returned "
                    'before the deadline: check the plugin, then Retry or Mark done',
                    0.0,
                )
            return found, (
                'retry',
                'not sent: the previous call of this delivery is still running',
                run.now + 60,
            )
        if not webhook_actions.plugin_slot_free(action['plugin'], found):
            # Not its turn yet (this plugin or every plugin is busy): no attempt is used, but the
            # wait is bounded by the deadline, after which it fails (never sent) and the owner
            # hears of it; hanging calls must not hold deliveries forever, unseen.
            return found, self._slot_wait(delivery, run.now)
        return found, None

    @staticmethod
    def _slot_wait(delivery: dict, now: float) -> tuple:
        if _past_deadline(delivery, now):
            return (
                'failed',
                "not sent: the plugin's earlier calls kept hanging until the "
                'deadline (check the plugin, then Retry)',
                0.0,
            )
        return 'retry', 'not sent yet: plugin handlers are busy', now + 30

    async def _with_secrets(self, run: _EventRun, action: dict) -> dict:
        aid = action['id']
        resolved = await asyncio.to_thread(
            lambda: {
                name: self._secret(ref, f'{run.hid}/a/{aid}/{name}')
                for name, ref in action['headers'].items()
            }
        )
        return dict(action, headers=resolved)

    async def _execute(self, run: _EventRun, action: dict, ctx: dict, found, args, held):
        kind = action['kind']
        deps = self.deps
        try:
            if kind == 'http':
                return await webhook_actions.run_http(
                    action, ctx, deps.http_transport, deps.resolve
                )
            if kind == 'apps_script':
                return await webhook_actions.run_apps_script(
                    action, ctx, deps.http_transport, deps.resolve
                )
            if kind == 'tool':
                return await webhook_actions.run_tool(action, ctx, deps.call_tool, run.level, args)
            return await webhook_actions.run_plugin(
                action, ctx, found, run.level, reserved=bool(held)
            )
        except Exception as e:
            return webhook_actions.Outcome(
                'unknown', f'{type(e).__name__}: {e}'[:300], maybe_acted=True
            )

    @staticmethod
    def _hide_secrets(outcome, action: dict) -> None:
        """Mask header values the receiver may have echoed back into the detail or receipt."""
        secrets_used = [
            value
            for value in (action.get('headers') or {}).values()
            if isinstance(value, str) and len(value) >= 4
        ]
        if not secrets_used:
            return

        def masked(text) -> str:
            text = str(text or '')
            for secret in secrets_used:
                text = text.replace(secret, _MASK)
            return text

        outcome.detail = masked(outcome.detail)
        receipt_json = json.dumps(outcome.receipt, ensure_ascii=False, default=str)
        outcome.receipt = json.loads(masked(receipt_json))

    async def _record_breaker(
        self, run: _EventRun, aid: str, target: str, status: str, detail: str
    ):
        try:
            change = ''
            if target and status in ('completed', 'accepted'):
                change = await asyncio.to_thread(run.st.breaker_record, '*', target, True)
            elif target and status in ('retry', 'unknown'):
                change = await asyncio.to_thread(run.st.breaker_record, '*', target, False)
            if change == 'opened':
                await self._breaker_notice(run.cur, aid, detail)
        except Exception as e:
            _log(f'breaker {run.hid}/{aid}: {type(e).__name__}: {e}')

    async def _run_delivery(self, run: _EventRun, delivery: dict) -> None:
        st, eid, fence = run.st, run.eid, run.fence
        action = run.by_action.get(delivery['action_id']) or {
            'id': delivery['action_id'],
            'kind': delivery['kind'],
        }
        aid = action['id']
        kind = action['kind']

        async def close(status, detail, nxt=0.0):
            await self._close_delivery(run, aid, status, detail, nxt)

        if kind == 'ai':
            removed = not run.current_has_ai
        else:
            removed = not webhook_actions.same_target(action, run.current.get(aid))
        if removed:
            # Never sent to a target other than the one the event arrived for (its secrets belong to
            # that one); "Process again" sends it with the current setup, after a preview.
            return await close(
                'cancelled',
                'action removed or changed since the event arrived: use Process '
                'again with the current setup to send it there',
            )
        if _MASK in [v for v in (action.get('headers') or {}).values() if isinstance(v, str)]:
            return await close(
                'blocked', 'a header secret of this action is missing: enter it again'
            )
        ctx = dict(
            run.base,
            action_id=aid,
            delivery_id=delivery['delivery_id'],
            attempt=int(delivery.get('tries') or 0) + 1,
        )
        found = None
        if kind == 'plugin':
            found, closing = await self._plugin_gate(run, action, delivery, ctx)
            if closing:
                return await close(*closing)
        elif kind != 'ai':
            reason = webhook_actions.level_ok(action, run.level)
            if reason:
                return await close('blocked', reason)
        needs_approval = action.get('approve') or (run.current.get(aid) or {}).get('approve')
        if needs_approval and not float(delivery.get('approved_at') or 0):
            await close('approval', 'waiting for your approval')
            await self._approval_notice(run.cur, eid, [aid])
            return
        if action.get('headers'):
            try:
                action = await self._with_secrets(run, action)
            except Exception as e:
                return await close(
                    'blocked',
                    f'a header secret is not available ({type(e).__name__}): enter it again',
                )
        args = None
        if kind == 'tool':
            try:
                args = webhook_actions.tool_args(action, ctx)
            except webhook_rules.TemplateError as e:
                return await close('failed', f'not sent: {e}')
        plugin_ai = bool((found or {}).get('ai'))
        calls_model = kind == 'ai' or (kind == 'plugin' and plugin_ai)
        if kind == 'ai' and self.deps.brain_exists and not self.deps.brain_exists(run.brain):
            return await close('blocked', "the webhook's brain folder no longer exists")
        if calls_model:
            free_at = await self._ai_wait(run.cur, run.hid)
            if free_at == float('inf'):
                return await close(
                    'blocked', 'the AI budget of this webhook is 0: raise it to run AI actions'
                )
            if free_at:
                # Spec 7: an engine held back by the quota WAITS; that is not an attempt or a call.
                return await close('retry', 'waiting for the AI budget (runs per hour)', free_at)
        target = webhook_actions.target_key(action) if kind != 'ai' else ''
        if target:
            paused_until = await asyncio.to_thread(st.breaker_open_until, '*', target)
            if paused_until:
                return await close(
                    'retry', 'paused: this receiver failed several times in a row', paused_until
                )
        repeat_safe = webhook_actions.retry_safe(action) or (
            kind == 'plugin' and bool((found or {}).get('idempotent'))
        )
        held = None
        if kind == 'plugin':
            # The slot is claimed together with the check, so a delivery that lost the race for the
            # last slot waits like the others (no attempt used) instead of being sent and refused.
            held = webhook_actions.plugin_reserve(action['plugin'], found)
            if held is False:
                return await close(*self._slot_wait(delivery, run.now))
        try:
            dispatched = await asyncio.to_thread(
                st.branch_dispatch,
                eid,
                fence,
                aid,
                self.worker_id,
                repeat_safe,
                webhook_actions.request_fingerprint(action, ctx),
                calls_model,
            )
        except BaseException:
            if held:
                webhook_actions.plugin_unreserve(action['plugin'])
            raise
        if not dispatched:
            if held:
                webhook_actions.plugin_unreserve(action['plugin'])
            return
        run.sent.add(aid)
        if kind == 'ai':
            await self._finish_ai_delivery(run, aid, delivery)
            return
        outcome = await self._execute(run, action, ctx, found, args, held)
        webhook_store._crash('after_dispatch')
        self._hide_secrets(outcome, action)
        status, next_at = outcome.status, 0.0
        if status == 'retry':
            tries = int(delivery.get('tries') or 0) + 1
            deadline = float(delivery.get('deadline') or 0)
            next_at = self._backoff(tries, run.snap, outcome.retry_after, deadline, self.clock())
            if not next_at:
                # Out of attempts or time. A certain "not done" ends as failed; a send that may
                # have acted is left to the owner as unknown.
                status = 'failed' if outcome.maybe_acted is False else 'unknown'
                outcome.detail = f'{outcome.detail} (gave up after {tries} attempts)'
        # A tool's answer becomes the run's result in the log, like an AI run's reply.
        said = ''
        if kind == 'tool' and status == 'completed':
            said = str(outcome.receipt.get('result') or '')
        await self._branch_finish(
            st,
            eid,
            fence,
            aid,
            status,
            outcome.detail,
            outcome.receipt,
            said,
            next_at,
            http_status=outcome.http_status,
            maybe_acted=outcome.maybe_acted,
        )
        await self._record_breaker(run, aid, target, status, outcome.detail)

    async def _finish_ai_delivery(self, run: _EventRun, aid: str, delivery: dict) -> None:
        status, detail, result = await self._run_ai(
            run.hook,
            run.brain,
            run.level,
            run.body,
            run.content_type,
            run.base,
            run.fields,
            delivery,
        )
        run.ai_out.update(result=result, error=detail if status == 'failed' else '', ran=True)
        webhook_store._crash('after_dispatch')
        # A failed AI run may already have used tools (say, a timeout mid-turn at level full), so it
        # counts as "maybe acted": deleting the event must never free the order for a second run.
        await self._branch_finish(
            run.st,
            run.eid,
            run.fence,
            aid,
            status,
            detail,
            {},
            result,
            maybe_acted=True if status == 'failed' else None,
        )

    async def _settle_with_retries(self, run: _EventRun, actions: list) -> str:
        final, _ = await _store_retry(
            f'{run.eid} settle',
            self._settle,
            run.st,
            run.eid,
            run.fence,
            actions,
            run.ai_out,
        )
        return final

    async def _conclude_event(self, run: _EventRun, actions: list) -> None:
        st, eid, fence, hid, cur = run.st, run.eid, run.fence, run.hid, run.cur
        final = await self._settle_with_retries(run, actions)
        if final == 'queued':
            self._kick()
            return
        if not final:
            _log(f'{eid}: the event was taken over; delivery outcomes are kept on the deliveries')
            return
        rows = await asyncio.to_thread(st.branches, eid)
        ai_failed = bool(run.ai_out.get('ran')) and any(
            r['kind'] == 'ai' and r['status'] == 'failed' for r in rows
        )
        if ai_failed and self.deps.incident_hook and self._ai_triage(cur):
            # Incident triage may call a model: only after a failed AI action, only if the hook
            # enabled it, and it is booked in the same AI ledger (spec 12).
            try:
                await asyncio.to_thread(st.ai_record, hid, eid)
                _, error = self._event_text(rows, actions, run.ai_out)
                self.deps.incident_hook(
                    'webhook',
                    hid,
                    brain=run.brain,
                    title=str(cur.get('name') or ''),
                    error=run.ai_out['error'] or error,
                    request=str(run.hook.get('text') or run.hook.get('workflow') or ''),
                )
            except Exception:
                pass
        await asyncio.to_thread(st.hook_ran, hid, final)
        if final in ('silent', 'cancelled'):
            await asyncio.to_thread(st.mark_notified, eid, fence)
            return
        stored = await asyncio.to_thread(st.get, eid)
        if stored:
            await self._notify(dict(stored, fence=fence))
        else:
            await self._notify({'id': eid, 'hook_id': hid, 'status': final, 'fence': fence})

    def _settle(self, st, eid, fence, actions, ai_out):
        return st.settle(eid, fence, lambda rows: self._event_text(rows, actions, ai_out))

    @staticmethod
    def _ai_triage(h: dict) -> bool:
        """Whether a failed AI run may trigger model triage of the incident (spec 12).

        `ai_triage` decides when set. Hooks from before the setting existed keep the old behaviour
        (on) until the owner turns it off; new hooks start with it off.
        """
        flag = h.get('ai_triage')
        if flag is None:
            return bool(h.get('legacy'))
        return bool(flag)

    async def _run_ai(
        self,
        hook: dict,
        brain: str,
        level: str,
        body: bytes,
        ct: str,
        base: dict,
        fields: dict,
        b: dict,
    ) -> tuple:
        """Run the hook's task or workflow, the only delivery that calls a model.

        The event and delivery ids are written into the prompt (spec 8.4) so the run can be traced
        back from the workflow history. Returns (status, detail, result).
        """
        from webhook_triggers import _is_silent, event_prompt, payload_text

        prompt = event_prompt(
            hook,
            payload_text(body, ct, compact=True),
            base['received_at'],
            fields,
            ids={'event': base['event_id'], 'delivery': b.get('delivery_id', '')},
        )
        reply, problem, asks_owner = await self._call_engine(hook, brain, prompt, level)
        if problem:
            if not reply:
                return 'failed', str(problem)[:1000], ''
            if not asks_owner:
                # Output plus an error is not "done" (spec 15, AI row): the owner judges it.
                return 'unknown', f'partial result with an error: {str(problem)[:600]}', reply
        if asks_owner:
            return 'waiting', '', reply
        return ('silent' if _is_silent(reply) else 'completed'), '', reply

    async def _call_engine(self, hook: dict, brain: str, prompt: str, level: str) -> tuple:
        """(reply, error, needs owner input) from the hook's workflow or plain task run."""
        try:
            if hook.get('target') != 'workflow':
                reply, problem = await self.deps.run_task(brain, prompt, level)
                return reply, problem, False
            reply, problem, asks_owner = await self.deps.run_workflow(
                brain, hook.get('workflow', ''), prompt, level
            )
            return reply, problem, asks_owner
        except Exception as e:
            return '', f'{type(e).__name__}: {e}', False

    async def _branch_finish(
        self,
        st,
        eid,
        fence,
        aid,
        status,
        detail,
        receipt,
        result,
        next_at=0.0,
        http_status=0,
        maybe_acted=None,
    ) -> None:
        """Record a delivery's outcome, retrying store faults; a lost lease still keeps it via branch_late."""

        def record() -> None:
            outcome = (status, detail, receipt, result)
            taken = st.branch_finish(
                eid, fence, aid, *outcome, next_at, None, http_status, maybe_acted
            )
            if not taken:
                st.branch_late(eid, aid, *outcome)

        await _store_retry(f'{eid}/{aid} delivery finish', record)

    @staticmethod
    def _event_text(rows: list, actions: list, ai_out: dict) -> tuple:
        """(result, error) of the whole event for the log and the notice.

        A lone AI delivery, or a lone tool that answered, reads exactly as it always did.
        """
        if len(rows) == 1 and (rows[0]['kind'] == 'ai' or rows[0].get('result')):
            only = rows[0]
            error = str(only.get('detail') or '') if only['status'] in _TROUBLE else ''
            return str(only.get('result') or ''), error
        good, bad = [], []
        for r in rows:
            line = f'{r["action_id"]}: {webhook_store.spec_delivery_state(r["status"])}'
            detail = str(r.get('detail') or '').strip()
            if detail:
                line = f'{line} ({detail[:160]})'
            if r['status'] in _TROUBLE:
                bad.append(line)
            else:
                good.append(line)
            if r['kind'] == 'ai' and r.get('result') and r['status'] != 'silent':
                good.append(str(r['result'])[:1500])
        return '\n'.join(good), '\n'.join(bad)

    def _plugin_handler(self, brain: str, slug: str, name: str) -> Optional[dict]:
        lookup = self.deps.plugin_handler
        if not lookup:
            return None
        try:
            return lookup(brain, slug, name)
        except Exception as e:
            _log(f'plugin handler lookup {slug}/{name} failed: {type(e).__name__}: {e}')
            return None

    # ------------------------------------------------------------- notices (durable outbox only)

    async def deliver_notifications(self) -> int:
        st = self.store()
        delivered = 0
        for item in await asyncio.to_thread(st.notify_due, self.clock()):
            try:
                answer = await self.deps.send(
                    item['chat_id'],
                    item['text'],
                    viec=webhook_store._loads(item['viec'], {}),
                    web=item['web'],
                    brain=item['brain'] or 'brain',
                    dedup=item['dkey'],
                )
                refused = isinstance(answer, tuple) and answer and not answer[0]
                ok = not refused
                if ok:
                    error = ''
                elif len(answer) > 1:
                    error = str(answer[1])
                else:
                    error = 'not delivered'
            except Exception as e:
                ok, error = False, f'{type(e).__name__}: {e}'
            await asyncio.to_thread(st.notify_result, item['id'], ok, error, self.clock())
            delivered += ok
        return delivered

    async def _enqueue(self, dkey, kind, text, h, eid='', mark=None, status='', web=None) -> None:
        if web is None:
            web = text[2:] if text.startswith('⚠ ') else text
        hook_id = str(h.get('id') or '')
        await asyncio.to_thread(
            self.store().notify_enqueue,
            dkey,
            kind,
            text,
            hook_id=hook_id,
            event_id=eid,
            chat_id=h.get('chat_id', ''),
            brain=h.get('brain') or 'brain',
            web=web,
            viec={
                'kind': 'webhook',
                'status': status or kind,
                'title': str(h.get('name') or '')[:160],
                'id': hook_id,
            },
            mark_event=mark,
        )

    @staticmethod
    def _approval_text(name, listed: str) -> str:
        return localefmt.chu(
            f'Webhook "{name}" cần bạn duyệt trước khi chạy: {listed}. Mở nhật ký webhook, bấm '
            'Chi tiết rồi Duyệt hoặc Từ chối.',
            f'Webhook "{name}" needs your approval before it runs: {listed}. Open the webhook log, '
            'press Details, then Approve or Reject.',
        )

    async def _approval_notice(self, h: dict, eid: str, aids: list) -> None:
        if (h.get('notify') or 'all') == 'none':
            return
        text = self._approval_text(h.get('name') or h.get('id'), ', '.join(aids))
        try:
            dkey = 'wha:' + eid + ':' + ','.join(sorted(aids))
            await self._enqueue(dkey, 'approval', text, h, eid, status='waiting')
            await self.deliver_notifications()
        except Exception as e:
            _log(f'approval notice failed: {type(e).__name__}: {e}')

    async def _breaker_notice(self, h: dict, aid: str, detail: str) -> None:
        """Tell the owner once per opening that a receiver is paused (plain text; every mode but none)."""
        if (h.get('notify') or 'all') == 'none':
            return
        name = h.get('name') or h.get('id')
        fails = webhook_store.BREAKER_FAILS
        last = detail[:200]
        text = localefmt.chu(
            f'⚠ Webhook "{name}": nơi nhận "{aid}" lỗi {fails} lần liền nên '
            f'Naota tạm ngừng gửi tới đó một lúc rồi thử lại. Lỗi cuối: {last}',
            f'⚠ Webhook "{name}": receiver "{aid}" failed {fails} times in a '
            f'row, so Naota pauses sending there for a while, then tries again. Last error: {last}',
        )
        window = int(self.clock() // 600)  # at most one notice per receiver per ten minutes
        await self._enqueue(
            f'whb:{h.get("id")}:{aid}:{window}', 'breaker', text, h, status='failed'
        )
        await self.deliver_notifications()

    def _incident(self, h: dict, ev: dict, prefix: str = 'inc', defer: bool = False) -> tuple:
        """errors_only grouping (spec 12): returns (send?, text suffix).

        A repeat of an open failure (same action, same kind of error) is not reported again until
        INCIDENT_REPEAT_S has passed; a different failure is. Prefix "qinc" keeps quarantines in
        their own incident, which a successful run does not close. With `defer`, a send returns the
        new state as a third item instead of writing it, so the caller saves it only after the
        notice is queued: a crash in between must not mark as told a notice that never went out.
        """
        st = self.store()
        broken = [b for b in ev.get('branches') or [] if b.get('status') in _TROUBLE]
        parts = sorted(
            f'{b["action_id"]}:{b["status"]}:{_failure_kind(b.get("detail"))}' for b in broken
        )
        signature = ','.join(parts) or f'event:{ev.get("status")}:{_failure_kind(ev.get("error"))}'
        key = f'{prefix}:{h.get("id")}'
        state = webhook_store._loads(st.meta_get(key), {})
        now = self.clock()
        # All open kinds are remembered (two alternating errors are not re-reported each time).
        if state.get('sigs'):
            known = state['sigs']
        elif state.get('sig'):
            known = {state['sig']: state.get('told_at') or 0}
        else:
            known = {}
        told = {sig: float(at) for sig, at in known.items()}
        # count: failures across the incident (used by the recovery notice); untold: since the
        # last notice that went out.
        total = int(state.get('count') or 0) + 1
        quiet = int(state.get('untold') or 0)
        if signature in told and now - told[signature] < INCIDENT_REPEAT_S:
            state.update(count=total, sigs=told, sig=signature, untold=quiet + 1)
            st.meta_set(key, json.dumps(state))
            return False, ''
        told[signature] = now
        newest = sorted(told.items(), key=lambda item: item[1])[-20:]
        fresh = json.dumps(
            {
                'sig': signature,
                'sigs': dict(newest),
                'count': total,
                'untold': 0,
                'since': state.get('since') or now,
                'told_at': now,
            }
        )
        suffix = ''
        if quiet > 0:
            suffix = localefmt.chu(
                f' (thêm {quiet} lần lỗi không báo riêng từ lần báo trước)',
                f' ({quiet} more failures since the last notice)',
            )
        if defer:
            return True, suffix, (key, fresh)
        st.meta_set(key, fresh)
        return True, suffix

    async def _notify(self, ev: dict) -> None:
        """Decide one hook's notices one at a time in this process, then flush the outbox.

        Reading the incident state, queuing the notice and writing the state happen under the
        hook's lock, so two events failing together give one notice, not two.
        """
        locks = self.__dict__.setdefault('_notify_locks', {})
        lock = locks.setdefault(str(ev.get('hook_id') or ''), asyncio.Lock())
        async with lock:
            await self._notify_one(ev)
        # Sending uses the network: never while holding the lock, or the pump would queue behind it.
        await self.deliver_notifications()

    async def _notify_quarantine(self, st, h: dict, ev: dict, name, mark, fence) -> None:
        """A quarantine is reported in every mode except none and the digest, always grouped by hook
        and reason kind: a broken rule on a busy shop is one notice, never one per event (spec 12)."""
        hid = str(ev.get('hook_id') or '')
        mode = h.get('notify') or 'all'
        if mode not in ('none', 'daily_digest'):
            send, suffix, *pending_state = await asyncio.to_thread(
                self._incident, h, ev, 'qinc', True
            )
            if send:
                reason = str(ev.get('error') or '')[:200]
                text = (
                    localefmt.chu(
                        f'⚠ Webhook "{name}": sự kiện bị cách ly vì quy tắc không đọc được ('
                        f'{reason}). Nội dung được giữ lại. Sửa quy tắc rồi bấm Chạy lại với '
                        'cấu hình hiện tại, hoặc Xoá nếu không cần.',
                        f'⚠ Webhook "{name}": events are quarantined because the rules could not read '
                        f'them ({reason}). Their bodies are kept. Fix the rules, then press '
                        'Process again with the current setup, or Delete them if not needed.',
                    )
                    + suffix
                )
                await self._enqueue(
                    f'wh:{hid}:{ev["id"]}:{fence}', 'event', text, h, ev['id'], mark, 'invalid'
                )
                if pending_state:
                    await asyncio.to_thread(st.meta_set, *pending_state[0])
                return
        await self._mark_told(st, ev, fence)

    async def _notify_recovery(self, st, h: dict, ev: dict, name, mark) -> bool:
        """errors_only: a run went fine after an incident. Say so once, then forget the incident."""
        hid = str(ev.get('hook_id') or '')
        incident = webhook_store._loads(await asyncio.to_thread(st.meta_get, f'inc:{hid}'), {})
        if not incident.get('sig'):
            return False
        await asyncio.to_thread(st.meta_del, f'inc:{hid}')
        failures = incident.get('count', 1)
        text = localefmt.chu(
            f'Webhook "{name}" đã chạy bình thường trở lại sau {failures} lần lỗi.',
            f'Webhook "{name}" runs normally again after {failures} failures.',
        )
        await self._enqueue(f'whr:{hid}:{ev["id"]}', 'recovered', text, h, ev['id'], mark, 'done')
        return True

    @staticmethod
    def _event_notice_text(ev: dict, status: str, name, approvals: list, suffix: str) -> str:
        error = str(ev.get('error') or '')[:300]
        if status in ('failed', 'dead'):
            partly = any(
                b.get('status') in webhook_store.BRANCH_OK for b in ev.get('branches') or []
            )
            if partly:
                head = localefmt.chu(
                    f'⚠ Webhook "{name}" chạy được một phần, phần lỗi: ',
                    f'⚠ Webhook "{name}" partly ran, failed part: ',
                )
            else:
                head = localefmt.chu(
                    f'⚠ Webhook "{name}" chưa chạy được: ', f'⚠ Webhook "{name}" could not run: '
                )
            return head + error + suffix
        if status == 'waiting' and approvals:
            return WebhookWorker._approval_text(name, ', '.join(approvals))
        if status == 'blocked':
            lead = localefmt.chu(
                f'⚠ Webhook "{name}" đang chờ bạn sửa cấu hình (khoá, quyền hoặc plugin): ',
                f'⚠ Webhook "{name}" waits for you to fix its configuration (key, permission or plugin): ',
            )
            tail = localefmt.chu(
                ' Sửa trong webhook thì nó tự chạy lại; sửa ở bên ngoài (bật plugin, đổi khoá ở nơi '
                'nhận) thì bấm Chạy lại mọi sự kiện bị chặn.',
                ' A fix in the webhook runs it again by itself; after a fix outside '
                '(plugin switched on, key changed at the receiver) press Retry all blocked.',
            )
            return lead + error + tail
        if status == 'unknown':
            text = localefmt.chu(
                f'⚠ Webhook "{name}": không rõ việc đã chạy xong chưa (máy dừng giữa chừng hoặc bên '
                'nhận không xác nhận). Kiểm tra bên ngoài rồi bấm Chạy lại hoặc Đã xong trong nhật ký '
                'webhook.',
                f'⚠ Webhook "{name}": not known whether the run finished (the server stopped mid-run '
                'or a receiver did not confirm). Check outside, then press Retry or Mark done in the '
                'webhook log.',
            )
            if ev.get('error'):
                text += '\n' + error
            if approvals:
                listed = ', '.join(approvals)
                text += localefmt.chu(
                    f'\nCũng đang chờ bạn duyệt: {listed}.',
                    f'\nAlso waiting for your approval: {listed}.',
                )
            return text
        return str(ev.get('result') or '').strip() or localefmt.chu(
            'Webhook đã chạy nhưng không trả về nội dung.', 'The webhook ran but returned nothing.'
        )

    @staticmethod
    async def _mark_told(st, ev: dict, fence) -> None:
        """Close the event's notice duty without sending anything."""
        await asyncio.to_thread(st.mark_notified, ev['id'], fence)

    async def _notify_one(self, ev: dict) -> None:
        """Queue the owner's notice for a finished event according to the hook's mode (spec 12).

        The dedup key names the ATTEMPT (fence): re-queuing after a crash reuses the key, while the
        result of an owner's Retry gets a new one.
        """
        st = self.store()
        hid = str(ev.get('hook_id') or '')
        h = await asyncio.to_thread(self._find_hook, hid) or {}
        status = str(ev.get('status') or '')
        fence = None if ev.get('fence') is None else int(ev.get('fence'))
        mark = (ev['id'], fence)
        if not h or status in ('silent', 'cancelled'):
            await self._mark_told(st, ev, fence)
            return
        name = h.get('name') or hid
        if status == 'invalid':
            await self._notify_quarantine(st, h, ev, name, mark, fence)
            return
        mode = h.get('notify') or 'all'
        needs_owner = status in ('unknown', 'waiting', 'blocked')
        is_error = status in ('failed', 'dead')
        stays_quiet = (
            mode == 'none'
            or (mode == 'errors_only' and not (is_error or needs_owner))
            or (mode == 'daily_digest' and not needs_owner)
        )
        if stays_quiet:
            if mode == 'errors_only' and status == 'done':
                if await self._notify_recovery(st, h, ev, name, mark):
                    return
            await self._mark_told(st, ev, fence)
            return
        suffix = ''
        pending_state: list = []
        if mode == 'errors_only' and (is_error or status in ('blocked', 'unknown')):
            # Repeated failures, blocks and unclear results of one hook form one incident, reported
            # again only when it changes or after INCIDENT_REPEAT_S (spec 12). Approvals stay one
            # notice per event, since each one asks for a decision.
            send, suffix, *pending_state = await asyncio.to_thread(
                self._incident, h, ev, 'inc', True
            )
            if not send:
                await self._mark_told(st, ev, fence)
                return
        approvals = sorted(
            b['action_id'] for b in ev.get('branches') or [] if b.get('status') == 'approval'
        )
        text = self._event_notice_text(ev, status, name, approvals, suffix)
        if status == 'waiting' and approvals:
            dkey = f'wha:{ev["id"]}:{",".join(approvals)}'
        else:
            dkey = f'wh:{hid}:{ev["id"]}:{fence}'
        await self._enqueue(dkey, 'event', text, h, ev['id'], mark, status)
        if pending_state:
            await asyncio.to_thread(st.meta_set, *pending_state[0])

    @staticmethod
    def _digest_text(name, hours: int, counts: dict) -> str:
        finished = sum(counts.get(k, 0) for k in ('done', 'silent'))
        troubled = sum(counts.get(k, 0) for k in ('failed', 'dead', 'unknown', 'blocked'))
        skipped = sum(counts.get(k, 0) for k in ('filtered', 'invalid', 'duplicate'))
        waiting = counts.get('waiting', 0)
        partly = counts.get('partial_failed', 0)
        if hours <= 25:
            span_vi, span_en = '24 giờ qua', 'the last 24 hours'
        else:
            span_vi = f'{hours} giờ qua (từ bản tóm tắt trước)'
            span_en = f'the last {hours} hours (since the last digest)'
        return localefmt.chu(
            f'Webhook "{name}" trong {span_vi}: {finished} lần chạy xong, {troubled} lần lỗi hoặc '
            f'chưa rõ ({partly} chạy được một phần), {waiting} đang chờ bạn, {skipped} sự '
            'kiện bị lọc, trùng hoặc cách ly.',
            f'Webhook "{name}" in {span_en}: {finished} runs done, {troubled} failed or '
            f'unknown ({partly} partly), {waiting} waiting for you, {skipped} events '
            'filtered, duplicate or quarantined.',
        )

    async def _digest_one(self, st, h: dict, now: float, today: str) -> int:
        """Queue today's digest of one hook if it is due and anything happened; 1 if queued."""
        hook_id = h['id']
        day_key, cursor_key = f'digest_day:{hook_id}', f'digest_at:{hook_id}'
        if await asyncio.to_thread(st.meta_get, day_key) == today:
            return 0
        # Start at the previous digest's cursor so days the server was off land in one catch-up
        # digest (spec 12: at most one per period), at most a week back; the first digest covers
        # the last day.
        last_cut = float(await asyncio.to_thread(st.meta_get, cursor_key) or 0)
        window_start = now - 86400 if not last_cut else max(last_cut, now - 7 * 86400)
        span_h = max(1, int(round((now - window_start) / 3600)))
        counts = await asyncio.to_thread(st.finished_counts, hook_id, window_start, now)
        sent = 0
        if any(counts.get(k, 0) for k in _DIGEST_STATES):
            text = self._digest_text(h.get('name') or hook_id, span_h, counts)
            await self._enqueue(f'whd:{hook_id}:{today}', 'digest', text, h, status='digest')
            sent = 1
        await asyncio.to_thread(st.meta_set, day_key, today)
        await asyncio.to_thread(st.meta_set, cursor_key, str(now))
        return sent

    async def _digest(self, now: Optional[float] = None) -> int:
        """`daily_digest` mode: one plain count message per hook and day.

        Sent once a day after DIGEST_HOUR in the hook's time zone (`digest_timezone`, else the
        owner's), built from counts only (no model). The outbox key `whd:<hook>:<day>` keeps a
        restart from sending more than one per period.
        """
        from webhook_triggers import _local

        now = self.clock() if now is None else now
        st = self.store()
        queued = 0
        for h in await asyncio.to_thread(st.hooks_all):
            if (h.get('notify') or 'all') != 'daily_digest':
                continue
            local_now = _local(now, h.get('digest_timezone'))
            if local_now.hour < DIGEST_HOUR:
                continue
            try:
                queued += await self._digest_one(st, h, now, local_now.strftime('%Y-%m-%d'))
            except Exception as e:
                _log(f'digest of {h["id"]} failed: {type(e).__name__}: {e}')
        if queued:
            await self.deliver_notifications()
        return queued
