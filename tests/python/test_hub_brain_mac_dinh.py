"""Regression: a Codex session (or any MCP client) calls Naota tools WITHOUT adding a header itself.

The incident: the hub only learned the brain from the `X-Naota-Vault` header, and the ONLY place
writing that header was Naota itself when it launched an engine process
(`mcp_hub.codex_vault_override` puts it in the `-c` argv, other engines write a per-turn config
file). The shared profile `~/.codex/<name>.config.toml` deliberately carries no header, so EVERY
Codex session the user opened by hand reached the hub with `vault_root = None`, and `naota_task`
failed closed with "chưa biết đang làm việc trên brain nào". The user had no way to tell what was
missing.

The rules after the fix:
  1. Valid header      -> use it, and add NO note line (the old path, unchanged).
  2. No header         -> take the brain of the MOST RECENTLY updated conversation ("the open
                          brain"), and EVERY tool result of that turn says which brain ran.
  3. No session yet    -> if BRAINS_DIR holds exactly ONE brain, use it (no way to be wrong).
  4. Cannot infer      -> still an error, but it must NAME the missing header and the cure.

Run with:
    python tests/run.py hub_brain_mac_dinh
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path)
import asyncio
import json
import os
import sys
import time
import tempfile
from pathlib import Path

scratch = Path(tempfile.mkdtemp(prefix='naota-hub-brain-'))
brains_dir = scratch / 'brains'
for brain_name in ('Brain Default', 'Brain Phu'):
    (brains_dir / brain_name / 'Naota').mkdir(parents=True, exist_ok=True)

state_dir = scratch / 'state'
os.environ['NAOTA_STATE_DIR'] = str(state_dir)
os.environ['NAOTA_SESSIONS_DB'] = str(scratch / 'conversations.db')
os.environ['BRAINS_DIR'] = str(brains_dir)
state_dir.mkdir(parents=True, exist_ok=True)

import mcp_hub  # noqa: E402
import sessions  # noqa: E402
import tasks  # noqa: E402

failures = []

DEFAULT_BRAIN = str((brains_dir / 'Brain Default').resolve())
OTHER_BRAIN = str((brains_dir / 'Brain Phu').resolve())


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


# A real Kanban queue, kept inside the scratch folder.
tasks._FEATURE = tasks.TasksFeature(
    tasks.TasksDeps(
        brain_root=lambda brain: brain or DEFAULT_BRAIN,
        atomic_write_text=lambda path, text: Path(path).write_text(text, encoding='utf-8'),
        execute_workflow=lambda *args, **kwargs: None,
        workflows_dir=lambda brain: Path(brain) / 'workflows',
        build_system_prompt=lambda brain: '',
        aux_model=lambda: None,
        safe_tools=[],
        state_dir=state_dir,
    )
)


class HubRequest:
    """Enough of a Starlette Request for `mcp_hub.handle_http`."""

    def __init__(self, vault, body):
        self.headers = {'authorization': f'Bearer {mcp_hub.hub_token()}', 'x-naota-mode': 'full'}
        if vault is not None:
            self.headers['x-naota-vault'] = vault
        self._body = body

    async def json(self):
        return self._body


def tool_call(name, args):
    # With lazy mode on (many connectors) plugin tools hide behind `naota_run_tool`; calling
    # through that meta-tool takes the same path in both modes.
    return {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {'name': 'naota_run_tool', 'arguments': {'name': name, 'args': args}},
    }


async def call_tool(vault, name, args):
    mcp_hub.invalidate_cache()
    mcp_hub.quen_brain_dang_mo()
    response = await mcp_hub.handle_http(HubRequest(vault, tool_call(name, args)))
    payload = json.loads(response.body.decode('utf-8'))
    content = (payload.get('result') or {}).get('content') or []
    if content:
        return content[0]['text']
    return json.dumps(payload, ensure_ascii=False)


async def list_tasks(vault):
    return await call_tool(vault, 'naota_task', {'op': 'list'})


async def header_scenarios():
    # 1. No chat session yet and two brains in BRAINS_DIR: no guessing.
    reply = await list_tasks(None)
    check(
        'several brains and no session -> still refused, never the wrong brain',
        reply.startswith('ERROR:'),
    )
    check('the error names the missing header', 'X-Naota-Vault' in reply)
    check('the error points at the cause (the client MCP config)', 'cấu hình MCP' in reply)

    # 2. With a header: it runs and adds NO brain note.
    reply = await list_tasks(DEFAULT_BRAIN)
    check('with a header -> passes the brain gate', not reply.startswith('ERROR: chưa biết'))
    check('with a header -> no extra note line', 'brain đang mở' not in reply)

    # 3. No header but chat sessions exist: use the brain of the latest one.
    store = sessions.get_store()
    older = store.create_session(brain=OTHER_BRAIN)
    store.append_message(older, 'user', 'cuộc cũ')
    await asyncio.sleep(0.02)
    newer = store.create_session(brain=DEFAULT_BRAIN)
    store.append_message(newer, 'user', 'cuộc đang nói')
    # Pin the OLDER one: `list_sessions` puts pinned items first, a trap for any "take the first
    # session listed" approach, which would answer Brain Phu instead of the brain being talked in.
    store.set_pinned(older, True)

    reply = await list_tasks(None)
    check('no header -> runs on the open brain', not reply.startswith('ERROR:'))
    check('it says which brain it runs on', 'Brain Default' in reply)
    check('a pinned item does not steal the open brain', 'Brain Phu' not in reply)

    # 4. op=add works too (the acceptance criterion of the incident).
    reply = await call_tool(None, 'naota_task', {'op': 'add', 'title': 'việc thử từ phiên Codex'})
    check(
        'op=add works without the user adding a header',
        'Mã việc:' in reply or 'Đã giao việc' in reply,
    )
    check('op=add names the brain too', 'Brain Default' in reply)

    # 5. A header pointing at a missing folder still falls back, and says the header is broken.
    reply = await list_tasks(str(scratch / 'khong-co-that'))
    check(
        'a header pointing at a non-existent path -> no silent death',
        not reply.startswith('ERROR: chưa biết'),
    )
    check(
        'it says a header was sent but could not be used',
        'không có thật' in reply or 'không dùng được' in reply,
    )


asyncio.run(header_scenarios())


# 5b. The sessions.brain column holds an ALIAS, not a path.
# The dashboard sends "brain" for the default brain; sessions created earlier, or early through
# /sessions/{id}/model|project, keep that word. The hub must read it the way the rest of Naota
# does, and a RELATIVE value such as "." must never resolve against the cwd into a "brain".
def latest_session_on(brain):
    time.sleep(0.02)
    store = sessions.get_store()
    session_id = store.create_session(brain=brain)
    store.append_message(session_id, 'user', 'lượt mới nhất')
    mcp_hub.quen_brain_dang_mo()


latest_session_on('brain')
root, source, _ = mcp_hub.resolve_vault('')
check(
    "the latest session says 'brain' -> read as Brain Default",
    root == DEFAULT_BRAIN and source == 'phien',
)
root, source, _ = mcp_hub.resolve_vault(OTHER_BRAIN)
check(
    'a valid header still beats the brain inferred from sessions',
    root == OTHER_BRAIN and source == 'header',
)

latest_session_on('.')
root, source, _ = mcp_hub.resolve_vault('')
check("the latest session says '.' -> NOT the process cwd", root != str(Path.cwd().resolve()))
check("'.' with several brains -> fail closed, no guess", root is None and source == '')

latest_session_on('Brain Phu')
root, source, _ = mcp_hub.resolve_vault('')
check('an odd relative path with several brains -> fail closed', root is None)

latest_session_on(OTHER_BRAIN)
root, source, _ = mcp_hub.resolve_vault('')
check('a proper absolute path -> exactly that brain', root == OTHER_BRAIN and source == 'phien')


# 6. BRAINS_DIR with ONE brain -> falls back to it, no session needed.
async def single_brain_scenario():
    lone_dir = scratch / 'brains-don'
    (lone_dir / 'Brain Default').mkdir(parents=True, exist_ok=True)
    os.environ['BRAINS_DIR'] = str(lone_dir)
    # An EMPTY session store: `SessionStore.__init__` fixes the default db_path at import time, so
    # changing `sessions.DB_PATH` does nothing; build a store pointing straight at an empty DB.
    saved_store = sessions._store
    sessions._store = sessions.SessionStore(scratch / 'trong.db')
    try:
        mcp_hub.quen_brain_dang_mo()
        root, source, _ = mcp_hub.resolve_vault('')
        check(
            'exactly one brain -> falls back to it',
            root and Path(root).resolve() == (lone_dir / 'Brain Default').resolve(),
        )
        check("the source is recorded as 'duy-nhat'", source == 'duy-nhat')
    finally:
        sessions._store = saved_store
        os.environ['BRAINS_DIR'] = str(brains_dir)
        mcp_hub.quen_brain_dang_mo()


asyncio.run(single_brain_scenario())

print(('ĐỎ: ' + str(len(failures))) if failures else 'XANH: tất cả đều qua')
sys.exit(1 if failures else 0)
