"""The Zalo bot card explains why the Zalo process died, instead of showing one config line.

    python tests/run.py zalo_loi_de_hieu      (offline)

The bug: the card of a bot called "Lan Anh" showed only
    RuntimeError: gọi tool lỗi: RuntimeError: process đóng stdout ([mcp] Config loaded: {...
and nothing more. The reader loop kept the FIRST 300 characters of the error, and the startup line
"[mcp] Config loaded" that naota-zalo prints filled nearly all of them, so the real reason further
along was cut off. Per src/commands/mcp.js in naota-zalo v1.2.0, after that line the process only
quits on its own when Zalo drops the session because the account opened elsewhere (code 3000,
"Duplicate Zalo Web session detected"), when signing in again fails, or when the server or the
listener cannot start.

Pinned here: the two errors an owner can fix are explained in plain words; any other error loses
the config line and keeps its TAIL.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import sys

import localefmt
import mcp_client
import zalo_personal_channel as zc

# Owner facing text is checked in Vietnamese; the English copy travels with chu().
localefmt.dat_ngon_ngu_yeu_cau('vi')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failures = []


def check(label, passed, detail=''):
    suffix = '' if passed else f'  [{detail!r}]'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


CONFIG_LINE = (
    '[mcp] Config loaded: {"maxMessagesPerPoll":20,"autoDigestThreshold":50,'
    '"bufferMaxAge":"2h","bufferMaxSize":500,"historyMaxPerThread":2000,'
    '"historyBackfillPages":5,"historyBackfillPageTimeout":"8s","groupJoinsMax":5000}'
)


def closed_stdout(prefix, lines):
    """The error text Naota builds when the CLI closes stdout after printing these lines."""
    return prefix + 'process đóng stdout (' + ' | '.join((CONFIG_LINE, *lines)) + ')'


def crash(*lines):
    return closed_stdout('RuntimeError: gọi tool lỗi: RuntimeError: ', lines)


def explain(*lines):
    return zc.mo_ta_loi(crash(*lines))


kicked_out = explain(
    '[mcp] Zalo listener started. MCP server ready.',
    '[mcp] Disconnected (code: 3000). Auto-retrying...',
    '[mcp] Duplicate Zalo Web session detected. Exiting.',
)
check(
    'session taken over: says the account was opened somewhere else',
    'nơi khác' in kicked_out and 'Zalo Web' in kicked_out and 'Config loaded' not in kicked_out,
    kicked_out,
)

expired = explain('[mcp] Auto-login failed: Cookie expired')
check(
    'signed out: points straight at signing in again',
    'đăng nhập lại' in expired and 'QR' in expired,
    expired,
)
relogin_failed = explain('[mcp] Re-login retry failed: blocked. Exiting.')
check(
    'a failed second sign-in also counts as signed out',
    'đăng nhập lại' in relogin_failed,
    relogin_failed,
)

# A lost session makes naota-zalo print "Not logged in. Run: naota-zalo login" AFTER the config
# line; keeping only the first 300 characters left the card with "...init failed (non-fatal): No".
NOT_LOGGED_IN = (
    '[mcp] Thread name cache init failed (non-fatal): Not logged in. Run: naota-zalo login',
    '[mcp] Failed to start MCP server: Not logged in. Run: naota-zalo login',
)
not_logged_in = explain(*NOT_LOGGED_IN)
check(
    "naota-zalo 'Not logged in' counts as signed out",
    'đăng nhập lại' in not_logged_in and 'QR' in not_logged_in,
    not_logged_in,
)


class SignedOutPool:
    """A session pool whose every tool call answers with the signed out crash text."""

    async def call_tool(self, spec, tool, args):
        return closed_stdout('ERROR: gọi tool lỗi: RuntimeError: ', NOT_LOGGED_IN)


def error_from_call():
    kept = (mcp_client.pool, mcp_client._conn_spec)
    mcp_client.pool = SignedOutPool()
    mcp_client._conn_spec = lambda conn: {}
    try:
        asyncio.run(zc._goi({'id': 'x'}, 'zalo_list_threads', {}))
        return 'không ném lỗi'
    except RuntimeError as error:
        return str(error)
    finally:
        mcp_client.pool, mcp_client._conn_spec = kept


raised = error_from_call()
check(
    '_goi keeps the exit reason and drops the config line',
    'Not logged in' in raised and 'Config loaded' not in raised,
    raised,
)
check(
    'the bot card then says the account is signed out',
    'đăng nhập lại' in zc.mo_ta_loi(f'RuntimeError: {raised}'),
    raised,
)

other = explain('[mcp] Failed to start listener: ECONNRESET')
check(
    'other errors: the config line goes, the real reason stays',
    'Config loaded' not in other and 'ECONNRESET' in other,
    other,
)

long_error = zc.mo_ta_loi(crash('x' * 500, '[mcp] Failed to start MCP server: boom'))
check(
    'a long error keeps its TAIL, where the process prints why it quit',
    long_error.endswith('boom)') and len(long_error) <= 300 and long_error.startswith('...'),
    long_error[-60:],
)

short_error = 'TimeoutError: tool không phản hồi sau 120s'
check('a short ordinary error is left as it is', zc.mo_ta_loi(short_error) == short_error)

channel_source = (SERVER / 'zalo_personal_channel.py').read_text(encoding='utf-8')
check(
    'the reader loop uses mo_ta_loi instead of the first 300 characters',
    "state['loi'] = mo_ta_loi(f'{type(err).__name__}: {err}')" in channel_source
    and '{err}"[:300]' not in channel_source,
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
