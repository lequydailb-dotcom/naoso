"""Times shown to a person use the timezone from Settings, not the server's clock.

    python tests/run.py owner_clock      (no network)

The owner got a security notice stamped "09/11 14:47", both in the bell and on
the "System notice" card in Naota Core, at a moment when Vietnam was at 21:47.
The VPS clock runs on UTC, and both texts were built with
`datetime.fromtimestamp(ts)` and no zone, so they showed server time. Settings
already holds the owner's timezone (`locale.tz`) for this purpose.

Covered here:
  1. `localefmt.format_ts` renders an epoch in the configured zone and tracks the setting when it changes.
  2. On a UTC server, the security alert and the Naota Core notice card show the owner's time.
  3. So do the webhook event prompt and the Naota Gate chat reader.
  4. Server code has no zone-less `fromtimestamp(x)` call left, other than inside an `except` fallback
     or on a line tagged "# server clock on purpose"."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import os
import sys
import tempfile
import time
from datetime import datetime, timezone

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-owner-clock-')
# Behave like a VPS whose process clock is UTC. Windows lacks tzset, but the
# checks still mean something there: the owner's zone is applied explicitly,
# only the "server sits on UTC" half goes unsimulated.
os.environ['TZ'] = 'UTC'
if hasattr(time, 'tzset'):
    time.tzset()
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import localefmt  # noqa: E402

failed_labels = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note)[:300] + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failed_labels.append(label)


owner_settings = {'tz': 'Asia/Ho_Chi_Minh'}
localefmt._cau_hinh = lambda: dict(owner_settings)

# 9 Nov 2026 14:47 UTC: 21:47 in Vietnam, 09:47 in New York (EST, summer time ended on 1 Nov).
EVENT_TS = datetime(2026, 11, 9, 14, 47, tzinfo=timezone.utc).timestamp()


def owner_time(value, fmt='%H:%M'):
    return localefmt.format_ts(value, fmt)


# ---- 1. format_ts itself ----
expect(
    "format_ts prints the owner's time, not UTC",
    owner_time(EVENT_TS, '%d/%m %H:%M') == '09/11 21:47',
    owner_time(EVENT_TS, '%d/%m %H:%M'),
)
owner_settings['tz'] = 'America/New_York'
expect(
    'it follows the timezone in Settings when it changes',
    owner_time(EVENT_TS) == '09:47',
    owner_time(EVENT_TS),
)
owner_settings['tz'] = 'Asia/Ho_Chi_Minh'
expect('a string timestamp works too', owner_time(str(EVENT_TS)) == '21:47')
expect(
    'an empty or broken value gives an empty string, never an exception',
    all(owner_time(bad) == '' for bad in (None, 'x', 1e30)),
)

# ---- 2. Security alert and the notice card in Naota Core ----
import main  # noqa: E402

login_event = {
    'event': 'login_new_network',
    'ts': EVENT_TS,
    'ip': '172.71.210.136',
    'ua': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1',
    'detail': 'password+2fa',
}
alert = main._security_alert_text(login_event)
expect(
    "security alert: the owner's time (21:47), not the server's (14:47)",
    '09/11 21:47' in alert and '14:47' not in alert,
    alert,
)
notice_item = {
    'id': 'n1',
    'ts': EVENT_TS,
    'title': '[Bảo mật] Đăng nhập',
    'body': 'chi tiết',
    'kind': 'system',
    'label': 'Thông báo hệ thống',
}
notice_card = main._cite_text('inbox', notice_item, 'brain')
expect(
    "notice card in Naota Core: the owner's date and time",
    '09/11/2026 21:47' in notice_card and '14:47' not in notice_card,
    notice_card,
)
news_item = {'id': 'release:1', 'published_at': '2026-11-09', 'title': 'v1', 'summary': 's'}
news_card = main._cite_text('news', news_item, 'brain')
expect('a news item keeps its published date as written', '2026-11-09' in news_card, news_card)

# ---- 3. Webhook prompt and the Naota Gate chat reader ----
import chat_bridge  # noqa: E402
import webhook_triggers  # noqa: E402

webhook_prompt = webhook_triggers.event_prompt({'name': 'Đơn mới'}, '{}', EVENT_TS)
expect(
    "webhook event prompt: the time it arrived on the owner's clock",
    'lúc 2026-11-09 21:47' in webhook_prompt,
    webhook_prompt[:200],
)
expect(
    "chat reader (Naota Gate): message times on the owner's clock",
    chat_bridge._gio(EVENT_TS) == '2026-11-09 21:47',
    chat_bridge._gio(EVENT_TS),
)
expect('chat reader: a missing time stays empty', chat_bridge._gio(None) == '')

# ---- 4. Guard: no zone-less fromtimestamp anywhere in server code ----

# When the machine clock really is the right one (limit_learner parses a reset time that a
# CLI printed in machine-local time), the line can carry this comment to be skipped.
# Anything a person reads never qualifies.
SERVER_CLOCK_TAG = '# server clock on purpose'


def within_except_block(node, parent_of):
    ancestor = parent_of.get(node)
    while ancestor is not None:
        if isinstance(ancestor, ast.ExceptHandler):
            return True
        ancestor = parent_of.get(ancestor)
    return False


def is_zoneless_fromtimestamp(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'fromtimestamp'
        and len(node.args) == 1
        and not any(keyword.arg == 'tz' for keyword in node.keywords)
    )


def zoneless_calls(path):
    try:
        source = path.read_text(encoding='utf-8')
        tree = ast.parse(source)
    except (SyntaxError, UnicodeDecodeError):
        return []
    source_lines = source.splitlines()
    parent_of = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    return [
        f'{path.relative_to(ROOT)}:{node.lineno}'
        for node in ast.walk(tree)
        if is_zoneless_fromtimestamp(node)
        and not within_except_block(node, parent_of)
        and SERVER_CLOCK_TAG not in source_lines[node.lineno - 1]
    ]


offenders = [hit for path in sorted(SERVER.rglob('*.py')) for hit in zoneless_calls(path)]
expect(
    'no server code calls fromtimestamp(x) without a zone (use localefmt.format_ts or pass localefmt.tz())',
    not offenders,
    offenders,
)

print()
if failed_labels:
    print(f'{len(failed_labels)} FAILED: {failed_labels}')
    sys.exit(1)
print('all passed')
