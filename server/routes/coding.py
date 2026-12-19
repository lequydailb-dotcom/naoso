"""Routes behind the Coding page: the folder registry, sessions, bindings, worktrees, restore points.

    GET  /coding/folders                    folders registered for the brain
    POST /coding/folders                    register a folder (git is NOT required)
    POST /coding/folders/{id}/delete        drop it from the registry; the disk is untouched
    GET  /coding/sessions                   Coding sessions together with the folder each is bound to
    GET  /coding/session/{sid}              current binding of a session
    POST /coding/session/{sid}              set folder / branch / permission level / worktree
    POST /coding/session/{sid}/pin          pin or unpin the composer folder in one request
    POST /coding/session/{sid}/checkpoint   make a restore point, answers with its tag name
    POST /coding/session/{sid}/rollback     git reset --hard to one of the session's restore points
    GET  /coding/session/{sid}/undo         automatic marks taken before each turn that changed files
    GET  /coding/session/{sid}/undo/{mid}   files that differ between a mark and now, or one file's diff
    POST /coding/session/{sid}/undo/{mid}   undo back to a mark (files the user edited by hand are kept)

Why `/coding/sessions` exists next to `/sessions?channel=...`: every Coding session shares ONE
channel (`coding_store.KENH`) and the folder is a binding that can change. A list showing each
session with its folder name has to join both sources, and doing that join here is cheaper than
having the page make one request per session.

The only thing taken from main through `deps` for that list is `brain_keys` (all spellings that
point at one brain). The session store keeps the brain string exactly as the creator passed it,
so filtering on a single spelling misses sessions; main already owns that alias table, and a copy
here would drift from it.
"""

from __future__ import annotations

import contextlib
import importlib
import itertools
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Form, Query
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

import coding_store
import localefmt
import sessions


@dataclass
class CodingDeps:
    brain_keys: Callable[[str], list[str]]
    # For the composer's pinned folder, both supplied by main: turn a browse-relative path into
    # a real one (ValueError when it climbs above the allowed root), and give the brain's root.
    resolve_path: Callable[[str, str], str] | None = None
    brain_root: Callable[[str], str] | None = None


_DEPS: 'CodingDeps' = None  # type: ignore

# How many sessions to read when building the Coding list. The store cannot filter on a channel
# PREFIX, so a batch is read and filtered here; 300 covers any list page and stays cheap.
_SCAN_LIMIT = 300
_OFF_WORDS = ('', '0', 'false', 'off', 'no')
_GITHUB = 'github'
_UNDO_FIELDS = ('id', 'ws', 'luc', 'luot', 'ly_do')


def _bad_request(message: str):
    return JSONResponse({'ok': False, 'error': message}, status_code=400)


def _switch_on(value) -> bool:
    return str(value or '').strip().lower() not in _OFF_WORDS


def _github_ids(sid: str) -> list:
    return [row['id'] for row in coding_store.thu_muc_cua_phien(sid) if row.get('nguon') == _GITHUB]


def _local_ids(sid: str) -> list:
    return [row['id'] for row in coding_store.thu_muc_cua_phien(sid) if row.get('nguon') != _GITHUB]


def _main_folder(sid: str):
    """The registry entry of the session's main folder, or a falsy value when none is bound."""
    binding = coding_store.rang_buoc(sid)
    return coding_store.thu_muc(binding.get('thu_muc') or '')


def _describe_folder(record: dict) -> dict:
    """A folder entry for the page, plus three facts read from disk at the moment of asking.

    `co_that`, `la_git` and `nhanh` are never stored in the registry: people run `git init`,
    switch branches or delete folders from a terminal all the time, and a stale value in the
    registry would give no hint that it is wrong."""
    path = record.get('duong_dan') or ''
    present = bool(path) and os.path.isdir(path)
    is_repo = present and coding_store.la_git(path)
    entry = {
        'id': record.get('id'),
        'ten': record.get('ten'),
        'duong_dan': path,
        'co_that': present,
        'la_git': is_repo,
        'nhanh': coding_store.nhanh_hien_tai(path) if is_repo else '',
        'nhanh_ds': coding_store.danh_sach_nhanh(path) if is_repo else [],
    }
    return entry


def _folder_view(record):
    """The same folder with English keys, for the composer chip."""
    return _english_folder(_describe_folder(record)) if record else None


def _english_folder(seen: dict) -> dict:
    return dict(
        id=seen['id'],
        name=seen['ten'],
        path=seen['duong_dan'],
        exists=seen['co_that'],
        is_git=seen['la_git'],
    )


def _relative_to_brain(folder_path: str, brain: str):
    """The folder relative to the brain root ('' for the root itself), or None when outside it."""
    with contextlib.suppress(ValueError, OSError):
        root = Path(_DEPS.brain_root(brain)).resolve()
        rel = Path(folder_path).resolve().relative_to(root).as_posix()
        return '' if rel == '.' else rel
    return None


def _brain_position(sid: str, brain: str) -> dict:
    """`in_brain` / `brain_rel` for the session's main folder, measured from the brain root."""
    fields = {'in_brain': False, 'brain_rel': ''}
    folder = _main_folder(sid)
    can_measure = bool(_DEPS and _DEPS.brain_root)
    if not (folder and brain and can_measure):
        return fields
    rel = _relative_to_brain(folder['duong_dan'], brain)
    if rel is not None:
        fields = {'in_brain': True, 'brain_rel': rel}
    # Extra folders bound before the composer pin was added still reach the prompt, so the chip
    # shows "+N" for them rather than hiding them.
    fields['extra_folders'] = [
        row.get('ten') or ''
        for row in coding_store.thu_muc_cua_phien(sid)
        if row.get('id') != folder.get('id') and row.get('nguon') != _GITHUB
    ]
    return fields


def _session_payload(sid: str, brain: str) -> dict:
    """Body of GET /coding/session/{sid}. Reads git and the disk, so it runs in a worker thread."""
    binding = coding_store.rang_buoc(sid)
    folder = coding_store.thu_muc(binding.get('thu_muc') or '')
    workdir = coding_store.cwd_cua_phien(sid)
    composer = None
    if folder and folder.get('nguon') != _GITHUB:
        composer = _folder_view(folder)
    view = {
        'rang_buoc': binding,
        # `thu_muc` is the MAIN folder (the engine and git run there); `thu_muc_ds` is every
        # folder bound to the session, in order, the main one first.
        'thu_muc': _describe_folder(folder) if folder else None,
        'thu_muc_ds': [_describe_folder(row) for row in coding_store.thu_muc_cua_phien(sid)],
        'cwd': workdir,
        'diem_hoi': coding_store.danh_sach_diem_hoi(sid),
        # No folder bound means git runs nowhere. Falling back to "." would run `git status` in
        # the server's own folder and report on a tree the user never asked about.
        'cay_sach': coding_store.cay_sach(workdir) if workdir else None,
        # English fields for the composer chip; the older fields above are unchanged.
        'folder': composer,
    }
    view.update(_brain_position(sid, brain))
    return view


def _unpin(sid: str, keep_repos: list) -> dict:
    previous = _local_ids(sid)
    coding_store.dat_rang_buoc(sid, thu_muc_ids=keep_repos)
    # Registry entries that no other conversation uses are forgotten so the registry does not
    # grow without end. This only touches the registry, never the disk.
    for folder_id in previous:
        if not coding_store.sessions_using(folder_id):
            coding_store.bo_thu_muc(folder_id)
    return {'ok': True, 'folder': None, 'in_brain': False, 'brain_rel': '', 'extra_folders': []}


def _pin_target(wanted: str, brain: str):
    """(absolute path, None) for the folder to pin, or (None, (status, payload)) on refusal."""
    if os.path.isabs(wanted):
        return wanted, None
    resolver = _DEPS.resolve_path if _DEPS else None
    if not resolver:
        message = localefmt.chu('Không đọc được đường dẫn.', 'Cannot read path.')
        return None, (400, {'ok': False, 'error': message})
    try:
        return resolver(brain, wanted), None
    except ValueError as exc:
        return None, (400, {'ok': False, 'error': str(exc)})


def _pin_folder(sid: str, raw: str, brain: str):
    """Body of POST /coding/session/{sid}/pin, run in a worker thread (git and disk reads).

    The answer is a (status, payload) pair."""
    try:
        # GitHub repos attached to the chat are separate from the pinned folder and survive
        # both pinning and unpinning.
        repos = _github_ids(sid)
        if raw == '':
            return 200, _unpin(sid, repos)
        target, refusal = _pin_target(raw, brain)
        if refusal is not None:
            return refusal
        record = coding_store.them_thu_muc(target, brain=brain)
        current_main = coding_store.rang_buoc(sid).get('thu_muc') or ''
        # Pinning the folder that is already the main one is a no-op: binding it again would
        # reset that session's worktree, branch and extra folders.
        if record['id'] != current_main:
            others = [repo for repo in repos if repo != record['id']]
            if repos:
                binding = {'thu_muc_ids': [record['id'], *others]}
            else:
                binding = {'thu_muc_id': record['id']}
            coding_store.dat_rang_buoc(sid, **binding)
    except coding_store.LoiCoding as exc:
        return 400, {'ok': False, 'error': str(exc)}
    payload = {'ok': True, 'folder': _folder_view(record)}
    payload.update(_brain_position(sid, brain))
    return 200, payload


def _list_row(session: dict, folders: dict) -> dict:
    """One line of GET /coding/sessions: the session and the folder it is bound to."""
    binding = coding_store.rang_buoc(session['id'])
    folder_id = binding.get('thu_muc') or ''
    if not folder_id:
        # Older sessions carry the folder in the channel name, not in the binding.
        suffix = str(session.get('channel') or '').split(':', 1)[-1]
        if suffix in folders:
            folder_id = suffix
    folder = folders.get(folder_id) or {}
    return {
        'id': session['id'],
        'title': session.get('title') or '',
        'preview': session.get('preview') or '',
        'updated_at': session.get('updated_at'),
        'msg_count': session.get('msg_count') or 0,
        'thu_muc': folder_id,
        'thu_muc_ten': folder.get('ten') or '',
        'muc_quyen': binding.get('muc_quyen') or coding_store.MUC_QUYEN_MAC_DINH,
    }


def _checkpoints():
    """coding_checkpoint, imported on first use."""
    return importlib.import_module('coding_checkpoint')


def _split_ids(text) -> list:
    return [part.strip() for part in str(text).split(',') if part.strip()]


def _build_router() -> APIRouter:
    api = APIRouter()

    @api.get('/coding/folders')
    async def coding_thu_muc_ds(brain: str = Query('')):
        listed = [_describe_folder(row) for row in coding_store.danh_sach_thu_muc(brain)]
        return {
            'thu_muc': listed,
            'muc_quyen': list(coding_store.MUC_QUYEN),
            'muc_quyen_mac_dinh': coding_store.MUC_QUYEN_MAC_DINH,
            'kenh': coding_store.KENH,
        }

    @api.post('/coding/folders')
    async def coding_thu_muc_them(
        duong_dan: str = Form(...), brain: str = Form(''), ten: str = Form('')
    ):
        try:
            record = coding_store.them_thu_muc(duong_dan, brain=brain, ten=ten)
        except coding_store.LoiCoding as exc:
            return _bad_request(str(exc))
        return {'ok': True, 'thu_muc': _describe_folder(record)}

    @api.post('/coding/folders/{tid}/delete')
    async def coding_thu_muc_bo(tid: str):
        # Registry only. The reply says so, so the page can tell the user "removed from Naota,
        # the folder is still on disk".
        if coding_store.bo_thu_muc(tid):
            return {'ok': True, 'con_tren_dia': True}
        message = localefmt.chu('Không có thư mục nào id đó', 'No folder with that id')
        return JSONResponse({'ok': False, 'error': message}, status_code=404)

    @api.get('/coding/sessions')
    async def coding_phien_ds(brain: str = Query(''), limit: int = Query(60)):
        """Coding sessions, newest first, each with the id and name of its bound folder.

        Every channel starting with `coding:` counts, not only the current constant: sessions
        from older versions carry `coding:<folder id>`, and dropping them would make a user's
        history vanish right after an update."""
        catalog = sessions.get_store()
        brain_aliases = _DEPS.brain_keys(brain) if (_DEPS and brain) else None
        candidates = catalog.list_sessions(limit=_SCAN_LIMIT, brain=brain_aliases, channel='*')
        folders = {row['id']: row for row in coding_store.danh_sach_thu_muc()}
        coding_only = (
            item for item in candidates if str(item.get('channel') or '').startswith('coding:')
        )
        rows = [_list_row(item, folders) for item in itertools.islice(coding_only, max(1, limit))]
        return {'phien': rows, 'kenh': coding_store.KENH}

    @api.get('/coding/session/{sid}')
    async def coding_phien(sid: str, brain: str = Query('')):
        return await run_in_threadpool(_session_payload, sid, brain)

    @api.post('/coding/session/{sid}/pin')
    async def coding_session_pin(sid: str, path: str = Form(''), brain: str = Form('')):
        """Pin the conversation's working folder, or unpin it with an empty path, in one call.

        `path` is either absolute (from the folder browser, trusted like POST /coding/folders)
        or relative as /files/list and /files/search give it. Registering and binding together
        means the page can never end up with a folder registered but not bound."""
        status, payload = await run_in_threadpool(_pin_folder, sid, str(path or '').strip(), brain)
        if status != 200:
            return JSONResponse(payload, status_code=status)
        return payload

    @api.post('/coding/session/{sid}')
    async def coding_phien_dat(
        sid: str,
        thu_muc: str = Form(None),
        nhanh: str = Form(None),
        muc_quyen: str = Form(None),
        worktree: str = Form(None),
        thu_mucs: str = Form(None),
    ):
        """`worktree` = "1" opens a new worktree, "0" removes it, empty leaves it alone.

        It is a flag and not a path: the store chooses the path itself, and letting the user type
        one would only invite a value pointing outside the work tree.

        `thu_mucs` is a comma separated id list that sets the session's WHOLE folder set at once,
        the first id being the MAIN folder; an empty string unbinds everything."""
        try:
            folder_ids = None if thu_mucs is None else _split_ids(thu_mucs)
            binding = coding_store.dat_rang_buoc(
                sid,
                thu_muc_id=thu_muc,
                nhanh=nhanh,
                muc_quyen=muc_quyen,
                thu_muc_ids=folder_ids,
            )
            extra = {}
            if worktree is not None and str(worktree).strip():
                toggle = (
                    coding_store.tao_worktree if _switch_on(worktree) else coding_store.go_worktree
                )
                extra = toggle(sid)
                binding = coding_store.rang_buoc(sid)
        except coding_store.LoiCoding as exc:
            return _bad_request(str(exc))
        reply = {
            'ok': True,
            'rang_buoc': binding,
            'cwd': coding_store.cwd_cua_phien(sid),
            'thu_muc_ds': coding_store.thu_muc_cua_phien(sid),
        }
        reply.update(extra)
        return reply

    @api.post('/coding/session/{sid}/checkpoint')
    async def coding_diem_hoi(sid: str):
        try:
            made = coding_store.tao_diem_hoi(sid)
        except coding_store.LoiCoding as exc:
            return _bad_request(str(exc))
        return {'ok': True, **made}

    @api.post('/coding/session/{sid}/rollback')
    async def coding_rollback(sid: str, tag: str = Form(...)):
        try:
            return coding_store.rollback(sid, tag)
        except coding_store.LoiCoding as exc:
            return _bad_request(str(exc))

    # ---- Undo to an automatic mark (coding_checkpoint) ----
    # Unlike the restore points above, Naota makes these marks ITSELF before the first change of
    # each turn. They live in a shadow git store (the repo is untouched), exist for folders that
    # are not git repos too, and restore selectively rather than with `reset --hard`.
    @api.get('/coding/session/{sid}/undo')
    async def coding_undo_ds(sid: str):
        marks = await run_in_threadpool(_checkpoints().danh_sach, sid)
        return {'moc': [{key: mark.get(key) for key in _UNDO_FIELDS} for mark in marks]}

    @api.get('/coding/session/{sid}/undo/{mid}')
    async def coding_undo_xem(sid: str, mid: str, file: str = Query('')):
        marks = _checkpoints()
        try:
            if not file:
                changes = await run_in_threadpool(marks.thay_doi, sid, mid)
                return {'file': changes['file'], 'ws': changes['moc'].get('ws')}
            patch = await run_in_threadpool(marks.diff_file, sid, mid, file)
            return {'diff': patch}
        except marks.LoiMoc as exc:
            return _bad_request(str(exc))

    @api.post('/coding/session/{sid}/undo/{mid}')
    async def coding_undo(sid: str, mid: str, tat_ca: str = Form(''), file: str = Form('')):
        marks = _checkpoints()
        keep_edits = not _switch_on(tat_ca)
        only_file = str(file or '').strip()
        try:
            return await run_in_threadpool(marks.khoi_phuc, sid, mid, keep_edits, only_file)
        except marks.LoiMoc as exc:
            return _bad_request(str(exc))

    return api


def register(app, deps: 'CodingDeps' = None):
    """Mount the router. main.py must call this exactly where the old route block stood (see
    routes/__init__.py)."""
    global _DEPS
    _DEPS = deps
    built = _build_router()
    app.include_router(built)
    return built
