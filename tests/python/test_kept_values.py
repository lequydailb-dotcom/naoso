"""Checks for kept.Value: on the event loop a slow disk read is answered from memory.

Run alone with `python tests/run.py kept_values` (needs no network).

Why this exists (2026-11-13): /health/loop on the owner's VPS showed plain stats and tiny reads
blocking for seconds, 93 of them in one sample. Five call sites touched the disk directly from
the event loop, so one sluggish disk stalled every request, most visibly just after an update.
The first group of tests fixes the contract of `kept.Value` itself. The second group takes every
call site that was moved onto it, makes the underlying read hang, and confirms the loop still
gets the previous answer straight away. The last group reads the server source for the wiring.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import threading
import time

import pytest

import kept

# A call on the loop that takes longer than this was blocked on the disk.
BLOCKED_AFTER_S = 2.0


@pytest.fixture(autouse=True)
def _steady_timing(monkeypatch):
    """Take wall-clock luck out of the outcome.

    Tests age a value with `age_out()` instead of sleeping through RECHECK_S. Reads that work
    get a generous WAIT_S; reads that must hang block on an Event the test releases itself.
    """
    monkeypatch.setattr(kept, 'RECHECK_S', 30.0)
    monkeypatch.setattr(kept, 'WAIT_S', 5.0)
    monkeypatch.delenv('NAOTA_KEPT_OFF', raising=False)


@pytest.fixture
def release_later():
    """Hand out Events for reads that should hang; all of them get set when the test ends,
    so no helper thread is left waiting."""
    handed_out = []

    def make_event():
        event = threading.Event()
        handed_out.append(event)
        return event

    yield make_event
    for event in handed_out:
        event.set()


def age_out(value, seconds=1000.0):
    """Pretend `value` was stored `seconds` ago by moving its timestamp back."""
    key, stored, stored_at = value._state
    value._state = (key, stored, stored_at - seconds)
    return value


def eventually(predicate, timeout_s=10.0):
    """Poll `predicate` until it holds or the timeout passes; return its last answer."""
    give_up_at = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= give_up_at:
            return predicate()
        time.sleep(0.005)
    return True


class CountingReader:
    """Stands in for a disk read. Each successful call returns the next integer.

    Set `blocker` to an Event to make calls hang until it is set, or `broken` to make them
    raise OSError.
    """

    def __init__(self):
        self.reads = 0
        self.broken = False
        self.blocker = None

    def __call__(self):
        if self.blocker:
            self.blocker.wait(30)
        if self.broken:
            raise OSError('disk says no')
        self.reads += 1
        return self.reads


def call_inside_loop(fn):
    """Run `fn()` from inside a live event loop and return (result, elapsed seconds)."""

    async def runner():
        began = time.monotonic()
        outcome = fn()
        return outcome, time.monotonic() - began

    return asyncio.run(runner())


def call_inside_loop_many(fn, count):
    """Call `fn()` `count` times from inside one live event loop and collect the results."""

    async def runner():
        return [fn() for _ in range(count)]

    return asyncio.run(runner())


def warmed_value(**options):
    """Build a CountingReader plus a kept.Value on top of it, already read once."""
    reader = CountingReader()
    value = kept.Value(reader, **options)
    value.get()
    return reader, value


def server_source(filename):
    return (SERVER / filename).read_text(encoding='utf-8')


def body_after(source, opening, stop):
    """The part of `source` that follows `opening`, cut at the first `stop` after it."""
    return source.split(opening, 1)[1].split(stop, 1)[0]


# ---- the contract of kept.Value ----


def test_off_loop_callers_always_read_fresh():
    value = kept.Value(CountingReader())
    assert [value.get(), value.get(), value.get()] == [1, 2, 3]


def test_fresh_s_applies_to_all_callers_and_may_be_callable():
    window = {'s': 3600.0}
    value = kept.Value(CountingReader(), fresh_s=lambda: window['s'])
    assert value.get() == 1 and value.get() == 1
    assert call_inside_loop(value.get)[0] == 1
    window['s'] = 0.0
    assert value.get() == 2


def test_loop_reuses_a_young_value_and_skips_the_read():
    reader, value = warmed_value()
    assert call_inside_loop_many(value.get, 50) == [1] * 50 and reader.reads == 1


def test_loop_sees_the_refreshed_value_when_the_disk_answers():
    _, value = warmed_value()
    assert call_inside_loop(age_out(value).get)[0] == 2


def test_loop_gets_the_previous_value_straight_away_when_the_disk_hangs(monkeypatch, release_later):
    monkeypatch.setattr(kept, 'WAIT_S', 0.02)
    reader, value = warmed_value()
    reader.blocker = release_later()  # every read from now on hangs
    got, elapsed = call_inside_loop(age_out(value).get)
    assert got == 1 and elapsed < BLOCKED_AFTER_S, (got, elapsed)
    assert value.late == 1
    again, elapsed_again = call_inside_loop(value.get)
    assert again == 1 and elapsed_again < BLOCKED_AFTER_S and value.late == 1, (
        again,
        elapsed_again,
        value.late,
    )
    reader.blocker.set()  # the read finally returns, long after the caller went on
    assert eventually(lambda: not value._busy)
    assert call_inside_loop(value.get)[0] == 2 and reader.reads == 2


def test_drop_forces_a_reread_and_throws_away_an_older_read_in_flight(monkeypatch, release_later):
    monkeypatch.setattr(kept, 'WAIT_S', 0.02)
    reader, value = warmed_value()
    reader.blocker = release_later()
    call_inside_loop(age_out(value).get)  # leaves a helper read hanging on the old files
    value.drop()  # as if Naota had just written those files itself
    reader.blocker.set()
    # That hanging read now completes, but it saw the old files, so its result is discarded.
    assert eventually(lambda: not value._busy)
    assert value.age() is None
    reader.blocker = None
    completed = reader.reads
    assert call_inside_loop(value.get)[0] == completed + 1 and value.age() is not None


def test_a_new_key_triggers_an_immediate_read():
    path = {'k': '/a'}
    value = kept.Value(CountingReader(), fresh_s=3600.0, key=lambda: path['k'])
    assert value.get() == 1 and value.get() == 1
    path['k'] = '/b'
    assert call_inside_loop(value.get)[0] == 2


def test_failed_helper_read_keeps_the_old_value_and_backs_off(monkeypatch):
    reader, value = warmed_value()
    age_out(value)
    reader.broken = True
    attempts = []
    real_behind = kept._behind

    def tracked_behind(job):
        attempts.append(1)
        real_behind(job)

    monkeypatch.setattr(kept, '_behind', tracked_behind)
    assert call_inside_loop_many(value.get, 30) == [1] * 30
    assert len(attempts) == 1  # tried once, then left alone until RECHECK_S passes
    reader.broken = False
    monkeypatch.setattr(kept, 'RECHECK_S', 0.0)  # pretend the back-off has run out
    assert call_inside_loop(value.get)[0] == 2 and len(attempts) == 2


def test_kill_switch_sends_the_loop_back_to_reading_directly(monkeypatch):
    _, value = warmed_value()
    monkeypatch.setenv('NAOTA_KEPT_OFF', '1')
    assert call_inside_loop(value.get)[0] == 2 and call_inside_loop(value.get)[0] == 3


def test_keyed_holds_a_value_per_argument_within_its_limit():
    requested = []

    def shout(word):
        requested.append(word)
        return word.upper()

    cache = kept.Keyed(shout, fresh_s=3600.0, limit=3)
    answers = [cache.get('a'), cache.get('b'), cache.get('a')]
    assert answers == ['A', 'B', 'A'] and requested == ['a', 'b']
    cache.drop('a')
    assert cache.get('a') == 'A' and requested == ['a', 'b', 'a']
    for word in ('c', 'd', 'e', 'f'):
        cache.get(word)
    assert len(cache._values) <= 3
    cache.drop()
    assert cache._values == {}


def test_report_names_the_reads_the_loop_did_not_wait_for(monkeypatch, release_later):
    monkeypatch.setattr(kept, 'WAIT_S', 0.02)
    reader, value = warmed_value(name='slow thing')

    def rows_for_it():
        return [row for row in kept.report()['slow'] if row['what'] == 'slow thing']

    assert not rows_for_it()
    reader.blocker = release_later()
    call_inside_loop(age_out(value).get)
    rows = rows_for_it()
    assert rows and rows[0]['late'] == 1 and kept.report()['late_total'] >= 1
    # The owner reads this report through GET /health/loop.
    endpoint = body_after(server_source('main.py'), 'async def health_loop():', '\n\n\n')
    assert 'report = dict(loop_watch.report())' in endpoint
    assert 'report["disk"] = kept.report()' in endpoint


# ---- every call site moved onto kept: a hung disk must leave the loop free ----


@pytest.fixture
def hang_reads(monkeypatch, release_later):
    """`hang_reads(module, 'name')` replaces module.name with a version that blocks first,
    the way a read behaves once the disk stops answering."""

    def install(target, name):
        real = getattr(target, name)
        blocker = release_later()

        def blocked(*args, **kwargs):
            blocker.wait(30)
            return real(*args, **kwargs)

        monkeypatch.setattr(target, name, blocked)

    monkeypatch.setattr(kept, 'WAIT_S', 0.02)
    return install


def served_from_memory(fn, value):
    """Age `value`, call `fn` on the loop, and fail if the call had to wait for the disk."""
    age_out(value)
    outcome, elapsed = call_inside_loop(fn)
    assert elapsed < BLOCKED_AFTER_S, f'the event loop waited {elapsed:.2f} s for the disk'
    return outcome


def test_packs_signature_answers_from_memory(monkeypatch, hang_reads):
    import packs

    monkeypatch.setattr(packs, 'SIGNATURE_S', 0.0)
    packs.invalidate()
    expected = packs.signature()
    hang_reads(packs, '_signature_now')
    assert served_from_memory(packs.signature, packs._SIG) == expected
    packs._SIG.drop()


def test_connector_catalog_answers_from_memory(monkeypatch, hang_reads):
    import mcp_catalog

    monkeypatch.setattr(mcp_catalog, 'CHECK_S', 0.0)
    mcp_catalog.invalidate()
    expected = mcp_catalog.load()
    assert expected, 'the bundled catalog is expected to list connectors'
    hang_reads(mcp_catalog, '_load_now')
    assert served_from_memory(mcp_catalog.load, mcp_catalog._LOADED) is expected
    mcp_catalog._LOADED.drop()
    mcp_catalog._cache.update(sig=None, by_id={})


def test_settings_answer_from_memory_and_a_save_is_seen_at_once(tmp_path, monkeypatch, hang_reads):
    import config

    monkeypatch.setattr(config, 'SETTINGS_PATH', tmp_path / 'settings.json')
    current = config.read_settings()

    def save_then_read(name):
        current['workspace_name'] = name
        config.write_settings(current)
        return call_inside_loop(config.read_settings)[0]['workspace_name']

    assert save_then_read('one') == 'one'
    # Naota wrote it itself, so the new name must appear without waiting for RECHECK_S.
    assert save_then_read('two') == 'two'
    hang_reads(config, '_settings_sig_now')
    from_memory = served_from_memory(config.read_settings, config._SETTINGS_SIG)
    assert from_memory['workspace_name'] == 'two'
    config._SETTINGS_SIG.drop()


def test_signed_in_request_guard_shares_the_kept_settings_signature():
    guard = body_after(server_source('config.py'), 'def auth_guard_check(', '\ndef ')
    assert '_SETTINGS_SIG.get()' in guard and 'SETTINGS_PATH.stat()' not in guard


def test_channel_accounts_answer_from_memory_and_a_save_is_seen_at_once(
    tmp_path, monkeypatch, hang_reads
):
    import channel_accounts

    monkeypatch.setattr(channel_accounts, 'STORE_PATH', tmp_path / 'channel_accounts.json')

    def account_ids():
        loaded = call_inside_loop(channel_accounts._load)[0]
        return [account['id'] for account in loaded['accounts']]

    channel_accounts._save({'version': 1, 'accounts': [{'id': 'a1'}]})
    assert account_ids() == ['a1']
    channel_accounts._save({'version': 1, 'accounts': [{'id': 'a1'}, {'id': 'a2'}]})
    assert account_ids() == ['a1', 'a2']
    # Every caller receives a private copy, so clearing one leaves the kept data whole.
    emptied, untouched = channel_accounts._load(), channel_accounts._load()
    emptied['accounts'].clear()
    assert len(untouched['accounts']) == 2 and len(channel_accounts._load()['accounts']) == 2
    hang_reads(channel_accounts, '_read_text')
    from_memory = served_from_memory(channel_accounts._load, channel_accounts._TEXT)
    assert len(from_memory['accounts']) == 2
    channel_accounts._TEXT.drop()


def test_chatbot_store_answers_from_memory(tmp_path, monkeypatch, hang_reads):
    import chatbot_store

    monkeypatch.setattr(chatbot_store, 'STORE_PATH', tmp_path / 'chatbots.json')
    chatbot_store._save({'version': 1, 'bots': [{'id': 'b1', 'accounts': []}]})
    loaded = call_inside_loop(chatbot_store._load)[0]
    assert [bot['id'] for bot in loaded['bots']] == ['b1']
    hang_reads(chatbot_store, '_read_text')
    from_memory = served_from_memory(chatbot_store._load, chatbot_store._TEXT)
    assert [bot['id'] for bot in from_memory['bots']] == ['b1']
    chatbot_store._TEXT.drop()


def test_hub_token_and_store_mtime_answer_from_memory(tmp_path, monkeypatch, hang_reads):
    import mcp_hub

    token_path = tmp_path / '.hub_token'
    monkeypatch.setattr(mcp_hub, '_TOKEN_PATH', token_path)
    token = mcp_hub.hub_token()
    assert token and token_path.read_text(encoding='utf-8').strip() == token
    assert mcp_hub.hub_token() == token  # first call writes the file, the second reads it
    hang_reads(mcp_hub, '_token_on_disk')
    assert served_from_memory(mcp_hub.hub_token, mcp_hub._TOKEN) == token
    store_mtime = mcp_hub._store_mtime()
    hang_reads(mcp_hub, '_store_mtime_now')
    assert served_from_memory(mcp_hub._store_mtime, mcp_hub._STORE_MTIME) == store_mtime
    mcp_hub._TOKEN.drop()
    mcp_hub._STORE_MTIME.drop()


def test_plugin_signature_answers_from_memory_until_invalidated(hang_reads):
    import plugins_host

    def signature_without_vault():
        return plugins_host._signature(None, scope_vault=False)

    plugins_host.invalidate()
    expected = signature_without_vault()
    hang_reads(plugins_host, '_signature_now')
    stored = plugins_host._SIGS._values[(None, False)]
    assert served_from_memory(signature_without_vault, stored) == expected
    plugins_host.invalidate()  # what the Plugins page and `naota_plugin` call after an edit
    assert plugins_host._SIGS._values == {}


def test_resolved_brain_paths_answer_from_memory(tmp_path, hang_reads):
    kept.forget_resolved()
    brain = tmp_path / 'brain'
    brain.mkdir()
    expected = kept.resolved(brain)
    assert expected == str(brain.resolve())
    hang_reads(kept._RESOLVED, '_read')
    stored = kept._RESOLVED._values[str(brain)]
    assert served_from_memory(lambda: kept.resolved(brain), stored) == expected
    kept.forget_resolved()


# ---- wiring, read from the server source ----

# These share and connect endpoints must stay plain `def` so FastAPI runs them on a worker
# thread instead of the event loop.
PLAIN_DEF_ENDPOINTS = (
    'share_xem',
    'share_raw',
    'share_asset',
    'share_sibling',
    'share_xem_html',
    'connect_catalog',
)


def test_main_py_uses_kept_values():
    main_py = server_source('main.py')
    assert (
        '_DEFAULT_BRAIN_DIR = kept.Value(' in main_py
        and 'return _DEFAULT_BRAIN_DIR.get()' in main_py
    )
    assert (
        'if brain and brain != "brain" and _BRAIN_IS_DIR.get(brain):\n        return brain'
        in main_py
    )
    assert 'return kept.resolved(root)' in main_py
    # Adding, removing or switching the default brain inside Naota shows up immediately.
    assert main_py.count('_brain_paths_changed()') >= 4
    for endpoint in PLAIN_DEF_ENDPOINTS:
        assert f'\ndef {endpoint}(' in main_py and f'async def {endpoint}(' not in main_py, endpoint
    health = body_after(main_py, 'async def health(request: Request):', '\n\n\n')
    assert 'cli_path = _HEALTH_CLI.get()' in health and 'find_claude_cli()' not in health
    warmup = body_after(main_py, 'async def _prime_kept_values():', '\n\n\n')
    assert 'await asyncio.wait_for(asyncio.to_thread(warm_all), timeout=10)' in warmup


THREADED_CALLS = (
    'for conn in await asyncio.to_thread(mcp_store.resolved, True):',
    "await asyncio.to_thread(_oauth_facts, oauth_mcp, conn['id'])",
    'await asyncio.to_thread(_last_notified)',
    'await asyncio.to_thread(_save_notified, fingerprint)',
)


def test_connect_health_does_its_reads_on_worker_threads():
    connect_health_py = server_source('connect_health.py')
    loop_body = body_after(connect_health_py, 'async def _loop():', '\ndef ')
    assert 'await asyncio.to_thread(probe_engines)' in loop_body
    assert 'await startup_smoke(await asyncio.to_thread(_app_version))' in loop_body
    for call in THREADED_CALLS:
        assert call in connect_health_py


def test_engine_notice_from_a_worker_thread_runs_on_the_loop():
    """probe_engines now runs off the loop, but the owner notice it sends is a coroutine that
    has to be scheduled on the loop."""
    import connect_health

    received = []

    async def fake_notice(text):
        received.append(text)

    async def runner():
        connect_health._main_loop = asyncio.get_running_loop()
        await asyncio.to_thread(connect_health._send, fake_notice('engine down'))
        polls = 0
        while not received and polls < 50:
            await asyncio.sleep(0.01)
            polls += 1

    asyncio.run(runner())
    connect_health._main_loop = None
    assert received == ['engine down']


def test_startup_warm_pass_limits_concurrent_sessions(monkeypatch):
    import mcp_client

    dial_limit = mcp_client._DIAL_SONG_SONG
    assert mcp_client.warm_parallel() == 3 < dial_limit
    # Env value -> expected parallelism: taken as given, capped at the dial limit, or the default.
    for raw, wanted in (('1', 1), ('99', dial_limit), ('x', 3)):
        monkeypatch.setenv('NAOTA_MCP_WARM_PARALLEL', raw)
        assert mcp_client.warm_parallel() == wanted
    warm_pool = body_after(
        server_source('mcp_client.py'), 'async def warm_pool(conns):', '\nasync def '
    )
    assert 'gate = asyncio.Semaphore(warm_parallel())' in warm_pool


if __name__ == '__main__':
    import sys

    try:
        import pytest  # noqa: F811
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
