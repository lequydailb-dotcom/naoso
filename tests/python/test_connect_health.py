"""connect_health: error classification, single checks, the sweep, snapshots and engine lamps."""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import time

import config
import connect_health
import mcp_store


def classify(err, ctx=None):
    if ctx is None:
        return connect_health.classify_error(err)
    return connect_health.classify_error(err, ctx)


def run(coro):
    return asyncio.run(coro)


# classify_error: every branch, in the right priority order.


def test_auth_errors_point_to_reconnect():
    for err in (
        'HTTP 401 Unauthorized',
        'TokenError: invalid_grant',
        'Failed to authenticate: OAuth session expired and could not be refreshed',
        'invalid token provided',
    ):
        kind, msg = classify(err)
        assert kind == 'auth', err
        assert 'Kết nối lại' in msg


def test_spawn_errors_blame_the_host_machine():
    for err in (
        'FileNotFoundError: uvx',
        "'uvx' is not recognized as an internal or external command",
        'process exited with code 1',
    ):
        kind, msg = classify(err)
        assert kind == 'spawn', err
        assert 'máy chạy Naota' in msg


def test_network_errors():
    for err in (
        'ReadTimeout: timed out',
        'ConnectError: getaddrinfo failed',
        'Server disconnected without response',
        'HTTP 503 Service Unavailable',
    ):
        kind, msg = classify(err)
        assert kind == 'net', err


def test_unknown_error_keeps_a_trimmed_original_message():
    kind, msg = classify('ValueError: something odd ' + 'x' * 300)
    assert kind == 'unknown'
    assert msg.startswith('ValueError')
    assert len(msg) <= 160


def test_auth_beats_network_when_both_match():
    # "401" and "timeout" in one string: auth wins because it comes with something to do.
    kind, _ = classify('401 unauthorized after timeout')
    assert kind == 'auth'


def test_status_code_inside_a_path_is_not_a_status():
    # 2026-11-10: a missing binary in a folder whose name contained "401" (a CI temp folder named
    # after the runner's pid) surfaced as "sign-in expired". Only a standalone code counts.
    for err in (
        "FileNotFoundError: [Errno 2] No such file or directory: '/tmp/jt-24013-ab/no-such-binary'",
        "FileNotFoundError: [Errno 2] No such file or directory: '/home/u401/bin/server'",
        "[WinError 2] The system cannot find the file specified: 'C:\\Users\\a\\app-401\\srv.exe' (ENOENT)",
        'process exited with code 1 (cwd /srv/401/naota)',
    ):
        kind, _ = classify(err)
        assert kind == 'spawn', (kind, err)
    # 503 buried in a path, with nothing else to go on, is unknown rather than "service down".
    kind, _ = classify('ValueError: bad manifest at /opt/packs/v503/pack.yaml')
    assert kind == 'unknown', kind


def test_real_status_codes_still_classify():
    auth_texts = (
        'HTTP 401',
        '401 Unauthorized',
        '(401)',
        'status_code=401',
        'error: 401, please sign in',
        "Client error '401 ' for url 'https://api.example.com/mcp'",
    )
    for err in auth_texts:
        kind, _ = classify(err)
        assert kind == 'auth', (kind, err)
    for err in ('HTTP 502 Bad Gateway', 'upstream returned 503', 'status=504'):
        kind, _ = classify(err)
        assert kind == 'net', (kind, err)
    composio = {'connector_id': 'composio'}
    kind, msg = classify('HTTP 401 from Composio', composio)
    assert kind == 'auth' and 'Composio' in msg
    kind, msg = classify('No such file: /tmp/jt-24013/x', composio)
    assert kind == 'spawn', kind


# check_one / sweep against a stand-in pool.


class StubPool:
    """Answers list_tools with a fixed list, or raises the given error; counts the dials."""

    def __init__(self, tools=None, raise_error=None):
        self.tools = [{'name': 'a'}, {'name': 'b'}] if tools is None else tools
        self.raise_error = raise_error
        self.calls = 0

    async def list_tools(self, spec, fresh=False):
        self.calls += 1
        if self.raise_error:
            raise self.raise_error
        return self.tools


def make_connection(conn_id='c1', **overrides):
    conn = dict(
        id=conn_id,
        label='Test',
        transport='http',
        url='http://example.local/mcp',
        headers={},
        args=[],
        env={},
        secrets={},
        config={},
        auth='apikey',
    )
    conn.update(overrides)
    return conn


def fresh_check(conn, pool):
    connect_health._state.clear()
    return run(connect_health.check_one(conn, pool))


def test_healthy_connection_is_recorded():
    record = fresh_check(make_connection(), StubPool())
    assert record['ok'] is True and record['tools'] == 2
    assert connect_health.snapshot()['c1']['ok'] is True


def test_auth_failure_is_recorded_with_advice():
    pool = StubPool(raise_error=RuntimeError('HTTP 401 unauthorized'))
    record = fresh_check(make_connection(), pool)
    assert record['ok'] is False and record['kind'] == 'auth'
    assert 'Kết nối lại' in record['message']


def test_unfinished_oauth_is_red_without_dialling():
    """A half-done OAuth connection (never got a token) must show red with the real reason and
    never dial the server. The Meta Ads case: an orphan connection looked like a real account and
    sat green on the UI."""
    pool = StubPool()
    record = fresh_check(make_connection('orphan', auth='oauth'), pool)
    assert record['ok'] is False and record['kind'] == 'auth'
    assert 'Chưa hoàn tất đăng nhập' in record['message']
    assert pool.calls == 0


def test_virtual_connector_is_always_alive():
    """A connector with no url and no command (its tools come from a plugin) must not go red."""
    pool = StubPool(raise_error=RuntimeError('would explode'))
    record = fresh_check(make_connection(url='', command=''), pool)
    assert record['ok'] is True
    assert pool.calls == 0


def test_one_broken_connection_does_not_abort_the_sweep(monkeypatch):
    connect_health._state.clear()

    class FailsForOne(StubPool):
        async def list_tools(self, spec, fresh=False):
            self.calls += 1
            if spec['key'] == 'die1':
                raise RuntimeError('timed out')
            return self.tools

    connections = [make_connection('ok1'), make_connection('die1'), make_connection('ok2')]
    monkeypatch.setattr(mcp_store, 'resolved', lambda enabled_only=True: connections)
    swept = run(connect_health.sweep(FailsForOne()))
    snap = connect_health.snapshot()
    assert swept == 3
    assert snap['ok1']['ok'] and snap['ok2']['ok']
    assert snap['die1']['kind'] == 'net'


def test_check_by_unknown_id(monkeypatch):
    monkeypatch.setattr(mcp_store, 'resolved', lambda enabled_only=False: [])
    record = run(connect_health.check_by_id('ma'))
    assert record['ok'] is False and 'Không tìm thấy' in record['message']


def test_forget_drops_the_state():
    fresh_check(make_connection('gone'), StubPool())
    assert 'gone' in connect_health.snapshot()
    connect_health.forget('gone')
    assert 'gone' not in connect_health.snapshot()


def test_snapshot_is_a_copy():
    fresh_check(make_connection('s1'), StubPool())
    snap = connect_health.snapshot()
    snap['s1']['ok'] = False
    assert connect_health.snapshot()['s1']['ok'] is True


# Engine lamps (is the brain itself signed in?).


def reset_engine_lamps():
    connect_health._engines.clear()
    connect_health.on_engine_down = None


def use_settings(monkeypatch, settings):
    monkeypatch.setattr(config, 'read_settings', lambda: settings)


def main_provider(provider, model=None):
    main = {'provider': provider}
    if model is not None:
        main['model'] = model
    return {'model': {'main': main}}


def claude_credentials_look_fine(monkeypatch):
    monkeypatch.setattr(connect_health, 'probe_claude_credentials', lambda path=None: (True, ''))


def test_real_claude_auth_error_lights_the_lamp():
    """The exact error text from the incident has to turn the lamp red."""
    reset_engine_lamps()
    lit = connect_health.flag_engine_auth_error(
        'claude', 'Failed to authenticate: OAuth session expired and could not be refreshed'
    )
    assert lit is True
    assert connect_health.engines_snapshot()['claude']['ok'] is False


def test_codex_refresh_token_errors_light_the_lamp(monkeypatch):
    """Real error texts from the incident: Codex lost its session but phrased it differently.

    None of them matched the old patterns, so the lamp stayed dark and the user saw three error
    bubbles in a row with nobody telling them to sign in again.

    The user must be simulated as being ON the ChatGPT plan: engines_snapshot() deliberately only
    returns lamps for brains currently in use (see engines_in_use), otherwise an OpenRouter machine
    would keep nagging "the claude brain lost its sign-in". With no provider set the default is
    claude and the freshly lit codex lamp is filtered out. The old test missed exactly that and was
    red, yet it never ran in CI (no __main__ block), so nobody noticed.
    """
    monkeypatch.setattr(connect_health, 'engines_in_use', lambda: {'codex'})
    for raw in (
        'Codex: Your access token could not be refreshed because your refresh token '
        'was already used. Please log out and sign in again.',
        'Your refresh token was already used.',
        'Please log out and sign in again.',
    ):
        reset_engine_lamps()
        assert connect_health.flag_engine_auth_error('codex', raw) is True, raw
        assert connect_health.engines_snapshot()['codex']['ok'] is False


def test_ordinary_output_does_not_light_the_lamp():
    reset_engine_lamps()
    assert connect_health.flag_engine_auth_error('claude', 'Doanh thu hôm nay 5 triệu.') is False
    assert 'claude' not in connect_health.engines_snapshot()


def test_one_alert_per_outage():
    """An outage pings Telegram ONCE; repeats stay quiet; recovering and failing again pings again."""
    reset_engine_lamps()
    alerts = []
    connect_health.on_engine_down = alerts.append
    for _ in range(2):
        connect_health.flag_engine_auth_error('claude', 'failed to authenticate')
    assert len(alerts) == 1 and 'claude' in alerts[0]
    connect_health.engine_run_ok('claude')
    assert connect_health.engines_snapshot()['claude']['ok'] is True
    connect_health.flag_engine_auth_error('claude', 'failed to authenticate')
    assert len(alerts) == 2
    reset_engine_lamps()


def test_probe_does_not_override_a_lamp_set_by_a_real_run(monkeypatch):
    """A red lamp from an actual run (source=run) outranks a guess from the token file."""
    reset_engine_lamps()
    use_settings(monkeypatch, main_provider('anthropic-cli'))
    claude_credentials_look_fine(monkeypatch)
    connect_health.flag_engine_auth_error('claude', 'failed to authenticate')
    connect_health.probe_engines()
    assert connect_health.engines_snapshot()['claude']['ok'] is False
    reset_engine_lamps()


def test_api_key_mode_needs_no_cli_sign_in(monkeypatch):
    """Running Claude on an API KEY has no CLI session to lose, so the probe must not say
    "not signed in" even on a machine that never signed in to Claude Code. The incident: the user
    had everything connected on the Models page and the "no AI model connected" banner still hung."""
    reset_engine_lamps()
    settings = main_provider('anthropic-cli')
    settings['model'].update(claude_auth='api_key', anthropic_api_key='sk-test')
    use_settings(monkeypatch, settings)
    monkeypatch.setattr(
        connect_health,
        'probe_claude_credentials',
        lambda path=None: (False, 'Chưa đăng nhập Claude Code trên máy này.'),
    )
    connect_health.probe_engines()
    assert connect_health.engines_snapshot()['claude']['ok'] is True
    reset_engine_lamps()


def test_banner_only_watches_the_main_model(monkeypatch):
    """The "no AI model connected" banner is about the MAIN model only. The background model is
    not watched here, even when it names a specific Claude model (haiku, as the UI itself suggests
    to save quota): background work has _FallbackChain, so if Claude dies it carries on with the
    chat brain and Naota still works. Both false alarms came through exactly this gap (main on
    Codex, background still pointing at Claude)."""
    background_choices = (
        {'provider': 'anthropic-cli', 'model': ''},
        {'provider': 'anthropic-cli', 'model': 'haiku'},
        {'provider': 'gemini-cli', 'model': 'gemini-2.5-pro'},
    )
    for background in background_choices:
        settings = main_provider('openai-oauth', 'gpt-5.6-terra')
        settings['model']['auxiliary'] = background
        use_settings(monkeypatch, settings)
        assert connect_health.engines_in_use() == {'codex'}, background
    # An API provider as main (key based, errors shown in place) means no lamp at all.
    use_settings(monkeypatch, main_provider('openrouter', 'openai/gpt-4o-mini'))
    assert connect_health.engines_in_use() == set()


def test_codex_lamp_follows_the_oauth_token(monkeypatch):
    """With the ChatGPT plan as main, the codex lamp must really exist: no or lost OAuth means red,
    a token means green. This lamp used to be missing (no probe, nobody called flag), so even a
    real ChatGPT disconnect raised no banner."""
    reset_engine_lamps()
    settings = main_provider('openai-oauth', 'gpt-5.6-terra')
    settings['model']['openai_oauth'] = {}
    use_settings(monkeypatch, settings)
    connect_health.probe_engines()
    record = connect_health.engines_snapshot().get('codex')
    assert record and record['ok'] is False and 'ChatGPT' in record['message']
    # A token turns it green (status() reads settings only, no network).
    settings['model']['openai_oauth'] = {'access_token': 'tok', 'refresh_token': 'r'}
    connect_health.probe_engines()
    assert connect_health.engines_snapshot()['codex']['ok'] is True
    reset_engine_lamps()


def test_no_telegram_alert_for_a_brain_that_is_not_main(monkeypatch):
    """A background run on Claude finds the sign-in gone on a machine whose main is Codex: the lamp
    is recorded but no "Naota cannot be used yet" Telegram goes out. That sentence would be false
    for that user (background work already carried on with the chat brain)."""
    reset_engine_lamps()
    use_settings(monkeypatch, main_provider('openai-oauth', 'gpt-5.6-terra'))
    alerts = []
    connect_health.on_engine_down = alerts.append
    connect_health.flag_engine_auth_error('claude', 'failed to authenticate')
    assert alerts == []
    # The main model's own lamp still has to alert.
    connect_health.flag_engine_auth_error('codex', 'please log out and sign in again')
    assert len(alerts) == 1 and 'codex' in alerts[0]
    reset_engine_lamps()


def test_reconnect_clears_even_a_run_lamp(monkeypatch):
    """Signing in again or changing the Models page makes older evidence stale, including a red
    lamp from a run: it must turn green AT ONCE, not after the 10 minute probe cycle."""
    reset_engine_lamps()
    use_settings(monkeypatch, main_provider('anthropic-cli'))
    claude_credentials_look_fine(monkeypatch)
    connect_health.flag_engine_auth_error('claude', 'failed to authenticate')
    assert connect_health.engines_snapshot()['claude']['ok'] is False
    connect_health.engine_reconnected('claude')
    assert connect_health.engines_snapshot()['claude']['ok'] is True
    reset_engine_lamps()


def write_oauth(path, oauth):
    path.write_text(json.dumps({'claudeAiOauth': oauth}), encoding='utf-8')


def test_claude_credentials_file_cases(tmp_path, monkeypatch):
    # Force non-darwin so the "no file" branch does not fall through to Keychain on a Mac.
    monkeypatch.setattr(connect_health.sys, 'platform', 'linux')
    cred_file = tmp_path / 'cred.json'
    # No file yet.
    ok, msg = connect_health.probe_claude_credentials(cred_file)
    assert ok is False and 'Chưa đăng nhập' in msg
    # A refresh token keeps it alive even when the access token expired.
    write_oauth(cred_file, {'refreshToken': 'r', 'expiresAt': 1})
    assert connect_health.probe_claude_credentials(cred_file)[0] is True
    # No refresh token but the access token is still valid: alive.
    write_oauth(cred_file, {'expiresAt': (time.time() + 3600) * 1000})
    assert connect_health.probe_claude_credentials(cred_file)[0] is True
    # No refresh token and expired: dead, with the reason.
    write_oauth(cred_file, {'expiresAt': 1000})
    ok, msg = connect_health.probe_claude_credentials(cred_file)
    assert ok is False and 'hết hạn' in msg


def test_mac_reads_keychain_instead_of_false_alarm(tmp_path, monkeypatch):
    """On macOS Claude Code stores OAuth in the Keychain with NO ~/.claude/.credentials.json, so
    the old probe wrongly concluded "not signed in" and a red banner hung forever while the brain
    worked fine. The darwin branch must ask the Keychain, and when that is inconclusive treat it
    as alive (better to miss one than to cry wolf)."""
    missing = tmp_path / 'khong-ton-tai.json'
    monkeypatch.setattr(connect_health.sys, 'platform', 'darwin')

    def keychain_returns(creds, certain):
        monkeypatch.setattr(connect_health, '_mac_keychain_creds', lambda: (creds, certain))

    # Keychain holds credentials with a refresh token: alive.
    keychain_returns({'claudeAiOauth': {'refreshToken': 'r'}}, True)
    assert connect_health.probe_claude_credentials(missing)[0] is True
    # Keychain is sure there is no item: genuinely not signed in.
    keychain_returns(None, True)
    ok, msg = connect_health.probe_claude_credentials(missing)
    assert ok is False and 'Chưa đăng nhập' in msg
    # Inconclusive (security blocked, hung, bad JSON): alive, no false alarm.
    keychain_returns(None, False)
    assert connect_health.probe_claude_credentials(missing)[0] is True
    # Item present but expired with no refresh token: dead, with the expiry reason.
    keychain_returns({'claudeAiOauth': {'expiresAt': 1000}}, True)
    ok, msg = connect_health.probe_claude_credentials(missing)
    assert ok is False and 'hết hạn' in msg


if __name__ == '__main__':
    # CI runs EACH FILE as a script (`python tests/python/test_x.py`), not through pytest.
    # Without this block the file only defines functions and exits 0: "green" without a single
    # assertion having run. Seven files were once like that, and four of their assertions were RED
    # with nobody aware (see CHANGELOG).
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
