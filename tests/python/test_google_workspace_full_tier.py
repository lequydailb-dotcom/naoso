"""The Google Workspace card loads the full workspace-mcp tool set, and each of those tools is classed correctly.

    python tests/run.py google_workspace_full_tier

Offline, no pytest.

Background (a customer report, 2026-11-14): "the Google connection cannot do anything on Forms, Drive
and Sheets". The card started `workspace-mcp --tool-tier core`, 43 tools that skip the everyday ones:
changing the questions of a form, reading its answers, listing a Drive folder, renaming, moving or
copying a file, finding the tabs of a spreadsheet, adding a tab, appending rows. The card promised
Forms, Drive and Sheets, so the model was handed jobs it had no tool for.

Tier `complete` fixes this and adds 76 tools. Several have no write word in their name, so
classify() would have filed them under READ and a Read-only connection could have run them (copying
a Drive file, appending rows, saving a PDF into Drive). The table below is the actual `tools/list`
of workspace-mcp 2.4.2 at tier complete together with the MCP readOnlyHint of each tool, so a tool
that writes can no longer drift into the read group unnoticed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ws-tier-'))

import mcp_catalog  # noqa: E402
import mcp_store  # noqa: E402

failures = []


def check(name, cond, extra=None):
    print(
        f"{'ok  ' if cond else 'FAIL'} {name}" + ('' if cond or extra is None else f'  [{extra}]')
    )
    if not cond:
        failures.append(name)


catalog = json.loads((ROOT / 'system' / 'mcp-catalog.json').read_text(encoding='utf-8'))
card = next(c for c in catalog['connectors'] if c['id'] == 'google-workspace')
ws = mcp_catalog.get('google-workspace')

# === 1. The card loads the full tool set, and older connections move along ===
args = card['args']
tier = args[args.index('--tool-tier') + 1] if '--tool-tier' in args else None
check(
    'Google Workspace runs tier complete (core lacks form editing, Drive listing and tab tools)',
    tier == 'complete',
    args,
)
check('it is still the latest official release', args[0] == 'workspace-mcp@latest', args)
check('there is no --tools filter, so every promised service loads', '--tools' not in args, args)
old_commands = [c.get('args') for c in card.get('lenh_cu') or []]
for old, label in (
    (
        ['workspace-mcp@latest', '--tool-tier', 'core'],
        'the previous default (latest + core) counts as an old command, so connections move',
    ),
    (
        ['workspace-mcp', '--tool-tier', 'core'],
        'the original default (bare name + core) still counts as an old command',
    ),
):
    check(label, old in old_commands, old_commands)


def resolved_args(conn_id):
    return next(r for r in mcp_store.resolved(enabled_only=False) if r['id'] == conn_id)['args']


login = {
    'client_id': 'x.apps.googleusercontent.com',
    'client_secret': 'y',
    'user_email': 'a@example.com',
}


def connect(label, command_args):
    conn_id, _ = mcp_store.add_connection(
        'google-workspace',
        {'label': label, 'command': 'uvx', 'args': command_args, 'fields': login},
    )
    return conn_id


core_conn = connect('made-with-core', ['workspace-mcp@latest', '--tool-tier', 'core'])
check(
    'a connection created with the old core command now runs tier complete',
    resolved_args(core_conn) == args,
    resolved_args(core_conn),
)
custom = ['workspace-mcp@latest', '--tools', 'drive', 'sheets', '--tool-tier', 'extended']
check(
    'a command the user typed by hand is left alone',
    resolved_args(connect('hand-made', custom)) == custom,
)

# === 2. Every tool of tier complete is classed correctly ===
# Per service: tools with readOnlyHint true, then tools with readOnlyHint false
# (workspace-mcp 2.4.2, `tools/list` at tier complete).
SERVICES = {
    'Apps Script': (
        'get_script_project list_script_deployments get_script_version get_script_activity generate_trigger_code',
        'manage_script_content run_script_function manage_deployment manage_script_project '
        'manage_script_version manage_script_trigger',
    ),
    'Calendar': (
        'list_calendars get_events query_freebusy',
        'manage_event manage_out_of_office manage_focus_time manage_calendar',
    ),
    'Chat': (
        'list_spaces get_messages search_messages',
        'send_message create_reaction download_chat_attachment',
    ),
    'Contacts': (
        'list_contacts get_contact search_contacts list_contact_groups get_contact_group',
        'manage_contact manage_contacts_batch manage_contact_group',
    ),
    'Docs': (
        'search_docs get_doc_content list_docs_in_folder inspect_doc_structure debug_table_structure '
        'get_doc_as_markdown list_document_comments',
        'create_doc modify_doc_text find_and_replace_doc insert_doc_elements insert_doc_image '
        'update_doc_headers_footers batch_update_doc create_table_with_data export_doc_to_pdf '
        'update_paragraph_style manage_doc_tab manage_document_comment',
    ),
    'Drive': (
        'search_drive_files get_drive_file_content get_drive_file_download_url list_drive_items '
        'get_drive_file_permissions check_drive_file_public_access get_drive_shareable_link',
        'create_drive_folder create_drive_file import_to_google_doc import_to_google_slides '
        'import_to_google_sheets update_drive_file manage_drive_access copy_drive_file '
        'set_drive_file_permissions',
    ),
    'Forms': (
        'get_form get_form_response list_form_responses',
        'create_form set_publish_settings batch_update_form',
    ),
    'Gmail': (
        'search_gmail_messages get_gmail_message_content get_gmail_messages_content_batch '
        'get_gmail_thread_content get_gmail_threads_content_batch list_gmail_labels list_gmail_filters',
        'get_gmail_attachment_content send_gmail_message draft_gmail_message manage_gmail_label '
        'manage_gmail_filter modify_gmail_message_labels batch_modify_gmail_message_labels',
    ),
    'Custom Search': ('search_custom get_search_engine_info', ''),
    'Sheets': (
        'list_spreadsheets get_spreadsheet_info read_sheet_values list_sheet_tables list_spreadsheet_comments',
        'modify_sheet_values format_sheet_range manage_conditional_formatting create_spreadsheet '
        'create_sheet append_table_rows manage_sheet_tab resize_sheet_dimensions move_sheet_rows '
        'manage_named_range manage_spreadsheet_comment',
    ),
    'Slides': (
        'get_presentation get_page render_page_to_image list_presentation_comments',
        'create_presentation batch_update_presentation manage_presentation_comment',
    ),
    'Tasks': ('list_task_lists get_task_list list_tasks get_task', 'manage_task_list manage_task'),
    'Auth': ('', 'start_google_auth'),
}
TOOLS = {}
for readers, writers in SERVICES.values():
    TOOLS.update(dict.fromkeys(readers.split(), True))
    TOOLS.update(dict.fromkeys(writers.split(), False))
check('the table covers the whole tier (119 tools)', len(TOOLS) == 119, len(TOOLS))

# MCP does not hint these as read-only, yet nothing changes on the Google side: they start a sign-in
# or save an attachment on the machine that runs Naota. Each was reviewed; the catalog lists them too.
REVIEWED_READ = {'start_google_auth', 'download_chat_attachment', 'get_gmail_attachment_content'}
check(
    'the catalog records the reviewed read tools',
    REVIEWED_READ <= set(card.get('ghi_da_can_nhac') or []),
    card.get('ghi_da_can_nhac'),
)

DANGER = {
    # sending and running code, as before
    'send_gmail_message',
    'send_message',
    'run_script_function',
    # sharing a file or giving away ownership
    'manage_drive_access',
    'set_drive_file_permissions',
    'manage_gmail_filter',  # affects every mail that arrives later
    'manage_deployment',  # publishes Apps Script
    'manage_task_list',  # removes a whole list (as on the Tasks card)
}
level = {tool: mcp_catalog.classify(ws, tool) for tool in TOOLS}
# Tools with a call rule are classed per action at call time (section 4). Without args classify()
# returns the lightest level any action reaches, which is why manage_calendar lists as Read only
# (for list_sharing).
ruled = {tool for tool in TOOLS if mcp_catalog.call_rule(ws, tool) is not None}
expected_ruled = {
    'manage_sheet_tab',
    'manage_doc_tab',
    'manage_contact_group',
    'manage_contacts_batch',
    'manage_calendar',
    'update_drive_file',
}
check(
    'call rules exist for exactly the combined tools that need them',
    ruled == expected_ruled,
    sorted(ruled),
)
leaked = sorted(
    tool
    for tool, read_only in TOOLS.items()
    if not read_only and level[tool] == 'read' and tool not in REVIEWED_READ | ruled
)
check('no tool that writes is classed read: ' + (', '.join(leaked) or 'none'), not leaked)
hidden = sorted(tool for tool, read_only in TOOLS.items() if read_only and level[tool] != 'read')
check('no read-only tool is hidden at Read only: ' + (', '.join(hidden) or 'none'), not hidden)
for tool in sorted(DANGER):
    check(f'{tool} needs Full access', level[tool] == 'danger', level[tool])

# === 3. What the customer asked for runs at Draft, the default ===
DRAFT = card['default_perm']
check('the default level is still Draft', DRAFT == 'safe')
everyday = [
    ('batch_update_form', {'form_id': 'f', 'requests': []}),  # change form questions
    ('list_form_responses', {'form_id': 'f'}),  # read the answers
    ('list_drive_items', {'folder_id': 'root'}),  # list a folder
    ('update_drive_file', {'file_id': 'x', 'name': 'new name'}),  # rename or move
    ('copy_drive_file', {'file_id': 'x'}),  # copy
    ('get_spreadsheet_info', {'spreadsheet_id': 's'}),  # find the tabs
    ('create_sheet', {'spreadsheet_id': 's', 'sheet_name': 'T2'}),  # add a tab
    ('append_table_rows', {'spreadsheet_id': 's'}),  # append rows
    ('manage_sheet_tab', {'spreadsheet_id': 's', 'action': 'rename'}),  # rename a tab
]
for tool, call_args in everyday:
    ok, why = mcp_catalog.allowed(ws, DRAFT, 'full', tool, call_args)
    check(f'Draft can run {tool}', ok, why)


# === 4. Combined tools: only an action that loses a container or shares needs Full access ===
def level_for(tool, call_args):
    return mcp_catalog.classify(ws, tool, call_args)


for tool in ('manage_sheet_tab', 'manage_doc_tab', 'manage_contact_group', 'manage_contacts_batch'):
    check(f'{tool} delete needs Full access', level_for(tool, {'action': 'delete'}) == 'danger')
    check(f'{tool} with no action stays at Draft', level_for(tool, {}) == 'write')
check(
    'manage_sheet_tab rename stays at Draft',
    level_for('manage_sheet_tab', {'action': 'rename'}) == 'write',
)
check(
    'manage_calendar create stays at Draft',
    level_for('manage_calendar', {'action': 'create'}) == 'write',
)
check(
    'manage_calendar list_sharing is a read',
    level_for('manage_calendar', {'action': 'list_sharing'}) == 'read',
)
for action in ('share', 'update_sharing', 'unshare', 'something_new'):
    check(
        f'manage_calendar {action} needs Full access',
        level_for('manage_calendar', {'action': action}) == 'danger',
    )
check(
    'update_drive_file trashed=true is a delete: Full access',
    level_for('update_drive_file', {'file_id': 'x', 'trashed': True}) == 'danger',
)
check(
    'update_drive_file trashed=false stays at Draft',
    level_for('update_drive_file', {'file_id': 'x', 'trashed': False}) == 'write',
)
for perm, tool, call_args, want, label in (
    (
        DRAFT,
        'manage_drive_access',
        {'file_id': 'x', 'action': 'grant'},
        False,
        'Draft cannot share a Drive file',
    ),
    ('readonly', 'copy_drive_file', {'file_id': 'x'}, False, 'Read only cannot copy a Drive file'),
    (
        'readonly',
        'get_drive_shareable_link',
        {'file_id': 'x'},
        True,
        "Read only can get a file's link (it changes nothing)",
    ),
):
    ok, _ = mcp_catalog.allowed(ws, perm, 'full', tool, call_args)
    check(label, ok is want)

# === 5. Behaviour the owner chose earlier stays the same ===
check(
    'manage_event delete stays at Draft (one event, as the risk text says)',
    level_for('manage_event', {'action': 'delete'}) == 'write',
)
check(
    'manage_task delete stays at Draft (one to-do)',
    level_for('manage_task', {'action': 'delete'}) == 'write',
)
check(
    'generate_trigger_code only returns code, so it is a read',
    level['generate_trigger_code'] == 'read',
)

# The risk text names what the new tools can do and at which level.
risk = card.get('risk', '')
check(
    'the risk text says Draft can edit forms and append rows',
    'Google Form' in risk and 'Sheets' in risk,
)
check('the risk text says Full access can SHARE files', 'CHIA SẺ' in risk)

if failures:
    print(f'\nFAIL - test_google_workspace_full_tier: {len(failures)} failed: {failures}')
    raise SystemExit(1)
print('\nOK - test_google_workspace_full_tier')
