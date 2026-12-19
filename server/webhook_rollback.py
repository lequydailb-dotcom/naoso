"""Get the webhook platform ready to run on an older Naota build again (spec section 13).

    python server/webhook_rollback.py --state-dir <STATE_DIR> [--check] [--force]

Newer builds keep hooks in `webhook_events.sqlite3` and move `webhooks.json` out of the way, so
an older build started by accident finds no stale hook list to run next to the new store. A
deliberate rollback therefore runs this tool FIRST, with the server stopped. It:

  1. refuses while a worker still holds a live lease (a server is running), unless --force;
  2. copies the store with SQLite's backup API to `webhook_events.backup-<time>.sqlite3` (600);
  3. exports every unsettled event (received, queued, running, unknown, waiting, blocked) with
     body and deliveries to `webhook_rollback-<time>/backlog.jsonl` (600); the older build cannot
     run them, so the owner reconciles them from that file;
  4. writes a `webhooks.json` in the older format (id, name, brain, chat, token hash, target,
     workflow, text, level, enabled, recent delivery keys). Hooks that rely on features the old
     build lacks (non-AI actions, rules, provider signatures...) are written SWITCHED OFF, so the
     old build never runs something other than what was configured;
  5. remembers each hook's own enabled/paused switches and which hooks it forced off, then clears
     the migration marker. The next upgrade re-imports that file (keeping changes made meanwhile),
     restores each hook's switches, and stops receiving on hooks the old build deleted;
  6. parks every exported event as unknown, so a later upgrade never runs it next to a manual
     resend;
  7. writes `report.txt` listing what will not run on the older build.

Paused hooks are written switched off too: the older build cannot store events without running
them.

`--check` writes nothing and only prints the report. The store stays where it is (the next
upgrade uses it) and nothing is deleted. Rolling back the binary does not undo what actions
already did elsewhere: reconcile receipts first.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import webhook_store  # noqa: E402

# Hook fields an older build understands, copied as they are when present.
LEGACY_FIELDS = (
    'id',
    'name',
    'brain',
    'chat_id',
    'enabled',
    'token_hash',
    'target',
    'workflow',
    'text',
    'level',
    'created_at',
    'count',
    'last_at',
    'last_status',
    'history',
)

_KEPT_DELIVERY_KEYS = 50
_LISTED_EVENTS = 200
_AI_PLAIN_FIELDS = ('id', 'kind')


def _write_owner_only(path: Path, text: str) -> None:
    """Write `text` to `path`, readable by the owner only (mode 600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, 'w', encoding='utf-8') as out:
        out.write(text)
    os.chmod(path, 0o600)


def _is_blank(value) -> bool:
    if value is None or value is False:
        return True
    return isinstance(value, (str, dict, list)) and not value


def _ai_extras(action: dict) -> list:
    """Settings on an AI action beyond the bare task (approval, `when`, ordering, retries...)."""
    return sorted(
        field
        for field, value in action.items()
        if field not in _AI_PLAIN_FIELDS and not _is_blank(value)
    )


def _unsupported(hook: dict) -> list:
    """Reasons this hook cannot run on the older build exactly as configured."""
    reasons = []
    actions = hook.get('actions') or []
    foreign = [action for action in actions if action.get('kind') != 'ai']
    if foreign:
        listed = ', '.join(f'{action["id"]} ({action["kind"]})' for action in foreign)
        reasons.append(f'actions {listed}')
    # The old build runs the hook's task on every event, unconditionally and without approval,
    # so an AI action carrying anything more cannot keep its meaning there.
    for action in actions:
        extras = _ai_extras(action) if action.get('kind') == 'ai' else []
        if extras:
            reasons.append(f'AI action {action.get("id")} with {", ".join(extras)}')
    if hook.get('rules'):
        reasons.append('rules (filter, mapping, business keys)')
    provider = (hook.get('verify') or {}).get('provider')
    if provider not in (None, '', 'none'):
        reasons.append(f'signature check {hook["verify"]["provider"]}')
    header = hook.get('token_header')
    if header and str(header).lower() != 'x-naota-token':
        reasons.append(f'token header {header}')
    if hook.get('target') not in ('task', 'workflow'):
        reasons.append('no task or workflow of its own')
    if hook.get('paused'):
        reasons.append('processing paused (the older build has no pause)')
    return reasons


def legacy_hook(h: dict, keys: list) -> tuple:
    """Return (the hook in the older build's format, reasons it cannot run there as configured)."""
    reasons = _unsupported(h)
    legacy = {}
    for field in LEGACY_FIELDS:
        if h.get(field) is not None:
            legacy[field] = h.get(field)
    legacy['count'] = int(h.get('count') or 0)
    legacy['seen_keys'] = keys[-_KEPT_DELIVERY_KEYS:]
    if reasons:
        legacy['enabled'] = False
    return legacy, reasons


def _delivery_keys(store, hook_id: str) -> list:
    """Idempotency keys the hook has already seen, oldest first, without their 'h:' prefix."""
    cursor = store._db.execute(
        "SELECT idem_key FROM dedup WHERE hook_id=? AND idem_key LIKE 'h:%' ORDER BY created_at",
        (hook_id,),
    )
    return [row[0][len('h:') :] for row in cursor]


def _clock(ts: float) -> str:
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))


def _compose_report(now: float, hooks: list, forced_off: dict, unsettled: list) -> str:
    out = [
        f'Webhook rollback report ({_clock(now)})',
        '',
        f'Hooks: {len(hooks)}. Written switched off for the older build: {len(forced_off)}.',
    ]
    out.extend(
        f'  - {hook_id}: uses {"; ".join(reasons)}' for hook_id, reasons in forced_off.items()
    )
    out.append('')
    out.append(
        f'Events not settled: {len(unsettled)} (the older build has no event store and will not '
        'run them; reconcile them from backlog.jsonl).'
    )
    for event in unsettled[:_LISTED_EVENTS]:
        out.append(
            f'  - {event["id"]} hook {event["hook_id"]} {event["status"]} received '
            + _clock(event['received_at'])
        )
    out.append('')
    out.append(
        'These events are now held as unknown: after an upgrade they wait for Mark done or Retry, '
        'never run on their own.'
    )
    out.append(
        'Actions already done outside are not undone by a rollback: check receipts before resending.'
    )
    return '\n'.join(out) + '\n'


def _backlog_lines(store, unsettled: list) -> str:
    """One JSON line per unsettled event, its raw body turned into text."""
    rows = []
    for event in unsettled:
        full = store.get(event['id'], True)
        raw = bytes(full.pop('body', b'') or b'')
        full['body_text'] = raw.decode('utf-8', 'replace')
        rows.append(json.dumps(full, ensure_ascii=False, default=str))
    return '\n'.join(rows) + '\n' if rows else ''


def _refusal(store, now: float, force: bool) -> str:
    """Why the rollback must not go ahead, or '' when it may."""
    if force:
        return ''
    live = store.live_leases(now)
    if live:
        return (
            f'{live} event(s) are running under a live lease: stop the server first '
            '(or pass --force if it is certainly stopped)'
        )
    if store.meta_get('rolled_back_at') and not store.meta_get('hooks_migrated'):
        return (
            'a rollback was already prepared and no newer build has run since: running it again '
            'would overwrite webhooks.json and lose what the older build changed '
            '(pass --force if that file is not in use)'
        )
    return ''


def run(state_dir: Path, check: bool = False, force: bool = False, now: float = 0.0) -> dict:
    now = now or time.time()
    db_path = state_dir / 'webhook_events.sqlite3'
    if not db_path.exists():
        return {'ok': False, 'error': 'no webhook store in this state folder'}
    store = webhook_store.Store(db_path)
    try:
        return _prepare(store, state_dir, check, force, now)
    finally:
        store.close()


def _prepare(store, state_dir: Path, check: bool, force: bool, now: float) -> dict:
    refused = _refusal(store, now, force)
    if refused:
        return {'ok': False, 'error': refused}

    hooks = store.hooks_all()
    unsettled = store.open_events()
    legacy_hooks = []
    forced_off = {}
    for hook in hooks:
        converted, reasons = legacy_hook(hook, _delivery_keys(store, hook['id']))
        legacy_hooks.append(converted)
        if reasons:
            forced_off[hook['id']] = reasons

    stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(now))
    export_dir = state_dir / f'webhook_rollback-{stamp}'
    report = _compose_report(now, hooks, forced_off, unsettled)
    summary = {
        'hooks': len(hooks),
        'blocked': forced_off,
        'open_events': len(unsettled),
    }
    if check:
        return {'ok': True, 'check': True, 'report': report, **summary}

    backup = store.backup(state_dir / f'webhook_events.backup-{stamp}.sqlite3')
    _write_owner_only(export_dir / 'backlog.jsonl', _backlog_lines(store, unsettled))
    legacy_file = json.dumps({'hooks': legacy_hooks}, ensure_ascii=False, indent=1)
    _write_owner_only(state_dir / 'webhooks.json', legacy_file)
    switches = {
        'at': now,
        'hooks': [hook['id'] for hook in hooks],
        'forced_off': sorted(forced_off),
        'enabled': {hook['id']: bool(hook.get('enabled', True)) for hook in hooks},
        'paused': {hook['id']: bool(hook.get('paused')) for hook in hooks},
    }
    store.meta_set('rollback_state', json.dumps(switches))
    held = store.hold_for_rollback([event['id'] for event in unsettled], now)
    store.meta_del('hooks_migrated')
    store.meta_set('rolled_back_at', str(now))
    _write_owner_only(export_dir / 'report.txt', report)
    return {
        'ok': True,
        'backup': str(backup),
        'out_dir': str(export_dir),
        **summary,
        'held': held,
        'report': report,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Prepare a rollback of the Naota webhook platform to an older build.'
    )
    parser.add_argument('--state-dir', required=True)
    parser.add_argument('--check', action='store_true', help='only print what would happen')
    parser.add_argument(
        '--force',
        action='store_true',
        help='go on although a lease looks live (server certainly stopped)',
    )
    options = parser.parse_args(argv)
    outcome = run(Path(options.state_dir), check=options.check, force=options.force)
    if not outcome.get('ok'):
        print('refused:', outcome.get('error'), file=sys.stderr)
        return 2
    print(outcome['report'])
    if not options.check:
        print(f'backup: {outcome["backup"]}\nfiles: {outcome["out_dir"]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
