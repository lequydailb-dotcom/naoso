"""An npx-launched connector recovers on its own when npm's cached version list is out of date.

Run alone, offline:  python tests/run.py npm_stale_metadata
(a small fake MCP server stands in for npx)

The incident: every zalo_* tool failed with "ETARGET No matching version found for
zca-js@^2.4.0". The Zalo connector runs `npx -y --prefer-offline <naota-zalo tarball> mcp start`
with HOME set to its private connector home, and the npm cache in there still held the zca-js
version list from before 2.4.0 was published. `--prefer-offline` believes a cached list however
old it is, so each start failed the same way and Check just relaunched the same command.

The fix pinned here: a start that fails this way marks the following start to use
`--prefer-online`, which refreshes the list, and the Zalo CLI path retries once by itself.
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

# Fake npx. Started with --prefer-offline it fails the way npm does on a stale cache; with
# --prefer-online it answers the MCP handshake and offers a single tool.
FAKE_NPX_SOURCE = (
    r"""
import json
import sys


def reply(request, result):
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)


if "--prefer-online" not in sys.argv:
    sys.stderr.write(%r)
    sys.exit(1)
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        reply(request, {"capabilities": {}})
    elif method == "tools/list":
        reply(request, {"tools": [{"name": "zalo_ping"}]})
"""
    % ETARGET
)

TARBALL_ARGS = ['-y', '--prefer-offline', 'https://x/v1.16.0.tar.gz', 'mcp', 'start']
ZALO_SEND = (['msg', 'send'], ['T1', 'hi'])


def test_only_npm_stale_metadata_is_recognised():
    for real_failure in (ETARGET, 'npm ERR! code ETARGET'):
        assert npx_cache.stale_metadata(real_failure)
    for unrelated in ("Error: Cannot find module 'ajv'", ''):
        assert not npx_cache.stale_metadata(unrelated)
    # "etarget" hidden inside an ordinary word (deleteTarget) must not cause a CLI resend.
    trace = 'TypeError: x is undefined\n    at deleteTarget (msg.js:12)'
    assert not npx_cache.stale_metadata(
        trace
    ), "a word that only contains 'etarget' must not rerun a CLI send"


def test_online_args_replaces_just_the_offline_flag():
    swapped = ['-y', '--prefer-online', 'https://x/v1.16.0.tar.gz', 'mcp', 'start']
    assert npx_cache.online_args(TARBALL_ARGS) == swapped
    assert npx_cache.online_args(['-y', 'pkg']) == ['-y', 'pkg']


def fake_npx_script() -> Path:
    folder = Path(tempfile.mkdtemp(prefix='naota-npm-stale-'))
    script = folder / 'fake_npx.py'
    script.write_text(FAKE_NPX_SOURCE, encoding='utf-8')
    return script


def test_stale_failure_switches_the_following_start_online():
    script = fake_npx_script()
    argv = [str(script), '-y', '--prefer-offline', 'pkg', 'mcp', 'start']
    pool_key = 'zalo-test-2273'
    npx_cache.online_done(pool_key)

    def open_session():
        return mcp_client.McpStdioSession(sys.executable, argv, key=pool_key)

    async def stale_start_fails():
        session = open_session()
        try:
            await session.ensure_init()
        except Exception:
            return
        finally:
            await session.close()
        raise AssertionError('the stale start must fail')

    async def scenario():
        await stale_start_fails()
        assert npx_cache.online_pending(
            pool_key
        ), 'the failure is remembered for the next start, not on the session'

        # The pool drops a session whose handshake failed; the one that replaces it goes online.
        replacement = open_session()
        try:
            assert '--prefer-online' in replacement._argv()
            listed = await replacement.list_tools()
            assert [tool['name'] for tool in listed] == ['zalo_ping']
        finally:
            await replacement.close()
        assert not npx_cache.online_pending(
            pool_key
        ), 'once through, later starts go back to --prefer-offline'

        next_argv = open_session()._argv()
        assert '--prefer-offline' in next_argv and '--prefer-online' not in next_argv

    asyncio.run(scenario())


def test_check_reports_the_stale_cache_for_npx_only():
    tarball_connection = {'command': 'npx', 'args': list(TARBALL_ARGS)}
    closed_stdout = 'RuntimeError: process đóng stdout (' + ETARGET + ')'
    kind, message = connect_health.classify_error(closed_stdout, tarball_connection)
    assert kind == 'install' and 'npm' in message

    kind, _ = connect_health.classify_error(ETARGET, {'command': 'uvx', 'args': ['x']})
    assert kind != 'install', 'only an npx connection can be repaired this way'

    # A pinned version launched without --prefer-offline: a cache refresh cannot help there.
    pinned = {'command': 'npx', 'args': ['-y', 'some-mcp@9.9.9']}
    _, message = connect_health.classify_error(ETARGET, pinned)
    assert (
        'danh sách phiên bản cũ' not in message
    ), 'without --prefer-offline a fresh start changes nothing: the version is really missing'


def route_zalo_cli_through(monkeypatch, fake_run):
    """Make zalo_cli launch through npx, with `fake_run` in place of the real process runner."""
    replacements = {
        'direct_command': lambda: None,
        'start_install': lambda: None,
        'npx_command': lambda: ['npx'],
        'run': fake_run,
    }
    for name, value in replacements.items():
        monkeypatch.setattr(zalo_cli, name, value)


def send_message():
    return asyncio.run(zalo_cli.run_cli({'home': '/h'}, *ZALO_SEND))


def test_zalo_cli_tries_again_online_once(monkeypatch):
    launches = []

    async def fake_run(argv, home, timeout=0):
        launches.append(list(argv))
        if '--prefer-online' in argv:
            return 0, '{"ok": true}', ''
        return 1, '', ETARGET

    route_zalo_cli_through(monkeypatch, fake_run)
    ok, data, err = send_message()
    assert ok and data == {'ok': True}, err
    first, second = (launches + [[], []])[:2]
    assert len(launches) == 2 and '--prefer-offline' in first and '--prefer-online' in second


def test_zalo_cli_leaves_other_failures_alone(monkeypatch):
    launches = []

    async def fake_run(argv, home, timeout=0):
        launches.append(list(argv))
        return 1, '', "Error: Cannot find module 'zca-js'"

    route_zalo_cli_through(monkeypatch, fake_run)
    ok, _, _ = send_message()
    assert not ok and len(launches) == 1
