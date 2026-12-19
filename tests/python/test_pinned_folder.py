"""A normal chat can be pinned to a working folder.

python tests/run.py pinned_folder
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import shutil
import sys
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-pin-')
os.environ['NAOTA_STATE_DIR'] = STATE
from fastapi.testclient import TestClient  # noqa: E402
import coding_store  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail) + ']'
    print(line)
    if not passed:
        failures.append(label)


def resolved(path):
    return os.path.realpath(path)


brain = tempfile.mkdtemp(prefix='naota-pin-brain-')
outside = tempfile.mkdtemp(prefix='naota-pin-out-')
client = None


def pin(session, path):
    return client.post(f'/coding/session/{session}/pin', data={'path': path, 'brain': brain})


def session_info(session):
    return client.get(f'/coding/session/{session}', params={'brain': brain}).json()


def session_cwd(session):
    return coding_store.cwd_cua_phien(session)


def bind_folder(session, folder):
    record = coding_store.them_thu_muc(folder, brain=brain)
    coding_store.dat_rang_buoc(session, thu_muc_id=record['id'])
    return record


def make_dir(*parts):
    path = os.path.join(brain, *parts)
    os.makedirs(path)
    return path


try:
    project = make_dir('projects', 'shop-site')
    project_real = resolved(project)

    # ---- 1. the prompt block a pinned normal chat receives ----------------------------
    bind_folder('s-in', project)
    inside_block = coding_store.pinned_folder_prompt('s-in', brain)
    check('the block names the folder by absolute path', project_real in inside_block, inside_block)
    check(
        'the block also gives the path relative to the brain, for API brains',
        'projects/shop-site' in inside_block,
        inside_block,
    )
    PERMISSION_WORDS = ('Toàn quyền', 'Tự động', 'Plan')
    check(
        'the block never mentions a permission level',
        not any(word in inside_block for word in PERMISSION_WORDS),
        inside_block,
    )

    outside_record = bind_folder('s-out', outside)
    outside_block = coding_store.pinned_folder_prompt('s-out', brain)
    check(
        'a folder outside the brain: absolute path only, no brain-relative line',
        resolved(outside) in outside_block and 'nằm trong brain' not in outside_block,
        outside_block,
    )
    check(
        'no pin at all: the block is empty',
        coding_store.pinned_folder_prompt('s-none', brain) == '',
    )

    # ---- 2. main wires the block in, keeping the coding block and the permission level ----
    chat_row = {'id': 's-in', 'channel': 'web'}
    coding_row = {'id': 's-in', 'channel': 'coding:phien'}
    check(
        'a pinned normal chat gets the pinned-folder block',
        'projects/shop-site' in main._khoi_coding(chat_row, brain),
    )
    check(
        'a coding session still gets its coding block',
        main._khoi_coding(coding_row, brain) == coding_store.khoi_prompt('s-in'),
    )
    check('a pinned normal chat still runs at full', main._muc_quyen_luot_chat(chat_row) == 'full')
    check(
        'the turn working directory follows the pin',
        main._cwd_luot_chat(chat_row, brain) == project_real,
    )

    # ---- 3. the one-call pin endpoint --------------------------------------------------
    client = TestClient(main.app, base_url='http://localhost')
    response = pin('s-api', project)
    reply = response.json()
    folder_view = reply.get('folder') or {}
    check(
        'pinning by absolute path binds the folder',
        response.status_code == 200 and reply.get('ok') and folder_view.get('name') == 'shop-site',
        reply,
    )
    check(
        'the pin reply includes in_brain and brain_rel',
        reply.get('in_brain') is True and reply.get('brain_rel') == 'projects/shop-site',
        reply,
    )
    check(
        'the folder view uses English keys',
        set(folder_view.keys()) == {'id', 'name', 'path', 'exists', 'is_git'},
        reply,
    )
    check('the session cwd follows the pin', session_cwd('s-api') == project_real)
    info = session_info('s-api')
    check(
        'GET session with a brain returns the folder and in_brain',
        (info.get('folder') or {}).get('name') == 'shop-site' and info.get('in_brain') is True,
        info,
    )

    rejected = pin('s-api', '../../../../no-such-place-xyz')
    check(
        'a relative path that escapes the ceiling or does not exist is refused',
        rejected.status_code == 400,
        rejected.text,
    )
    check('a refused pin leaves the earlier folder in place', session_cwd('s-api') == project_real)

    relative = pin('s-rel', 'projects/shop-site')
    check(
        'pinning by a path relative to the brain works',
        relative.status_code == 200 and session_cwd('s-rel') == project_real,
        relative.text,
    )

    # Pinning the already pinned folder again must keep worktree, branch and extra folders.
    current_folder = coding_store.rang_buoc('s-api')['thu_muc']
    coding_store.dat_rang_buoc(
        's-api',
        worktree=outside,
        nhanh='feature-x',
        thu_muc_ids=[current_folder, outside_record['id']],
    )
    repin = pin('s-api', project)
    binding = coding_store.rang_buoc('s-api')
    check(
        'pinning the same folder again keeps worktree, branch and extra folders',
        repin.status_code == 200
        and binding.get('worktree') == outside
        and binding.get('nhanh') == 'feature-x'
        and len(binding.get('thu_mucs') or []) == 2,
        binding,
    )
    coding_store.dat_rang_buoc('s-api', worktree='', thu_muc_ids=[binding['thu_muc']])

    unpinned = pin('s-api', '').json()
    check(
        'an empty path removes the pin',
        unpinned.get('ok') and unpinned.get('folder') is None and session_cwd('s-api') == '',
        unpinned,
    )

    # ---- 3b. smaller follow-ups ------------------------------------------------------
    for number in range(40):
        Path(brain, f'shop-note-{number}.md').write_text('x', encoding='utf-8')
    search_params = {
        'brain': brain,
        'q': 'shop',
        'mode': 'name',
        'only_dirs': 'true',
        'limit': 30,
    }
    hits = client.get('/files/search', params=search_params).json().get('items') or []
    check(
        'only_dirs search still finds folders when many files match',
        hits
        and all(hit.get('type') == 'dir' for hit in hits)
        and any(hit.get('name') == 'shop-site' for hit in hits),
        hits[:3],
    )

    extra_record = coding_store.them_thu_muc(make_dir('docs-extra'), brain=brain)
    pin('s-x', project)
    coding_store.dat_rang_buoc(
        's-x', thu_muc_ids=[coding_store.rang_buoc('s-x')['thu_muc'], extra_record['id']]
    )
    extra_info = session_info('s-x')
    check(
        'the session lists its extra folders so the chip can show +N',
        extra_info.get('extra_folders') == ['docs-extra'],
        extra_info.get('extra_folders'),
    )

    solo_reply = pin('s-solo', make_dir('solo')).json()
    solo_id = (solo_reply.get('folder') or {}).get('id')
    pin('s-solo', '')
    check(
        'unpinning a folder no other chat uses removes it from the registry',
        solo_id and coding_store.thu_muc(solo_id) is None,
        solo_id,
    )
    project_id = coding_store.rang_buoc('s-in')['thu_muc']
    pin('s-rel', '')
    check(
        'a folder another chat still uses stays registered',
        coding_store.thu_muc(project_id) is not None,
    )

    pin('s-x', '')
    check(
        'unpinning also drops extra folders that nobody else uses',
        coding_store.thu_muc(extra_record['id']) is None,
    )
    check(
        'while a folder another chat uses is kept',
        coding_store.thu_muc(project_id) is not None,
    )

    import routes.coding as coding_routes  # noqa: E402

    original_resolve = coding_routes._DEPS.resolve_path

    def refuse_everything(brain_root, relative_path):
        raise ValueError('outside the browse ceiling')

    coding_routes._DEPS.resolve_path = refuse_everything
    try:
        ceiling_reply = pin('s-y', 'anything')
    finally:
        coding_routes._DEPS.resolve_path = original_resolve
    check(
        'a path the ceiling refuses gives 400 carrying that message',
        ceiling_reply.status_code == 400 and 'outside the browse ceiling' in ceiling_reply.text,
        ceiling_reply.text,
    )
    routes_source = Path(SERVER, 'routes', 'coding.py').read_text(encoding='utf-8')
    check(
        'GET session and /pin push git and disk work off the event loop',
        routes_source.count('run_in_threadpool(') >= 2,
    )

    # ---- 4. the pinned folder vanishes: the turn falls back to the brain, no block ------
    shutil.rmtree(outside)
    check(
        'with the folder deleted from disk the block is empty',
        coding_store.pinned_folder_prompt('s-out', brain) == '',
    )
finally:
    for leftover in (brain, outside, STATE):
        shutil.rmtree(leftover, ignore_errors=True)

if failures:
    print('\nFAIL - test_pinned_folder: %d' % len(failures))
    sys.exit(1)
print('\nOK - test_pinned_folder: all pass')
