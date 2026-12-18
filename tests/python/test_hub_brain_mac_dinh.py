"""Regression: a Codex session (or any MCP client) calls Naota tools WITHOUT adding the header.

Background (incident): the hub only learned the brain from the `X-Naota-Vault` header, and the
ONLY place that header was written was when Naota itself launched the engine process
(`mcp_hub.codex_vault_override` puts it into the `-c` argv; other engines get a per-turn config
file). The shared profile `~/.codex/<name>.config.toml` deliberately carries no header, so EVERY
Codex session the user opened by hand reached the hub with `vault_root = None`, and `naota_task`
failed closed with "chưa biết đang làm việc trên brain nào". The user had no way to tell what
was missing.

Rules after the fix:
  1. A valid header      -> use it and add NO note line (the old path, unchanged).
  2. No header           -> take the brain of the most recently updated conversation (the
                            "open brain"), and EVERY tool result of that turn carries a line
                            saying which brain it ran on.
  3. No session at all   -> if BRAINS_DIR holds exactly ONE brain, use it (it cannot be wrong).
  4. Nothing to go on    -> still an error, but the error NAMES the missing header and how to
                            fix it.

Run:
    python tests/run.py hub_brain_mac_dinh
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

_SCRATCH = Path(tempfile.mkdtemp(prefix='naota-hub-brain-'))
_BRAINS = _SCRATCH / 'brains'
for brain_name in ('Brain Default', 'Brain Phu'):
    (_BRAINS / brain_name / 'Naota').mkdir(parents=True, exist_ok=True)

os.environ['NAOTA_STATE_DIR'] = str(_SCRATCH / 'state')
os.environ['NAOTA_SESSIONS_DB'] = str(_SCRATCH / 'conversations.db')
os.environ['BRAINS_DIR'] = str(_BRAINS)
(_SCRATCH / 'state').mkdir(parents=True, exist_ok=True)

import mcp_hub  # noqa: E402
import sessions  # noqa: E402
import tasks  # noqa: E402

failures = []

DEFAULT_BRAIN = str((_BRAINS / 'Brain Default').resolve())
SECOND_BRAIN = str((_BRAINS / 'Brain Phu').resolve())
LIST_TASKS = {'op': 'list'}


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


# A real Kanban queue, kept inside the temp folder.
tasks._FEATURE = tasks.TasksFeature(
    tasks.TasksDeps(
        brain_root=lambda b: b or DEFAULT_BRAIN,
        atomic_write_text=lambda p, s: Path(p).write_text(s, encoding='utf-8'),
        execute_workflow=lambda *a, **k: None,
        workflows_dir=lambda b: Path(b) / 'workflows',
        build_system_prompt=lambda b: '',
        aux_model=lambda: None,
        safe_tools=[],
        state_dir=_SCRATCH / 'state',
    )
)


class FakeRequest:
    """Just enough of a starlette Request for `mcp_hub.handle_http`."""

    def __init__(self, vault, body):
        self.headers = {'authorization': f'Bearer {mcp_hub.hub_token()}', 'x-naota-mode': 'full'}
        if vault is not None:
            self.headers['x-naota-vault'] = vault
        self._body = body

    async def json(self):
        return self._body


def run_tool_body(name, args):
    # With lazy loading on (many connectors) plugin tools hide behind `naota_run_tool`; calling
    # through that meta tool works the same way in both modes.
    return {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {'name': 'naota_run_tool', 'arguments': {'name': name, 'args': args}},
    }


async def call_tool(vault, name, args):
    """Call a tool through the HTTP hub with fresh caches; return the first text block."""
    mcp_hub.invalidate_cache()
    mcp_hub.quen_brain_dang_mo()
    reply = await mcp_hub.handle_http(FakeRequest(vault, run_tool_body(name, args)))
    data = json.loads(reply.body.decode('utf-8'))
    content = (data.get('result') or {}).get('content') or []
    return content[0]['text'] if content else json.dumps(data, ensure_ascii=False)


async def header_and_session_cases():
    # 1. No chat session yet and two brains in BRAINS_DIR -> refuse rather than guess.
    answer = await call_tool(None, 'naota_task', LIST_TASKS)
    expect(
        'several brains + no session yet -> refused, never runs on the wrong brain',
        answer.startswith('ERROR:'),
    )
    expect('the error names the missing header', 'X-Naota-Vault' in answer)
    expect('the error points at the cause (the client side MCP config)', 'cấu hình MCP' in answer)

    # 2. With the header -> it runs, and no brain note is added.
    answer = await call_tool(DEFAULT_BRAIN, 'naota_task', LIST_TASKS)
    expect('with the header -> passes the brain gate', not answer.startswith('ERROR: chưa biết'))
    expect('with the header -> no extra note line', 'brain đang mở' not in answer)

    # 3. No header but chat sessions exist -> the brain of the latest session.
    store = sessions.get_store()
    older_session = store.create_session(brain=SECOND_BRAIN)
    store.append_message(older_session, 'user', 'cuộc cũ')
    await asyncio.sleep(0.02)
    latest_session = store.create_session(brain=DEFAULT_BRAIN)
    store.append_message(latest_session, 'user', 'cuộc đang nói')
    # Pin the OLDER one. `list_sessions` puts pinned items first, so "take the first session in
    # the list" would fall into this trap and answer Brain Phu instead of the brain in use.
    store.set_pinned(older_session, True)

    answer = await call_tool(None, 'naota_task', LIST_TASKS)
    expect('no header -> runs on the open brain', not answer.startswith('ERROR:'))
    expect('says which brain it ran on', 'Brain Default' in answer)
    expect('a pinned session does not steal the open brain', 'Brain Phu' not in answer)

    # 4. op=add must work too (the incident's acceptance criterion).
    answer = await call_tool(None, 'naota_task', {'op': 'add', 'title': 'việc thử từ phiên Codex'})
    expect(
        'op=add works without the user adding the header',
        'Mã việc:' in answer or 'Đã giao việc' in answer,
    )
    expect('op=add also names the brain', 'Brain Default' in answer)

    # 5. A header pointing at a folder that does not exist -> fall back, and say the header is bad.
    answer = await call_tool(str(_SCRATCH / 'khong-co-that'), 'naota_task', LIST_TASKS)
    expect(
        'a header with a non-existent path -> no silent failure',
        not answer.startswith('ERROR: chưa biết'),
    )
    expect(
        'says the header was sent but could not be used',
        'không có thật' in answer or 'không dùng được' in answer,
    )


asyncio.run(header_and_session_cases())


# 5b. The sessions.brain column may hold an ALIAS instead of a path. The dashboard sends "brain"
# for the default brain, and sessions created earlier, or early through
# /sessions/{id}/model|project, keep that word. The hub must read it the way the rest of Naota
# does, and a RELATIVE value such as "." must never be resolved against the cwd into a "brain".
def start_latest_session(brain):
    time.sleep(0.02)
    store = sessions.get_store()
    session_id = store.create_session(brain=brain)
    store.append_message(session_id, 'user', 'lượt mới nhất')
    mcp_hub.quen_brain_dang_mo()


start_latest_session('brain')
root, origin, _ = mcp_hub.resolve_vault('')
expect(
    "latest session says 'brain' -> read as Brain Default",
    root == DEFAULT_BRAIN and origin == 'phien',
)
root, origin, _ = mcp_hub.resolve_vault(SECOND_BRAIN)
expect(
    'a valid header still beats the brain inferred from sessions',
    root == SECOND_BRAIN and origin == 'header',
)

start_latest_session('.')
root, origin, _ = mcp_hub.resolve_vault('')
expect("latest session says '.' -> NOT the process cwd", root != str(Path.cwd().resolve()))
expect("'.' + several brains -> fail closed, no guessing", root is None and origin == '')

start_latest_session('Brain Phu')
root, origin, _ = mcp_hub.resolve_vault('')
expect('an unknown relative path + several brains -> fail closed', root is None)

start_latest_session(SECOND_BRAIN)
root, origin, _ = mcp_hub.resolve_vault('')
expect('a proper absolute path -> exactly that brain', root == SECOND_BRAIN and origin == 'phien')


# 6. BRAINS_DIR with exactly ONE brain -> fall back to it, no session needed.
async def single_brain_case():
    single = _SCRATCH / 'brains-don'
    (single / 'Brain Default').mkdir(parents=True, exist_ok=True)
    os.environ['BRAINS_DIR'] = str(single)
    # An EMPTY session store. `SessionStore.__init__` fixes its default db_path at import time,
    # so changing `sessions.DB_PATH` does nothing; build a store on an empty database instead.
    saved_store = sessions._store
    sessions._store = sessions.SessionStore(_SCRATCH / 'trong.db')
    try:
        mcp_hub.quen_brain_dang_mo()
        root, origin, _ = mcp_hub.resolve_vault('')
        expect(
            'exactly one brain -> fall back to it',
            root and Path(root).resolve() == (single / 'Brain Default').resolve(),
        )
        expect("the origin is recorded as 'duy-nhat'", origin == 'duy-nhat')
    finally:
        sessions._store = saved_store
        os.environ['BRAINS_DIR'] = str(_BRAINS)
        mcp_hub.quen_brain_dang_mo()


asyncio.run(single_brain_case())

print(('RED: ' + str(len(failures))) if failures else 'GREEN: every check passed')
sys.exit(1 if failures else 0)
