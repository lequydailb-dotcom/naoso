"""An npx connector whose npm cache holds an outdated package list heals itself.

    python tests/run.py npm_stale_metadata      (offline; a fake MCP server plays the part of npx)

What happened: every zalo_* tool failed with "ETARGET No matching version found for
zca-js@^2.4.0". The Zalo connector starts `npx -y --prefer-offline <naota-zalo tarball> mcp
start` with HOME pointing at its own connector home, and that npm cache still had the zca-js
version list from before 2.4.0 existed. `--prefer-offline` trusts a cached list no matter its
age, so every start failed and Check simply relaunched the identical command. The repair: a
start that fails this way flags the next start to use `--prefer-online` (which refreshes the
list), and the Zalo CLI path retries once on its own.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import sys
import tempfile
from pathlib import Path

import connect_health
import mcp_client
import npx_cache
import zalo_cli

ETARGET = (
    'npm error code ETARGET\n'
    'npm error notarget No matching version found for zca-js@^2.4.0.\n'
    'npm error notarget In most cases you or one of your dependencies are requesting\n'
)

# A stand-in for npx: with --prefer-offline it fails exactly like npm on a stale cache;
# with --prefer-online it completes the MCP handshake and lists one tool.
FAKE_NPX_SOURCE = (
    r"""
import json
import sys
if "--prefer-online" not in sys.argv:
    sys.stderr.write(%r)
    sys.exit(1)
for raw in sys.stdin:
    msg = json.loads(raw)
    if msg.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {}}}), flush=True)
    elif msg.get("method") == "tools/list":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [{"name": "zalo_ping"}]}}),
              flush=True)
"""
    % ETARGET
)

TARBALL_ARGS = ['-y', '--prefer-offline', 'https://x/v1.16.0.tar.gz', 'mcp', 'start']
ZALO_SEND = (['msg', 'send'], ['T1', 'hi'])


def test_detects_npm_stale_metadata_only():
    assert npx_cache.stale_metadata(ETARGET)
    assert npx_cache.stale_metadata('npm ERR! code ETARGET')
    assert not npx_cache.stale_metadata("Error: Cannot find module 'ajv'")
    assert not npx_cache.stale_metadata('')
    # A stack trace that merely contains the letters "etarget" must not trigger a resend.
    look_alike = 'TypeError: x is undefined\n    at deleteTarget (msg.js:12)'
    assert not npx_cache.stale_metadata(
        look_alike
    ), "a word that only contains 'etarget' must not rerun a CLI send"


def test_online_args_swaps_only_prefer_offline():
    expected = ['-y', '--prefer-online', 'https://x/v1.16.0.tar.gz', 'mcp', 'start']
    assert npx_cache.online_args(TARBALL_ARGS) == expected
    assert npx_cache.online_args(['-y', 'pkg']) == ['-y', 'pkg']


def write_fake_npx() -> Path:
    script = Path(tempfile.mkdtemp(prefix='naota-npm-stale-')) / 'fake_npx.py'
    script.write_text(FAKE_NPX_SOURCE, encoding='utf-8')
    return script


def test_a_failed_start_on_stale_metadata_makes_the_next_one_online():
    script = write_fake_npx()
    argv = [str(script), '-y', '--prefer-offline', 'pkg', 'mcp', 'start']
    pool_key = 'zalo-test-2273'
    npx_cache.online_done(pool_key)

    def new_session():
        return mcp_client.McpStdioSession(sys.executable, argv, key=pool_key)

    async def scenario():
        stale = new_session()
        try:
            await stale.ensure_init()
            raise AssertionError('the stale start must fail')
        except AssertionError:
            raise
        except Exception:
            pass
        finally:
            await stale.close()
        assert npx_cache.online_pending(
            pool_key
        ), 'the failure is remembered for the next start, not on the session'

        # The pool throws away a session whose handshake failed; the replacement starts online.
        refreshed = new_session()
        try:
            assert '--prefer-online' in refreshed._argv()
            tools = await refreshed.list_tools()
            assert [tool['name'] for tool in tools] == ['zalo_ping']
        finally:
            await refreshed.close()
        assert not npx_cache.online_pending(
            pool_key
        ), 'once through, later starts go back to --prefer-offline'

        later = new_session()
        later_argv = later._argv()
        assert '--prefer-offline' in later_argv and '--prefer-online' not in later_argv

    asyncio.run(scenario())


def test_check_names_the_stale_cache_for_an_npx_connector():
    npx_conn = {'command': 'npx', 'args': list(TARBALL_ARGS)}
    kind, message = connect_health.classify_error(
        'RuntimeError: process đóng stdout (' + ETARGET + ')', npx_conn
    )
    assert kind == 'install' and 'npm' in message

    kind, _ = connect_health.classify_error(ETARGET, {'command': 'uvx', 'args': ['x']})
    assert kind != 'install', 'only an npx connection can be repaired this way'

    # Pinned version with no --prefer-offline: refreshing the cache cannot help.
    _, message = connect_health.classify_error(
        ETARGET, {'command': 'npx', 'args': ['-y', 'some-mcp@9.9.9']}
    )
    assert (
        'danh sách phiên bản cũ' not in message
    ), 'without --prefer-offline a fresh start changes nothing: the version is really missing'


def stub_zalo_cli(monkeypatch, fake_run):
    """Route zalo_cli through npx and replace the process runner with `fake_run`."""
    monkeypatch.setattr(zalo_cli, 'direct_command', lambda: None)
    monkeypatch.setattr(zalo_cli, 'start_install', lambda: None)
    monkeypatch.setattr(zalo_cli, 'npx_command', lambda: ['npx'])
    monkeypatch.setattr(zalo_cli, 'run', fake_run)


def send_via_cli():
    return asyncio.run(zalo_cli.run_cli({'home': '/h'}, *ZALO_SEND))


def test_zalo_cli_retries_once_online(monkeypatch):
    launched = []

    async def fake_run(argv, home, timeout=0):
        launched.append(list(argv))
        if '--prefer-online' in argv:
            return 0, '{"ok": true}', ''
        return 1, '', ETARGET

    stub_zalo_cli(monkeypatch, fake_run)
    ok, data, err = send_via_cli()
    assert ok and data == {'ok': True}, err
    assert (
        len(launched) == 2
        and '--prefer-offline' in launched[0]
        and '--prefer-online' in launched[1]
    )


def test_zalo_cli_does_not_retry_other_failures(monkeypatch):
    launched = []

    async def fake_run(argv, home, timeout=0):
        launched.append(list(argv))
        return 1, '', "Error: Cannot find module 'zca-js'"

    stub_zalo_cli(monkeypatch, fake_run)
    ok, _, _ = send_via_cli()
    assert not ok and len(launched) == 1
