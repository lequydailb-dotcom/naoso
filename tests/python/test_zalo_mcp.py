"""The trimmed-down Zalo Agent MCP integration: catalog entry, removed listener, docs and QR login."""

import io
import json
import os
import tempfile

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-zalo-mcp-'))

import mcp_catalog  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_login  # noqa: E402


failed = []


def check(name: str, condition: bool) -> None:
    print(('PASS: ' if condition else 'FAIL: ') + name)
    if not condition:
        failed.append(name)


def read_text(relative):
    return (ROOT / relative).read_text(encoding='utf-8')


READ_TOOLS = {
    'zalo_get_messages',
    'zalo_get_history',
    'zalo_list_threads',
    'zalo_search_threads',
    'zalo_view_media',
    'zalo_search_history',
    'zalo_get_group_joins',
    'zalo_list_join_requests',
    'zalo_get_labels',
}
OTHER_DOCUMENTED_TOOLS = {'zalo_mark_read', 'zalo_send_message', 'zalo_review_join_requests'}
OLD_PLUGIN_FILES = (
    'system/plugins/zalo-rule/plugin.py',
    'system/plugins/zalo-rule/plugin.yaml',
    'system/plugins/zalo-send/plugin.py',
    'system/plugins/zalo-send/plugin.yaml',
)

catalog = json.loads(read_text('system/mcp-catalog.json'))
zalo_entry = next(c for c in catalog['connectors'] if c['id'] == 'zalo')
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
console_source = read_text('dashboard/console.js')
zalo_doc = read_text('docs/12-zalo.md')
system_prompt = read_text('CLAUDE.md')


def catalog_entry():
    release_prefix = 'https://codeload.github.com/vuongtex/naota-zalo/tar.gz/refs/tags/v'
    check(
        'the catalog runs our own naota-zalo CLI pinned to a release tag, cache first',
        zalo_entry['command'] == 'npx'
        and zalo_entry['args'] == ['-y', '--prefer-offline', zalo_cli.CLI_PACKAGE, 'mcp', 'start']
        and zalo_cli.CLI_PACKAGE.startswith(release_prefix),
    )
    legacy = {'command': 'npx', 'args': ['-y', 'zalo-agent-cli@1.6.2', 'mcp', 'start']}
    check(
        'a Zalo connection signed in with 1.6.2 moves to the new build by itself (lenh_cu)',
        legacy in zalo_entry['lenh_cu'],
    )
    check(
        'the catalog lists all nine read tools', set(zalo_entry['tool_meta']['read']) == READ_TOOLS
    )
    check(
        'mark-read counts as a write and send-message as dangerous',
        mcp_catalog.classify(zalo_entry, 'zalo_mark_read') == 'write'
        and mcp_catalog.classify(zalo_entry, 'zalo_send_message') == 'danger',
    )


def listener_is_gone():
    check(
        'the backend has no old Zalo listener or webhook left',
        'zalo_listener_feature' not in main_source
        and '/hook/zalo' not in main_source
        and not (SERVER / 'zalo_listener.py').exists()
        and not (SERVER / 'zalo_rules.py').exists(),
    )
    check(
        'start-up re-enables the connector and then drops the old listener settings',
        'listener = settings.pop("zalo_listener", None)' in main_source
        and 'mcp_store.update_connection(connector_id, {"enabled": True})' in main_source,
    )
    check(
        'the dashboard no longer hangs a listener panel on the Zalo card',
        'con.id === "zalo" ? zaloListenerPanel' not in console_source
        and '\n    wireZaloListener(el);' not in console_source,
    )
    check(
        'both old Zalo plugins have been removed',
        not any((ROOT / path).exists() for path in OLD_PLUGIN_FILES),
    )


def docs_and_prompt():
    guide_url = 'https://github.com/vuongtex/naota/blob/main/docs/12-zalo.md'
    check(
        'the guide button in the catalog opens the GitHub doc',
        zalo_entry['auth']['guide_url'] == guide_url,
    )
    check(
        'the doc names all eleven tools and links the naota-zalo repo',
        all(tool in zalo_doc for tool in READ_TOOLS | OTHER_DOCUMENTED_TOOLS)
        and 'https://github.com/vuongtex/naota-zalo' in zalo_doc,
    )
    check(
        'the prompt allows sending directly, with no listener or old tool involved',
        'do NOT demand a listener be' in system_prompt
        and 'do NOT check any "currently listening"' in system_prompt
        and 'do NOT use the old `naota_zalo_send` tool' in system_prompt,
    )


# QR login: the CLI reports trouble as {"event": "login_error", "message": ...} (src/commands/login.js).
# NAOSO once only looked for "error"/"failed", so an expired or rejected QR showed no real reason.
class ScriptedLoginProcess:
    def __init__(self, lines):
        self.stdout = io.StringIO(''.join(line + '\n' for line in lines))
        self.stderr = io.StringIO('')

    def wait(self, timeout=None):
        return 0


def run_login_reader(lines):
    session_id = 'test-' + str(len(zalo_login._sessions))
    zalo_login._sessions[session_id] = {
        'state': 'starting',
        'qr': '',
        'label': 't',
        'conn_id': '',
        'error': '',
        'proc': ScriptedLoginProcess(lines),
        'home': tempfile.mkdtemp(),
        'ts': 0,
    }
    zalo_login._reader(session_id)
    return zalo_login._sessions.pop(session_id)


def qr_login_error():
    session = run_login_reader(
        [
            '{"event":"qr_server","port":18927,"publicUrl":null}',
            '{"event":"qr","dataUrl":"data:image/png;base64,AAAA"}',
            '{"event":"login_error","message":"QR code expired"}',
        ]
    )
    check(
        "QR login: a login_error event shows the CLI's own error text",
        session['state'] == 'error' and session['error'] == 'QR code expired',
    )


catalog_entry()
listener_is_gone()
docs_and_prompt()
qr_login_error()

if failed:
    raise SystemExit(f"{len(failed)} kiểm tra lỗi: {', '.join(failed)}")

print('OK: Zalo Agent MCP tối giản')
