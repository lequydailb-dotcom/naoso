"""Chats find the project they belong to: suggested, filed on request, or filed alone when certain.

    python tests/run.py project_chat_match      (no model, no network)

`sessions.project_id` existed, yet only the dashboard could set it and nothing in a project said
which chats were its own, so the owner filed every chat by hand. This file holds:
  1. scoring (project_match): a chat in one project's own words is "sure", a chat with a bit of
     evidence is "maybe", a word shared by several projects weighs little, and an unrelated
     chat is "none";
  2. the `naota_project` tool: op=suggest_chats lists the unfiled chats of THIS brain only and
     changes nothing; op=assign_chat files a chat, will not move one out of another project
     without force, unfiles with project=none, and logs every assignment with what it replaced;
  3. the automatic pass at the end of a turn: nothing while the switch is off (the default);
     once on, a sure chat is filed once with an Undo line, a likely one gets a single "may
     belong to" line, and chats already filed or already told are left alone;
  4. the dashboard: the switch in the project menu, the Undo / "Add to it" line, and the words.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import os
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-projmatch-')
os.environ['NAOTA_STATE_DIR'] = STATE
BRAIN = Path(tempfile.mkdtemp(prefix='naota-projmatch-brain-')).resolve()
OTHER_BRAIN = Path(tempfile.mkdtemp(prefix='naota-projmatch-other-')).resolve()

import main  # noqa: E402
import project_context as PC  # noqa: E402,F401
import project_match as PM  # noqa: E402
import turn_context  # noqa: E402,F401

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:400] + ']'
    print(line)
    if not passed:
        failures.append(label)


def load_project_plugin():
    path = ROOT / 'system' / 'plugins' / 'naota-project' / 'plugin.py'
    spec = importlib.util.spec_from_file_location('naota_project_plugin', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


registered_tools = []


class PluginContext:
    """Just enough of the host context for the project plugin to register its tool."""

    def __init__(self, vault_root):
        self.vault_root = vault_root
        self.slug = 'naota-project'

    def register_tool(self, *args, **options):
        registered_tools.append((args, options))

    def register_hook(self, *args, **options):
        pass


load_project_plugin().register(PluginContext(str(BRAIN)))
(tool_name, tool_description, tool_handler), tool_options = registered_tools[0]


def run_tool(arguments, root=BRAIN):
    loop = asyncio.new_event_loop()
    return loop.run_until_complete(tool_handler(arguments, PluginContext(str(root))))


def assign(session_id, **fields):
    return run_tool({'op': 'assign_chat', 'session_id': session_id, **fields})


store = main.get_store()


def project_of(session_id):
    return store.get_session(session_id).get('project_id')


def make_project(name, brain, instructions=None):
    project_id = store.create_project(name, brain=str(brain))
    if instructions:
        store.update_project(project_id, instructions=instructions)
    return project_id


fish_sauce = make_project(
    'Biển Xanh',
    BRAIN,
    'Bán nước mắm truyền thống, chăm khách mua sỉ và lẻ, giao hàng toàn quốc.',
)
store.add_project_note(fish_sauce, 'nước mắm cá cơm', kind='term', source='owner')
software = make_project(
    'Naota', BRAIN, 'Phần mềm trợ lý AI, cài đặt VPS, lỗi cập nhật, plugin và chatbot.'
)
# Same name in a different brain: it must never be a candidate.
make_project('Biển Xanh', OTHER_BRAIN)


def new_chat(title, *messages, brain=BRAIN):
    """A titled chat whose messages alternate user / assistant, starting with the user."""
    session_id = store.get_or_create(None, brain=str(brain), engine='cli', model='x')
    store.rename(session_id, title)
    roles = ('user', 'assistant')
    for index, text in enumerate(messages):
        store.append_message(session_id, roles[index % 2], text)
    return session_id


sure_chat = new_chat(
    'Đơn nước mắm Biển Xanh',
    'Khách hỏi giá nước mắm cá cơm Biển Xanh loại 40 độ đạm',
    'Dạ giá sỉ là...',
)
maybe_chat = new_chat('Hỏi giá sỉ', 'Khách muốn mua sỉ giao toàn quốc')
unrelated_chat = new_chat('Công thức bánh flan', 'Chỉ mình cách làm bánh flan mềm')
foreign_chat = new_chat('Đơn nước mắm Biển Xanh', 'nước mắm cá cơm Biển Xanh', brain=OTHER_BRAIN)
filed_chat = new_chat('Lỗi cập nhật VPS', 'Naota báo lỗi cập nhật trên VPS')
store.set_project(filed_chat, software)

brain_root = main._project_brain_root(str(BRAIN))
same_brain = main._same_project_brain
candidates = PM.brain_projects(store, brain_root, same_brain)
check(
    'only the projects of this brain are candidates',
    {project['id'] for project in candidates} == {fish_sauce, software},
    candidates,
)


# ---- 1. scoring ---------------------------------------------------------------------------
def verdict(session_id):
    return PM.judge(store, store.get_session(session_id), candidates)


sure = verdict(sure_chat)
check(
    "a chat written in one project's own words is sure",
    sure['tier'] == 'sure' and sure['project']['id'] == fish_sauce,
    sure,
)
maybe = verdict(maybe_chat)
check(
    'a chat with only a little evidence is maybe',
    maybe['tier'] == 'maybe' and maybe['project']['id'] == fish_sauce,
    maybe,
)
check('an unrelated chat is none', verdict(unrelated_chat)['tier'] == 'none')
profiles = {'a': {'phan': 1.0, 'mem': 1.0}, 'b': {'phan': 1.0}}
scored = PM.score_chat([({'phan'}, 3.0)], profiles, PM._spread(profiles))
check(
    'a word that two projects share counts for half', scored and scored[0]['score'] == 1.5, scored
)

# ---- 2. the tool ------------------------------------------------------------------------
op_choices = set(tool_options['schema']['properties']['op']['enum'])
check(
    'the tool describes and accepts the new ops',
    'op=suggest_chats' in tool_description
    and 'op=assign_chat' in tool_description
    and {'suggest_chats', 'assign_chat'} <= op_choices,
)
listing = run_tool({'op': 'suggest_chats'})
check(
    'suggest puts the sure chat first, with its project and the reason',
    listing.index(sure_chat) < listing.index(maybe_chat)
    and '[sure]' in listing
    and 'Biển Xanh' in listing,
    listing,
)
check(
    'suggest leaves out chats of another brain, chats already filed and chats with no match',
    all(session not in listing for session in (foreign_chat, filed_chat, unrelated_chat)),
    listing,
)
check('suggest changes nothing', not project_of(sure_chat))
reply = assign(sure_chat, project='Biển Xanh')
check(
    'assign files the chat in the project of this brain',
    project_of(sure_chat) == fish_sauce and 'Hoàn tác' in reply,
    reply,
)
reply = assign(filed_chat, project=fish_sauce)
check(
    'a chat filed in another project stays put without force',
    reply.startswith('ERROR') and store.get_session(filed_chat)['project_id'] == software,
    reply,
)
reply = assign(filed_chat, project=fish_sauce, force=True)
check(
    'with force (the owner asked) it does move',
    store.get_session(filed_chat)['project_id'] == fish_sauce,
    reply,
)
assign(filed_chat, project=software, force=True)
reply = assign(sure_chat, project='none')
check('project=none unfiles the chat', not project_of(sure_chat), reply)
reply = assign(foreign_chat, project=fish_sauce)
check(
    'a chat from another brain is refused',
    reply.startswith('ERROR') and not project_of(foreign_chat),
    reply,
)
check('assign without a project is an error', assign(maybe_chat).startswith('ERROR'))
log_lines = (Path(STATE) / PM.ASSIGN_LOG).read_text(encoding='utf-8').splitlines()
assignments = [json.loads(line) for line in log_lines]
check(
    'each assignment is logged together with what it replaced',
    any(
        entry['session_id'] == filed_chat
        and entry['from'] == software
        and entry['to'] == fish_sauce
        for entry in assignments
    ),
    assignments[-3:],
)

# ---- 3. the automatic pass ------------------------------------------------------------------
SWITCH_OFF = {'chat': {}}
SWITCH_ON = {'chat': {'auto_project': True}}


def after_turn(session_id, settings):
    return PM.after_turn(store, brain_root, same_brain, session_id, settings)


check(
    'with the switch off (the default) nothing happens',
    after_turn(sure_chat, SWITCH_OFF) == [] and not project_of(sure_chat),
)
filed = after_turn(sure_chat, SWITCH_ON)
check(
    'switch on and sure: the chat is filed, with an Undo line',
    filed and filed[0]['act'] == 'moved' and project_of(sure_chat) == fish_sauce,
    filed,
)
receipt = PM.receipt_block(filed, 'brain')
check(
    'the line is a NAOTA_DOI block that the chat renders',
    receipt.startswith('<!-- NAOTA_DOI: ') and '"chat_project"' in receipt and sure_chat in receipt,
    receipt,
)
suggested = after_turn(maybe_chat, SWITCH_ON)
check(
    'switch on and maybe: one suggestion, and the chat is not moved',
    suggested
    and suggested[0]['act'] == 'suggest'
    and suggested[0]['pid'] == fish_sauce
    and not project_of(maybe_chat),
    suggested,
)
check('a chat is told only once', after_turn(maybe_chat, SWITCH_ON) == [])
check('a chat already in a project is not touched', after_turn(filed_chat, SWITCH_ON) == [])
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'the web chat runs the pass after the change receipt',
    'project_match.after_turn, t.store, _project_brain_root(t.brain)' in main_source
    and main_source.index('project_match.after_turn')
    > main_source.index('change_receipt.receipt_block(made'),
)
SWITCH_LOOP = 'for switch in ("suggest_next", "plan_tool", "tool_trace", "auto_project"):'
check(
    'the menu saves the switch and the sidebar reads it',
    SWITCH_LOOP in main_source and '"auto_project": project_match.auto_on()' in main_source,
)

# ---- 4. dashboard -----------------------------------------------------------------------------
sessions_js = (ROOT / 'dashboard/sessions-ui.js').read_text(encoding='utf-8')
check(
    'the project menu carries the switch',
    "window.t('sess.auto_project')" in sessions_js
    and 'run: () => flipAutoFiling(),' in sessions_js
    and 'JSON.stringify({ auto_project: enable })' in sessions_js,
)
doi_js = (ROOT / 'dashboard/chat-doi.js').read_text(encoding='utf-8')
check(
    'the line shows Undo for a filed chat and Add for a suggestion',
    "'chat_project'" in doi_js
    and 'doi-proj' in doi_js
    and "'/sessions/' + encodeURIComponent(id) + '/project'" in doi_js,
)
WORDING_KEYS = (
    'sess.auto_project',
    'sess.auto_project_on',
    'sess.auto_project_off',
    'sess.auto_project_fail',
    'doi.moved',
    'doi.suggest',
    'doi.k_project',
    'doi.apply',
    'doi.applied',
)
for lang in ('vi', 'en'):
    strings = json.loads((ROOT / f'dashboard/i18n/{lang}.json').read_text(encoding='utf-8'))
    missing = [key for key in WORDING_KEYS if not strings.get(key)]
    check(
        f'every word it uses exists in {lang}',
        all(strings.get(key) for key in WORDING_KEYS),
        missing,
    )

if failures:
    print(f'\nFAIL - test_project_chat_match: {len(failures)}')
    raise SystemExit(1)
print('\nOK - test_project_chat_match: all pass')
