"""Ring the bell when the GitHub brain sync fails again and again.

A broken sync used to surface only as a status line on the Self-learning page, so a backup that
had quietly stopped could stay unnoticed for weeks. `main._do_backup` now passes every outcome to
`record`, which keeps a run of consecutive failures in the backup settings. From the second
failure in a row it files a single bell notice per day carrying the error and what to do next.
A successful sync clears the run and marks that notice read so the bell goes quiet; a sync that
bumped into another one already running counts as neither.

A lone failure stays silent because a dropped connection usually heals on the next round."""

import sys
import time

import localefmt

ALERT_AFTER = 2  # consecutive failures before the owner is told
ERROR_CHARS = 300


def _notice_key(day: str) -> str:
    return 'backup-failing:' + day


def _notice_body(streak: int, error: str) -> str:
    vietnamese = (
        f'Đồng bộ brain với GitHub đã lỗi {streak} lần liên tiếp, '
        'bản sao lưu đang không được cập nhật. '
        f'Lỗi gần nhất: {error}\n'
        'Mở trang Tự học, khung Đồng bộ brain với GitHub, để xem và bấm Đồng bộ ngay.'
    )
    english = (
        f'Syncing brains with GitHub failed {streak} times in a row, '
        'so the backup is not being updated. '
        f'Last error: {error}\n'
        'Open the Self-learning page, Sync brains with GitHub box, to check and click Sync now.'
    )
    return localefmt.chu(vietnamese, english)


def _apply(settings: dict, outcome: dict, bell, day: str) -> dict | None:
    """Update the counters; return the bell notice when one is filed, else None."""
    if outcome.get('busy'):
        # A manual "Sync now" overlapping a long scheduled run: the lock was taken, nothing failed.
        return None
    if outcome.get('ok'):
        settings['fail_streak'] = 0
        # This key belongs to the notice really filed, possibly on an earlier day.
        earlier = str(settings.pop('alert_key', '') or '')
        if earlier:
            bell.read_by_dedup(earlier)
        return None
    run = 1 + int(settings.get('fail_streak') or 0)
    settings['fail_streak'] = run
    if run < ALERT_AFTER:
        return None
    message = str(outcome.get('error') or '').strip()[:ERROR_CHARS]
    key = _notice_key(day)
    settings['alert_key'] = key
    return bell.add(
        _notice_body(run, message),
        kind='system',
        source='backup',
        level='important',
        title=localefmt.chu('Sao lưu GitHub đang lỗi', 'GitHub backup is failing'),
        dedup=key,
    )


def record(backup_cfg: dict, result: dict, *, inbox=None, today: str = '') -> dict:
    """Fold one sync `result` into `backup_cfg` (the settings' `backup` section, changed in place).

    Files a bell notice once failures repeat and returns it, otherwise {}. Errors are logged,
    never raised."""
    bell = inbox
    if bell is None:
        import inbox as default_bell

        bell = default_bell
    day = today or time.strftime('%Y-%m-%d')
    notice = {}
    try:
        filed = _apply(backup_cfg, result, bell, day)
    except Exception as exc:  # noqa: BLE001
        print(f'[backup alert] {type(exc).__name__}: {exc}', file=sys.stderr)
    else:
        if filed is not None:
            notice = filed
    return notice
