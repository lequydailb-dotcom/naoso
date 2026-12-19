"""Built-in connectors (Substack, Botcake) must go through tool discovery like any other.

Run directly: python tests/python/test_mcp_connector_internal.py

No pytest needed and no network: `list_tools` of both modules returns a fixed list.

The symptom, confirmed in the code: a Substack connection switched on, full permission, a live
token, "Connected" on the Connections page, and yet no brain could call a single one of its
tools, with no error line anywhere.

The cause: three places asked the same question, "does this connection have a server to dial",
and each answered it with its own hand-written `not (url or command)`:

  - `mcp_client.discover_resolved`  drops it from discovery (this is where the tools vanished)
  - `mcp_hub.validate_connection`   makes the Test button say "fine" without trying anything
  - `connect_health`                keeps the health light green forever

The `internal` transport calls a Python module inside the repo, so it has neither a url nor a
command and lands squarely in the "no server" branch. The last two were worse than the first:
they reported that all was well, which left no way to notice the first one was broken.

The fix is ONE shared helper, `mcp_client.co_server_de_dial`. This file checks its behaviour and
also that all three places really call it, since the original bug was three copies drifting.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path)
import asyncio
import sys
from pathlib import Path

import mcp_client

failures = []


def check(name, cond, detail=''):
    note = ('  [' + repr(detail) + ']') if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


def connection(**overrides):
    """A connection shaped like `mcp_store.resolved()` output, with `overrides` applied.

    Built fresh on every call so no two connections share a list or dict.
    """
    fields = {
        'id': 'c1',
        'connector_id': 'x',
        'label': 'X',
        'slug': 'x',
        'namespace': 'x',
        'transport': 'http',
        'url': '',
        'command': '',
        'args': [],
        'headers': {},
        'env': {},
        'internal': '',
        'secrets': {},
        'config': {},
        'perm': 'full',
        'deny_tools': [],
        'is_default': False,
        'auth': None,
        'connector': {},
    }
    fields.update(overrides)
    return fields


def built_in(module, conn_id, **extra):
    return connection(
        id=conn_id,
        connector_id=module,
        namespace=module,
        transport='internal',
        internal=module,
        **extra,
    )


SUBSTACK = built_in('substack', 'c_sub', secrets={'token': 'x', 'publication': 'y'})
BOTCAKE = built_in('botcake', 'c_bc')
# A connection that only holds an OAuth token for a plugin (Meta Ads Graph API). This is what
# the original guard was written to skip, and it must still be skipped.
OAUTH_ONLY = connection(id='c_meta', connector_id='meta-ads-graph', namespace='meta', auth='oauth')

DIAL_CASES = (
    ('internal Substack: CÓ server để dial', SUBSTACK, True),
    ('internal Botcake: CÓ server để dial', BOTCAKE, True),
    ('OAuth-only: KHÔNG (đây là thứ câu chặn sinh ra để loại)', OAUTH_ONLY, False),
    ('http có url: CÓ', connection(url='https://a.b/mcp'), True),
    ('stdio có command: CÓ', connection(transport='stdio', command='npx'), True),
    # A broken record: letting it through would only turn a silent failure into a KeyError
    # on every discovery pass.
    ('internal mà thiếu tên module: KHÔNG', connection(transport='internal', internal=''), False),
    (
        'internal với tên module lạ: KHÔNG',
        connection(transport='internal', internal='khong-co-that'),
        False,
    ),
)


def server_text(filename):
    return (Path(SERVER) / filename).read_text(encoding='utf-8')


def handwritten_guards(source):
    """Code lines (comments skipped) that still test url and command by hand."""
    found = []
    for line in source.split('\n'):
        if line.strip().startswith('#'):
            continue
        tests_both = 'get("url")' in line and 'get("command")' in line
        if tests_both and ('if not' in line or 'continue' in line):
            found.append(line.strip())
    return found


def dial_question():
    for name, conn, expected in DIAL_CASES:
        answer = mcp_client.co_server_de_dial(conn)
        check(name, answer if expected else not answer)


def discovery_sees_built_in_tools():
    tools, route = asyncio.run(mcp_client.discover_resolved([SUBSTACK, BOTCAKE, OAUTH_ONLY]))
    names = [tool['fn'] for tool in tools]
    check('Substack ra tool', any(name.startswith('substack__') for name in names), names[:4])
    check('Botcake ra tool', any(name.startswith('botcake__') for name in names), names[:4])
    check(
        'OAuth-only KHÔNG ra tool nào', not any(name.startswith('meta__') for name in names), names
    )
    check(
        'tool đăng ký được vào bảng định tuyến để gọi',
        all(name in route for name in names) and len(route) == len(names),
    )
    core_substack = {
        'substack__substack_list_drafts',
        'substack__substack_create_draft',
        'substack__substack_publish',
    }
    check('ba tool cốt lõi của Substack đều có', core_substack <= set(names), names)
    check(
        'route giữ đúng mức quyền của connection để hub còn chặn',
        all((route[name].get('conn') or {}).get('perm') == 'full' for name in names),
    )


def one_shared_helper():
    # The real bug was three hand copies drifting apart, so this is what keeps it fixed.
    sources = {
        'mcp_client.py': server_text('mcp_client.py'),
        'mcp_hub.py': server_text('mcp_hub.py'),
        'connect_health.py': server_text('connect_health.py'),
    }
    client_py = sources['mcp_client.py']
    check('vòng dò gọi hàm chung', 'if not co_server_de_dial(spec):' in client_py)
    check(
        'nút Test gọi hàm chung',
        'if not mcp_client.co_server_de_dial(conn):' in sources['mcp_hub.py'],
    )
    check(
        'vòng kiểm sức khoẻ gọi hàm chung',
        'if not mcp_client.co_server_de_dial(conn):' in sources['connect_health.py'],
    )
    # No hand copy may remain. Only real code lines count: the old text still sits in comments
    # that tell the story, and a test that caught comments would forbid explaining the fix.
    for filename, source in sources.items():
        leftovers = handwritten_guards(source)
        check(f'{filename}: không còn bản chép tay của câu chặn', not leftovers, leftovers)
    helper_head = client_py.split('def co_server_de_dial')[1][:1600]
    check(
        'hàm chung nói rõ vì sao internal khác OAuth-only',
        'internal' in helper_head and 'Substack' in helper_head,
    )


dial_question()
discovery_sees_built_in_tools()
one_shared_helper()

print()
if failures:
    print(f'{len(failures)} test ĐỎ: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test xanh.')
