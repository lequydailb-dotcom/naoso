"""A broken CLI must not take the whole dashboard down with it.

    python tests/run.py settings_khong_treo_theo_cli     (no network, agy need not be installed)

Seen in the field: right after picking an Antigravity model, every control went grey, the model
could not be changed, the Update page could not check versions, and reinstalling the source did
not help. The chosen model was not the cause. This call chain was:

    GET /settings (async handler, runs ON the event loop)
      -> _providers_view
        -> antigravity_cli.auth_status()
          -> `agy --help` (20s) + `agy models` JSON (30s) + plain `agy models` (30s)

An `agy` that is not signed in opens a "Select login method" menu and waits for a keypress, so a
broken binary blocked the event loop for up to ~80 seconds on every /settings call. Every other
endpoint stalled with it, and since a failed probe was cached for only 60 seconds the freeze kept
coming back. Reinstalling changed nothing because the bad binary was still on PATH.

The fix has three layers and this test pins each one:
  1. auth_status_nen(): the hot path only reads the cache; a single background thread refreshes it.
  2. _help_text also remembers an EMPTY result; before, a broken binary re-ran `--help` each time.
  3. Every subprocess.run probe in both CLI drivers closes stdin (DEVNULL), so a CLI that drops into
     an interactive prompt exits at once instead of waiting out its whole timeout for a keyboard.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import contextlib
import io
import os
import re
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-treo-'))

import antigravity_cli  # noqa: E402
import grok_cli  # noqa: E402

failed_names = []


def check(name, passed, detail=''):
    note = ' [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + name + note)
    if not passed:
        failed_names.append(name)


def server_source(file_name):
    return io.open(os.path.join(ROOT, 'server', file_name), encoding='utf-8').read()


REAL_AUTH_STATUS = antigravity_cli.auth_status
REAL_FIND_AGY = antigravity_cli.find_antigravity_cli


def reset_agy_auth_cache():
    antigravity_cli._AUTH_CACHE.update(ts=0.0, val=None)
    antigravity_cli._AUTH_LAM_MOI['dang_chay'] = False


@contextlib.contextmanager
def fake_agy_probe(probe):
    """Swap in a fake auth probe for a fake `agy`, and always restore the real ones."""
    antigravity_cli.find_antigravity_cli = lambda: '/fake/agy'
    antigravity_cli.auth_status = probe
    try:
        yield
    finally:
        antigravity_cli.auth_status = REAL_AUTH_STATUS
        antigravity_cli.find_antigravity_cli = REAL_FIND_AGY
        reset_agy_auth_cache()


# Part 1: auth_status_nen never makes the caller wait, even on a hanging CLI.
SLOW_CLI_SECONDS = 1.2  # how long the fake `agy` takes; the timing limit below is derived from it
probe_runs = {'count': 0}


def slow_probe(bo_qua_cache=False):
    """Pretend auth_status takes SLOW_CLI_SECONDS, like a slow or stuck `agy` (up to ~80s live)."""
    probe_runs['count'] += 1
    time.sleep(SLOW_CLI_SECONDS)
    result = {'connected': True, 'method': 'gia-lap', 'email': '', 'error': ''}
    antigravity_cli._AUTH_CACHE.update(ts=time.time(), val=dict(result))
    return result


with fake_agy_probe(slow_probe):
    reset_agy_auth_cache()  # as if no probe ever ran

    started = time.time()
    first_answer = antigravity_cli.auth_status_nen()
    waited = time.time() - started
    # The question is only "did it wait for the CLI?", so half the CLI's delay separates the two
    # outcomes cleanly. That is also twice as roomy as the old fixed 0.3s, which was tight
    # enough for one GC pause on a CI runner to fail it for nothing.
    check(
        f'lần đầu (cache trống) trả lời NGAY, không chờ CLI ({waited * 1000:.0f}ms)',
        waited < SLOW_CLI_SECONDS / 2,
        waited,
    )
    check(
        "và nói thật là đang kiểm chứ không bịa 'đã kết nối'",
        first_answer.get('connected') is False and first_answer.get('dang_kiem') is True,
        first_answer,
    )

    # A burst of calls while the background probe runs must not start more probes.
    for _ in range(5):
        antigravity_cli.auth_status_nen()
    time.sleep(1.5)  # let the background thread finish
    check(
        f'5 lượt gọi dồn chỉ đẻ ĐÚNG 1 probe nền (đếm được {probe_runs["count"]})',
        probe_runs['count'] == 1,
    )

    filled = antigravity_cli.auth_status_nen()
    check(
        'lượt sau đọc được kết quả thread nền đã điền',
        filled.get('connected') is True,
        filled,
    )

    # While the cache is fresh, no new probe starts.
    antigravity_cli.auth_status_nen()
    check('cache còn hạn thì thôi, không probe thêm', probe_runs['count'] == 1)


# If the background probe raises, the single-flight flag must still be released, or it sticks forever.
def crashing_probe(bo_qua_cache=False):
    raise RuntimeError('giả lập probe nổ')


with fake_agy_probe(crashing_probe):
    antigravity_cli._AUTH_CACHE.update(ts=0.0, val=None)
    antigravity_cli.auth_status_nen()
    time.sleep(0.3)
    check(
        'probe nền nổ lỗi thì cờ single-flight được nhả (lần sau còn probe lại được)',
        antigravity_cli._AUTH_LAM_MOI['dang_chay'] is False,
    )


# Part 2: _providers_view has no remaining path to the BLOCKING auth_status.
# Reading the source is enough here (importing main.py is heavy): the risk to guard is someone
# switching auth_status_nen back to auth_status inside _providers_view, and a text check sees that.
main_py = server_source('main.py')
# _providers_view reads sign-in state through its helpers _card_signed_in and _card_extras, which sit
# right above it, so the span checked runs from the first helper to the end of _providers_view.
providers_view = main_py[main_py.index('def _card_signed_in(') :]
providers_view = providers_view[: providers_view.index('def _providers_view')] + (
    providers_view.split('def _providers_view', 1)[1].split('\ndef ', 1)[0]
)
check(
    'CANARY: _providers_view chỉ dùng auth_status_nen cho agy, không gọi bản chặn',
    'antigravity_cli.auth_status_nen()' in providers_view
    and 'antigravity_cli.auth_status()' not in providers_view,
)
check(
    'grok trong _providers_view vẫn là bản đọc-file (rẻ, không phải sửa)',
    'grok_cli.auth_status()' in providers_view,
)


# Part 3: _help_text caches an empty result too.
DRIVERS = (
    (antigravity_cli, 'agy', 'find_antigravity_cli'),
    (grok_cli, 'grok', 'find_grok_cli'),
)
for driver, cli_name, finder_name in DRIVERS:
    help_runs = {'n': 0}
    real_run = driver.subprocess.run
    real_finder = getattr(driver, finder_name)

    def broken_run(*args, **kwargs):
        help_runs['n'] += 1
        raise OSError('giả lập binary hỏng')

    try:
        setattr(driver, finder_name, lambda: '/fake/bin')
        driver._HELP_CACHE.update(path=None, text='', ts=0.0)
        driver.subprocess.run = broken_run
        driver._help_text()
        driver._help_text()
        driver.co_co('--gi-do')
        check(
            f'{cli_name}: `--help` hỏng chỉ chạy 1 lần rồi nhớ, không chạy lại mỗi lượt '
            f'(đếm được {help_runs["n"]})',
            help_runs['n'] == 1,
        )
    finally:
        driver.subprocess.run = real_run
        driver._HELP_CACHE.update(path=None, text='', ts=0.0)
        setattr(driver, finder_name, real_finder)


# Part 4: every subprocess.run probe in the two drivers closes stdin.
# A CLI that lands on an interactive screen (agy's login menu, a first-run dialog) while it still
# has stdin waits for an invisible keyboard until the timeout. Apart from calls that deliberately
# feed stdin (input=...), every subprocess.run must pass stdin=subprocess.DEVNULL.
RUN_CALL = re.compile(r'subprocess\.run\((?:[^()]|\([^()]*\))*\)')
for file_name in ('antigravity_cli.py', 'grok_cli.py'):
    source = server_source(file_name)
    open_stdin_lines = []
    for match in RUN_CALL.finditer(source):
        call_text = match.group(0)
        if 'input=' in call_text or 'stdin=' in call_text:
            continue
        line_number = source[: match.start()].count('\n') + 1
        open_stdin_lines.append(f'dòng {line_number}')
    check(
        f'{file_name}: mọi subprocess.run đều cắt stdin (hoặc cố ý bơm input)',
        not open_stdin_lines,
        '; '.join(open_stdin_lines),
    )

print()
if failed_names:
    print(f'FAIL {len(failed_names)}: ' + '; '.join(failed_names))
    raise SystemExit(1)
print('TẤT CẢ PASS')
