"""Naota Gate chooses a brain deliberately, never by accident.

    python tests/run.py gate_brain_selector -v      (offline)

claude.ai has no way to send headers, so each Gate call used to drop through to "the brain used
last" and the owner's personal notes ended up in some other brain. Here the hub's Gate door runs for
real (`mcp_hub.tra_loi_jsonrpc(gate=...)`) over a few throwaway brains, and these rules are pinned:

1. Gate tools take `brain`: a name (label or folder, ignoring case and accents) or a path, limited to
   registered brains. Unknown names and outside paths are refused and the valid names are listed.
2. `naota_brains` reports every brain, the default, and the brain used last.
3. Results that touch a brain name it; tools that touch no brain have no brain argument.
4. With no `brain`: the owner's Gate default; if none is set (or it was deleted), the brain used
   last, as before.
5. Notes (`naota_chat_note`) and transcripts obey the same rules; `naota_chat_send` refuses a chat
   that belongs to a different brain.
6. The Gate's `initialize` instructions ask the client to confirm the brain before it writes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

SANDBOX = Path(tempfile.mkdtemp(prefix='gate-brain-'))
BRAINS = SANDBOX / 'brains'
for folder in ('Brain Default', 'Cá Nhân', 'Work', 'Side'):
    (BRAINS / folder / 'Naota').mkdir(parents=True, exist_ok=True)
NOT_A_BRAIN = SANDBOX / 'outside'
NOT_A_BRAIN.mkdir()
(SANDBOX / 'state').mkdir(parents=True, exist_ok=True)
os.environ.update(
    {
        'NAOTA_STATE_DIR': str(SANDBOX / 'state'),
        'NAOTA_SESSIONS_DB': str(SANDBOX / 'conversations.db'),
        'BRAINS_DIR': str(BRAINS),
    }
)

import brain_label  # noqa: E402
import chat_bridge as CB  # noqa: E402
import gate_brain  # noqa: E402
import mcp_hub  # noqa: E402
import sessions  # noqa: E402

failed = []


def check(label, passed, detail=None):
    note = '' if passed or detail is None else f'  ({detail!r})'[:600]
    print(f"{'ok  ' if passed else 'FAIL'} {label}{note}")
    if not passed:
        failed.append(label)


def brain_path(folder):
    return str((BRAINS / folder).resolve())


PERSONAL = brain_path('Cá Nhân')
WORK = brain_path('Work')
DEFAULT = brain_path('Brain Default')
SIDE = brain_path('Side')
ALL_BRAINS = (WORK, PERSONAL, DEFAULT, SIDE)
# Side was renamed, so its label no longer matches the folder.
brain_label.write(SIDE, 'Công Việc Phụ')

# Make Work the brain used last: its chat is touched after the one in Brain Default.
store = sessions.get_store()
older = store.create_session(brain=DEFAULT)
store.append_message(older, 'user', 'older chat')
time.sleep(0.02)
recent = store.create_session(brain=WORK, title='Work chat')
store.append_message(recent, 'user', 'the chat the owner touched last')


class Req:
    """Just enough of a Starlette request for the hub: an awaitable json()."""

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


async def rpc(method, params=None, mode='full'):
    mcp_hub.invalidate_cache()
    mcp_hub.quen_brain_dang_mo()
    envelope = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}
    resp = await mcp_hub.tra_loi_jsonrpc(Req(envelope), mode, gate={'source': 'claude.ai'})
    return json.loads(resp.body.decode('utf-8'))


async def call(name, args, mode='full'):
    result = (await rpc('tools/call', {'name': name, 'arguments': args}, mode)).get('result') or {}
    first = (result.get('content') or [{}])[0]
    return first.get('text', ''), bool(result.get('isError'))


async def write(path, content, brain=None, mode='full'):
    args = {'path': path, 'content': content}
    if brain is not None:
        args['brain'] = brain
    return await call('naota_write_file', args, mode)


def written(root, rel):
    return (Path(root) / rel).is_file()


def schema_of(spec):
    return (spec or {}).get('inputSchema') or {}


async def check_tool_list():
    listing = await rpc('tools/list')
    tools = {t['name']: t for t in (listing.get('result') or {}).get('tools') or []}

    def has_brain(name):
        return 'brain' in (schema_of(tools.get(name)).get('properties') or {})

    check('the Gate offers naota_brains', 'naota_brains' in tools)
    check('naota_write_file carries an optional brain argument', has_brain('naota_write_file'))
    check(
        'so do naota_read_file and naota_list_dir',
        has_brain('naota_read_file') and has_brain('naota_list_dir'),
    )
    check(
        'the brain argument is not required',
        'brain' not in schema_of(tools.get('naota_write_file')).get('required', []),
    )
    if 'naota_run_tool' in tools:
        check(
            'naota_run_tool, which hides the Naota tools, carries brain too',
            has_brain('naota_run_tool'),
        )
        check(
            'naota_search_tools does not, since a search touches no brain',
            'naota_search_tools' in tools and not has_brain('naota_search_tools'),
        )
    connection_spec = {
        'fn': 'pos__orders',
        'schema': {'type': 'object', 'properties': {'day': {'type': 'string'}}},
    }
    check(
        'a connection tool is left without brain, because every brain shares connections',
        mcp_hub._gate_brain_spec(connection_spec, {'conn': {'id': 'c1'}, 'call': None})
        is connection_spec,
    )
    lifted = mcp_hub._gate_brain_spec(
        {'fn': 'naota_connections', 'schema': {'type': 'object'}}, {'call': None}
    )
    check(
        'naota_connections is left without one as well',
        'brain' not in lifted['schema'].get('properties', {}),
    )
    check(
        'the chat tools of the Gate take brain where it counts',
        all(has_brain(n) for n in ('naota_chat_note', 'naota_chat_send', 'naota_chat_find')),
    )
    await rpc('tools/list')
    own_specs = (await mcp_hub.discover_all('full', vault_root=WORK))[0]
    check(
        "Naota's own engines still see the cached spec unchanged",
        all(
            'brain' not in ((t.get('schema') or {}).get('properties') or {})
            for t in own_specs
            if t['fn'] == 'naota_write_file'
        ),
    )


async def check_choosing_brain():
    # Rule 4 with nothing configured: behaves as before.
    txt, err = await write('notes/a.md', 'A')
    check(
        'without default or brain the write lands in the brain used last',
        not err and written(WORK, 'notes/a.md'),
        txt,
    )
    check('the reply names that brain and the reason', '"Work"' in txt and 'used last' in txt, txt)
    check(
        'the X-Naota-Vault header hint (Vietnamese) stays out of Gate replies',
        'X-Naota-Vault' not in txt,
        txt,
    )

    # Rule 1: matching by name ignores case and accents.
    txt, err = await write('notes/b.md', 'B', brain='ca NHAN')
    check(
        'a name typed without accents still writes into that brain',
        not err and written(PERSONAL, 'notes/b.md'),
        txt,
    )
    check('the brain used last stays untouched', not written(WORK, 'notes/b.md'))
    check(
        'the reply names the brain that got the write',
        '"Cá Nhân"' in txt and 'named in this call' in txt,
        txt,
    )
    txt, err = await write('notes/c.md', 'C', brain='cong viec phu')
    check(
        'a renamed brain is found through its label', not err and written(SIDE, 'notes/c.md'), txt
    )
    txt, err = await write('notes/d.md', 'D', brain='side')
    check('and through its folder', not err and written(SIDE, 'notes/d.md'), txt)

    # Rule 1: matching by path.
    txt, err = await write('notes/e.md', 'E', brain=PERSONAL)
    check(
        'a brain given as a path receives the write',
        not err and written(PERSONAL, 'notes/e.md'),
        txt,
    )

    # Rule 1: refusals.
    txt, err = await write('x.md', 'X', brain='Nope')
    check('a brain nobody knows is refused', err and txt.startswith('ERROR:'), txt)
    check(
        'and the error spells out the valid names',
        all(n in txt for n in ('"Brain Default"', '"Cá Nhân"', '"Work"', '"Công Việc Phụ"')),
        txt,
    )
    check('no brain received the file', not any(written(b, 'x.md') for b in ALL_BRAINS))
    txt, err = await write('x.md', 'X', brain=str(NOT_A_BRAIN))
    check(
        'a real folder that is no brain is refused',
        err and 'not the path of a Naota brain' in txt,
        txt,
    )
    check('and that folder gets no file', not (NOT_A_BRAIN / 'x.md').exists())
    txt, err = await write('x.md', 'X', brain=str(BRAINS))
    check('BRAINS_DIR does not count as a brain', err and not (BRAINS / 'x.md').exists(), txt)
    txt, err = await write('../Work/escape.md', 'X', brain='Cá Nhân')
    check(
        'climbing out of the chosen brain with .. is still refused',
        err and not written(WORK, 'escape.md') and not (BRAINS / 'escape.md').exists(),
        txt,
    )

    # Reads go to the same brain.
    txt, err = await call('naota_read_file', {'path': 'notes/b.md', 'brain': 'Cá Nhân'})
    check('naota_read_file reads the brain it was given', not err and txt.startswith('B'), txt)
    txt, err = await call('naota_list_dir', {'path': 'notes', 'brain': 'Cá Nhân'})
    check(
        'naota_list_dir lists the brain it was given',
        not err and 'b.md' in txt and 'a.md' not in txt,
        txt,
    )

    # The permission level is not bypassed by naming a brain.
    txt, err = await write('ro.md', 'X', brain='Cá Nhân', mode='suggest')
    check('a read-only Gate door is still unable to write', not written(PERSONAL, 'ro.md'), txt)


async def check_brain_listing():
    txt, err = await call('naota_brains', {})
    listing = json.loads(txt) if not err else {}
    entries = listing.get('brains') or []
    names = [b['name'] for b in entries]
    check(
        'naota_brains names each brain',
        sorted(names) == sorted(['Brain Default', 'Cá Nhân', 'Work', 'Công Việc Phụ']),
        names,
    )
    check('every entry carries its path', all(b.get('path') for b in entries))
    check('the renamed brain lists its folder too', any(b.get('folder') == 'Side' for b in entries))
    check(
        'with no default it says so and flags the brain used last',
        listing.get('default') is None
        and any(b.get('last_used') and b['name'] == 'Work' for b in listing['brains']),
        listing,
    )
    check(
        'with several brains the hint asks to confirm before writing',
        'ask which brain' in (listing.get('hint') or ''),
    )
    reply = await rpc('tools/call', {'name': 'naota_brains', 'arguments': {}}, mode='suggest')
    check(
        'naota_brains only reads, so the read-only level may use it',
        not (reply.get('result') or {}).get('isError'),
    )


async def check_owner_default():
    ok, _ = gate_brain.set_default('Cá Nhân')
    check('saving the default works', ok and gate_brain.configured_folder() == 'Cá Nhân')
    txt, err = await write('notes/f.md', 'F')
    check(
        "with no brain named the owner's default wins over the brain used last",
        not err and written(PERSONAL, 'notes/f.md') and not written(WORK, 'notes/f.md'),
        txt,
    )
    check(
        'the reply calls it the default brain of the Gate',
        'default brain for Naota Gate' in txt,
        txt,
    )
    txt, err = await write('notes/g.md', 'G', brain='work')
    check(
        'naming a brain in the call overrides the default',
        not err and written(WORK, 'notes/g.md'),
        txt,
    )
    txt, err = await call('naota_brains', {})
    listing = json.loads(txt)
    check(
        'naota_brains reports the default',
        listing.get('default') == 'Cá Nhân'
        and any(b.get('default') and b['name'] == 'Cá Nhân' for b in listing['brains']),
    )
    ok, msg = gate_brain.set_default('Missing')
    check(
        'a folder that does not exist cannot become the default',
        not ok and msg and gate_brain.configured_folder() == 'Cá Nhân',
    )


async def note(args):
    txt, err = await call('naota_chat_note', args)
    return txt, err, (json.loads(txt) if not err else {})


async def check_chat_tools():
    CB._HOST['runtime'] = lambda: _RT
    CB._HOST['luu'] = _save

    # Rule 5: notes.
    txt, err, first = await note({'title': 'Plan', 'asked': 'remember this'})
    row = store.get_session(first.get('id') or '') or {}
    check(
        'a note with no brain opens in the default brain of the Gate',
        gate_brain.same_brain(row.get('brain'), PERSONAL),
        (txt, row.get('brain')),
    )
    check('the note reply says which brain', first.get('brain') == 'Cá Nhân', first)
    txt, err, second = await note({'title': 'Plan', 'asked': 'again', 'brain': 'Work'})
    row = store.get_session(second.get('id') or '') or {}
    check(
        'the same title in another brain opens a separate conversation there',
        second.get('id') != first.get('id') and gate_brain.same_brain(row.get('brain'), WORK),
        (txt, row),
    )
    txt, err, third = await note({'title': 'Plan', 'asked': 'third'})
    check(
        'while the default brain keeps the conversation it already had',
        not err and third.get('id') == first.get('id'),
        txt,
    )
    txt, err, _ = await note({'asked': 'x', 'id': recent, 'brain': 'Cá Nhân'})
    check(
        'noting into a chat owned by another brain is refused',
        err and 'is in the brain' in txt,
        txt,
    )
    txt, err, _ = await note({'title': 'T', 'asked': 'x', 'brain': 'nope'})
    check('noting with a brain nobody knows is refused', err and 'Valid brains' in txt, txt)

    # Rule 5: sending, where the conversation decides the brain.
    CB._HOST['chay'] = _no_run
    txt, err = await call(
        'naota_chat_send',
        {'id': recent, 'message': 'do it', 'brain': 'Cá Nhân', 'wait_seconds': 0},
    )
    check(
        'naota_chat_send turns down a chat owned by another brain',
        err and '"Work"' in txt and '"Cá Nhân"' in txt,
        txt,
    )
    check('and no run was started', not _RAN)

    # Finding: every row has its brain, and the filter narrows to one.
    txt, err = await call('naota_chat_find', {'query': '', 'brain': 'Work'})
    rows = json.loads(txt).get('results') if not err else []
    check(
        'naota_chat_find narrows the rows to the brain asked for',
        rows
        and all(r.get('brain') == 'Work' for r in rows)
        and any(r['id'] == recent for r in rows),
        rows,
    )
    txt, err = await call('naota_chat_find', {'query': ''})
    rows = json.loads(txt).get('results') if not err else []
    check('each row names its brain', rows and all(r.get('brain') for r in rows), rows)


async def check_deleted_default_and_instructions():
    # Rule 4: the default brain was removed, so fall back to the brain used last.
    gate_brain.set_default('Side')
    shutil.rmtree(SIDE)
    store.append_message(recent, 'user', 'touch Work again')
    txt, err = await write('notes/h.md', 'H')
    check(
        'once the default brain is gone the brain used last takes over',
        not err and written(WORK, 'notes/h.md'),
        txt,
    )
    gate_brain.set_default('')
    check("an empty default means 'Brain used last' again", gate_brain.configured_folder() == '')

    # Rule 6.
    reply = await rpc('initialize', {'protocolVersion': ''})
    text = (reply.get('result') or {}).get('instructions') or ''
    check(
        'initialize explains brains and naota_brains to the client',
        'naota_brains' in text and 'brain' in text,
    )
    check(
        'and asks it to confirm the brain before writing when there are several',
        'more than one brain' in text and 'ask the owner which brain' in text,
        text,
    )


async def run_gate_flow():
    await check_tool_list()
    await check_choosing_brain()
    await check_brain_listing()
    await check_owner_default()
    await check_chat_tools()
    await check_deleted_default_and_instructions()


class _Runtime:
    async def publish(self, ev):
        return None

    def get_job(self, sid):
        return None


_RT = _Runtime()
_RAN = []


async def _save(sid, brain, msg, reply):
    store.append_message(sid, 'user', msg)
    return store.append_message(sid, 'assistant', reply) or 1


async def _no_run(ws):
    _RAN.append(ws)


asyncio.run(run_gate_flow())

# naota_run_tool hides the Naota tools: their inner brain is lifted out, a connection tool keeps its args.
args, wanted = mcp_hub._gate_take_brain(
    'naota_run_tool', {'name': 'naota_task', 'args': {'op': 'list', 'brain': 'Work'}}, None, True
)
check(
    'naota_run_tool: a brain inside the args of a Naota tool selects that brain',
    wanted == 'Work' and 'brain' not in args['args'],
    (args, wanted),
)
args, wanted = mcp_hub._gate_take_brain(
    'naota_run_tool', {'name': 'pos__orders', 'args': {'brain': 'x'}}, None, True
)
check(
    'naota_run_tool: the args of a connection tool pass through untouched',
    wanted == '' and args['args'] == {'brain': 'x'},
)
args, wanted = mcp_hub._gate_take_brain(
    'naota_web_search', {'query': 'q', 'brain': 'Work'}, None, False
)
check(
    'a tool with no brain drops the argument and picks nothing',
    wanted == '' and 'brain' not in args,
)
own = {'fn': 'x', 'schema': {'type': 'object', 'properties': {'brain': {'type': 'string'}}}}
args, wanted = mcp_hub._gate_take_brain('x', {'brain': 'own'}, own, True)
check(
    'a tool that declares its own brain parameter keeps it',
    args == {'brain': 'own'} and wanted == '',
)

# Naota Sync transcripts also open in the default brain of the Gate.
bridge_source = Path(CB.__file__).read_text(encoding='utf-8')
check(
    'transcripts open their conversation in the brain of the Gate',
    'brain=_gate_brain(st)' in bridge_source,
)

print(f'FAILED: {len(failed)}' if failed else 'all ok')
sys.exit(1 if failed else 0)
