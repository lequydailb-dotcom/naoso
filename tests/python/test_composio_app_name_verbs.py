"""A verb hiding inside an app name must not decide how a Composio command is classed.

    python tests/run.py composio_app_name_verbs      (no network)

What happened: Composio names its SharePoint tools SHARE_POINT_<VERB>_..., and SHARE counts as
a write verb in the COMPOSIO_MULTI_EXECUTE_TOOL rule. So every SharePoint command, reads too,
was classed `danger`: listing a folder or downloading a scan was blocked at Read-only and
Draft and only ran at Full access. The rule now glues the words of known app names together
(`joined_words`) before looking for verbs, and real share, upload and delete commands are
still blocked.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-composio-verbs-'))

import mcp_catalog  # noqa: E402

wrong = []
TOOL = 'COMPOSIO_MULTI_EXECUTE_TOOL'


def check(label, passed, got=None):
    note = f'  [{got}]' if not passed and got is not None else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        wrong.append(label)


def batch(*slugs):
    return {'tools': [{'tool_slug': slug, 'arguments': {}} for slug in slugs]}


composio = mcp_catalog.get('composio')
check('catalog đi kèm có connector Composio', bool(composio))
rules = (composio or {}).get('call_rules', {})
multi_rule = rules.get(TOOL) or {}
check(
    'luật của nó ghép tên app SharePoint', 'SHARE_POINT' in (multi_rule.get('joined_words') or [])
)


def class_of(*slugs):
    return mcp_catalog.classify(composio, TOOL, batch(*slugs))


# The three commands from the report now count as reads.
REPORTED_READS = [
    'SHARE_POINT_GET_SITE_DRIVE_ITEM_BY_PATH',
    'SHARE_POINT_DOWNLOAD_FILE_BY_SERVER_RELATIVE_URL',
    'SHARE_POINT_LIST_FILES_IN_FOLDER',
]
for slug in REPORTED_READS:
    got = class_of(slug)
    check(f'{slug} là read', got == 'read', got)
check('ca đối chứng Outlook vẫn là read', class_of('OUTLOOK_LIST_MESSAGES') == 'read')

# Writes and genuine shares stay blocked; failing closed is unchanged.
STILL_DANGER = [
    'SHARE_POINT_UPLOAD_FILE',
    'SHARE_POINT_DELETE_ITEM',
    'SHARE_POINT_SHARE_FILE',
    'SHARE_POINT_CREATE_FOLDER',
    'DROPBOX_SHARE_FILE',
    'GMAIL_SEND_EMAIL',
]
for slug in STILL_DANGER:
    got = class_of(slug)
    check(f'{slug} là danger', got == 'danger', got)
check(
    'lệnh SharePoint lạ không có động từ thì danger', class_of('SHARE_POINT_SITE_INFO') == 'danger'
)
check(
    'một lệnh ghi trong cả lô làm cả lần gọi thành danger',
    class_of('SHARE_POINT_LIST_FILES_IN_FOLDER', 'SHARE_POINT_UPLOAD_FILE') == 'danger',
)


# Permission levels: reads go through at Read-only, the write still needs Full access.
def permitted(level, payload):
    return mcp_catalog.allowed(composio, level, 'full', TOOL, payload)


download = batch('SHARE_POINT_DOWNLOAD_FILE_BY_SERVER_RELATIVE_URL')
passed, reason = permitted('readonly', download)
check('Chỉ đọc cho chạy tải file SharePoint', passed, reason)
passed, reason = permitted('safe', download)
check('Nháp cho chạy tải file SharePoint', passed, reason)
passed, _reason = permitted('readonly', batch('SHARE_POINT_UPLOAD_FILE'))
check('Chỉ đọc vẫn chặn tải file lên SharePoint', not passed)

# The gluing step: only exact consecutive words, scanning left to right.
glue = mcp_catalog._join_words
APP = ['SHARE_POINT']
check('ghép cụm từ', glue(['SHARE', 'POINT', 'GET'], APP) == ['SHAREPOINT', 'GET'])
check(
    'SHARE đứng riêng ở sau vẫn giữ',
    glue(['SHARE', 'POINT', 'SHARE', 'FILE'], APP) == ['SHAREPOINT', 'SHARE', 'FILE'],
)
check(
    'không ghép các từ không liền nhau',
    glue(['SHARE', 'FILE', 'POINT'], APP) == ['SHARE', 'FILE', 'POINT'],
)
check('không có joined_words thì để nguyên', glue(['SHARE', 'POINT'], None) == ['SHARE', 'POINT'])

if wrong:
    raise SystemExit(f'{len(wrong)} FAIL')
print('All passed')
