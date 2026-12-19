"""SQLite-backed ledger for incoming webhook events: intake, triage, deliveries, owner actions.

Why it exists: an event that was only held in memory vanished on a restart or a crash after the
sender had already heard "202 accepted", so the sender never retried. The delivery key also used
to be recorded in webhooks.json ahead of the queue decision, which turned a refused (429) event
into a "duplicate" on the sender's retry. Here the key and the event commit together.

Guarantees this module keeps (the reference is the webhook-event-platform spec, sections 4, 6, 7,
11 and 13; docs/webhook-platform/README.md lists the test that covers each one):

* Acknowledge after commit. `ingest()` stores the event, its delivery key and a receipt in one
  transaction and the caller answers 202 only afterwards. A refusal (429 or 503) leaves no trace.
* A delivery key maps to one event per hook, enforced by a unique index, so concurrent copies
  from threads or processes cannot both land. Later copies only add a small receipt.
* Rules run after the commit through `triage_commit()`. The decision, the business key and the
  delivery rows are written together and only while the event is still `received`, so two
  workers can never both decide.
* A worker takes an event with a lease and a fencing counter that grows on every claim. All of
  its later writes check that counter, so a worker whose lease lapsed cannot overwrite the work
  of the one that took over.
* A delivery is marked dispatched, and committed, before its side effect begins. If the lease
  lapses after that point the delivery is not repeated on its own: it becomes `unknown`, unless
  it was flagged retry-safe (the receiver drops repeats of the same delivery id).
* Hook configuration lives here as well, with every revision kept: an event remembers the
  revision it arrived under and runs with that configuration, but with today's permissions.

Internal event states run received, queued, running and then one of done, silent, waiting,
blocked, failed, unknown, dead or cancelled; triage can also end an event as filtered, invalid
or duplicate. The API reports the spec's vocabulary via `spec_event_state` and
`spec_delivery_state`. This module neither imports main nor calls any model.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Iterable

SCHEMA_VERSION: int = 7
MiB: int = 1 << 20

# Limits from spec section 11. They are starting points rather than measured capacity, and a hook
# may tune its own within these bounds.
BODY_DEFAULT: int = 256 << 10
BODY_CEILING: int = 2 * MiB
INGRESS_PER_MIN: int = 300
INGRESS_BURST: int = 100  # accepted within any 10 seconds
BACKLOG_MAX: int = 10_000  # open events of one hook (received through blocked)
BACKLOG_BYTES: int = 256 * MiB  # bytes of those open events
DB_MAX_BYTES: int = 1024 * MiB  # live pages plus WAL; beyond it settled events go, then 503
DISK_RESERVE: int = 128 * MiB  # free disk to keep; refuse rather than fill the volume
RATE_PER_HOUR: int = 0  # optional hourly ceiling, 0 disables it
LEASE_S: float = 120.0
HEARTBEAT_S: float = 30.0
MAX_AUTO_TRIES: int = 3  # automatic retries allowed before anything was dispatched
SAFE_RESEND_MAX: int = 4  # cap for resending a retry-safe delivery after a crash
BACKOFF_S: tuple = (5.0, 30.0, 120.0)
KEEP_DAYS: int = 30  # metadata of settled events
KEEP_PER_HOOK: int = 5000  # settled runs kept per hook
KEEP_IGNORED_PER_HOOK: int = 2000  # ignored or quarantined events kept per hook
KEEP_DAYS_MAX: int = 365
BODY_KEEP_DAYS: int = 7  # body of a settled event
RETRY_WINDOW_S: float = 86400.0  # fresh window granted to an owner's retry
DEP_CANCEL: str = 'not run: an action it depends on did not succeed'
DEDUP_KEEP_DAYS: int = 7  # delivery keys outlive events; providers retry for up to 72 h
NOTIFY_TRIES: int = 5
RECEIPTS_PER_HOUR: int = 600  # duplicate receipts logged per hook and hour
APPROVAL_TTL_DAYS: int = 14
RECENT_KEEP_S: float = 90_000.0  # rows newer than 25 h are never cap-pruned (quotas count them)
BREAKER_FAILS: int = 5
BREAKER_COOLDOWN_S: float = 600.0
BREAKER_MAX_S: float = 3600.0

OPEN = tuple('received queued running unknown waiting blocked'.split())
FINAL = tuple('done silent waiting blocked failed unknown dead cancelled'.split())
IGNORED = tuple('filtered invalid duplicate'.split())
SETTLED = tuple('done silent failed dead cancelled'.split()) + IGNORED
# Delivery states: pending and retry may still run, running means dispatched without a recorded
# outcome, and the members of BRANCH_FINAL end the delivery for this run.
BRANCH_FINAL = tuple(
    'completed accepted silent waiting cancelled failed unknown approval blocked'.split()
)
BRANCH_OK = tuple('completed accepted silent'.split())
SPEC_DELIVERY = dict(
    pending='pending',
    retry='retry_wait',
    running='running',
    completed='succeeded',
    silent='succeeded',
    accepted='waiting_result',
    waiting='waiting_approval',
    approval='waiting_approval',
    blocked='blocked',
    unknown='unknown',
    failed='dead',
    cancelled='cancelled',
)
JSON_COL_MAX: int = 64_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS hooks (
    id TEXT PRIMARY KEY, brain TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
    paused INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1,
    config TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0, runs INTEGER NOT NULL DEFAULT 0,
    last_at REAL NOT NULL DEFAULT 0, last_status TEXT NOT NULL DEFAULT '',
    legacy INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS hook_revisions (
    hook_id TEXT NOT NULL, revision INTEGER NOT NULL, config TEXT NOT NULL, at REAL NOT NULL,
    by TEXT NOT NULL DEFAULT '', PRIMARY KEY (hook_id, revision));

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, hook_id TEXT NOT NULL, brain TEXT NOT NULL DEFAULT '',
    received_at REAL NOT NULL, content_type TEXT NOT NULL DEFAULT '', body BLOB NOT NULL,
    body_sha TEXT NOT NULL, idem_key TEXT NOT NULL DEFAULT '',
    hook_snapshot TEXT NOT NULL DEFAULT '{}', source TEXT NOT NULL DEFAULT 'http',
    status TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
    lease_owner TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
    fence INTEGER NOT NULL DEFAULT 0, dispatched_at REAL NOT NULL DEFAULT 0,
    finished_at REAL NOT NULL DEFAULT 0, notified_at REAL NOT NULL DEFAULT 0,
    notify_tries INTEGER NOT NULL DEFAULT 0, result TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_ev_claim ON events (status, next_at);
CREATE INDEX IF NOT EXISTS ix_ev_hook ON events (hook_id, received_at);
CREATE INDEX IF NOT EXISTS ix_ev_hook_status ON events (hook_id, status);

CREATE TABLE IF NOT EXISTS dedup (
    hook_id TEXT NOT NULL, idem_key TEXT NOT NULL, event_id TEXT NOT NULL,
    created_at REAL NOT NULL, PRIMARY KEY (hook_id, idem_key));

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, hook_id TEXT NOT NULL, event_id TEXT NOT NULL,
    at REAL NOT NULL, result TEXT NOT NULL, idem TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_rc_hook ON receipts (hook_id, at);
CREATE INDEX IF NOT EXISTS ix_rc_ev ON receipts (event_id);

CREATE TABLE IF NOT EXISTS attempts (
    event_id TEXT NOT NULL, n INTEGER NOT NULL, fence INTEGER NOT NULL, worker TEXT NOT NULL,
    started_at REAL NOT NULL, ended_at REAL NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
    late_result TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_att_ev ON attempts (event_id, n);

CREATE TABLE IF NOT EXISTS biz_keys (
    brain TEXT NOT NULL, scope TEXT NOT NULL, bkey TEXT NOT NULL, event_id TEXT NOT NULL,
    hook_id TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
    PRIMARY KEY (brain, scope, bkey));
CREATE INDEX IF NOT EXISTS ix_bk_exp ON biz_keys (expires_at);
CREATE INDEX IF NOT EXISTS ix_bk_ev ON biz_keys (event_id);

CREATE TABLE IF NOT EXISTS deliveries (
    event_id TEXT NOT NULL, action_id TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 1,
    kind TEXT NOT NULL, delivery_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    tries INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
    dispatched_at REAL NOT NULL DEFAULT 0, finished_at REAL NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '', receipt TEXT NOT NULL DEFAULT '{}',
    result TEXT NOT NULL DEFAULT '', approved_at REAL NOT NULL DEFAULT 0,
    safe INTEGER NOT NULL DEFAULT 0, deadline REAL NOT NULL DEFAULT 0,
    depends TEXT NOT NULL DEFAULT '[]', PRIMARY KEY (event_id, action_id, generation));

CREATE TABLE IF NOT EXISTS delivery_attempts (
    event_id TEXT NOT NULL, action_id TEXT NOT NULL, generation INTEGER NOT NULL,
    n INTEGER NOT NULL, worker TEXT NOT NULL, fence INTEGER NOT NULL, started_at REAL NOT NULL,
    ended_at REAL NOT NULL DEFAULT 0, request_sha TEXT NOT NULL DEFAULT '',
    http_status INTEGER NOT NULL DEFAULT 0, outcome TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '', maybe_acted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_da_ev ON delivery_attempts (event_id, action_id, generation, n);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT, dkey TEXT NOT NULL UNIQUE,
    hook_id TEXT NOT NULL DEFAULT '', event_id TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL,
    chat_id TEXT NOT NULL DEFAULT '', brain TEXT NOT NULL DEFAULT '', text TEXT NOT NULL,
    web TEXT NOT NULL DEFAULT '', viec TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending', tries INTEGER NOT NULL DEFAULT 0,
    next_at REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL,
    sent_at REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_nt_due ON notifications (status, next_at);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, action TEXT NOT NULL,
    hook_id TEXT NOT NULL DEFAULT '', event_id TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '');

CREATE TABLE IF NOT EXISTS ai_runs (hook_id TEXT NOT NULL, event_id TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_ai_runs ON ai_runs (hook_id, at);
CREATE INDEX IF NOT EXISTS ix_ai_runs_at ON ai_runs (at);

CREATE TABLE IF NOT EXISTS breakers (
    hook_id TEXT NOT NULL, action_id TEXT NOT NULL, fails INTEGER NOT NULL DEFAULT 0,
    open_until REAL NOT NULL DEFAULT 0, opens INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (hook_id, action_id));
"""

# Columns added to `events` after the first release, as "name declaration" in their final order.
_EVENT_COLUMNS = [
    "trace TEXT NOT NULL DEFAULT '{}'",
    "fields TEXT NOT NULL DEFAULT '{}'",
    "biz_key TEXT NOT NULL DEFAULT ''",
    'biz_ttl REAL NOT NULL DEFAULT 0',
    'hook_rev INTEGER NOT NULL DEFAULT 0',
    "headers TEXT NOT NULL DEFAULT '{}'",
    'verified_at REAL NOT NULL DEFAULT 0',
    "key_version TEXT NOT NULL DEFAULT ''",
    "correlation TEXT NOT NULL DEFAULT ''",
    "provider_id TEXT NOT NULL DEFAULT ''",
    'generation INTEGER NOT NULL DEFAULT 1',
    'size INTEGER NOT NULL DEFAULT 0',
    "reasons TEXT NOT NULL DEFAULT '[]'",
]
# Indexes that need those late columns, for paging across hooks, lookups and retention.
_LATE_INDEXES = [
    'ix_ev_received ON events (received_at)',
    'ix_ev_corr ON events (correlation)',
    'ix_ev_prov ON events (provider_id)',
    'ix_ev_idem ON events (idem_key)',
    'ix_dd_created ON dedup (created_at)',
    'ix_dd_event ON dedup (event_id)',
]
_DELIVERY_COLS = ', '.join(
    'event_id action_id generation kind delivery_id status tries next_at dispatched_at'
    ' finished_at detail receipt result approved_at safe deadline depends'.split()
)
PROVIDER_KEY_PREFIXES = tuple('stripe: github: shopify: systeme_io:'.split())

# ---------------------------------------------------------------------------------------- SQL

_SQL_SET_META = 'INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)'
_SQL_PUT_REVISION = (
    'INSERT OR REPLACE INTO hook_revisions(hook_id, revision, config, at, by) VALUES(?,?,?,?,?)'
)
_SQL_UPDATE_HOOK = """UPDATE hooks SET brain=?, name=?, token_hash=?, enabled=?, paused=?,
    revision=?, config=?, updated_at=? WHERE id=?"""
_SQL_REIMPORT_HOOK = """UPDATE hooks SET name=?, token_hash=?, enabled=?, revision=?, config=?,
    updated_at=? WHERE id=?"""
_SQL_LEGACY_KEY = """INSERT OR IGNORE INTO dedup(hook_id, idem_key, event_id, created_at)
    VALUES(?,?,'',?)"""
_SQL_BRANCHES_TO_DELIVERIES = """INSERT OR IGNORE INTO deliveries(event_id, action_id,
    generation, kind, delivery_id, status, tries, next_at, dispatched_at, finished_at, detail,
    receipt, result, approved_at)
    SELECT event_id, action_id, 1, kind, delivery_id, status, tries, next_at, dispatched_at,
    finished_at, detail, receipt, result, {approved} FROM branches"""

_SQL_BLOCKED_EVENTS = """SELECT DISTINCT e.id FROM events e JOIN deliveries d
    ON d.event_id=e.id AND d.generation=e.generation
    WHERE e.hook_id=? AND d.status='blocked'"""
_SQL_UNBLOCK_DELIVERIES = """UPDATE deliveries SET status='pending', next_at=0, finished_at=0,
    detail=detail || ' | configuration changed: tried again'
    WHERE event_id=? AND status='blocked'
    AND generation=(SELECT generation FROM events WHERE id=?)"""
_SQL_REQUEUE_UNBLOCKED = """UPDATE events SET status='queued', next_at=?, finished_at=0,
    notified_at=0, notify_tries=0, tries=0, dispatched_at=0
    WHERE id=? AND status IN ('blocked','failed','waiting','unknown','done')"""

_SQL_HOLD_EVENT = """UPDATE events SET status='unknown',
    error='exported at rollback: reconcile it from backlog.jsonl, then Mark done or Retry',
    lease_owner='', lease_until=0, finished_at=?, notified_at=?
    WHERE id=? AND status IN ('received','queued','running','waiting','blocked','unknown')"""
_SQL_HOLD_DELIVERIES = """UPDATE deliveries SET status='unknown', detail='exported at rollback',
    finished_at=? WHERE event_id=?
    AND status IN ('pending','retry','running','approval','waiting','blocked')"""

# Settled, already told, and not holding a live business key: these may go to make room.
# Quarantined events count as told only once the owner heard of them.
_TOLD = """status IN ('done','silent','cancelled','filtered','invalid','duplicate')
    AND (notified_at>0 OR status IN ('silent','cancelled'))
    AND id NOT IN (SELECT event_id FROM biz_keys)"""
_ROOM_STAGES = (
    (
        """SELECT id FROM events WHERE status IN ('filtered','duplicate')
        ORDER BY received_at LIMIT 100""",
        'drop',
    ),
    (
        f'SELECT id FROM events WHERE {_TOLD} AND length(body)>0 ORDER BY received_at LIMIT 100',
        'strip',
    ),
    (f'SELECT id FROM events WHERE {_TOLD} ORDER BY received_at LIMIT 100', 'drop'),
)
_SQL_DROP_OLD_KEYS = """DELETE FROM dedup WHERE rowid IN
    (SELECT rowid FROM dedup WHERE created_at<? ORDER BY created_at LIMIT 2000)"""

_SQL_DEDUP_HIT = 'SELECT event_id FROM dedup WHERE hook_id=? AND idem_key=?'
_SQL_RECEIPT = """INSERT INTO receipts(hook_id, event_id, at, result, idem, source)
    VALUES(?,?,?,?,?,?)"""
_SQL_DUP_RECEIPTS_HOUR = """SELECT COUNT(*) FROM receipts
    WHERE hook_id=? AND at>? AND result='duplicate'"""
_SQL_RECENT_COUNTS = """SELECT SUM(received_at>?), COUNT(*) FROM events
    WHERE hook_id=? AND received_at>?"""
_SQL_COUNTED_SINCE = """SELECT COUNT(*) FROM events WHERE hook_id=? AND received_at>?
    AND status NOT IN ('filtered','invalid','duplicate')"""
_SQL_OPEN_LOAD = """SELECT COUNT(*), COALESCE(SUM(size),0) FROM events WHERE hook_id=?
    AND status IN ('received','queued','running','unknown','waiting','blocked')"""
_SQL_KEPT_FAILED_BYTES = """SELECT COALESCE(SUM(length(body)),0) FROM events
    WHERE hook_id=? AND status IN ('failed','dead')"""

_SQL_TRIAGE_READY = """SELECT e.id, e.hook_id, e.brain, e.received_at, e.content_type, e.body,
    e.hook_rev, e.trace, e.source, e.headers
    FROM events e LEFT JOIN hooks h ON h.id=e.hook_id
    WHERE e.status='received' AND e.next_at<=? AND COALESCE(h.paused,0)=0
    ORDER BY e.received_at, e.id LIMIT ?"""
_SQL_ANY_TO_TRIAGE = """SELECT 1 FROM events e LEFT JOIN hooks h ON h.id=e.hook_id
    WHERE e.status='received' AND e.next_at<=? AND COALESCE(h.paused,0)=0 LIMIT 1"""
_SQL_LIVE_KEY = """SELECT b.event_id FROM biz_keys b LEFT JOIN events e ON e.id=b.event_id
    WHERE b.brain=? AND b.scope=? AND b.bkey=?
    AND (b.expires_at>? OR e.status IN ('received','queued','running'))"""
_SQL_PUT_BIZ_KEY = """INSERT OR REPLACE INTO biz_keys(brain, scope, bkey, event_id, hook_id,
    created_at, expires_at) VALUES(?,?,?,?,?,?,?)"""
_SQL_TRIAGE_IGNORE = """UPDATE events SET status=?, trace=?, fields=?, correlation=?, reasons=?,
    error=?, finished_at=?, notified_at=?, biz_key=? WHERE id=?"""
_SQL_TRIAGE_QUEUE = """UPDATE events SET status='queued', next_at=?, trace=?, fields=?,
    correlation=?, reasons=?, error=?, biz_key=?, biz_ttl=? WHERE id=?"""
_SQL_EVER_DISPATCHED = """SELECT 1 FROM deliveries WHERE event_id=? AND dispatched_at>0
    UNION ALL SELECT 1 FROM events WHERE id=? AND dispatched_at>0
    UNION ALL SELECT 1 FROM attempts WHERE event_id=?
    AND (outcome IN ('done','silent','waiting','failed','unknown') OR outcome LIKE 'late:%')
    AND NOT EXISTS (SELECT 1 FROM deliveries WHERE event_id=?) LIMIT 1"""

_SQL_CLAIMABLE = """SELECT e.* FROM events e WHERE e.status='queued' AND e.next_at<=?
    AND NOT EXISTS (SELECT 1 FROM events r WHERE r.hook_id=e.hook_id AND r.status='running')
    AND NOT EXISTS (SELECT 1 FROM hooks h WHERE h.id=e.hook_id AND h.paused=1)"""
_SQL_TAKE_EVENT = """UPDATE events SET status='running', lease_owner=?, lease_until=?, fence=?,
    tries=? WHERE id=?"""
_SQL_NEW_ATTEMPT = 'INSERT INTO attempts(event_id, n, fence, worker, started_at) VALUES(?,?,?,?,?)'
_SQL_RENEW = "UPDATE events SET lease_until=? WHERE id=? AND fence=? AND status='running'"
_SQL_EVENT_DISPATCH_MARK = """UPDATE events SET dispatched_at=?, lease_until=?
    WHERE id=? AND fence=? AND status='running' AND lease_until>?"""
_SQL_FINISH_EVENT = """UPDATE events SET status=?, result=?, error=?, finished_at=?,
    lease_owner='', lease_until=0, notified_at=0, notify_tries=0
    WHERE id=? AND fence=? AND status='running'"""
_SQL_CLOSE_ATTEMPT = (
    'UPDATE attempts SET ended_at=?, outcome=?, error=? WHERE event_id=? AND fence=?'
)
_SQL_LATE_ATTEMPT = (
    'UPDATE attempts SET ended_at=?, outcome=?, late_result=? WHERE event_id=? AND fence=?'
)
_SQL_BACKOFF = """UPDATE events SET status=?, next_at=?, error=?, lease_owner='', lease_until=0,
    finished_at=? WHERE id=?"""
_SQL_OWNED = "SELECT 1 FROM events WHERE id=? AND fence=? AND status='running'"

_SQL_DELIVERY_ROWS = (
    f'SELECT {_DELIVERY_COLS} FROM deliveries WHERE event_id=? AND generation=? ORDER BY rowid'
)
_SQL_BRIEF_DELIVERIES = """SELECT action_id, status, next_at, depends FROM deliveries
    WHERE event_id=? AND generation=?"""
_SQL_DISPATCHABLE = """SELECT generation FROM events WHERE id=? AND fence=?
    AND status='running' AND lease_until>?
    AND NOT EXISTS (SELECT 1 FROM meta WHERE k='deleted:' || events.hook_id)"""
_SQL_START_DELIVERY = """UPDATE deliveries SET status='running', dispatched_at=?, tries=tries+1,
    safe=? WHERE event_id=? AND action_id=? AND generation=? AND status IN ('pending','retry')"""
_SQL_DELIVERY_ATTEMPT = """INSERT INTO delivery_attempts(event_id, action_id, generation, n,
    worker, fence, started_at, request_sha, maybe_acted) VALUES(?,?,?,?,?,?,?,?,1)"""
_SQL_EVENT_DISPATCHED = """UPDATE events
    SET dispatched_at=CASE WHEN dispatched_at=0 THEN ? ELSE dispatched_at END, lease_until=?
    WHERE id=?"""
_SQL_FINISH_DELIVERY = """UPDATE deliveries SET status=?, detail=?, receipt=?, result=?,
    next_at=?, finished_at=? WHERE event_id=? AND action_id=? AND generation=?
    AND status IN ('running','pending','retry')"""
_SQL_FINISH_DELIVERY_ATTEMPT = """UPDATE delivery_attempts SET ended_at=?, outcome=?, detail=?,
    http_status=?, maybe_acted=? WHERE event_id=? AND action_id=? AND generation=? AND fence=?
    AND ended_at=0"""
_SQL_LATE_DELIVERY = """UPDATE deliveries SET detail=substr(detail || ' | ' || ?, 1, 4000)
    WHERE event_id=? AND action_id=? AND generation=(SELECT generation FROM events WHERE id=?)"""
_SQL_DELIVERY_ATTEMPTS = """SELECT action_id, generation, n, started_at, ended_at, http_status,
    outcome, detail, maybe_acted FROM delivery_attempts WHERE event_id=?
    ORDER BY started_at, n"""

_SQL_SETTLE_REQUEUE = """UPDATE events SET status='queued', next_at=?, lease_owner='',
    lease_until=0, dispatched_at=0, tries=0 WHERE id=?"""
_SQL_SETTLE_FINAL = """UPDATE events SET status=?, result=?, error=?, finished_at=?,
    lease_owner='', lease_until=0, notified_at=0, notify_tries=0 WHERE id=?"""
_SQL_ANSWER_APPROVAL = """UPDATE deliveries SET status=?, approved_at=?, detail=?, finished_at=?
    WHERE event_id=? AND action_id=? AND generation=? AND status='approval'"""
_SQL_WAKE_EVENT = """UPDATE events SET status='queued', next_at=?, dispatched_at=0,
    finished_at=0, notified_at=0, notify_tries=0, tries=0 WHERE id=?"""

_RESEND_NOTE = (
    'lease expired after dispatch: resent with the same delivery id'
    ' (the receiver drops a second copy)'
)
_SQL_LAPSED = """SELECT id, fence, tries, dispatched_at, generation FROM events
    WHERE status='running' AND lease_until<=?"""
_SQL_RESEND_SAFE = """UPDATE deliveries SET status='retry', next_at=?, detail=?
    WHERE event_id=? AND generation=? AND status='running' AND safe=1 AND tries<?
    AND (deadline=0 OR deadline>?)"""
_SQL_MARK_UNKNOWN = """UPDATE deliveries SET status='unknown', finished_at=?, detail=?
    WHERE event_id=? AND generation=? AND status='running'"""
_SQL_LEASE_LOST = """UPDATE delivery_attempts SET ended_at=?, outcome='lease_lost'
    WHERE event_id=? AND generation=? AND ended_at=0"""
_SQL_RECOVER_FINAL = """UPDATE events SET status=?, finished_at=?, lease_owner='', lease_until=0,
    notified_at=0, notify_tries=0, error=CASE WHEN ?='' THEN error ELSE ? END WHERE id=?"""
_SQL_RECOVER_REQUEUE = """UPDATE events SET status='queued', next_at=?, lease_owner='',
    lease_until=0, dispatched_at=0, tries=CASE WHEN ? THEN 0 ELSE tries END WHERE id=?"""
_SQL_RECOVER_UNKNOWN = """UPDATE events SET status='unknown', finished_at=?, lease_owner='',
    lease_until=0, error=? WHERE id=?"""
_SQL_RECOVER_RETURN = """UPDATE events SET status='queued', next_at=?, lease_owner='',
    lease_until=0 WHERE id=?"""
_SQL_BURY = """UPDATE events SET status='dead', finished_at=?, lease_owner='', lease_until=0,
    error=? WHERE id=?"""
_SQL_CLOSE_LAPSED_ATTEMPT = 'UPDATE attempts SET ended_at=?, outcome=? WHERE event_id=? AND fence=?'

_SQL_UNNOTIFIED = """SELECT * FROM events
    WHERE status IN ('done','waiting','blocked','failed','unknown','dead','invalid')
    AND notified_at=0 AND finished_at>0 ORDER BY finished_at LIMIT ?"""
_SQL_NOTICES = """SELECT id, dkey, hook_id, event_id, kind, status, tries, created_at, sent_at,
    error FROM notifications WHERE (?='' OR hook_id=?) AND (?='' OR event_id=?)
    ORDER BY id DESC LIMIT ?"""
_SQL_AUDIT_ROWS = """SELECT at, action, hook_id, event_id, detail FROM audit
    WHERE (?='' OR hook_id=?) ORDER BY id DESC LIMIT ?"""

_SQL_RETRY_ROW = """SELECT status, brain, hook_id, biz_key, biz_ttl, generation, size,
    received_at, length(body) AS blen FROM events WHERE id=?"""
_SQL_RETRY_DELIVERIES = """UPDATE deliveries SET status='pending', next_at=0, finished_at=0,
    tries=0, deadline=CASE WHEN deadline>0 THEN ? ELSE 0 END
    WHERE event_id=? AND generation=? AND (status IN ('failed','unknown','blocked')
    OR (status='cancelled' AND detail LIKE ?))"""
_SQL_NEVER_RAN = """SELECT 1 FROM deliveries WHERE event_id=? AND generation=?
    UNION ALL SELECT 1 FROM attempts WHERE event_id=? LIMIT 1"""
_SQL_RETRY_EVENT = """UPDATE events SET status=?, next_at=?, dispatched_at=0, finished_at=0,
    notified_at=0, notify_tries=0, tries=0, error='', result='' WHERE id=?"""
_SQL_REPLAY_EVENT = """UPDATE events SET status='queued', generation=?, next_at=?,
    dispatched_at=0, finished_at=0, notified_at=0, notify_tries=0, tries=0, error='',
    result='', hook_rev=CASE WHEN ?>0 THEN ? ELSE hook_rev END WHERE id=?"""
_SQL_SETTLE_FAILED_DELIVERIES = """UPDATE deliveries
    SET status=CASE WHEN ?='done' THEN 'completed' ELSE status END, detail='owner: ' || ?
    WHERE event_id=? AND generation=? AND status IN ('failed','unknown','blocked')"""
_SQL_OWNER_CLOSE = """UPDATE events SET status=?, result=CASE WHEN ?='' THEN result ELSE ? END,
    finished_at=?, notified_at=? WHERE id=?"""
_SQL_OWNER_RESOLVES = """UPDATE deliveries SET status=?,
    detail=CASE WHEN ?='' THEN detail ELSE ? END, finished_at=?
    WHERE event_id=? AND generation=? AND status IN ('unknown','waiting','blocked','accepted')"""
_SQL_OWNER_DROPS_APPROVAL = """UPDATE deliveries SET status='cancelled',
    detail='closed by the owner', finished_at=?
    WHERE event_id=? AND generation=? AND status='approval'"""
_SQL_OWNER_REQUEUE = """UPDATE events SET status='queued', next_at=?, dispatched_at=0,
    finished_at=0, notified_at=0, notify_tries=0, tries=0,
    result=CASE WHEN ?='' THEN result ELSE ? END WHERE id=?"""
_SQL_MAY_HAVE_ACTED = """SELECT 1 FROM deliveries WHERE event_id=?
    AND status IN ('completed','accepted','silent','unknown','running','waiting')
    UNION ALL SELECT 1 FROM delivery_attempts WHERE event_id=? AND maybe_acted=1
    UNION ALL SELECT 1 FROM deliveries d WHERE d.event_id=? AND d.dispatched_at>0
    AND NOT EXISTS (SELECT 1 FROM delivery_attempts a
    WHERE a.event_id=d.event_id AND a.action_id=d.action_id) LIMIT 1"""
_SQL_EXPIRABLE = """SELECT id FROM events WHERE hook_id=? AND status IN ('received','queued')
    AND received_at<? AND dispatched_at=0 AND NOT EXISTS
    (SELECT 1 FROM deliveries d WHERE d.event_id=events.id AND d.dispatched_at>0)"""

_SQL_EVENT_ATTEMPTS = """SELECT n, fence, started_at, ended_at, outcome, error, late_result
    FROM attempts WHERE event_id=? ORDER BY n"""
_SQL_EVENT_DELIVERIES = """SELECT action_id, kind, generation, delivery_id, status, tries,
    dispatched_at, finished_at, approved_at, detail, receipt, substr(result, 1, 600) AS result,
    safe, depends FROM deliveries WHERE event_id=? AND generation=? ORDER BY rowid"""
_SQL_OLDER_GENERATIONS = """SELECT COUNT(DISTINCT generation) FROM deliveries
    WHERE event_id=? AND generation<?"""
_SQL_EVENT_NOTICES = """SELECT kind, status, tries, created_at, sent_at, error FROM notifications
    WHERE event_id=? ORDER BY id"""
_PAGE_COLUMNS = """id, hook_id, brain, received_at, status, tries, idem_key, biz_key, source,
    dispatched_at, finished_at, correlation, generation, substr(result, 1, 300) AS result,
    substr(error, 1, 300) AS error, size, reasons"""
_EXPORT_COLUMNS = """id, hook_id, brain, received_at, status, tries, idem_key, biz_key, source,
    dispatched_at, finished_at, correlation, generation, result, error, fields, trace, reasons"""

_SQL_FORGET_QUEUED = """UPDATE events SET status='cancelled', finished_at=?, notified_at=?,
    error='hook deleted' WHERE hook_id=? AND status IN ('queued','received')"""
_SQL_FORGET_OPEN = """UPDATE events SET status='cancelled', finished_at=?, notified_at=?,
    error='hook deleted: ' || error WHERE hook_id=?
    AND status IN ('unknown','waiting','blocked','failed','dead')
    AND error NOT LIKE 'hook deleted%'"""
_SQL_FORGET_META = """DELETE FROM meta
    WHERE k LIKE ? OR k LIKE ? OR k LIKE ? OR k LIKE ? OR k=? OR k=?"""

_RAN = "('done','silent','cancelled')"
_SETTLED_SET = "('done','silent','cancelled','filtered','invalid','duplicate')"
_SQL_PUT_BREAKER = """INSERT OR REPLACE INTO breakers(hook_id, action_id, fails, open_until,
    opens, updated_at) VALUES(?,?,?,?,?,?)"""
_SQL_PARTIAL_FAILED = """SELECT COUNT(DISTINCT e.id) FROM events e JOIN deliveries d
    ON d.event_id=e.id AND d.generation=e.generation
    WHERE e.hook_id=? AND e.finished_at>=? AND e.finished_at<?
    AND e.status IN ('failed','dead') AND d.status IN ('completed','accepted','silent')"""

# Event state words of the spec (section 7); 'failed' and 'dead' are decided per delivery.
_EVENT_WORDS = {
    'filtered': 'ignored',
    'duplicate': 'ignored',
    'invalid': 'quarantined',
    'received': 'processing',
    'queued': 'processing',
    'running': 'processing',
    'waiting': 'waiting',
    'unknown': 'waiting',
    'blocked': 'waiting',
    'done': 'done',
    'silent': 'done',
    'cancelled': 'cancelled',
}
# After the queue checks, the first state present among the deliveries decides the event.
_FLAT_PRIORITY = (
    ('unknown', 'unknown'),
    ('approval', 'waiting'),
    ('blocked', 'blocked'),
    ('failed', 'failed'),
    ('waiting', 'waiting'),
)
_RUNNABLE = ('pending', 'retry')


# ------------------------------------------------------------------------------------ helpers


def _clock(now: float | None) -> float:
    return time.time() if now is None else now


def _marks(count: int) -> str:
    return ','.join('?' * count)


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _dicts(rows) -> list[dict]:
    return list(map(dict, rows))


def _tally_rows(rows) -> dict:
    return {r['status']: r['n'] for r in rows}


def _hit(cursor) -> bool:
    """True when the statement touched exactly one row."""
    return cursor.rowcount == 1


def _insert_row(db, table: str, row: dict, verb: str = 'INSERT'):
    columns = ', '.join(row)
    return db.execute(f'{verb} INTO {table}({columns}) VALUES({_marks(len(row))})', [*row.values()])


def _dumps(v, limit: int = JSON_COL_MAX) -> str:
    """Serialise for a JSON column, always to valid JSON: a value that cannot be stored, or one
    longer than `limit`, becomes a small marker object rather than a cut-off string."""
    try:
        text = json.dumps({} if v is None else v, ensure_ascii=False, default=str, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return json.dumps({'_unstorable': True})
    if len(text) > limit:
        text = json.dumps({'_truncated': True, 'size': len(text)})
    return text


def _loads(t, fallback):
    """Parse a JSON column; anything unreadable or of another type than `fallback` gives
    `fallback` back."""
    try:
        parsed = json.loads(t or '')
    except (TypeError, ValueError):
        parsed = fallback
    return parsed if isinstance(parsed, type(fallback)) else fallback


def _crash(point: str) -> None:
    """Crash hook for the durability tests, which run the store in a child process: exits hard
    when NAOTA_WH_CRASH_AT names exactly this point, otherwise does nothing."""
    if os.environ.get('NAOTA_WH_CRASH_AT') == point:
        os._exit(77)  # simulated power cut


def idem_storage_key(key: str, kind: str) -> str:
    """Stored form of a delivery key, tagged with its policy kind so the two kinds never clash
    (spec 6.1): `p:` for a provider's own message id, `h:` for an Idempotency-Key header."""
    raw = str(key or '').strip()[:200]
    if not raw:
        return ''
    tag = 'p:' if kind == 'provider' else 'h:'
    return tag + raw


def spec_delivery_state(status: str) -> str:
    mapped = SPEC_DELIVERY.get(status)
    return status if mapped is None else mapped


def spec_event_state(status: str, deliveries: list | None = None) -> str:
    """Translate an internal event status to the spec's word (section 7): ignored, quarantined,
    processing, waiting, done, partial_failed, failed or cancelled."""
    word = _EVENT_WORDS.get(status)
    if word is not None:
        return word
    if status not in ('failed', 'dead'):
        return status
    partly = any(d.get('status') in BRANCH_OK for d in deliveries or [])
    return 'partial_failed' if partly else 'failed'


def dep_state(row: dict, by_id: dict) -> str:
    """Where a delivery stands against what it depends on: 'ready'; 'wait' while a dependency is
    still running; 'held' when one waits for the owner or was merely queued by its receiver
    though this delivery needs it finished; 'doomed' once one failed or was cancelled."""
    links = row.get('depends')
    if isinstance(links, str):
        links = _loads(links, [])
    verdict = 'ready'
    for link in links or []:
        target = by_id.get(link.get('id'))
        state = None if target is None else target['status']
        met = state in ('completed', 'silent') or (
            state == 'accepted' and link.get('on') == 'accepted'
        )
        if state is None or met:
            continue
        if state in ('failed', 'cancelled'):
            return 'doomed'
        if state in ('pending', 'retry', 'running'):
            verdict = 'wait'
        elif verdict == 'ready':
            verdict = 'held'
    return verdict


def _flat_status(rows: list) -> tuple:
    """Event status and next due time from delivery rows, ignoring dependencies."""
    states = [r['status'] for r in rows]
    if not states:
        return 'done', 0.0
    if 'running' in states:
        return 'unknown', 0.0
    due = [float(r.get('next_at') or 0) for r in rows if r['status'] in _RUNNABLE]
    if due:
        return 'queued', min(due)
    for marker, verdict in _FLAT_PRIORITY:
        if marker in states:
            return verdict, 0.0
    if all(s == 'cancelled' for s in states):
        return 'cancelled', 0.0
    if all(s in ('silent', 'cancelled') for s in states):
        return 'silent', 0.0
    return 'done', 0.0


# --------------------------------------------------------------------------- schema upgrades


def _add_late_columns(db) -> None:
    present = {info[1] for info in db.execute('PRAGMA table_info(events)')}
    for spec in _EVENT_COLUMNS:
        column, declaration = spec.split(' ', 1)
        if column not in present:
            db.execute(f'ALTER TABLE events ADD COLUMN {column} {declaration}')
    # Created only now, when an upgraded file is sure to have the columns (spec 12: no query
    # may need a full table scan).
    for index in _LATE_INDEXES:
        db.execute(f'CREATE INDEX IF NOT EXISTS {index}')


def _move_branches(db) -> None:
    """The v6 `branches` table becomes generation 1 of `deliveries`, in one statement."""
    legacy = "SELECT name FROM sqlite_master WHERE type='table' AND name='branches'"
    if db.execute(legacy).fetchone() is None:
        return
    columns = {info[1] for info in db.execute('PRAGMA table_info(branches)')}
    approved = 'approved_at' if 'approved_at' in columns else '0'
    db.execute(_SQL_BRANCHES_TO_DELIVERIES.format(approved=approved))
    db.execute('DROP TABLE branches')


def _tag_dedup_kinds(db) -> None:
    """Older delivery keys carry no kind tag: provider ids get `p:`, the rest `h:`."""
    if db.execute("SELECT 1 FROM meta WHERE k='dedup_kinds'").fetchone() is not None:
        return
    untagged = "idem_key NOT LIKE 'p:%' AND idem_key NOT LIKE 'h:%'"
    provider = ' OR '.join(f"idem_key LIKE '{p}%'" for p in PROVIDER_KEY_PREFIXES)
    db.execute(f"UPDATE dedup SET idem_key='p:'||idem_key WHERE ({provider}) AND {untagged}")
    db.execute(f"UPDATE dedup SET idem_key='h:'||idem_key WHERE {untagged}")
    db.execute('UPDATE events SET size=length(body) WHERE size=0')
    db.execute(_SQL_SET_META, ('dedup_kinds', '1'))


def _hook_from_row(r: sqlite3.Row) -> dict:
    """A stored hook row as the dict callers use: its config with the state columns on top."""
    hook = _loads(r['config'], {})
    hook.update(
        id=r['id'],
        brain=r['brain'],
        name=r['name'],
        token_hash=r['token_hash'],
        enabled=bool(r['enabled']),
        paused=bool(r['paused']),
        revision=int(r['revision']),
        created_at=r['created_at'],
        updated_at=r['updated_at'],
        count=int(r['runs']),
        last_at=r['last_at'],
        last_status=r['last_status'],
        legacy=bool(r['legacy']),
    )
    return hook


def _delivery_view(raw: sqlite3.Row) -> dict:
    item = dict(raw)
    item['receipt'] = _loads(item['receipt'], {})
    item['depends'] = _loads(item['depends'], [])
    item['state'] = spec_delivery_state(item['status'])
    return item


class Busy(Exception):
    """The store cannot accept an event right now: size cap, free disk, or a lock timeout."""

    def __init__(self, msg: str, code: str = 'store_busy'):
        Exception.__init__(self, msg)
        self.code: str = code


class Conflict(Exception):
    """Someone saved the hook in the meantime (another tab); reload and try again."""

    def __init__(self, revision: int):
        Exception.__init__(self, 'revision_conflict')
        self.revision: int = revision


class Store:
    """One SQLite file holding hooks, events, deliveries, notices and the audit trail."""

    # Hook fields that are state rather than configuration, kept out of every revision.
    _HOOK_COLS = frozenset(
        'id brain name token_hash enabled paused revision created_at updated_at count last_at'
        ' last_status legacy seen_keys runs'.split()
    )

    def __init__(self, path: Path):
        self.path: Path = Path(path)
        os.makedirs(self.path.parent, exist_ok=True)
        # Bodies are customer data. Creating the file as 0600 before SQLite opens it also makes
        # the -wal and -shm companions private, since SQLite copies the main file's mode.
        with contextlib.suppress(OSError):
            handle = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
            os.close(handle)
            self.path.chmod(0o600)
        self._lock: threading.RLock = threading.RLock()
        self.busy_count: int = 0
        db = sqlite3.connect(
            str(self.path), timeout=5, isolation_level=None, check_same_thread=False
        )
        db.row_factory = sqlite3.Row
        self._db: sqlite3.Connection = db
        journal = str(db.execute('PRAGMA journal_mode=WAL').fetchone()[0]).lower()
        if journal != 'wal':
            print(
                f'[webhook_store] journal_mode is {journal}, not wal (network drive?):'
                ' writes may block readers',
                file=sys.stderr,
            )
        # FULL sync so an acknowledged event survives a power cut; a bounded busy wait so a
        # stuck lock turns into a 503 the sender retries; the WAL shrinks to 16 MB on checkpoint.
        for pragma in (
            'synchronous=FULL',
            'busy_timeout=5000',
            'foreign_keys=ON',
            'journal_size_limit=16777216',
        ):
            db.execute(f'PRAGMA {pragma}')
        with self._lock:
            db.executescript(_SCHEMA)
            self._upgrade_schema()

    # -------------------------------------------------------------------------- upgrades

    def _upgrade_schema(self) -> None:
        """Bring an older file (v1 to v6) up to v7 in place. It runs under BEGIN IMMEDIATE and
        re-reads everything inside, because several processes may open one old file together.
        The version marker only ever moves up, so an older build leaves a newer file alone."""
        db = self._db
        self._begin()
        try:
            for step in (_add_late_columns, _move_branches, _tag_dedup_kinds):
                step(db)
            mark = db.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
            if mark is None or int(mark['v']) < SCHEMA_VERSION:
                db.execute(_SQL_SET_META, ('schema_version', str(SCHEMA_VERSION)))
            db.execute('COMMIT')
        except BaseException:
            db.execute('ROLLBACK')
            raise

    def close(self) -> None:
        connection = self._db
        with self._lock, contextlib.suppress(Exception):
            connection.close()

    # ------------------------------------------------------------------------ transactions

    def _begin(self):
        """Open a write transaction that takes the lock immediately, which makes a read followed
        by an insert atomic across processes as well."""
        self._db.execute('BEGIN IMMEDIATE')

    @contextlib.contextmanager
    def _txn(self):
        """A write transaction around the block. It commits when the block ends (an early
        `return` included) and rolls back on any exception, so the shared connection is never
        left inside an open transaction."""
        with self._lock:
            self._begin()
            try:
                yield self._db
                self._db.execute('COMMIT')
            except BaseException:
                with contextlib.suppress(Exception):
                    self._db.execute('ROLLBACK')
                raise

    _write = _txn

    @contextlib.contextmanager
    def _view(self):
        """Reads hold the same lock: on a shared connection a read slipped in between another
        thread's BEGIN and COMMIT would see rows that are not committed yet."""
        with self._lock:
            yield self._db

    _read = _view

    # ------------------------------------------------------------------------ size and disk

    def schema_version(self) -> int:
        mark = self._db.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
        return 0 if mark is None else int(mark['v'])

    def size_bytes(self) -> int:
        """Bytes of live pages; pages freed by deletes are not counted."""
        with self._view() as db:
            pages, free, page = (
                db.execute(f'PRAGMA {name}').fetchone()[0]
                for name in ('page_count', 'freelist_count', 'page_size')
            )
        return int((pages - free) * page)

    def wal_bytes(self) -> int:
        with contextlib.suppress(OSError):
            return os.path.getsize(f'{self.path}-wal')
        return 0

    def disk_free(self) -> int:
        with contextlib.suppress(OSError):
            return int(shutil.disk_usage(str(self.path.parent)).free)
        return 1 << 62  # unknown: never the reason to refuse

    def checkpoint(self) -> None:
        """Fold the WAL into the main file and truncate it, since it counts toward the cap.
        Best effort: a reader in another process can pin part of it for a while."""
        with contextlib.suppress(sqlite3.OperationalError), self._lock:
            self._db.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def used_bytes(self) -> int:
        """The figure compared with DB_MAX_BYTES: live pages plus the WAL (spec 11)."""
        return self.size_bytes() + self.wal_bytes()

    def space_state(self) -> dict:
        used = self.used_bytes()
        free = self.disk_free()
        if used >= DB_MAX_BYTES or free < DISK_RESERVE:
            level = 'full'
        elif used >= DB_MAX_BYTES * 0.8 or free < DISK_RESERVE * 2:
            level = 'warn'
        else:
            level = 'ok'
        state = {'db_bytes': self.size_bytes(), 'wal_bytes': self.wal_bytes(), 'used': used}
        state.update(cap=DB_MAX_BYTES, disk_free=free, reserve=DISK_RESERVE, level=level)
        return state

    def backup(self, dest: Path) -> Path:
        """Consistent copy made with SQLite's backup API (a plain file copy would ignore the
        WAL), private to the owner."""
        target = Path(dest)
        os.makedirs(target.parent, exist_ok=True)
        handle = os.open(str(target), os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o600)
        os.close(handle)
        with contextlib.closing(sqlite3.connect(str(target))) as copy, self._lock:
            self._db.backup(copy)
        target.chmod(0o600)
        return target

    # ------------------------------------------------------------------ hooks (spec 13)

    @classmethod
    def _config_of(cls, hook: dict) -> dict[str, object]:
        state_columns = cls._HOOK_COLS
        return {key: value for key, value in hook.items() if key not in state_columns}

    def hooks_all(self, brain: str = '') -> list:
        sql, params = 'SELECT * FROM hooks', ()
        if brain:
            sql, params = sql + ' WHERE brain=?', (brain,)
        with self._view() as db:
            found = db.execute(sql + ' ORDER BY created_at, id', params).fetchall()
        return [_hook_from_row(r) for r in found]

    def hook_get(self, hid: str) -> dict | None:
        with self._view() as db:
            found = db.execute('SELECT * FROM hooks WHERE id=?', (hid,)).fetchone()
        return None if found is None else _hook_from_row(found)

    def hook_count(self) -> int:
        with self._view() as db:
            total = db.execute('SELECT COUNT(*) FROM hooks').fetchone()[0]
        return int(total)

    def hook_revision(self, hid: str, rev: int) -> dict | None:
        sql = 'SELECT config FROM hook_revisions WHERE hook_id=? AND revision=?'
        with self._view() as db:
            found = db.execute(sql, (hid, rev)).fetchone()
        return None if found is None else _loads(found['config'], {})

    def _store_new_hook(self, hook: dict, now: float, by: str, legacy: bool = False) -> None:
        config_text = _dumps(self._config_of(hook), 10**7)
        revision = int(hook.get('revision') or 1)
        row = {
            'id': hook['id'],
            'brain': str(hook.get('brain') or ''),
            'name': str(hook.get('name') or ''),
            'token_hash': str(hook.get('token_hash') or ''),
            'enabled': 1 if hook.get('enabled', True) else 0,
            'paused': 1 if hook.get('paused') else 0,
            'revision': revision,
            'config': config_text,
            'created_at': float(hook.get('created_at') or now),
            'updated_at': now,
            'runs': int(hook.get('count') or 0),
            'last_at': float(hook.get('last_at') or 0),
            'last_status': str(hook.get('last_status') or ''),
            'legacy': 1 if legacy else 0,
        }
        _insert_row(self._db, 'hooks', row)
        self._db.execute(_SQL_PUT_REVISION, (hook['id'], revision, config_text, now, by))
        # The id is back (imported again after a rollback); a leftover tombstone would block
        # every dispatch of it.
        self._db.execute('DELETE FROM meta WHERE k=?', (f"deleted:{hook['id']}",))

    def hook_insert(
        self, hook: dict, max_hooks: int = 0, now: float | None = None, by: str = 'owner'
    ) -> int:
        """Add a hook at revision 1 and return 1. Past `max_hooks` it raises
        ValueError('too_many')."""
        now = _clock(now)
        with self._txn() as db:
            if max_hooks:
                total = int(db.execute('SELECT COUNT(*) FROM hooks').fetchone()[0])
                if total >= max_hooks:
                    raise ValueError('too_many')
            self._store_new_hook(dict(hook, revision=1), now, by)
        return 1

    def hook_update(
        self,
        hook: dict,
        expected: int | None = None,
        now: float | None = None,
        by: str = 'owner',
    ) -> int:
        """Store an edited hook as a new revision and return its number; earlier revisions stay
        readable for the events that arrived under them. `expected` is the revision the editor
        started from, and a different current revision raises Conflict (two open tabs)."""
        now = _clock(now)
        with self._txn() as db:
            found = db.execute('SELECT revision FROM hooks WHERE id=?', (hook['id'],)).fetchone()
            if found is None:
                raise KeyError(hook['id'])
            current = int(found['revision'])
            if expected is not None and int(expected) != current:
                raise Conflict(current)
            new_revision = current + 1
            config_text = _dumps(self._config_of(hook), 10**7)
            values = (
                str(hook.get('brain') or ''),
                str(hook.get('name') or ''),
                str(hook.get('token_hash') or ''),
                1 if hook.get('enabled', True) else 0,
                1 if hook.get('paused') else 0,
                new_revision,
                config_text,
                now,
                hook['id'],
            )
            db.execute(_SQL_UPDATE_HOOK, values)
            db.execute(_SQL_PUT_REVISION, (hook['id'], new_revision, config_text, now, by))
            # A delivery blocked by this hook's settings (a missing credential, a plugin that
            # was off, a 401) may succeed now, so it gets another go (spec 7).
            self._requeue_blocked(hook['id'], now)
        return new_revision

    def unblock(self, hid: str, now: float | None = None) -> int:
        """The owner fixed something outside the hook (re-enabled a plugin, corrected a receiver
        key, redeployed an Apps Script): run this hook's blocked deliveries again. A block is
        decided before the receiver acts, so this cannot double an effect. Audited; returns
        the number of events queued again."""
        now = _clock(now)
        with self._txn():
            count = self._requeue_blocked(hid, now)
            if count:
                self._log_audit(now, 'retry_blocked', hid, '', f'{count} events')
        return count

    def _requeue_blocked(self, hid: str, now: float) -> int:
        db = self._db
        event_ids = [r[0] for r in db.execute(_SQL_BLOCKED_EVENTS, (hid,))]
        for eid in event_ids:
            db.execute(_SQL_UNBLOCK_DELIVERIES, (eid, eid))
            db.execute(_SQL_REQUEUE_UNBLOCKED, (now, eid))
        return len(event_ids)

    def rewrite_revisions(self, hid: str, fn) -> int:
        """Run `fn(config) -> config` over every stored revision of a hook and over its live
        config (used to scrub secrets). Returns how many rows changed."""
        changed = 0
        with self._txn() as db:
            history = db.execute(
                'SELECT revision, config FROM hook_revisions WHERE hook_id=?', (hid,)
            ).fetchall()
            for entry in history:
                cleaned = _dumps(fn(_loads(entry['config'], {})), 10**7)
                if cleaned != entry['config']:
                    db.execute(
                        'UPDATE hook_revisions SET config=? WHERE hook_id=? AND revision=?',
                        (cleaned, hid, entry['revision']),
                    )
                    changed += 1
            live = db.execute('SELECT config FROM hooks WHERE id=?', (hid,)).fetchone()
            if live is not None:
                cleaned = _dumps(fn(_loads(live['config'], {})), 10**7)
                if cleaned != live['config']:
                    db.execute('UPDATE hooks SET config=? WHERE id=?', (cleaned, hid))
                    changed += 1
        return changed

    def hook_set(self, hid: str, **cols) -> bool:
        """Update state columns (token, switches, counters); these never make a new revision."""
        allowed = ('token_hash', 'enabled', 'paused', 'runs', 'last_at', 'last_status')
        updates = {k: v for k, v in cols.items() if k in allowed}
        if not updates:
            return False
        assignments = ', '.join(f'{k}=?' for k in updates)
        sql = f'UPDATE hooks SET {assignments}, updated_at=? WHERE id=?'
        with self._txn() as db:
            return _hit(db.execute(sql, [*updates.values(), time.time(), hid]))

    def hook_ran(self, hid: str, status: str, now: float | None = None) -> None:
        stamp = _clock(now)
        sql = 'UPDATE hooks SET runs=runs+1, last_at=?, last_status=? WHERE id=?'
        with self._txn() as db:
            db.execute(sql, (stamp, status, hid))

    def hook_delete(self, hid: str) -> bool:
        with self._txn() as db:
            return _hit(db.execute('DELETE FROM hooks WHERE id=?', (hid,)))

    def import_hooks(self, hooks: list, now: float | None = None) -> int:
        """Bring hooks over from webhooks.json (spec 13). Safe to repeat: a hook already stored
        keeps its rows, and one edited in the JSON since (a rollback to an older build followed
        by another upgrade) becomes a new revision. Legacy seen keys stay duplicates. The
        completion marker is written in the same transaction. Returns hooks added or changed."""
        now = _clock(now)
        imported = 0
        entries = [h for h in hooks or [] if isinstance(h, dict) and h.get('id')]
        with self._txn() as db:
            # After server/webhook_rollback.py the file may list hooks the tool switched off
            # only because the older build could not run them; their real switch is restored
            # from what the tool saved. A hook stored here but missing from the file was deleted
            # in the older build: it stops receiving but is kept (its log survives), audited.
            saved = db.execute("SELECT v FROM meta WHERE k='rollback_state'").fetchone()
            rollback = _loads(saved[0], {}) if saved else {}
            forced_off = set(rollback.get('forced_off') or [])
            listed = {h['id'] for h in entries}
            for missing in rollback.get('hooks') or []:
                if missing in listed:
                    continue
                stopped = db.execute(
                    'UPDATE hooks SET enabled=0, updated_at=? WHERE id=? AND enabled=1',
                    (now, missing),
                ).rowcount
                if stopped:
                    self._log_audit(
                        now, 'rollback:deleted_in_older_build', missing, '', 'receiving stopped'
                    )
            for entry in entries:
                imported += self._import_one(db, dict(entry), forced_off, rollback, now)
            db.execute(_SQL_SET_META, ('hooks_migrated', str(now)))
            db.execute(_SQL_SET_META, ('legacy_keys_imported', str(now)))
            db.execute("DELETE FROM meta WHERE k='rollback_state'")
        return imported

    def _import_one(self, db, h: dict, forced_off: set, rollback: dict, now: float) -> int:
        if h['id'] in forced_off and not h.get('enabled', True):
            h['enabled'] = bool((rollback.get('enabled') or {}).get(h['id'], True))
        existing = db.execute(
            'SELECT config, revision, token_hash, enabled, name, brain FROM hooks WHERE id=?',
            (h['id'],),
        ).fetchone()
        added = 0
        if existing is None:
            self._store_new_hook(dict(h, revision=1), now, 'migration', legacy=True)
            added = 1
        else:
            old_config = _loads(existing['config'], {})
            new_config = dict(old_config, **self._config_of(h))
            differs = (
                new_config != old_config
                or existing['token_hash'] != h.get('token_hash')
                or existing['name'] != h.get('name')
                or bool(existing['enabled']) != bool(h.get('enabled', True))
            )
            if differs:
                revision = int(existing['revision']) + 1
                config_text = _dumps(new_config, 10**7)
                values = (
                    str(h.get('name') or existing['name']),
                    str(h.get('token_hash') or existing['token_hash']),
                    1 if h.get('enabled', True) else 0,
                    revision,
                    config_text,
                    now,
                    h['id'],
                )
                db.execute(_SQL_REIMPORT_HOOK, values)
                db.execute(_SQL_PUT_REVISION, (h['id'], revision, config_text, now, 'migration'))
                added = 1
        for seen in h.get('seen_keys') or []:
            stored = idem_storage_key(seen, 'header')
            if stored:
                db.execute(_SQL_LEGACY_KEY, (h['id'], stored, now))
        return added

    def hold_for_rollback(self, ids: list, now: float | None = None) -> int:
        """The rollback tool exported these open events for the owner to reconcile. They turn
        `unknown` (the owner picks Mark done or Retry), so a later upgrade never runs them by
        itself next to a manual resend."""
        now = _clock(now)
        held = 0
        with self._txn() as db:
            for eid in ids:
                if db.execute(_SQL_HOLD_EVENT, (now, now, eid)).rowcount:
                    db.execute(_SQL_HOLD_DELIVERIES, (now, eid))
                    held += 1
        return held

    def import_legacy_keys(
        self, hook_id: str, keys: Iterable[str], now: float | None = None
    ) -> int:
        """Delivery keys an older hook kept in webhooks.json remain duplicates after the upgrade.
        They point at no event, since the old runs were never stored, and expire after
        DEDUP_KEEP_DAYS."""
        now = _clock(now)
        added = 0
        with self._txn() as db:
            for key in keys:
                stored = idem_storage_key(key, 'header')
                if stored:
                    added += db.execute(_SQL_LEGACY_KEY, (hook_id, stored, now)).rowcount
        return added

    # ------------------------------------------------------------------------------ space

    def make_room(self, need: int = 0, now: float | None = None) -> int:
        """Close to the cap, reclaim space from settled events the owner already heard about,
        oldest first: ignored events, then bodies of finished runs, then whole rows. Never
        touched: open events (spec 11 forbids dropping pending work), failed or dead ones (their
        body is what a retry sends), events whose notice is still due, and events holding a live
        business key. Last resort: delivery keys older than DEDUP_KEEP_DAYS, never newer ones;
        beyond that the store refuses with 503."""
        now = _clock(now)
        self.checkpoint()
        target = int(DB_MAX_BYTES * 0.8) - int(need)
        freed = 0
        for select_sql, how in _ROOM_STAGES:
            while self.size_bytes() > target:
                with self._txn() as db:
                    ids = [r[0] for r in db.execute(select_sql)]
                    if not ids:
                        break
                    if how == 'strip':
                        db.execute(
                            f"UPDATE events SET body=x'' WHERE id IN ({_marks(len(ids))})", ids
                        )
                    else:
                        self._purge_events(ids)
                freed += len(ids)
        cutoff = now - DEDUP_KEEP_DAYS * 86400
        while self.size_bytes() > target:
            with self._txn() as db:
                dropped = db.execute(_SQL_DROP_OLD_KEYS, (cutoff,)).rowcount
            if dropped <= 0:
                break
            freed += dropped
        return freed

    def _purge_events(self, ids: list) -> None:
        for chunk in _chunks(ids, 500):
            marks = _marks(len(chunk))
            for table in ('attempts', 'deliveries', 'delivery_attempts', 'receipts', 'events'):
                column = 'id' if table == 'events' else 'event_id'
                self._db.execute(f'DELETE FROM {table} WHERE {column} IN ({marks})', chunk)

    # ---------------------------------------------------------------------------- intake

    def ingest(
        self,
        hook: dict,
        body: bytes,
        content_type: str,
        idem_key: str = '',
        now: float | None = None,
        source: str = 'http',
        meta: dict | None = None,
    ) -> tuple:
        """Persist one authenticated event before any rule looks at it (spec 4.2). `idem_key`
        is already in stored form (see idem_storage_key). `meta` may carry headers (the allowed
        ones), verified_at, key_version, provider_id, event (the provider's normalised event)
        and correlation. Outcomes:

        * (202, {"event_id"}): committed; only now may the caller say "accepted".
        * (200, {"event_id", "duplicate": True}): this hook already stored that delivery key.
        * (401, {"reason": "off"}): the hook was switched off or deleted meanwhile.
        * (429, {"reason", "retry_after"}): refused by rate, burst, backlog or bytes, nothing kept.
        * Busy raised: the store cannot take it (space, lock); the caller answers 503."""
        now = _clock(now)
        meta = meta or {}
        key = str(idem_key or '')[:210]
        hid = str(hook['id'])
        limits = hook.get('limits') or {}
        if key:
            # A repeat is answered even when the store or the backlog is full: no body is needed.
            with self._view() as db:
                seen = db.execute(_SQL_DEDUP_HIT, (hid, key)).fetchone()
            if seen is not None:
                return self._answer_duplicate(hid, seen['event_id'], now, key, source)
        size = len(body)
        if not self._room_for(size):
            self.make_room(size, now)
            if not self._room_for(size):
                raise Busy('store full', 'store_full')
        eid = 'ev_' + uuid.uuid4().hex[:16]
        with self._lock:
            try:
                self._begin()
            except sqlite3.OperationalError as exc:
                self.busy_count += 1
                raise Busy(str(exc))
            try:
                answer = self._ingest_locked(
                    hook, hid, key, eid, body, content_type, now, source, meta, limits
                )
            except sqlite3.IntegrityError:
                self._db.execute('ROLLBACK')
                winner = self._db.execute(_SQL_DEDUP_HIT, (hid, key)).fetchone()
                return 200, {'event_id': winner['event_id'] if winner else '', 'duplicate': True}
            except sqlite3.OperationalError as exc:
                with contextlib.suppress(Exception):
                    self._db.execute('ROLLBACK')
                self.busy_count += 1
                code = 'store_full' if 'full' in str(exc).lower() else 'store_busy'
                raise Busy(str(exc), code)
            except BaseException:
                with contextlib.suppress(Exception):
                    self._db.execute('ROLLBACK')
                raise
        if answer[0] == 202:
            _crash('after_commit')
        return answer

    def _room_for(self, size: int) -> bool:
        space = self.space_state()
        fits = space['used'] + size <= DB_MAX_BYTES
        return fits and space['disk_free'] >= DISK_RESERVE + size

    def _answer_duplicate(
        self, hid: str, event_id: str, now: float, key: str, source: str
    ) -> tuple:
        self._log_repeat(hid, event_id, now, 'duplicate', key, source)
        return 200, {'event_id': event_id, 'duplicate': True}

    def _ingest_locked(self, hook, hid, key, eid, body, content_type, now, source, meta, limits):
        """Body of ingest() inside its open transaction; every path ends it (commit or rollback)."""
        db = self._db
        if key:
            seen = db.execute(_SQL_DEDUP_HIT, (hid, key)).fetchone()
            if seen is not None:
                db.execute('COMMIT')
                return self._answer_duplicate(hid, seen['event_id'], now, key, source)
        current = db.execute('SELECT enabled, revision FROM hooks WHERE id=?', (hid,)).fetchone()
        if current is None:
            # Deleted between the token check and this transaction. Its tombstone says so even
            # when it was the last hook; with no hooks at all this is a first-run hook.
            tombstone = db.execute('SELECT 1 FROM meta WHERE k=?', (f'deleted:{hid}',)).fetchone()
            refused = (
                tombstone is not None
                or db.execute('SELECT 1 FROM hooks LIMIT 1').fetchone() is not None
            )
        else:
            # Switched off between the token check and here (spec 4.2 step 4).
            refused = not current['enabled']
        if refused:
            db.execute('ROLLBACK')
            return 401, {'reason': 'off'}
        brain = str(hook.get('brain') or '')
        if current is not None:
            hook = dict(hook, revision=int(current['revision']))  # revision as of the commit
        refusal = self._check_quota(hid, limits, now, len(body))
        if refusal:
            db.execute('ROLLBACK')
            return 429, refusal
        blob = bytes(body)
        row = {
            'id': eid,
            'hook_id': hid,
            'brain': brain,
            'received_at': now,
            'content_type': str(content_type or '')[:200],
            'body': blob,
            'body_sha': hashlib.sha256(blob).hexdigest(),
            'idem_key': key,
            'hook_snapshot': '{}',
            'source': source,
            'status': 'received',
            'next_at': now,
            'hook_rev': int(hook.get('revision') or 0),
            'headers': _dumps(meta.get('headers') or {}, 8000),
            'verified_at': float(meta.get('verified_at') or 0),
            'key_version': str(meta.get('key_version') or '')[:40],
            'provider_id': str(meta.get('provider_id') or '')[:200],
            'trace': _dumps({'event': meta['event']} if meta.get('event') else {}, 8000),
            'size': len(body),
        }
        _insert_row(db, 'events', row)
        if key:
            _insert_row(
                db, 'dedup', {'hook_id': hid, 'idem_key': key, 'event_id': eid, 'created_at': now}
            )
        db.execute(_SQL_RECEIPT, (hid, eid, now, 'accepted', key, source))
        _crash('before_commit')
        db.execute('COMMIT')
        return 202, {'event_id': eid}

    def _check_quota(self, hid: str, lim: dict, now: float, size: int) -> dict | None:
        """Checked inside ingest's transaction: None, or a refusal carrying Retry-After seconds."""
        db = self._db
        per_minute = int(lim.get('per_minute') or INGRESS_PER_MIN)
        burst = int(lim.get('burst') or INGRESS_BURST)
        last10, last60 = db.execute(_SQL_RECENT_COUNTS, (now - 10, hid, now - 60)).fetchone()
        if int(last10 or 0) >= burst:
            return {'reason': 'burst', 'retry_after': 10}
        if int(last60 or 0) >= per_minute:
            return {'reason': 'rate', 'retry_after': 60}
        for field, span, why, wait in (
            ('per_hour', 3600, 'hour', 600),
            ('per_day', 86400, 'day', 3600),
        ):
            cap = int(lim.get(field) or 0)
            if cap and int(db.execute(_SQL_COUNTED_SINCE, (hid, now - span)).fetchone()[0]) >= cap:
                return {'reason': why, 'retry_after': wait}
        pending, open_bytes = db.execute(_SQL_OPEN_LOAD, (hid,)).fetchone()
        # Bodies kept for failed and dead events until the owner settles them count too (11).
        kept = db.execute(_SQL_KEPT_FAILED_BYTES, (hid,)).fetchone()[0]
        held_bytes = int(open_bytes) + int(kept)
        if int(pending) >= int(lim.get('backlog') or BACKLOG_MAX):
            return {'reason': 'backlog', 'retry_after': 60}
        allowed = int(lim.get('backlog_mb') or BACKLOG_BYTES // MiB) * MiB
        if held_bytes + size > allowed:
            return {'reason': 'backlog_bytes', 'retry_after': 60}

    def _log_repeat(
        self, hid: str, eid: str, now: float, result: str, key: str, source: str
    ) -> None:
        """Log a sender's repeat of an event already stored, within the hourly allowance. It is
        evidence only, so a busy database never turns it into a refusal."""
        with contextlib.suppress(sqlite3.OperationalError), self._txn() as db:
            logged = db.execute(_SQL_DUP_RECEIPTS_HOUR, (hid, now - 3600)).fetchone()[0]
            if logged < RECEIPTS_PER_HOUR:
                db.execute(_SQL_RECEIPT, (hid, eid, now, result, key, source))

    # ------------------------------------------------------------- triage (spec 5 and 6)

    def triage_candidates(self, limit: int = 50, now: float | None = None) -> list:
        """Events still waiting for their rules, oldest first, skipping paused hooks."""
        now = _clock(now)
        with self._view() as db:
            found = db.execute(_SQL_TRIAGE_READY, (now, limit)).fetchall()
        return _dicts(found)

    def _key_holder(self, brain: str, scope: str, bkey: str, now: float):
        """Inside a transaction: the event holding this business key while the key is live. A key
        past its TTL still holds while its event has not run, so a backlog cannot let a second
        copy slip through."""
        return self._db.execute(_SQL_LIVE_KEY, (brain, scope, bkey, now)).fetchone()

    @staticmethod
    def key_scope(hid: str, bk: dict, source: str = 'http') -> str:
        """Namespace of a business key: the hook's own (spec 6.2, hooks never block each other)
        unless the rules name a deliberately shared one. Test sends live in their own space, so
        they never take a real order's key (spec 12)."""
        base = f"ns:{bk['shared']}" if bk.get('shared') else f'hook:{hid}'
        prefix = 'test:' if source == 'test' else ''
        return f"{prefix}{base}:v{int(bk.get('policy') or 1)}"

    def triage_commit(self, eid: str, pre: dict, deliveries: list, now: float | None = None) -> str:
        """Record the triage decision for a received event in one transaction, and only while it
        is still `received` (another worker may have got there first). `pre` comes from
        webhook_rules.evaluate() (decision run, filtered or invalid); `deliveries` are the rows
        to create when it runs, each with action_id, kind, delivery_id, status, detail, safe,
        deadline and depends. Returns the new status, or '' when the event had moved on."""
        now = _clock(now)
        decision = str(pre.get('decision') or 'run')
        with self._txn() as db:
            row = db.execute(
                'SELECT hook_id, brain, source, status, trace FROM events WHERE id=?', (eid,)
            ).fetchone()
            if row is None or row['status'] != 'received':
                return ''
            trace = dict(_loads(row['trace'], {}), **(pre.get('trace') or {}))
            bk = pre.get('business_key') if decision == 'run' else None
            scope = self.key_scope(row['hook_id'], bk, row['source']) if bk else ''
            first = ''
            if bk:
                holder = self._key_holder(row['brain'], scope, bk['hash'], now)
                if holder is not None and holder['event_id'] != eid:
                    decision, first = 'duplicate', holder['event_id']
                    trace['duplicate_of'] = first
            reasons = list(pre.get('reasons') or [])
            reason = str(pre.get('reason') or '')
            if decision == 'duplicate':
                reason, reasons = f'duplicate_of:{first}', ['duplicate']
            shared = (
                _dumps(trace),
                _dumps(pre.get('fields') or {}),
                str(pre.get('correlation') or '')[:120],
                _dumps(reasons[:10]),
                reason[:2000],
            )
            key_ref = f"{scope}/{bk['hash']}" if bk else ''
            if decision != 'run':
                status = decision if decision in IGNORED else 'invalid'
                # A quarantined event means a broken payload or broken rules, which the owner
                # must hear about (spec 12); the worker queues that notice. Ignored events
                # (filtered, duplicate) are not reported.
                told = 0 if status == 'invalid' and reason != 'hook_deleted' else now
                db.execute(_SQL_TRIAGE_IGNORE, (status, *shared, now, told, key_ref, eid))
                return status
            if bk:
                expires = now + float(bk['ttl_s'])
                db.execute(
                    _SQL_PUT_BIZ_KEY,
                    (row['brain'], scope, bk['hash'], eid, row['hook_id'], now, expires),
                )
            for item in deliveries:
                self._add_delivery(eid, 1, item)
            ttl = float(bk['ttl_s']) if bk else 0.0
            db.execute(_SQL_TRIAGE_QUEUE, (now, *shared, key_ref, ttl, eid))
            _crash('triage_before_commit')
            return 'queued'

    def triage_defer(self, eid: str, delay: float, why: str, now: float | None = None) -> None:
        """The hook's settings cannot be read at the moment: decide later, never drop or guess."""
        now = _clock(now)
        sql = "UPDATE events SET next_at=?, error=? WHERE id=? AND status='received'"
        with self._txn() as db:
            db.execute(sql, (now + delay, str(why)[:500], eid))

    def _add_delivery(self, eid: str, gen: int, d: dict) -> None:
        row = {
            'event_id': eid,
            'action_id': d['action_id'],
            'generation': gen,
            'kind': d['kind'],
            'delivery_id': d['delivery_id'],
            'status': d.get('status') or 'pending',
            'detail': str(d.get('detail') or '')[:1000],
            'safe': 1 if d.get('safe') else 0,
            'deadline': float(d.get('deadline') or 0),
            'depends': _dumps(d.get('depends') or [], 2000),
            'finished_at': time.time() if d.get('status') == 'cancelled' else 0,
        }
        _insert_row(self._db, 'deliveries', row, 'INSERT OR IGNORE')

    def _dispatched_ever(self, eid: str) -> bool:
        """Did any attempt of this event reach its effect? Dispatch marks survive retries."""
        found = self._db.execute(_SQL_EVER_DISPATCHED, (eid, eid, eid, eid)).fetchone()
        return found is not None

    def _free_business_key(self, eid: str) -> None:
        """Within a write: an event that will never run (dead) hands back its business key, so
        the source's next copy of that order is not called a duplicate of something that never
        happened. Only when nothing of it was ever dispatched."""
        if not self._dispatched_ever(eid):
            self._db.execute('DELETE FROM biz_keys WHERE event_id=?', (eid,))

    # ----------------------------------------------------------------------------- workers

    def claim(
        self, worker: str, now: float | None = None, avoid: list | None = None
    ) -> dict | None:
        """Take the oldest runnable event whose hook is not paused and has nothing else running
        (spec 11: one at a time per hook). Returns the row with its new `fence`, or None.
        `avoid` lists hooks to skip this time (the worker keeps a slot for code-only hooks)."""
        now = _clock(now)
        skip = [str(x) for x in (avoid or [])][:5000]
        sql = _SQL_CLAIMABLE
        if skip:
            sql += f' AND e.hook_id NOT IN ({_marks(len(skip))})'
        sql += ' ORDER BY e.received_at, e.id LIMIT 1'
        with self._txn() as db:
            row = db.execute(sql, (now, *skip)).fetchone()
            if row is None:
                return None
            fence = int(row['fence']) + 1
            tries = int(row['tries']) + 1
            db.execute(_SQL_TAKE_EVENT, (worker, now + LEASE_S, fence, tries, row['id']))
            db.execute(_SQL_NEW_ATTEMPT, (row['id'], tries, fence, worker, now))
        taken = dict(row)
        taken.update(status='running', lease_owner=worker, fence=fence, tries=tries)
        return taken

    def heartbeat(self, eid: str, fence: int, now: float | None = None) -> bool:
        """Extend the lease. While the event is `running` at our fence it is ours, since claim()
        never takes a running row."""
        now = _clock(now)
        with self._txn() as db:
            return _hit(db.execute(_SQL_RENEW, (now + LEASE_S, eid, fence)))

    def mark_dispatched(self, eid: str, fence: int, now: float | None = None) -> bool:
        """Event-wide dispatch mark committed before a run that has no delivery rows (older
        callers); it also renews the lease. False means the event is no longer ours (or the
        lease lapsed), so it must not run."""
        now = _clock(now)
        with self._txn() as db:
            cur = db.execute(_SQL_EVENT_DISPATCH_MARK, (now, now + LEASE_S, eid, fence, now))
            return _hit(cur)

    def finish(
        self,
        eid: str,
        fence: int,
        status: str,
        result: str = '',
        error: str = '',
        now: float | None = None,
    ) -> bool:
        """Final state of this attempt, for an event that ends without its deliveries (the hook
        was deleted). False when a newer owner holds the event; its outcome is kept as late."""
        assert status in FINAL
        now = _clock(now)
        with self._txn() as db:
            values = (status, str(result or '')[:4000], str(error or '')[:2000], now, eid, fence)
            won = _hit(db.execute(_SQL_FINISH_EVENT, values))
            if won:
                db.execute(_SQL_CLOSE_ATTEMPT, (now, status, str(error or '')[:500], eid, fence))
                if status == 'dead':
                    self._free_business_key(eid)
            else:
                late = str(result or error or '')[:4000]
                db.execute(_SQL_LATE_ATTEMPT, (now, 'late:' + status, late, eid, fence))
        return won

    def requeue_before_dispatch(
        self, eid: str, fence: int, error: str, now: float | None = None
    ) -> str:
        """A failure before anything was dispatched is safe to retry: back off, or go `dead` once
        MAX_AUTO_TRIES is reached."""
        now = _clock(now)
        with self._txn() as db:
            row = db.execute(
                "SELECT tries, dispatched_at FROM events WHERE id=? AND fence=? AND status='running'",
                (eid, fence),
            ).fetchone()
            if row is None:
                return ''
            if row['dispatched_at']:
                raise ValueError('already dispatched')
            tries = int(row['tries'])
            give_up = tries >= MAX_AUTO_TRIES
            if give_up:
                state, due = 'dead', 0.0
            else:
                state, due = 'queued', now + BACKOFF_S[min(tries - 1, len(BACKOFF_S) - 1)]
            ended = now if give_up else 0
            db.execute(_SQL_BACKOFF, (state, due, str(error)[:2000], ended, eid))
            outcome = 'dead' if give_up else 'retry'
            db.execute(_SQL_CLOSE_ATTEMPT, (now, outcome, str(error)[:500], eid, fence))
            if give_up:
                self._free_business_key(eid)
        return state

    # -------------------------------------------------------------------------- deliveries

    def _holds_lease(self, eid: str, fence: int) -> bool:
        return self._db.execute(_SQL_OWNED, (eid, fence)).fetchone() is not None

    def _current_generation(self, eid: str) -> int:
        found = self._db.execute('SELECT generation FROM events WHERE id=?', (eid,)).fetchone()
        return 1 if found is None else int(found['generation'])

    def _rows_of(self, eid: str, gen: int) -> list:
        return _dicts(self._db.execute(_SQL_DELIVERY_ROWS, (eid, gen)))

    def _brief_rows(self, eid: str, gen: int) -> list:
        return _dicts(self._db.execute(_SQL_BRIEF_DELIVERIES, (eid, gen)))

    def branches_init(self, eid: str, fence: int, actions: list, delivery_of) -> list | None:
        """Delivery rows of the event's current generation. Triage normally created them; an
        event queued by an older build gets them here. None when this worker lost the event."""
        with self._txn() as db:
            if not self._holds_lease(eid, fence):
                return None
            gen = self._current_generation(eid)
            present = db.execute(
                'SELECT 1 FROM deliveries WHERE event_id=? AND generation=?', (eid, gen)
            ).fetchone()
            if present is None:
                for action in actions:
                    planned = {
                        'action_id': action['id'],
                        'kind': action['kind'],
                        'delivery_id': delivery_of(eid, action['id'], gen),
                        'depends': action.get('depends_on') or [],
                    }
                    self._add_delivery(eid, gen, planned)
            return self._rows_of(eid, gen)

    def branches(self, eid: str, gen: int | None = None) -> list:
        with self._view():
            which = self._current_generation(eid) if gen is None else gen
            return self._rows_of(eid, which)

    def branch_dispatch(
        self,
        eid: str,
        fence: int,
        aid: str,
        worker: str = '',
        safe: bool = False,
        request_sha: str = '',
        ai: bool = False,
        now: float | None = None,
    ) -> bool:
        """Committed before the delivery's effect starts, together with its attempt row. False
        means do not run it: the event was lost or the delivery is no longer runnable. `safe`
        lets a lapsed lease resend it, because the receiver drops repeats."""
        now = _clock(now)
        with self._txn() as db:
            live = db.execute(_SQL_DISPATCHABLE, (eid, fence, now)).fetchone()
            if not live:
                return False
            gen = int(live['generation'])
            started = db.execute(_SQL_START_DELIVERY, (now, 1 if safe else 0, eid, aid, gen))
            if started.rowcount != 1:
                return False
            attempt_no = db.execute(
                'SELECT tries FROM deliveries WHERE event_id=? AND action_id=? AND generation=?',
                (eid, aid, gen),
            ).fetchone()[0]
            attempt = (eid, aid, gen, int(attempt_no), worker, fence, now, request_sha)
            db.execute(_SQL_DELIVERY_ATTEMPT, attempt)
            db.execute(_SQL_EVENT_DISPATCHED, (now, now + LEASE_S, eid))
            if ai:
                # Each dispatch of an AI action, retries too, is one model run against the AI
                # budget; the ledger is append-only.
                db.execute(
                    'INSERT INTO ai_runs(hook_id, event_id, at) SELECT hook_id, id, ? FROM events WHERE id=?',
                    (now, eid),
                )
        return True

    def branch_finish(
        self,
        eid: str,
        fence: int,
        aid: str,
        status: str,
        detail: str = '',
        receipt: dict | None = None,
        result: str = '',
        next_at: float = 0.0,
        now: float | None = None,
        http_status: int = 0,
        maybe_acted: bool | None = None,
    ) -> bool:
        """Record one delivery's outcome, including one closed before dispatch (a permission, a
        missing plugin). `retry` keeps it runnable from `next_at`. False means a newer owner
        holds the event; the caller then keeps the outcome with branch_late."""
        assert status in BRANCH_FINAL or status == 'retry'
        now = _clock(now)
        with self._txn() as db:
            if not self._holds_lease(eid, fence):
                return False
            gen = self._current_generation(eid)
            values = (
                status,
                str(detail or '')[:1000],
                _dumps(receipt or {}, 4000),
                str(result or '')[:4000],
                float(next_at or 0),
                0 if status == 'retry' else now,
                eid,
                aid,
                gen,
            )
            db.execute(_SQL_FINISH_DELIVERY, values)
            if maybe_acted is None:
                maybe_acted = status in ('completed', 'accepted', 'silent', 'unknown', 'waiting')
            closing = (
                now,
                status,
                str(detail or '')[:500],
                int(http_status or 0),
                1 if maybe_acted else 0,
                eid,
                aid,
                gen,
                fence,
            )
            db.execute(_SQL_FINISH_DELIVERY_ATTEMPT, closing)
        return True

    def branch_late(
        self, eid: str, aid: str, status: str, detail: str, receipt: dict | None, result: str
    ) -> None:
        """The event changed hands while this delivery was still running (lease lost). Its real
        outcome does not become the state, which the owner reconciles, but it is kept beside it."""
        parts = [f'late outcome: {status}' + (f' ({detail[:300]})' if detail else '')]
        if receipt:
            parts.append(_dumps(receipt, 1500))
        if result:
            parts.append(str(result)[:1500])
        with self._txn() as db:
            db.execute(_SQL_LATE_DELIVERY, (' '.join(parts), eid, aid, eid))

    def attempts_of(self, eid: str) -> list:
        with self._view() as db:
            return _dicts(db.execute(_SQL_DELIVERY_ATTEMPTS, (eid,)))

    @staticmethod
    def summarize(rows: list) -> tuple:
        """(event status, next_at) derived from delivery rows; `queued` means some delivery
        still runs later. Dependencies count (spec 8.5): a delivery stuck behind one that waits
        for the owner makes the event wait instead of cycling through the queue, and one whose
        dependency failed is due now so it can be cancelled."""
        by_id = {r.get('action_id'): r for r in rows}
        # A delivery is never due before what it waits on, all the way down the chain; else a
        # dependent pending at 0 behind a retry 30 minutes out would requeue the event at once
        # and be claimed and settled in a loop, adding an attempt row every time.
        due = {r.get('action_id'): float(r.get('next_at') or 0) for r in rows}
        needs = {}
        for r in rows:
            raw = r.get('depends')
            links = _loads(raw, []) if isinstance(raw, str) else (raw or [])
            needs[r.get('action_id')] = [link.get('id') for link in links]

        def runnable(aid) -> bool:
            return (by_id.get(aid) or {}).get('status') in _RUNNABLE

        for _round in range(len(rows)):
            moved = False
            for aid, wanted in needs.items():
                for dep in wanted:
                    if runnable(dep) and due.get(dep, 0) > due[aid]:
                        due[aid], moved = due[dep], True
            if not moved:
                break
        # Being held spreads: waiting on a held delivery (behind an approval, a block or an
        # unknown outcome) holds you too, or the event would be requeued in a tight loop.
        held_ids = {
            r.get('action_id')
            for r in rows
            if r['status'] in _RUNNABLE and dep_state(r, by_id) == 'held'
        }
        for _round in range(len(rows)):
            more = {
                aid
                for aid, wanted in needs.items()
                if aid not in held_ids
                and runnable(aid)
                and any(dep in held_ids for dep in wanted)
                and dep_state(by_id[aid], by_id) != 'doomed'
            }
            if not more:
                break
            held_ids |= more
        held, timed = [], []
        for r in rows:
            if r['status'] in _RUNNABLE:
                if r.get('action_id') in held_ids:
                    held.append(r)
                    continue
                if dep_state(r, by_id) == 'wait':
                    r = dict(r, next_at=due[r.get('action_id')])
            timed.append(r)
        if not held:
            return _flat_status(timed)
        rest = [r for r in timed + held if r not in held]
        state, nxt = _flat_status(rest) if rest else ('waiting', 0.0)
        if state in ('done', 'silent', 'cancelled'):
            state, nxt = 'waiting', 0.0
        return state, nxt

    def settle(self, eid: str, fence: int, text_of, now: float | None = None) -> tuple:
        """Close a run over deliveries in one write: read them as they are now (an approval may
        have arrived), then requeue the event if something can still run, or write its final
        state. Returns (status, next_at), or ('', 0) when this worker lost the event."""
        now = _clock(now)
        with self._txn() as db:
            if not self._holds_lease(eid, fence):
                return '', 0.0
            rows = self._rows_of(eid, self._current_generation(eid))
            status, nxt = self.summarize(rows)
            if status == 'queued':
                db.execute(_SQL_SETTLE_REQUEUE, (max(nxt, now), eid))
                db.execute(
                    "UPDATE attempts SET ended_at=?, outcome='branch_retry' WHERE event_id=? AND fence=?",
                    (now, eid, fence),
                )
                return 'queued', nxt
            result, error = text_of(rows)
            final = (status, str(result or '')[:4000], str(error or '')[:2000], now, eid)
            db.execute(_SQL_SETTLE_FINAL, final)
            db.execute(_SQL_CLOSE_ATTEMPT, (now, status, str(error or '')[:500], eid, fence))
            return status, 0.0

    def approve(self, eid: str, aid: str, decision: str, now: float | None = None) -> tuple:
        """The owner approves or rejects one delivery that waits for approval. Approved, it runs
        on the next pass, where current permissions are checked again; rejected, it is
        cancelled. Returns (ok, error_code)."""
        if decision not in ('approve', 'reject'):
            return False, 'bad_decision'
        now = _clock(now)
        with self._txn() as db:
            row = db.execute('SELECT status, generation FROM events WHERE id=?', (eid,)).fetchone()
            if row is None:
                return False, 'not_found'
            gen = int(row['generation'])
            if decision == 'approve':
                answer = ('pending', now, 'approved by the owner', 0)
            else:
                answer = ('cancelled', 0, 'rejected by the owner', now)
            if db.execute(_SQL_ANSWER_APPROVAL, (*answer, eid, aid, gen)).rowcount != 1:
                return False, 'not_waiting'
            self._log_audit(now, decision, '', eid, aid)
            if row['status'] == 'queued':
                db.execute('UPDATE events SET next_at=? WHERE id=?', (now, eid))
            elif row['status'] != 'running':
                state, nxt = self.summarize(self._brief_rows(eid, gen))
                if state == 'queued':
                    db.execute(_SQL_WAKE_EVENT, (max(now, nxt), eid))
                else:
                    db.execute(
                        'UPDATE events SET status=?, finished_at=?, notified_at=? WHERE id=?',
                        (state, now, now, eid),
                    )
        return True, ''

    def recover(self, now: float | None = None) -> dict:
        """Handle lapsed leases (a worker died or hung). Per delivery: one dispatched but never
        finished turns `unknown` because it may have acted, unless it was retry-safe, which is
        sent again (spec 7: retry only when proven safe). Deliveries that never started send
        the event back to the queue. Returns counts."""
        now = _clock(now)
        requeued = unknown = 0
        with self._txn() as db:
            for ev in db.execute(_SQL_LAPSED, (now,)).fetchall():
                outcome = self._recover_one(db, ev, now)
                if outcome == 'lease_expired':
                    requeued += 1
                elif outcome == 'unknown':
                    unknown += 1
                db.execute(_SQL_CLOSE_LAPSED_ATTEMPT, (now, outcome, ev['id'], ev['fence']))
        return {'requeued': requeued, 'unknown': unknown}

    def _recover_one(self, db, ev, now: float) -> str:
        eid, gen = ev['id'], int(ev['generation'])
        if self._brief_rows(eid, gen):
            # A retry-safe delivery is resent within the usual limits (attempts, deadline), so a
            # worker that keeps crashing cannot resend it forever; past them it is unknown.
            db.execute(_SQL_RESEND_SAFE, (now, _RESEND_NOTE, eid, gen, SAFE_RESEND_MAX, now))
            db.execute(
                _SQL_MARK_UNKNOWN,
                (now, 'lease expired after dispatch: it may have acted', eid, gen),
            )
            db.execute(_SQL_LEASE_LOST, (now, eid, gen))
            final, nxt = self.summarize(self._brief_rows(eid, gen))
            if final != 'queued':
                note = (
                    'lease expired after dispatch: a delivery may have acted'
                    if final == 'unknown'
                    else ''
                )
                db.execute(_SQL_RECOVER_FINAL, (final, now, note, note, eid))
                return final
            if ev['dispatched_at'] or int(ev['tries']) < MAX_AUTO_TRIES:
                # tries goes back to 0 only when this attempt dispatched something: an event that
                # keeps killing the worker before any dispatch must hit MAX_AUTO_TRIES and stop.
                reset = 1 if ev['dispatched_at'] else 0
                db.execute(_SQL_RECOVER_REQUEUE, (max(now, nxt), reset, eid))
                return 'lease_expired'
            return self._bury(db, eid, now)
        if ev['dispatched_at']:
            db.execute(
                _SQL_RECOVER_UNKNOWN,
                (now, 'lease expired after dispatch: the run may have acted', eid),
            )
            return 'unknown'
        if int(ev['tries']) >= MAX_AUTO_TRIES:
            return self._bury(db, eid, now)
        db.execute(_SQL_RECOVER_RETURN, (now, eid))
        return 'lease_expired'

    def _bury(self, db, eid: str, now: float) -> str:
        db.execute(_SQL_BURY, (now, 'worker lost it before dispatch too many times', eid))
        self._free_business_key(eid)
        return 'dead'

    def has_claimable(self, now: float | None = None) -> bool:
        """Is there anything a worker could pick up right now, to triage or to run?"""
        now = _clock(now)
        with self._view() as db:
            ready = db.execute(_SQL_ANY_TO_TRIAGE, (now,)).fetchone() is not None
            if not ready:
                ready = db.execute(_SQL_CLAIMABLE + ' LIMIT 1', (now,)).fetchone() is not None
        return ready

    def _stamp_told(self, eid: str, fence: int | None, now: float) -> None:
        sql, params = 'UPDATE events SET notified_at=? WHERE id=?', [now, eid]
        if fence is not None:
            sql += ' AND fence=?'
            params.append(fence)
        self._db.execute(sql, params)

    def mark_notified(self, eid: str, fence: int | None = None, now: float | None = None) -> None:
        now = _clock(now)
        with self._txn():
            self._stamp_told(eid, fence, now)

    def unnotified(self, limit: int = 50) -> list:
        """Finished events whose notice was never queued (a crash between commit and notice)."""
        with self._view() as db:
            found = db.execute(_SQL_UNNOTIFIED, (limit,)).fetchall()
        return _dicts(found)

    # ---------------------------------------------------- notice outbox (spec 4.1 and 12)

    def notify_enqueue(
        self,
        dkey: str,
        kind: str,
        text: str,
        *,
        hook_id: str = '',
        event_id: str = '',
        chat_id: str = '',
        brain: str = '',
        web: str = '',
        viec: dict | None = None,
        mark_event: tuple | None = None,
        now: float | None = None,
    ) -> bool:
        """Queue a notice under its dedup key; enqueueing the same key again does nothing. With
        `mark_event` = (event_id, fence) the event is stamped as told in the same transaction,
        so a crash can neither lose the notice nor queue it twice. A failed notice is retried on
        its own, never the action. True when the notice is new."""
        now = _clock(now)
        row = {
            'dkey': dkey[:300],
            'hook_id': hook_id,
            'event_id': event_id,
            'kind': kind,
            'chat_id': chat_id,
            'brain': brain,
            'text': text[:8000],
            'web': (web or text)[:8000],
            'viec': _dumps(viec or {}, 2000),
            'created_at': now,
            'next_at': now,
        }
        with self._txn() as db:
            cur = _insert_row(db, 'notifications', row, 'INSERT OR IGNORE')
            if mark_event:
                target, fence = mark_event
                self._stamp_told(target, fence, now)
            return _hit(cur)

    def notify_due(self, now: float | None = None, limit: int = 50) -> list:
        now = _clock(now)
        sql = (
            "SELECT * FROM notifications WHERE status='pending' AND next_at<=? ORDER BY id LIMIT ?"
        )
        with self._view() as db:
            return _dicts(db.execute(sql, (now, limit)))

    def notify_result(self, nid: int, ok: bool, error: str = '', now: float | None = None) -> None:
        now = _clock(now)
        with self._txn() as db:
            if ok:
                db.execute(
                    "UPDATE notifications SET status='sent', sent_at=?, tries=tries+1 WHERE id=?",
                    (now, nid),
                )
            else:
                found = db.execute('SELECT tries FROM notifications WHERE id=?', (nid,)).fetchone()
                tries = NOTIFY_TRIES if found is None else int(found['tries']) + 1
                state = 'failed' if tries >= NOTIFY_TRIES else 'pending'
                backoff = min(30 * 2**tries, 3600)
                db.execute(
                    'UPDATE notifications SET status=?, tries=?, next_at=?, error=? WHERE id=?',
                    (state, tries, now + backoff, str(error)[:500], nid),
                )

    def notify_exists(self, dkey: str) -> bool:
        with self._view() as db:
            found = db.execute('SELECT 1 FROM notifications WHERE dkey=?', (dkey,)).fetchone()
        return found is not None

    def notifications(self, hook_id: str = '', event_id: str = '', limit: int = 50) -> list:
        params = (hook_id, hook_id, event_id, event_id, limit)
        with self._view() as db:
            return _dicts(db.execute(_SQL_NOTICES, params))

    # ----------------------------------------------- audit (spec 12: raw data access logged)

    def _log_audit(
        self, now: float, action: str, hook_id: str, event_id: str, detail: str = ''
    ) -> None:
        entry = {
            'at': now,
            'action': action,
            'hook_id': hook_id,
            'event_id': event_id,
            'detail': str(detail)[:500],
        }
        _insert_row(self._db, 'audit', entry)

    def audit(self, action: str, hook_id: str = '', event_id: str = '', detail: str = '') -> None:
        with self._txn():
            self._log_audit(time.time(), action, hook_id, event_id, detail)

    def audit_rows(self, hook_id: str = '', limit: int = 100) -> list:
        with self._view() as db:
            return _dicts(db.execute(_SQL_AUDIT_ROWS, (hook_id, hook_id, limit)))

    # -------------------------------------------------------------------- owner actions

    def retry(self, eid: str, now: float | None = None, window_s: float = 0.0) -> tuple:
        """The owner reruns an event (failed, unknown, dead or blocked) after reconciling it.
        Only deliveries that failed, are unknown or are blocked run again, with the same
        delivery ids and the same snapshot; a delivery that succeeded never repeats. Returns
        (ok, error_code)."""
        now = _clock(now)
        with self._txn() as db:
            row = db.execute(_SQL_RETRY_ROW, (eid,)).fetchone()
            if row is None:
                return False, 'not_found'
            if row['status'] not in ('failed', 'unknown', 'dead', 'blocked'):
                return False, 'not_retryable'
            if int(row['size'] or 0) > 0 and not int(row['blen'] or 0):
                # The body is gone (deleted by the owner or pruned by an older build). A rerun
                # would send nothing and look done, so it is refused rather than sent empty.
                return False, 'body_pruned'
            key_ref = row['biz_key']
            if key_ref and '/' in key_ref:
                scope, bkey = key_ref.rsplit('/', 1)
                holder = self._key_holder(row['brain'], scope, bkey, now)
                if holder is not None and holder['event_id'] != eid:
                    return False, 'key_taken'
                if holder is None:
                    expires = now + float(row['biz_ttl'] or 7 * 86400)
                    db.execute(
                        _SQL_PUT_BIZ_KEY,
                        (row['brain'], scope, bkey, eid, row['hook_id'], now, expires),
                    )
            gen = int(row['generation'])
            # A fresh retry window from now (else an event retried a day later had one try);
            # dependents cancelled only because a dependency failed run again as well.
            window = now + float(window_s or RETRY_WINDOW_S)
            db.execute(_SQL_RETRY_DELIVERIES, (window, eid, gen, DEP_CANCEL + '%'))
            # Never triaged (held at rollback while still `received`) means no delivery rows:
            # it goes back through the rules, filters and business key instead of running
            # every action unfiltered.
            untouched = db.execute(_SQL_NEVER_RAN, (eid, gen, eid)).fetchone() is None
            db.execute(_SQL_RETRY_EVENT, ('received' if untouched else 'queued', now, eid))
            self._log_audit(now, 'retry', row['hook_id'], eid)
        return True, ''

    def replay(
        self,
        eid: str,
        deliveries: list,
        now: float | None = None,
        revision: int = 0,
        bk: dict | None = None,
    ) -> tuple:
        """ "Process with the new configuration" (spec 7): a new generation of deliveries, with
        new delivery ids, planned by the caller from the hook's current revision once the owner
        has seen the simulation. The event keeps its business identity. Returns
        (ok, error_code)."""
        now = _clock(now)
        with self._txn() as db:
            row = db.execute(
                'SELECT status, generation, hook_id, brain, source FROM events WHERE id=?', (eid,)
            ).fetchone()
            if row is None:
                return False, 'not_found'
            if row['status'] in ('received', 'queued', 'running'):
                return False, 'busy'
            if bk:
                # Business dedup applies to a replay as well (spec 7). If another event holds
                # this order's key, the order ran there and this replay is refused, naming it.
                # Otherwise this event takes or refreshes the key, so the source's next copy is
                # a duplicate of it.
                scope = self.key_scope(row['hook_id'], bk, row['source'])
                holder = self._key_holder(row['brain'], scope, bk['hash'], now)
                if holder is not None and holder['event_id'] not in (eid, ''):
                    return False, f"key_taken:{holder['event_id']}"
                ttl = float(bk['ttl_s'])
                db.execute(
                    _SQL_PUT_BIZ_KEY,
                    (row['brain'], scope, bk['hash'], eid, row['hook_id'], now, now + ttl),
                )
                db.execute(
                    'UPDATE events SET biz_key=?, biz_ttl=? WHERE id=?',
                    (f"{scope}/{bk['hash']}", ttl, eid),
                )
            gen = int(row['generation']) + 1
            for item in deliveries:
                self._add_delivery(eid, gen, item)
            # The new generation runs under the revision it was planned from (the hook as it is
            # now); with the old snapshot the worker would cancel every changed action.
            planned_rev = int(revision or 0)
            db.execute(_SQL_REPLAY_EVENT, (gen, now, planned_rev, planned_rev, eid))
            self._log_audit(
                now,
                'replay',
                row['hook_id'],
                eid,
                f"generation {gen}, revision {revision or 'kept'}",
            )
        return True, ''

    def resolve(self, eid: str, outcome: str, note: str = '', now: float | None = None) -> tuple:
        """Reconcile an `unknown` event after checking the outside system: done means it
        happened, failed means it did not and may be retried. It also closes a `waiting` or
        `blocked` event the owner handled, and settles a receiver that only accepted the work:
        done counts it finished so its dependents run, failed cancels them."""
        if outcome not in ('done', 'failed'):
            return False, 'bad_outcome'
        now = _clock(now)
        done = outcome == 'done'
        with self._txn() as db:
            row = db.execute(
                'SELECT status, generation, hook_id FROM events WHERE id=?', (eid,)
            ).fetchone()
            if row is not None and row['status'] in ('failed', 'dead'):
                # Settling a failed event without resending (done: handled elsewhere; failed:
                # given up). It leaves the kept-body set, so normal retention applies and it no
                # longer counts toward the byte quota.
                gen = int(row['generation'])
                db.execute(
                    _SQL_SETTLE_FAILED_DELIVERIES,
                    (outcome, str(note or 'settled')[:900], eid, gen),
                )
                closed = 'done' if done else 'cancelled'
                db.execute(_SQL_OWNER_CLOSE, (closed, note, str(note)[:1000], now, now, eid))
                self._log_audit(now, 'settle:' + outcome, row['hook_id'], eid, note)
                return True, ''
            if row is None or row['status'] not in ('unknown', 'waiting', 'blocked'):
                return False, 'not_unknown'
            gen = int(row['generation'])
            verdict = 'completed' if done else 'failed'
            db.execute(
                _SQL_OWNER_RESOLVES, (verdict, note, 'owner: ' + str(note)[:900], now, eid, gen)
            )
            db.execute(_SQL_OWNER_DROPS_APPROVAL, (now, eid, gen))
            remaining = self._brief_rows(eid, gen)
            final, nxt = self.summarize(remaining) if remaining else (outcome, 0.0)
            self._log_audit(now, 'resolve:' + outcome, row['hook_id'], eid, note)
            if final == 'queued':
                db.execute(_SQL_OWNER_REQUEUE, (max(now, nxt), note, str(note)[:1000], eid))
            else:
                db.execute(_SQL_OWNER_CLOSE, (final, note, str(note)[:1000], now, now, eid))
        return True, ''

    def close_failed(self, hook_id: str, now: float | None = None) -> int:
        """Give up every failed, dead or quarantined event of a hook (cancelled, audited) without
        resending: the way out when kept failed bodies fill the hook's byte quota."""
        now = _clock(now)
        with self._txn() as db:
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM events WHERE hook_id=? AND status IN ('failed','dead','invalid')",
                    (hook_id,),
                )
            ]
            for chunk in _chunks(ids, 500):
                db.execute(
                    "UPDATE events SET status='cancelled', error='closed by the owner: ' || error,"
                    f' finished_at=?, notified_at=? WHERE id IN ({_marks(len(chunk))})',
                    [now, now, *chunk],
                )
            if ids:
                self._log_audit(now, 'close_failed', hook_id, '', f'{len(ids)} events')
        return len(ids)

    def delete_event(self, eid: str, now: float | None = None) -> tuple:
        """The owner deletes one event that is not in progress (spec 11 keeps a failed body until
        the owner settles or deletes it). When nothing of it can have acted, its delivery key
        goes too, so the source's resend is received again, and its business key is released.
        Audited. Returns (ok, error_code)."""
        now = _clock(now)
        with self._txn() as db:
            row = db.execute('SELECT status, hook_id FROM events WHERE id=?', (eid,)).fetchone()
            if row is None:
                return False, 'not_found'
            if row['status'] not in ('failed', 'dead', 'invalid'):
                # Finished or ignored events keep their key (a provider resend stays a
                # duplicate) and open ones are in progress: only failed, dead and quarantined
                # events can be deleted by hand.
                return False, 'not_deletable'
            has_rows = db.execute(
                'SELECT 1 FROM deliveries WHERE event_id=? LIMIT 1', (eid,)
            ).fetchone()
            if has_rows:
                # Possibly acted: a delivery that succeeded or is unclear, an attempt flagged as
                # possibly acting, or a dispatched delivery with no attempt rows (moved from an
                # older store). Only certain no-effect attempts (a 4xx, a block) free the order.
                acted = db.execute(_SQL_MAY_HAVE_ACTED, (eid, eid, eid)).fetchone() is not None
            else:
                acted = self._dispatched_ever(eid)  # an older build's event, no delivery rows
            if not acted:
                db.execute('DELETE FROM dedup WHERE event_id=?', (eid,))
                db.execute('DELETE FROM biz_keys WHERE event_id=?', (eid,))
            # Otherwise the keys outlive the event, as after retention, so the source's resend
            # is a duplicate and nothing that succeeded runs twice; they expire by themselves.
            db.execute("DELETE FROM notifications WHERE event_id=? AND status='pending'", (eid,))
            self._purge_events([eid])
            self._log_audit(now, 'delete_event', row['hook_id'], eid, row['status'])
        return True, ''

    def expire(self, hid: str, max_age_s: float, now: float | None = None) -> int:
        """Business expiry (spec 11), only where the hook configures it: an event of this hook
        that has not run within `max_age_s` is not sent days late. It goes dead with the
        reason, audited, and the owner is told."""
        now = _clock(now)
        why = f"expired: not run within {int(max_age_s // 3600)} h (the hook's expiry)"
        with self._txn() as db:
            ids = [r[0] for r in db.execute(_SQL_EXPIRABLE, (hid, now - max_age_s))]
            for eid in ids:
                db.execute(
                    "UPDATE events SET status='dead', finished_at=?, notified_at=0, error=? WHERE id=?",
                    (now, why, eid),
                )
                self._free_business_key(eid)
                self._log_audit(now, 'expired', hid, eid)
        return len(ids)

    # ----------------------------------------------------------------------------- reading

    def get(self, eid: str, with_body: bool = False) -> dict | None:
        with self._view() as db:
            found = db.execute('SELECT * FROM events WHERE id=?', (eid,)).fetchone()
            if found is None:
                return None
            ev = dict(found)
            gen = int(ev.get('generation') or 1)
            ev['attempts'] = _dicts(db.execute(_SQL_EVENT_ATTEMPTS, (eid,)).fetchall())
            ev['branches'] = [
                _delivery_view(b) for b in db.execute(_SQL_EVENT_DELIVERIES, (eid, gen))
            ]
            older = db.execute(_SQL_OLDER_GENERATIONS, (eid, gen)).fetchone()[0]
            ev['older_generations'] = int(older)
            ev['receipts'] = _dicts(
                db.execute(
                    'SELECT at, result, source FROM receipts WHERE event_id=? ORDER BY id LIMIT 50',
                    (eid,),
                )
            )
            ev['delivery_attempts'] = _dicts(
                db.execute(_SQL_DELIVERY_ATTEMPTS + ' LIMIT 200', (eid,))
            )
            ev['notices'] = _dicts(db.execute(_SQL_EVENT_NOTICES, (eid,)))
        if not with_body:
            ev.pop('body', None)
        for column in ('trace', 'fields', 'headers'):
            ev[column] = _loads(ev.get(column), {})
        ev['reasons'] = _loads(ev.get('reasons'), [])
        ev['state'] = spec_event_state(ev['status'], ev['branches'])
        return ev

    def page(
        self,
        hook_id: str = '',
        status: str = '',
        limit: int = 20,
        before: str = '',
        ran_only: bool = False,
        since: float = 0.0,
        until: float = 0.0,
        q: str = '',
        hooks: list | None = None,
    ) -> dict:
        """Newest first with keyset paging: `before` is the previous page's `next` cursor.
        Filters: one hook or a list of them (one brain's), statuses, `ran_only` (drop the
        ignored), a received time range, and `q` (exact correlation id, delivery key or event
        id)."""
        limit = max(1, min(int(limit or 20), 100))
        where: list = []
        args: list = []
        if ran_only:
            where.append("status NOT IN ('filtered','invalid','duplicate')")
        if hook_id:
            where.append('hook_id=?')
            args.append(hook_id)
        elif hooks is not None:
            listed = _marks(len(hooks)) or "''"
            where.append(f'hook_id IN ({listed})')
            args.extend(hooks)
        if status:
            wanted = [x for x in str(status).split(',') if x][:16]
            where.append(f'status IN ({_marks(len(wanted))})')
            args.extend(wanted)
        if since:
            where.append('received_at>=?')
            args.append(float(since))
        if until:
            where.append('received_at<?')
            args.append(float(until))
        if q:
            needle = str(q).strip()[:200]
            where.append('(correlation=? OR id=? OR idem_key IN (?, ?, ?) OR provider_id=?)')
            args.extend([needle, needle, 'h:' + needle, 'p:' + needle, needle, needle])
        if before:
            try:
                stamp, last_id = before.split('|', 1)
                where.append('(received_at<? OR (received_at=? AND id<?))')
                args.extend([float(stamp), float(stamp), last_id])
            except ValueError:
                pass
        clause = ' WHERE ' + ' AND '.join(where) if where else ''
        sql = (
            f'SELECT {_PAGE_COLUMNS} FROM events{clause} ORDER BY received_at DESC, id DESC LIMIT ?'
        )
        with self._view() as db:
            rows = _dicts(db.execute(sql, [*args, limit + 1]).fetchall())
            for item in rows[:limit]:
                states = _dicts(
                    db.execute(
                        'SELECT action_id, status FROM deliveries WHERE event_id=? AND generation=?',
                        (item['id'], item['generation']),
                    )
                )
                item['deliveries'] = [
                    {'action_id': b['action_id'], 'state': spec_delivery_state(b['status'])}
                    for b in states
                ]
                item['state'] = spec_event_state(item['status'], states)
                item['reasons'] = _loads(item['reasons'], [])
        has_more = len(rows) > limit
        rows = rows[:limit]
        cursor = f"{rows[-1]['received_at']}|{rows[-1]['id']}" if has_more and rows else ''
        return {'items': rows, 'next': cursor}

    def biz_key_holder(self, brain: str, scope: str, bkey: str, now: float | None = None) -> str:
        """Read only: the event holding this business key as ingest and replay would judge it
        (past its TTL a key still holds while its event has not run), or ''."""
        now = _clock(now)
        with self._view():
            holder = self._key_holder(brain, scope, bkey, now)
        return '' if holder is None else str(holder['event_id'])

    def biz_key_lookup(
        self, brain: str, scope: str, bkey: str, now: float | None = None
    ) -> dict | None:
        """Read only, for the simulation: the live event holding this business key, or None."""
        now = _clock(now)
        sql = """SELECT event_id, hook_id, created_at, expires_at FROM biz_keys
            WHERE brain=? AND scope=? AND bkey=? AND expires_at>?"""
        with self._view() as db:
            found = db.execute(sql, (brain, scope, bkey, now)).fetchone()
        return None if found is None else dict(found)

    def counts(self, hook_id: str) -> dict:
        sql = 'SELECT status, COUNT(*) AS n FROM events WHERE hook_id=? GROUP BY status'
        with self._view() as db:
            found = db.execute(sql, (hook_id,)).fetchall()
        return _tally_rows(found)

    def health(self, hook_id: str = '', now: float | None = None, window: float = 86400) -> dict:
        """Health per spec 12: received, matched, ignored and duplicate counts, backlog, age of
        the oldest open event, processing latency, retry, dead and unknown, AI calls, errors by
        target, SQL busy, database and WAL size."""
        now = _clock(now)
        since = now - window
        scope, base = ('hook_id=? AND ', (hook_id,)) if hook_id else ('', ())
        joined = 'e.' + scope if scope else ''
        windowed = base + (since,)
        with self._view() as db:
            by = _tally_rows(
                db.execute(
                    f'SELECT status, COUNT(*) AS n FROM events WHERE {scope}received_at>? GROUP BY status',
                    windowed,
                )
            )
            open_n, oldest = db.execute(
                f'SELECT COUNT(*), MIN(received_at) FROM events WHERE {scope}status IN'
                " ('received','queued','running','unknown','waiting','blocked')",
                base,
            ).fetchone()
            latencies = [
                r[0]
                for r in db.execute(
                    f'SELECT finished_at-received_at FROM events WHERE {scope}finished_at>? AND'
                    " status IN ('done','silent','failed','waiting','unknown','blocked','cancelled')"
                    ' ORDER BY finished_at DESC LIMIT 500',
                    windowed,
                )
            ]
            dups = db.execute(
                f"SELECT COUNT(*) FROM receipts WHERE {scope}at>? AND result='duplicate'", windowed
            ).fetchone()[0]
            per_delivery = _tally_rows(
                db.execute(
                    'SELECT d.status, COUNT(*) AS n FROM deliveries d JOIN events e ON'
                    f' e.id=d.event_id AND d.generation=e.generation WHERE {joined}e.received_at>?'
                    ' GROUP BY d.status',
                    windowed,
                )
            )
            errors = _dicts(
                db.execute(
                    'SELECT d.action_id, d.kind, COUNT(*) AS n FROM deliveries d JOIN events e ON'
                    f' e.id=d.event_id AND d.generation=e.generation WHERE {joined}e.received_at>?'
                    " AND d.status IN ('failed','unknown','blocked') GROUP BY d.action_id, d.kind"
                    ' ORDER BY n DESC LIMIT 20',
                    windowed,
                )
            )
            ai_calls = db.execute(
                f'SELECT COUNT(*) FROM ai_runs WHERE {scope}at>?', windowed
            ).fetchone()[0]
        latencies.sort()

        def percentile(p: float):
            if not latencies:
                return None
            return round(latencies[min(len(latencies) - 1, int(len(latencies) * p))], 3)

        ignored = by.get('filtered', 0) + by.get('duplicate', 0)
        received = sum(by.values())
        quarantined = by.get('invalid', 0)
        report = {
            'window_s': window,
            'received': received,
            'ignored': ignored,
            'quarantined': quarantined,
            'matched': received - ignored - quarantined - by.get('received', 0),
            'duplicate_deliveries': int(dups),
            'duplicate_business': by.get('duplicate', 0),
            'backlog': int(open_n or 0),
            'oldest_open_age_s': round(now - oldest, 1) if oldest else 0,
            'processing_p50_s': percentile(0.5),
            'processing_p95_s': percentile(0.95),
            'retry_wait': per_delivery.get('retry', 0),
            'dead': per_delivery.get('failed', 0) + by.get('dead', 0),
            'unknown': per_delivery.get('unknown', 0),
            'blocked': per_delivery.get('blocked', 0),
            'ai_calls': int(ai_calls),
            'errors_by_target': errors,
            'sql_busy': self.busy_count,
        }
        report.update(self.space_state())
        return report

    def last(self, hook_id: str) -> dict | None:
        sql = """SELECT status, finished_at, received_at FROM events WHERE hook_id=?
            ORDER BY received_at DESC, id DESC LIMIT 1"""
        with self._view() as db:
            found = db.execute(sql, (hook_id,)).fetchone()
        return None if found is None else dict(found)

    def forget_hook(self, hook_id: str) -> None:
        """Clean up after a deleted hook: its events will never run, and its keys, breakers and
        switches are dropped."""
        now = time.time()
        with self._txn() as db:
            queued = db.execute(
                "SELECT id FROM events WHERE hook_id=? AND status IN ('queued','received')",
                (hook_id,),
            ).fetchall()
            for (queued_id,) in queued:
                self._free_business_key(queued_id)
            # Cancelled rather than dead: nobody can retry them any more, and retention clears
            # cancelled events (a dead one waits for a retry a deleted hook can never get, so its
            # customer data would stay forever).
            db.execute(_SQL_FORGET_QUEUED, (now, now, hook_id))
            # Events waiting for the owner and the kept failed ones belong to a hook no view can
            # show any more: they are closed so retention removes them.
            db.execute(_SQL_FORGET_OPEN, (now, now, hook_id))
            db.execute('DELETE FROM breakers WHERE hook_id=?', (hook_id,))
            patterns = (
                f'digest_day:{hook_id}',
                f'digest_at:{hook_id}',
                f'digest_try:{hook_id}:%',
                f'inc:{hook_id}:%',
                f'inc:{hook_id}',
                f'qinc:{hook_id}',
            )
            db.execute(_SQL_FORGET_META, patterns)
            db.execute(_SQL_SET_META, (f'deleted:{hook_id}', str(now)))
            db.execute('DELETE FROM dedup WHERE hook_id=?', (hook_id,))
            db.execute('DELETE FROM hooks WHERE id=?', (hook_id,))

    def prune(self, now: float | None = None, keep_days: dict | None = None) -> int:
        """Retention. Settled events past KEEP_DAYS (or the hook's own setting) or beyond the
        per-hook row caps go; bodies of settled events go after BODY_KEEP_DAYS together with
        their mapped fields (customer data does not outlive the body); delivery keys go after
        DEDUP_KEEP_DAYS. Open events, unknown, waiting and blocked ones included, and failed or
        dead ones keep their body until the owner settles (Mark done, Retry) or deletes them
        (spec 11): a retry must send what was received, never an empty body."""
        now = _clock(now)
        fin = _SETTLED_SET
        with self._txn() as db:
            self._expire_approvals(db, now)
            ids = [
                r[0]
                for r in db.execute(
                    f'SELECT id FROM events WHERE (status IN {fin}) AND finished_at>0 AND finished_at<?',
                    (now - KEEP_DAYS * 86400,),
                )
            ]
            for hid_k, days in (keep_days or {}).items():
                span = max(1, min(int(days or KEEP_DAYS), KEEP_DAYS_MAX))
                if span < KEEP_DAYS:
                    ids += [
                        r[0]
                        for r in db.execute(
                            f'SELECT id FROM events WHERE hook_id=? AND (status IN {fin}) AND'
                            ' finished_at>0 AND finished_at<?',
                            (hid_k, now - span * 86400),
                        )
                    ]
            if keep_days:
                longer = {
                    h: max(1, min(int(d or KEEP_DAYS), KEEP_DAYS_MAX))
                    for h, d in keep_days.items()
                    if int(d or KEEP_DAYS) > KEEP_DAYS
                }
                ids = [i for i in ids if not self._has_longer_retention(i, longer, now)]
            caps = (
                (_RAN, KEEP_PER_HOOK),
                ("('filtered','duplicate')", KEEP_IGNORED_PER_HOOK),
                ("('invalid')", KEEP_IGNORED_PER_HOOK),
            )
            for (hid,) in db.execute('SELECT DISTINCT hook_id FROM events').fetchall():
                for group, keep in caps:
                    ids += [
                        r[0]
                        for r in db.execute(
                            f'SELECT id FROM events WHERE hook_id=? AND status IN {group}'
                            ' ORDER BY received_at DESC LIMIT -1 OFFSET ?',
                            (hid, keep),
                        )
                    ]
            ids = list(dict.fromkeys(ids))
            if ids:
                pinned = {
                    r[0]
                    for r in db.execute(
                        'SELECT e.id FROM events e JOIN biz_keys b ON b.event_id=e.id'
                        " WHERE e.status IN ('failed','dead') AND b.expires_at>?",
                        (now,),
                    )
                }
                ids = [x for x in ids if x not in pinned]
            if ids:
                recent: set = set()
                for chunk in _chunks(ids, 500):
                    recent |= {
                        r[0]
                        for r in db.execute(
                            f'SELECT id FROM events WHERE id IN ({_marks(len(chunk))}) AND'
                            " received_at>? AND status NOT IN ('filtered','duplicate')",
                            [*chunk, now - RECENT_KEEP_S],
                        )
                    }
                ids = [x for x in ids if x not in recent]
        # Small transactions: one long delete would hold the store lock and stall every intake.
        for chunk in _chunks(ids, 200):
            with self._txn() as db:
                # Checked again inside the delete: an event replayed meanwhile is open again.
                still = [
                    r[0]
                    for r in db.execute(
                        f'SELECT id FROM events WHERE id IN ({_marks(len(chunk))}) AND (status IN {fin})',
                        chunk,
                    )
                ]
                self._purge_events(still)
        old_keys = now - DEDUP_KEEP_DAYS * 86400
        month = now - KEEP_DAYS * 86400
        year = now - KEEP_DAYS_MAX * 86400
        cleanup = (
            ('DELETE FROM dedup WHERE created_at<?', old_keys),
            ('DELETE FROM ai_runs WHERE at<?', now - 3 * 86400),
            ("DELETE FROM receipts WHERE at<? AND result='duplicate'", month),
            ("DELETE FROM notifications WHERE status IN ('sent','failed') AND created_at<?", month),
            ('DELETE FROM audit WHERE at<?', year),
            (
                'DELETE FROM hook_revisions WHERE at<? AND (hook_id, revision) NOT IN'
                ' (SELECT id, revision FROM hooks) AND (hook_id, revision) NOT IN'
                ' (SELECT hook_id, hook_rev FROM events)',
                year,
            ),
            (
                'DELETE FROM biz_keys WHERE expires_at<=? AND event_id NOT IN'
                " (SELECT id FROM events WHERE status IN ('received','queued','running'))",
                now,
            ),
            # A quarantined event keeps its body for its whole retention so the owner, once
            # told, can fix the rules and process it again; the per-hook cap bounds that.
            (
                f"UPDATE events SET body=x'', fields='{{}}' WHERE (status IN {fin})"
                " AND status<>'invalid' AND finished_at>0 AND finished_at<? AND length(body)>0",
                now - BODY_KEEP_DAYS * 86400,
            ),
        )
        with self._txn() as db:
            for sql, cutoff in cleanup:
                db.execute(sql, (cutoff,))
        self.checkpoint()
        return len(ids)

    @staticmethod
    def _expire_approvals(db, now: float) -> None:
        """Waiting events nobody answered within APPROVAL_TTL_DAYS fail."""
        stale = [
            r[0]
            for r in db.execute(
                "SELECT id FROM events WHERE status='waiting' AND finished_at>0 AND finished_at<?",
                (now - APPROVAL_TTL_DAYS * 86400,),
            )
        ]
        expired_error = f'expired: nobody answered in {APPROVAL_TTL_DAYS} days'
        for sid in stale:
            db.execute(
                "UPDATE deliveries SET status='cancelled', detail='approval expired: nobody answered',"
                " finished_at=? WHERE event_id=? AND status='approval'",
                (now, sid),
            )
            db.execute(
                "UPDATE deliveries SET status='failed', detail='no answer from the owner',"
                " finished_at=? WHERE event_id=? AND status='waiting'",
                (now, sid),
            )
            db.execute(
                "UPDATE events SET status='failed', error=?, finished_at=?, notified_at=? WHERE id=?",
                (expired_error, now, now, sid),
            )

    def _has_longer_retention(self, eid: str, longer: dict, now: float) -> bool:
        if not longer:
            return False
        found = self._db.execute(
            'SELECT hook_id, finished_at FROM events WHERE id=?', (eid,)
        ).fetchone()
        if found is None or found['hook_id'] not in longer:
            return False
        return found['finished_at'] >= now - longer[found['hook_id']] * 86400

    # ------------------------------------------------- breakers, AI budget, meta, export

    def breaker_open_until(self, hook_id: str, action_id: str, now: float | None = None) -> float:
        now = _clock(now)
        sql = 'SELECT open_until FROM breakers WHERE hook_id=? AND action_id=?'
        with self._view() as db:
            found = db.execute(sql, (hook_id, action_id)).fetchone()
        until = float(found['open_until']) if found else 0.0
        return until if until > now else 0.0

    def breaker_record(
        self, hook_id: str, action_id: str, ok: bool, now: float | None = None
    ) -> str:
        """Record one outcome for a target. Returns 'opened' when this failure tripped the
        breaker, 'closed' when a success reset an open or failing one, otherwise ''."""
        now = _clock(now)
        with self._txn() as db:
            found = db.execute(
                'SELECT fails, open_until, opens FROM breakers WHERE hook_id=? AND action_id=?',
                (hook_id, action_id),
            ).fetchone()
            fails = int(found['fails']) if found else 0
            opens = int(found['opens']) if found else 0
            until = float(found['open_until']) if found else 0.0
            if ok:
                if not (found and (fails or until)):
                    return ''
                db.execute(
                    'UPDATE breakers SET fails=0, open_until=0, opens=0, updated_at=?'
                    ' WHERE hook_id=? AND action_id=?',
                    (now, hook_id, action_id),
                )
                return 'closed'
            fails += 1
            verdict = ''
            if fails >= BREAKER_FAILS:
                until = now + min(BREAKER_COOLDOWN_S * (2**opens), BREAKER_MAX_S)
                opens += 1
                # Half open once the cooldown ends: a single further failure trips it again.
                fails = BREAKER_FAILS - 1
                verdict = 'opened'
            db.execute(_SQL_PUT_BREAKER, (hook_id, action_id, fails, until, opens, now))
            return verdict

    def breaker_reset(self, hook_id: str, action_id: str = '') -> None:
        sql, params = 'DELETE FROM breakers WHERE hook_id=?', [hook_id]
        if action_id:
            sql += ' AND action_id=?'
            params.append(action_id)
        with self._txn() as db:
            db.execute(sql, params)

    def breakers(self, hook_id: str, now: float | None = None) -> list:
        now = _clock(now)
        sql = """SELECT action_id, fails, open_until, opens FROM breakers
            WHERE hook_id=? AND (open_until>? OR fails>0)"""
        with self._view() as db:
            return _dicts(db.execute(sql, (hook_id, now)))

    def ai_runs_since(self, hook_id: str, since: float) -> int:
        """AI dispatches of this hook since `since`; an empty hook_id counts every hook (the
        global ceiling)."""
        if hook_id:
            sql, params = 'SELECT COUNT(*) FROM ai_runs WHERE hook_id=? AND at>=?', (hook_id, since)
        else:
            sql, params = 'SELECT COUNT(*) FROM ai_runs WHERE at>=?', (since,)
        with self._view() as db:
            total = db.execute(sql, params).fetchone()[0]
        return int(total)

    def ai_oldest_since(self, hook_id: str, since: float) -> float:
        sql = "SELECT MIN(at) FROM ai_runs WHERE (?='' OR hook_id=?) AND at>=?"
        with self._view() as db:
            oldest = db.execute(sql, (hook_id, hook_id, since)).fetchone()[0]
        return float(oldest or 0)

    def ai_record(self, hook_id: str, event_id: str, now: float | None = None) -> None:
        """A model call made outside a delivery (incident triage, when the hook allows it); it
        goes into the same ledger."""
        stamp = _clock(now)
        with self._txn() as db:
            _insert_row(db, 'ai_runs', {'hook_id': hook_id, 'event_id': event_id, 'at': stamp})

    def meta_get(self, k: str) -> str:
        with self._view() as db:
            found = db.execute('SELECT v FROM meta WHERE k=?', (k,)).fetchone()
        return '' if found is None else found['v']

    def meta_set(self, k: str, v: str) -> None:
        with self._txn() as db:
            db.execute(_SQL_SET_META, (k, str(v)))

    def meta_prefix(self, prefix: str) -> list:
        pattern = prefix.replace('_', '\\_') + '%'
        with self._view() as db:
            found = db.execute("SELECT k, v FROM meta WHERE k LIKE ? ESCAPE '\\'", (pattern,))
            return [(r['k'], r['v']) for r in found]

    def meta_del(self, k: str) -> None:
        with self._txn() as db:
            db.execute('DELETE FROM meta WHERE k=?', (k,))

    def finished_counts(self, hook_id: str, since: float, until: float) -> dict:
        sql = """SELECT status, COUNT(*) AS n FROM events
            WHERE hook_id=? AND finished_at>=? AND finished_at<? GROUP BY status"""
        with self._view() as db:
            totals = _tally_rows(db.execute(sql, (hook_id, since, until)).fetchall())
            partial = db.execute(_SQL_PARTIAL_FAILED, (hook_id, since, until)).fetchone()[0]
        totals['partial_failed'] = int(partial)
        return totals

    def export_rows(
        self,
        hook_id: str = '',
        since: float = 0.0,
        until: float = 0.0,
        with_body: bool = False,
        batch: int = 200,
        hooks: list | None = None,
    ):
        """Yield the events of a hook, of a list of hooks, or of all hooks, oldest first, in
        batches keyed on (received_at, id). Bodies only on request; hook configuration never."""
        last_ts, last_id = float(since or 0), ''
        until = float(until or 0) or 1e18
        if not hook_id and hooks is not None:
            listed = _marks(len(hooks)) or "''"
            cond, scope_args = f'hook_id IN ({listed})', list(hooks)
        else:
            cond, scope_args = "(?='' OR hook_id=?)", [hook_id, hook_id]
        columns = _EXPORT_COLUMNS + (', body, content_type' if with_body else '')
        sql = (
            f'SELECT {columns} FROM events WHERE {cond} AND received_at<? AND (received_at>?'
            ' OR (received_at=? AND id>?)) ORDER BY received_at, id LIMIT ?'
        )
        history_sql = """SELECT action_id, kind, generation, status, tries, delivery_id, detail
            FROM deliveries WHERE event_id=? ORDER BY generation, rowid"""
        while True:
            with self._view() as db:
                params = [*scope_args, until, last_ts, last_ts, last_id, batch]
                chunk = _dicts(db.execute(sql, params).fetchall())
                for item in chunk:
                    history = _dicts(db.execute(history_sql, (item['id'],)))
                    for b in history:
                        b['state'] = spec_delivery_state(b['status'])
                    item['branches'] = history
                    current = [b for b in history if b['generation'] == item['generation']]
                    item['state'] = spec_event_state(item['status'], current)
            if not chunk:
                return
            yield from chunk
            last_ts, last_id = chunk[-1]['received_at'], chunk[-1]['id']

    def open_events(self) -> list:
        """Unsettled events, for the rollback tool: what an older build would have to take over."""
        sql = """SELECT id, hook_id, status, received_at, generation, error FROM events
            WHERE status IN ('received','queued','running','unknown','waiting','blocked')
            ORDER BY received_at"""
        with self._view() as db:
            return _dicts(db.execute(sql))

    def live_leases(self, now: float | None = None) -> int:
        now = _clock(now)
        sql = "SELECT COUNT(*) FROM events WHERE status='running' AND lease_until>?"
        with self._view() as db:
            total = db.execute(sql, (now,)).fetchone()[0]
        return int(total)
