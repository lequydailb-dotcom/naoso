"""kept.Value: the event loop answers from memory instead of waiting on the disk.

    python tests/run.py kept_values      (no network)

Background (2026-11-13): GET /health/loop on the owner's VPS showed a single stat or small read
taking seconds, once 93 of them. Five places read the disk straight from the event loop, so one
slow disk froze the whole server, worst of all right after an update. The first half of this file
pins down how `kept.Value` behaves; the second half takes each place that now uses it, makes the
read behind it hang, and checks the loop still gets the last known value immediately.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import threading
import time

import pytest

import kept

# Anything slower than this on the loop means it sat waiting for the disk.
NOT_WAITED = 2.0


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """Keep timing out of the results.

    Values are made old with `make_stale()`, never by sleeping past RECHECK_S. A working read
    gets a roomy WAIT_S, and a hanging read waits on a gate that the test itself opens.
    """
    monkeypatch.setattr(kept, 'RECHECK_S', 30.0)
    monkeypatch.setattr(kept, 'WAIT_S', 5.0)
    monkeypatch.delenv('NAOTA_KEPT_OFF', raising=False)


@pytest.fixture
def gates():
    """Factory of gates for hanging reads. Every gate is opened at teardown so no thread leaks."""
    opened_later = []

    def new_gate():
        gate = threading.Event()
        opened_later.append(gate)
        return gate

    yield new_gate
    for gate in opened_later:
        gate.set()


def make_stale(value, seconds=1000.0):
    """Shift the stored timestamp back so the value looks `seconds` old."""
    key, stored, stored_at = value._state
    value._state = (key, stored, stored_at - seconds)
    return value


def wait_until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


class FakeDisk:
    """A read that counts successful calls, and can be told to hang on a gate or to fail."""

    def __init__(self):
        self.reads = 0
        self.fail = False
        self.gate = None

    def __call__(self):
        if self.gate is not None:
            self.gate.wait(30)
        if self.fail:
            raise OSError('disk says no')
        self.reads += 1
        return self.reads


def timed_on_loop(call):
    """Call `call()` inside a running event loop; return (its result, seconds spent)."""

    async def body():
        started = time.monotonic()
        result = call()
        return result, time.monotonic() - started

    return asyncio.run(body())


def repeat_on_loop(call, times):
    async def body():
        return [call() for _ in range(times)]

    return asyncio.run(body())


def primed_value(**options):
    """A FakeDisk and a kept.Value over it that has already been read once."""
    disk = FakeDisk()
    value = kept.Value(disk, **options)
    value.get()
    return disk, value


def server_source(filename):
    return (SERVER / filename).read_text(encoding='utf-8')


def body_after(source, opening, stop):
    """The text of `source` between `opening` and the next `stop`."""
    return source.split(opening, 1)[1].split(stop, 1)[0]


# == how kept.Value behaves ==


def test_other_threads_read_for_themselves_every_time():
    value = kept.Value(FakeDisk())
    assert [value.get(), value.get(), value.get()] == [1, 2, 3]


def test_fresh_s_is_honoured_by_every_caller_and_can_be_a_function():
    freshness = {'s': 3600.0}
    value = kept.Value(FakeDisk(), fresh_s=lambda: freshness['s'])
    assert value.get() == 1 and value.get() == 1
    assert timed_on_loop(value.get)[0] == 1
    freshness['s'] = 0.0
    assert value.get() == 2


def test_the_loop_reuses_a_recent_value_without_asking():
    disk, value = primed_value()
    assert repeat_on_loop(value.get, 50) == [1] * 50 and disk.reads == 1


def test_on_a_healthy_disk_the_loop_gets_the_new_value():
    _, value = primed_value()
    assert timed_on_loop(make_stale(value).get)[0] == 2


def test_on_a_stalled_disk_the_loop_gets_the_last_value_at_once(monkeypatch, gates):
    monkeypatch.setattr(kept, 'WAIT_S', 0.02)
    disk, value = primed_value()
    disk.gate = gates()  # from here on the disk does not answer
    first, first_took = timed_on_loop(make_stale(value).get)
    assert first == 1 and first_took < NOT_WAITED, (first, first_took)
    assert value.late == 1
    second, second_took = timed_on_loop(value.get)
    assert second == 1 and second_took < NOT_WAITED and value.late == 1, (
        second,
        second_took,
        value.late,
    )
    disk.gate.set()  # the disk wakes up and the late read lands after the callers moved on
    assert wait_until(lambda: not value._busy)
    assert timed_on_loop(value.get)[0] == 2 and disk.reads == 2


def test_drop_makes_the_next_call_read_and_discards_a_read_that_started_before(monkeypatch, gates):
    monkeypatch.setattr(kept, 'WAIT_S', 0.02)
    disk, value = primed_value()
    disk.gate = gates()
    timed_on_loop(make_stale(value).get)  # a helper read is now stuck on the old files
    value.drop()  # Naota itself changed the files
    disk.gate.set()
    # The stuck read finishes now, but what it read is outdated and must be thrown away.
    assert wait_until(lambda: not value._busy)
    assert value.age() is None
    disk.gate = None
    reads_so_far = disk.reads
    assert timed_on_loop(value.get)[0] == reads_so_far + 1 and value.age() is not None


def test_a_changed_key_is_read_at_once():
    current = {'k': '/a'}
    value = kept.Value(FakeDisk(), fresh_s=3600.0, key=lambda: current['k'])
    assert value.get() == 1 and value.get() == 1
    current['k'] = '/b'
    assert timed_on_loop(value.get)[0] == 2


def test_a_failing_helper_read_keeps_the_value_and_is_not_retried_on_every_call(monkeypatch):
    disk, value = primed_value()
    make_stale(value)
    disk.fail = True
    helper_runs = []
    original_behind = kept._behind

    def counting_behind(job):
        helper_runs.append(1)
        original_behind(job)

    monkeypatch.setattr(kept, '_behind', counting_behind)
    assert repeat_on_loop(value.get, 30) == [1] * 30
    assert len(helper_runs) == 1  # one attempt, then quiet for RECHECK_S
    disk.fail = False
    monkeypatch.setattr(kept, 'RECHECK_S', 0.0)  # the quiet period is over
    assert timed_on_loop(value.get)[0] == 2 and len(helper_runs) == 2


def test_the_kill_switch_makes_the_loop_read_for_itself(monkeypatch):
    _, value = primed_value()
    monkeypatch.setenv('NAOTA_KEPT_OFF', '1')
    assert timed_on_loop(value.get)[0] == 2 and timed_on_loop(value.get)[0] == 3


def test_keyed_keeps_one_value_per_argument_and_stays_bounded():
    asked_for = []

    def read(argument):
        asked_for.append(argument)
        return argument.upper()

    per_key = kept.Keyed(read, fresh_s=3600.0, limit=3)
    first_round = [per_key.get('a'), per_key.get('b'), per_key.get('a')]
    assert first_round == ['A', 'B', 'A'] and asked_for == ['a', 'b']
    per_key.drop('a')
    assert per_key.get('a') == 'A' and asked_for == ['a', 'b', 'a']
    for argument in ('c', 'd', 'e', 'f'):
        per_key.get(argument)
    assert len(per_key._values) <= 3
    per_key.drop()
    assert per_key._values == {}


def test_report_lists_the_reads_the_loop_went_on_without(monkeypatch, gates):
    monkeypatch.setattr(kept, 'WAIT_S', 0.02)
    disk, value = primed_value(name='slow thing')

    def slow_rows():
        return [row for row in kept.report()['slow'] if row['what'] == 'slow thing']

    assert not slow_rows()
    disk.gate = gates()
    timed_on_loop(make_stale(value).get)
    rows = slow_rows()
    assert rows and rows[0]['late'] == 1 and kept.report()['late_total'] >= 1
    # GET /health/loop is where the owner sees this report.
    health_loop = body_after(server_source('main.py'), 'async def health_loop():', '\n\n\n')
    assert 'report = dict(loop_watch.report())' in health_loop
    assert 'report["disk"] = kept.report()' in health_loop


# == each place moved onto kept: a hanging disk must not hold the event loop ==


@pytest.fixture
def stalled(monkeypatch, gates):
    """`stalled(owner, 'attr')` makes owner.attr hang from now on, like a disk gone quiet."""

    def make_hang(owner, attribute):
        original = getattr(owner, attribute)
        gate = gates()

        def hanging(*args, **kwargs):
            gate.wait(30)
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, attribute, hanging)

    monkeypatch.setattr(kept, 'WAIT_S', 0.02)
    return make_hang


def answered_without_disk(call, value):
    """Age `value`, run `call` on the loop and insist it came back without the disk."""
    make_stale(value)
    result, took = timed_on_loop(call)
    assert took < NOT_WAITED, f'the event loop waited {took:.2f} s for the disk'
    return result


def test_pack_signature_does_not_hold_the_loop(monkeypatch, stalled):
    import packs

    monkeypatch.setattr(packs, 'SIGNATURE_S', 0.0)
    packs.invalidate()
    before_hang = packs.signature()
    stalled(packs, '_signature_now')
    assert answered_without_disk(packs.signature, packs._SIG) == before_hang
    packs._SIG.drop()


def test_catalog_does_not_hold_the_loop(monkeypatch, stalled):
    import mcp_catalog

    monkeypatch.setattr(mcp_catalog, 'CHECK_S', 0.0)
    mcp_catalog.invalidate()
    before_hang = mcp_catalog.load()
    assert before_hang, 'the bundled catalog is expected to list connectors'
    stalled(mcp_catalog, '_load_now')
    assert answered_without_disk(mcp_catalog.load, mcp_catalog._LOADED) is before_hang
    mcp_catalog._LOADED.drop()
    mcp_catalog._cache.update(sig=None, by_id={})


def test_settings_do_not_hold_the_loop_and_a_save_shows_at_once(tmp_path, monkeypatch, stalled):
    import config

    monkeypatch.setattr(config, 'SETTINGS_PATH', tmp_path / 'settings.json')
    settings = config.read_settings()

    def save_and_read_on_loop(name):
        settings['workspace_name'] = name
        config.write_settings(settings)
        return timed_on_loop(config.read_settings)[0]['workspace_name']

    assert save_and_read_on_loop('one') == 'one'
    # Saved through Naota, so it must show without waiting out RECHECK_S.
    assert save_and_read_on_loop('two') == 'two'
    stalled(config, '_settings_sig_now')
    assert (
        answered_without_disk(config.read_settings, config._SETTINGS_SIG)['workspace_name'] == 'two'
    )
    config._SETTINGS_SIG.drop()


def test_the_account_check_of_every_signed_in_request_uses_the_same_kept_signature():
    guard = body_after(server_source('config.py'), 'def auth_guard_check(', '\ndef ')
    assert '_SETTINGS_SIG.get()' in guard and 'SETTINGS_PATH.stat()' not in guard


def test_channel_accounts_do_not_hold_the_loop_and_a_save_shows_at_once(
    tmp_path, monkeypatch, stalled
):
    import channel_accounts as ca

    monkeypatch.setattr(ca, 'STORE_PATH', tmp_path / 'channel_accounts.json')

    def ids_on_loop():
        return [account['id'] for account in timed_on_loop(ca._load)[0]['accounts']]

    ca._save({'version': 1, 'accounts': [{'id': 'a1'}]})
    assert ids_on_loop() == ['a1']
    ca._save({'version': 1, 'accounts': [{'id': 'a1'}, {'id': 'a2'}]})
    assert ids_on_loop() == ['a1', 'a2']
    # Each caller gets its own copy: emptying one must not touch the kept data.
    mutated, other = ca._load(), ca._load()
    mutated['accounts'].clear()
    assert len(other['accounts']) == 2 and len(ca._load()['accounts']) == 2
    stalled(ca, '_read_text')
    assert len(answered_without_disk(ca._load, ca._TEXT)['accounts']) == 2
    ca._TEXT.drop()


def test_chatbot_store_does_not_hold_the_loop(tmp_path, monkeypatch, stalled):
    import chatbot_store as cs

    monkeypatch.setattr(cs, 'STORE_PATH', tmp_path / 'chatbots.json')
    cs._save({'version': 1, 'bots': [{'id': 'b1', 'accounts': []}]})
    assert [bot['id'] for bot in timed_on_loop(cs._load)[0]['bots']] == ['b1']
    stalled(cs, '_read_text')
    assert [bot['id'] for bot in answered_without_disk(cs._load, cs._TEXT)['bots']] == ['b1']
    cs._TEXT.drop()


def test_hub_token_and_store_mtime_do_not_hold_the_loop(tmp_path, monkeypatch, stalled):
    import mcp_hub

    token_file = tmp_path / '.hub_token'
    monkeypatch.setattr(mcp_hub, '_TOKEN_PATH', token_file)
    token = mcp_hub.hub_token()
    assert token and token_file.read_text(encoding='utf-8').strip() == token
    assert mcp_hub.hub_token() == token  # written the first time, read back afterwards
    stalled(mcp_hub, '_token_on_disk')
    assert answered_without_disk(mcp_hub.hub_token, mcp_hub._TOKEN) == token
    mtime = mcp_hub._store_mtime()
    stalled(mcp_hub, '_store_mtime_now')
    assert answered_without_disk(mcp_hub._store_mtime, mcp_hub._STORE_MTIME) == mtime
    mcp_hub._TOKEN.drop()
    mcp_hub._STORE_MTIME.drop()


def test_plugin_signature_does_not_hold_the_loop_and_invalidate_drops_it(stalled):
    import plugins_host

    def vault_free_signature():
        return plugins_host._signature(None, scope_vault=False)

    plugins_host.invalidate()
    before_hang = vault_free_signature()
    stalled(plugins_host, '_signature_now')
    kept_signature = plugins_host._SIGS._values[(None, False)]
    assert answered_without_disk(vault_free_signature, kept_signature) == before_hang
    plugins_host.invalidate()  # called by the Plugins page and `naota_plugin` after a change
    assert plugins_host._SIGS._values == {}


def test_resolved_paths_come_from_memory_on_the_loop(tmp_path, stalled):
    kept.forget_resolved()
    brain_dir = tmp_path / 'brain'
    brain_dir.mkdir()
    resolved = kept.resolved(brain_dir)
    assert resolved == str(brain_dir.resolve())
    stalled(kept._RESOLVED, '_read')
    kept_path = kept._RESOLVED._values[str(brain_dir)]
    assert answered_without_disk(lambda: kept.resolved(brain_dir), kept_path) == resolved
    kept.forget_resolved()


# == wiring checked in the source text ==

# Share and connect handlers that must stay plain functions so FastAPI runs them off the loop.
SYNC_HANDLERS = (
    'share_xem',
    'share_raw',
    'share_asset',
    'share_sibling',
    'share_xem_html',
    'connect_catalog',
)


def test_main_wiring():
    source = server_source('main.py')
    assert (
        '_DEFAULT_BRAIN_DIR = kept.Value(' in source and 'return _DEFAULT_BRAIN_DIR.get()' in source
    )
    assert (
        'if brain and brain != "brain" and _BRAIN_IS_DIR.get(brain):\n        return brain' in source
    )
    assert 'return kept.resolved(root)' in source
    # Creating, deleting or switching the default brain through Naota is visible at once.
    assert source.count('_brain_paths_changed()') >= 4
    for name in SYNC_HANDLERS:
        assert f'\ndef {name}(' in source and f'async def {name}(' not in source, name
    health = body_after(source, 'async def health(request: Request):', '\n\n\n')
    assert 'cli_path = _HEALTH_CLI.get()' in health and 'find_claude_cli()' not in health
    prime = body_after(source, 'async def _prime_kept_values():', '\n\n\n')
    assert 'await asyncio.wait_for(asyncio.to_thread(warm_all), timeout=10)' in prime


def test_connection_health_reads_on_worker_threads():
    source = server_source('connect_health.py')
    loop_body = body_after(source, 'async def _loop():', '\ndef ')
    assert 'await asyncio.to_thread(probe_engines)' in loop_body
    assert 'await startup_smoke(await asyncio.to_thread(_app_version))' in loop_body
    for line in (
        'for conn in await asyncio.to_thread(mcp_store.resolved, True):',
        "await asyncio.to_thread(_oauth_facts, oauth_mcp, conn['id'])",
        'await asyncio.to_thread(_last_notified)',
        'await asyncio.to_thread(_save_notified, fingerprint)',
    ):
        assert line in source


def test_engine_notice_reaches_the_loop_from_a_worker_thread():
    """probe_engines runs on a worker thread now, yet its owner notice is a coroutine that only
    the loop can start."""
    import connect_health as ch

    delivered = []

    async def notice(text):
        delivered.append(text)

    async def body():
        ch._main_loop = asyncio.get_running_loop()
        await asyncio.to_thread(ch._send, notice('engine down'))
        for _ in range(50):
            if delivered:
                break
            await asyncio.sleep(0.01)

    asyncio.run(body())
    ch._main_loop = None
    assert delivered == ['engine down']


def test_startup_warm_pass_opens_few_sessions_at_once(monkeypatch):
    import mcp_client

    assert mcp_client.warm_parallel() == 3 < mcp_client._DIAL_SONG_SONG
    for setting, expected in (
        ('1', 1),
        ('99', mcp_client._DIAL_SONG_SONG),
        ('x', 3),
    ):
        monkeypatch.setenv('NAOTA_MCP_WARM_PARALLEL', setting)
        assert mcp_client.warm_parallel() == expected
    warm = body_after(server_source('mcp_client.py'), 'async def warm_pool(conns):', '\nasync def ')
    assert 'gate = asyncio.Semaphore(warm_parallel())' in warm


if __name__ == '__main__':
    import sys

    try:
        import pytest  # noqa: F811
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
