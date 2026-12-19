"""HTTP side of the Packs page: list, install from a .zip, switch on or off, uninstall.

This lives in its own router module, following the two rules in `routes/__init__.py`:
it never imports `main`, and the `register` call in main.py must stay at its exact spot
because `tests/python/route_table.json` pins the route order too.

Every endpoint needs a real signed-in session
---------------------------------------------
main.py's auth middleware only runs when `cfgmod.gate_active()` is True, and that is False
on a local install without a password. That relaxed default is fine for most pages, not for
this one: installing a pack runs someone else's code inside the server. So each handler
checks the session itself through `deps.co_phien`.

API tokens are not accepted either. Tokens exist for automation, and "install a pack
automatically" is exactly the path that should not exist; a person has to be at the screen.

Installing takes two calls
--------------------------
`POST /packs/inspect` opens the file, checks every rule, unpacks it into a staging folder
(outside the packs folder, so nothing is loaded yet) and reports what would happen along
with a `sha256`. `POST /packs/install` only proceeds when the caller hands back that same
sha256, which ties what was shown on screen to what actually gets installed.
"""

import asyncio
import inspect
import sys
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

import pack_install
import packs
import packs_fetch
import packs_store
import localefmt
import config as cfgmod

# Raster images only. An SVG served from our own origin is inert inside <img>, but it runs
# script when opened directly in a tab, which would be XSS on the dashboard origin.
_IMAGE_TYPES = {
    '.png': 'image/png',
    '.webp': 'image/webp',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.gif': 'image/gif',
}

MAX_UPLOAD = pack_install.MAX_ZIP
_MAX_MB = MAX_UPLOAD // 1024 // 1024

# Brain item kinds a pack can place; a pack with only these lives entirely in the brain.
_BRAIN_KINDS = ('agents', 'workflows', 'skills')

_EMPTY_BRAIN_INFO = {'brain': '', 'name': '', 'present': 0, 'here': 0, 'other': False, 'names': []}


@dataclass
class PacksDeps:
    """Everything this module needs from main, injected so it never imports main."""

    co_phien: Callable[[Request], bool]  # does this request carry a real session?
    lam_moi_hub: Callable[[], None]  # refresh the MCP hub after packs change
    brain_root: Callable[[str], str]  # brain name from the dashboard -> folder on disk
    # Called after a pack placed or removed assistant files in a brain folder, so main can
    # resync the Auto registry and notify open tabs. May return an awaitable.
    agents_changed: Callable[[str], Any] = lambda root: None


_DEPS: PacksDeps = None


def _localized(value, fallback=''):
    """Pick a display string from a {lang: text} map: Vietnamese, then English, then any."""
    if not isinstance(value, dict):
        return str(value or fallback)
    return value.get('vi') or value.get('en') or next(iter(value.values()), fallback)


def _group_label(item: dict) -> str:
    """The group a Store card is listed under, keyed by the words people see.

    Store catalog entries carry a machine `category` (like `ban-hang`) plus a
    `category_label` to show, while the connectors bundled with the app only have a
    `category` already written in Vietnamese. Grouping by the code would split the
    same meaning into two groups and show the same heading twice.
    """
    label = _localized(item.get('category_label'))
    return label or str(item.get('category') or '') or 'Khác'


def _error(vi: str, en: str, status: int, **extra) -> JSONResponse:
    body = {'ok': False, **extra, 'error': localefmt.chu(vi, en)}
    return JSONResponse(body, status_code=status)


def _vault():
    # Imported on use: a broken pack_vault must only break the calls that need it.
    import pack_vault

    return pack_vault


def _catalog_parts():
    import core_off
    import mcp_catalog

    return core_off, mcp_catalog


def _id_app_dang_cap() -> set:
    """Connector ids the app itself provides right now, minus the ones the user removed.

    Removed ones must not count: once the user removes a bundled service its id is free,
    and a Store pack offering that same id has to show up and be installable, otherwise
    there is no way back to the Store's version.
    """
    try:
        removals, catalog = _catalog_parts()
        return set(catalog.tat_ca() or {}) - removals.da_go('connectors')
    except Exception:
        return set()


def _bundled_connector_card(cid: str, spec: dict, removed: set) -> dict:
    # Launching a command is code-level trust even without a line of Python:
    # `transport: stdio` makes Naota run `npx` with the server's whole environment.
    runs_command = str(spec.get('transport') or 'http').lower() == 'stdio'
    runs_command = runs_command or bool(spec.get('command'))
    group = str(spec.get('category') or 'Khác')
    return {
        'id': cid,
        'kind': 'connector',
        'name': {'vi': spec.get('name', cid)},
        'description': {'vi': spec.get('description', '')},
        'version': '',
        'author': {'name': 'Naota'},
        'category': group,
        'category_label': {'vi': group},
        'nhom': group,
        'tier': 'code' if runs_command else 'data',
        'verified': True,
        'icon': spec.get('icon', ''),
        'installed': cid not in removed,
        'installed_version': '',
        'nguon': 'app',
        'download': {'url': '', 'sha256': '', 'size': 0},
    }


def _connector_cua_app() -> list:
    """The connectors shipped with the app, shaped as Store cards.

    `tat_ca()` returns the full catalog including removed entries, which is what we want:
    a removed one must still show so it can be installed again. Connectors that come from
    packs are left out on purpose; their pack already has its own card.
    """
    try:
        removals, catalog = _catalog_parts()
        # The key is the plural "connectors" (`core_off.LOAI`). The singular silently
        # returns nothing, and every connector would then look installed forever.
        removed = removals.da_go('connectors')
        entries = catalog.tat_ca() or {}
        return [_bundled_connector_card(cid, spec, removed) for cid, spec in entries.items()]
    except Exception as exc:
        # The Store must still render: downloaded packs do not depend on this catalog.
        print(f'[packs] không gộp được connector của app vào kho: {exc}', file=sys.stderr)
        return []


def _gone_from_brain(pid: str, hang: dict, g: dict) -> bool:
    """True when an installed pack only placed brain items and none of them is left.

    A pack with a connector or a plugin counts as installed regardless of the brain:
    those live in the pack folder and keep working.
    """
    provides = g.get('provides') or {}
    for source in (hang, provides):
        if (source.get('connectors') or []) or (source.get('plugins') or []):
            return False
    if not any(provides.get(kind) for kind in _BRAIN_KINDS):
        return False
    try:
        return _vault().con_lai(pid)['present'] == 0
    except Exception:
        return False


def _items_brain(pid: str, brain: str) -> dict:
    """Where pack `pid` placed its items, seen from the brain the dashboard has open.

    Never raises: a Store page must not break over a label.
    """
    try:
        root = _DEPS.brain_root(str(brain)) if brain else ''
        return _vault().brain_of(pid, root)
    except Exception:  # noqa: BLE001
        return dict(_EMPTY_BRAIN_INFO, names=[])


async def _agents_changed(root: str) -> None:
    """Tell main the assistants of brain folder `root` changed; never fails the caller."""
    if root:
        try:
            pending = _DEPS.agents_changed(root)
            if inspect.isawaitable(pending):
                await pending
        except Exception as exc:  # noqa: BLE001
            print(f'[packs] agents_changed: {type(exc).__name__}: {exc}', file=sys.stderr)


def _pack_brains(pid: str) -> list:
    """Every brain folder holding items of pack `pid` (a pack can sit in several)."""
    try:
        return _vault().brains(pid)
    except Exception:  # noqa: BLE001
        return []


def _tu_choi():
    # With no password set, a local install leaves every other page open but no session
    # can ever exist, so the Store used to stay shut without saying why. `need_password`
    # lets the page ask for a password first and point to Account instead of "Sign in".
    no_password = not cfgmod.auth_enabled()
    if no_password:
        message = localefmt.chu(
            'Naota Store cần mật khẩu đăng nhập. Đặt mật khẩu ở trang Tài khoản rồi đăng nhập.',
            'Naota Store needs a sign-in password. Set one on the Account page, then sign in.',
        )
    else:
        message = localefmt.chu(
            'Cần đăng nhập vào Naota để quản lý gói.',
            'Sign in to Naota to manage packs.',
        )
    payload = {'ok': False, 'need_password': no_password, 'error': message}
    return JSONResponse(payload, status_code=401)


def _session_refusal(request: Request):
    """None when the request has a real session, otherwise the 401 answer to send."""
    return None if _DEPS.co_phien(request) else _tu_choi()


def _ok_or(result: dict, status: int):
    return result if result.get('ok') else JSONResponse(result, status_code=status)


def _clean_source(raw):
    """Keep only a short `kind` and `url` from the client-sent source note.

    The note is just written into the install ledger to say where a pack came from;
    nothing trusts it, so trimming is all it needs.
    """
    if not isinstance(raw, dict):
        return None
    if not raw:
        return raw
    return {'kind': str(raw.get('kind') or '')[:16], 'url': str(raw.get('url') or '')[:500]}


def _decorate_store_card(card: dict, ledger: dict, brain: str, kept: dict | None = None) -> None:
    """Fill in install state for one Store card, in place. `kept` holds the versions that ran before
    each pack's last update (pack_rollback.all_previous)."""
    entry = ledger.get(card['id'])
    if not entry:
        # A pack that changed id lists the old ids in `replaces`; a machine with the old
        # id installed sees the new card as installed with an update available.
        older = next((old for old in (card.get('replaces') or []) if old in ledger), '')
        if older:
            entry = ledger[older]
            card['replaces_installed'] = older
    card['installed'] = bool(entry)
    card['installed_version'] = (entry or {}).get('version', '')
    owner_id = card.get('replaces_installed') or card['id']
    # The version that ran before the last update, when one is kept: "Back to <version>".
    if entry and (kept or {}).get(owner_id):
        card['previous_version'] = kept[owner_id].get('version') or ''
    if entry and _gone_from_brain(owner_id, entry, card):
        # Brain-only pack whose items were all deleted: offer Install again.
        card['installed'] = False
        card['removed_from_brain'] = True
    elif entry:
        # Installed, but its items sit in a brain other than the open one: say which,
        # and offer to add them here as well.
        where = _items_brain(owner_id, brain)
        if where['other']:
            card['items_brain'] = where['name']
            card['add_to_brain'] = True
    # Packs dropped into the folder by hand have no ledger entry and count as on.
    card['enabled'] = bool(entry.get('enabled', True)) if entry else True
    card['nguon'] = 'kho'
    card['nhom'] = _group_label(card)


def _build_router() -> APIRouter:
    router = APIRouter()

    @router.get('/packs')
    async def packs_list(request: Request):
        if denied := _session_refusal(request):
            return denied
        import pack_rollback

        return {
            'packs': packs.installed(),
            'dir': str(packs.PACKS_DIR),
            'disabled': packs.tat_het(),
            'ledger': pack_install.doc_so(),
            'previous': pack_rollback.all_previous(),
            'max_mb': _MAX_MB,
        }

    @router.post('/packs/inspect')
    async def packs_inspect(request: Request, file: UploadFile = File(...)):
        """Look inside an uploaded .zip and report what installing it would do. Places nothing."""
        if denied := _session_refusal(request):
            return denied
        # Read in 1 MB pieces and give up as soon as the limit is passed; reading the whole
        # upload first would let a huge file fill the server's memory before any check.
        pieces = []
        received = 0
        while chunk := await file.read(1 << 20):
            received += len(chunk)
            if received > MAX_UPLOAD:
                return _error(
                    f'tệp quá lớn, trần {_MAX_MB}MB',
                    f'file too large, limit {_MAX_MB}MB',
                    413,
                    stage='verify',
                )
            pieces.append(chunk)
        return pack_install.soi(b''.join(pieces), (file.filename or '').strip())

    @router.post('/packs/install')
    async def packs_install(request: Request):
        if denied := _session_refusal(request):
            return denied
        body = await request.json()
        source = _clean_source(body.get('source'))
        # Agents, workflows and skills belong to one brain (unlike connectors and plugins,
        # which every brain shares), so they go into the brain open when Install was
        # pressed. People keep work and personal brains apart and want them that way.
        root = _DEPS.brain_root(str(body.get('brain') or 'brain'))
        result = pack_install.cai(
            str(body.get('staging_id') or ''),
            str(body.get('consent_sha256') or ''),
            enable=bool(body.get('enable')),
            nguon=source,
            brain_root=root,
        )
        if result.get('ok'):
            _DEPS.lam_moi_hub()
            # Let the Auto registry take the pack's assistants back right away, so a team
            # or goal can use them without anyone visiting the Partners page first.
            await _agents_changed(root)
        return _ok_or(result, 400)

    @router.post('/packs/toggle')
    async def packs_toggle(request: Request):
        if denied := _session_refusal(request):
            return denied
        body = await request.json()
        result = pack_install.dat_bat_tat(str(body.get('id') or ''), bool(body.get('enabled')))
        if result.get('ok'):
            _DEPS.lam_moi_hub()
        return _ok_or(result, 400)

    @router.post('/packs/restore-previous')
    async def packs_restore_previous(request: Request):
        """Swap a pack with the version that ran before its last update (pack_rollback). Pressed
        again, it goes forward to the newer version."""
        if denied := _session_refusal(request):
            return denied
        body = await request.json()
        import pack_rollback

        result = await asyncio.to_thread(pack_rollback.restore, str(body.get('id') or ''))
        if result.get('ok'):
            _DEPS.lam_moi_hub()
        return _ok_or(result, 409)

    @router.post('/packs/add-to-brain')
    async def packs_add_to_brain(request: Request):
        """Copy an installed pack's assistants, workflows and skills into the open brain.

        The pack is already on this machine (checked and agreed to at install time), so
        this copies from its folder and downloads nothing. Install rules still apply: the
        user's own files are never overwritten, and a name clash gets a free name instead.
        """
        if denied := _session_refusal(request):
            return denied
        body = await request.json()
        pid = str(body.get('id') or '').strip()
        pack_dir = packs.PACKS_DIR / pid
        installed_here = (
            packs._ID_RE.match(pid)
            and pid in pack_install.doc_so()
            and pack_dir.is_dir()
            and packs.PACKS_DIR.resolve() in pack_dir.resolve().parents
        )
        if not installed_here:
            return _error(
                'Gói này chưa được cài trên máy.',
                'This pack is not installed on this machine.',
                404,
            )
        root = _DEPS.brain_root(str(body.get('brain') or 'brain'))
        place = _vault().cai
        report = await asyncio.to_thread(place, pid, pack_dir, root)
        if any(report.get(key) for key in ('them', 'cap_nhat', 'doi_ten')):
            _DEPS.lam_moi_hub()
            await _agents_changed(root)
            return {'ok': True, 'vault': report}
        reason = '; '.join(report.get('loi') or []) or localefmt.chu(
            'Gói không có trợ lý, quy trình hay skill nào để đặt vào brain này.',
            'The pack has no assistants, workflows or skills to put in this brain.',
        )
        return JSONResponse({'ok': False, 'error': reason, 'vault': report}, status_code=400)

    @router.get('/packs/uninstall-plan')
    async def packs_uninstall_plan(request: Request, id: str = '', brain: str = ''):
        if denied := _session_refusal(request):
            return denied
        pid = id.strip()
        plan = pack_install.ke_hoach_go(pid)
        # Name every brain holding the pack's items (uninstalling clears them all), and flag
        # when one of them is not the brain open now, so nobody loses assistants unawares.
        if isinstance(plan, dict) and plan.get('ok') and isinstance(plan.get('vault'), dict):
            where = _items_brain(pid, brain)
            names = where.get('names') or []
            vault = plan['vault']
            vault['brain_name'] = ', '.join(names) or where['name']
            vault['other_brain'] = bool(brain) and len(names) > (1 if where.get('here') else 0)
        return plan

    @router.post('/packs/uninstall')
    async def packs_uninstall(request: Request):
        if denied := _session_refusal(request):
            return denied
        body = await request.json()
        raw_id = str(body.get('id') or '')
        # Sync before the files go, so the registry records these assistants as the pack's
        # own (that lets a reinstall take them back silently), and again afterwards.
        roots = _pack_brains(raw_id.strip())
        for root in roots:
            await _agents_changed(root)
        result = await pack_install.go(
            raw_id,
            purge_data=bool(body.get('purge_data')),
            purge_audit=bool(body.get('purge_audit')),
        )
        if result.get('ok'):
            _DEPS.lam_moi_hub()
            for root in roots:
                await _agents_changed(root)
        return _ok_or(result, 409)

    @router.get('/packs/store')
    async def packs_store_list(request: Request, refresh: int = 0, brain: str = ''):
        """The Store catalog, fetched by the server rather than the browser.

        The SSRF guard lives on the server, most file hosts would hit CORS from a browser,
        and a private store that needs a token must never put that token in JavaScript.
        """
        if denied := _session_refusal(request):
            return denied
        catalog = await packs_store.lay(lam_moi=bool(refresh))

        # Hide Store cards for a connector id the app already provides: `packs.py` refuses
        # a pack connector that reuses a bundled id (it could quietly redirect a live,
        # signed-in connection), so such a card could never install anyway. Once the user
        # removes the bundled service the id frees up and the Store card appears; that is
        # the gradual path from bundled connectors to Store packs.
        app_dang_cap = _id_app_dang_cap()
        visible = []
        for card in catalog.get('packs') or []:
            offered = set((card.get('provides') or {}).get('connectors') or [])
            if not offered & app_dang_cap:
                visible.append(card)

        ledger = pack_install.doc_so()
        # A card listed in another card's `replaces` is superseded and no longer shown.
        replaced_ids = {old for card in visible for old in (card.get('replaces') or [])}
        catalog['packs'] = [card for card in visible if card['id'] not in replaced_ids]
        import pack_rollback

        kept = pack_rollback.all_previous()
        for card in catalog['packs']:
            _decorate_store_card(card, ledger, brain, kept)

        # Bundled connectors appear in the Store too, marked installed. Users do not care
        # whether something shipped with the app or came from the Store; they want one
        # place to see what Naota connects to. They download from nowhere (empty
        # `download.url`) and are removed through `core_off`, not the pack uninstaller,
        # which is why each card carries `nguon`.
        catalog.setdefault('packs', []).extend(_connector_cua_app())
        return catalog

    @router.post('/packs/install-url')
    async def packs_install_url(request: Request):
        """Download a pack from an address and inspect it like an upload. Installs nothing.

        Stopping at inspection is deliberate: a pack from the Store must take the same
        road as one from a file, with the same confirmation screen and fingerprint lock.
        """
        if denied := _session_refusal(request):
            return denied
        body = await request.json()
        try:
            url = packs_fetch.url_zip_github(str(body.get('url') or ''))
            payload = await packs_fetch.tai(url)
        except packs_fetch.LoiTai as exc:
            failure = {'ok': False, 'stage': 'download', 'error': str(exc)}
            return JSONResponse(failure, status_code=400)
        result = pack_install.soi(payload, url.rsplit('/', 1)[-1] or 'goi.zip')
        # When the Store published a fingerprint, compare at once: a different file means
        # the download was tampered with, which is a reason to stop, not a question to ask.
        expected = str(body.get('expect_sha256') or '').strip()
        if expected and result.get('ok') and result.get('sha256') != expected:
            return _error(
                'Tệp tải về không khớp dấu vân tay mà kho công bố. Đã dừng.',
                'The downloaded file does not match the fingerprint the store published. Stopped.',
                400,
                stage='verify',
            )
        result['source'] = {'kind': 'url', 'url': url}
        return _ok_or(result, 400)

    @router.get('/packs/token')
    async def packs_token_list(request: Request):
        """Hosts that have a saved token. The token values themselves are never returned."""
        if denied := _session_refusal(request):
            return denied
        tokens = (cfgmod.read_settings().get('packs') or {}).get('tokens') or {}
        return {'hosts': sorted(tokens)}

    @router.post('/packs/token')
    async def packs_token_set(request: Request):
        """Save or clear the token for one host; settings encrypt it on disk."""
        if denied := _session_refusal(request):
            return denied
        body = await request.json()
        host = str(body.get('host') or '').strip().lower()
        if not host or '/' in host or ' ' in host:
            return _error('Tên máy không hợp lệ', 'Invalid host name', 400)
        value = str(body.get('token') or '').strip()
        settings = cfgmod.read_settings()
        saved = dict((settings.get('packs') or {}).get('tokens') or {})
        if value:
            saved[host] = value
        else:
            saved.pop(host, None)
        settings.setdefault('packs', {})['tokens'] = saved
        cfgmod.write_settings(settings)
        return {'ok': True, 'hosts': sorted(saved)}

    @router.get('/packs/{pid}/asset/{duong:path}')
    async def packs_asset(pid: str, duong: str):
        """A pack's image. No session needed: it goes into <img> tags like any other logo
        and comes from a pack the user installed. In return the file type is strict."""
        target = packs.asset_path(pid, duong)
        kind = _IMAGE_TYPES.get(target.suffix.lower()) if target is not None else None
        if kind is None:
            return JSONResponse({'error': 'not found'}, status_code=404)
        return FileResponse(
            str(target),
            media_type=kind,
            headers={
                'X-Content-Type-Options': 'nosniff',
                'Content-Security-Policy': "default-src 'none'; sandbox",
                'Cache-Control': 'public, max-age=300',
            },
        )

    return router


def register(app, deps: PacksDeps):
    """Attach the router. Must be called at its fixed spot in main.py, see routes/__init__.py."""
    global _DEPS
    _DEPS = deps
    built = _build_router()
    app.include_router(built)
    return built
