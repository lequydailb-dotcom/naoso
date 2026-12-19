"""Install a single plugin from an uploaded .zip on the Plugins page.

A plugin is foreign Python that will run inside the server, so the two rules of `routes/packs.py`
apply here unchanged:

- Every route demands a genuine signed-in session, whatever `gate_active()` says (it is False on a
  local install with no password), and an API token never works: automation must not install code.
- It takes two calls. `POST /plugins/inspect` validates and stages the zip, then answers with what
  would happen and the `sha256`; `POST /plugins/install` will install only that exact sha256.

Dropping a whole store pack zip here still works: `inspect` hands back the PACK inspector's report
marked `kind: "pack"`, the dashboard shows its pack confirmation and installs through
`/packs/install`. A single pack installer means a single set of rules."""

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

import localefmt
import pack_install
import plugin_install

MAX_UPLOAD: int = pack_install.MAX_ZIP  # same ceiling as a store pack upload

_CHUNK = 1 << 20
_DEFAULT_BRAIN = 'brain'


@dataclass
class PluginZipDeps:
    co_phien: Callable[[Request], bool]
    brain_root: Callable[[str], str]
    # The refresh /plugins/toggle does too: hub route cache plus that brain's operations index.
    after_install: Callable[[str], None]


def _not_signed_in() -> JSONResponse:
    message = localefmt.chu(
        'Cần đăng nhập vào Naota để cài plugin.', 'Sign in to Naota to install plugins.'
    )
    return JSONResponse({'ok': False, 'error': message}, status_code=401)


def _too_large() -> JSONResponse:
    limit_mb = MAX_UPLOAD // 1024 // 1024
    message = localefmt.chu(
        f'tệp quá lớn, trần {limit_mb}MB', f'file too large, limit {limit_mb}MB'
    )
    return JSONResponse({'ok': False, 'stage': 'verify', 'error': message}, status_code=413)


async def read_capped(file: UploadFile) -> bytes | None:
    """Read the upload a chunk at a time, giving up (None) once it passes MAX_UPLOAD.

    That way an oversized upload is never held in memory in full."""
    chunks: list[bytes] = []
    size = 0
    while chunk := await file.read(_CHUNK):
        size += len(chunk)
        if size > MAX_UPLOAD:
            return None
        chunks.append(chunk)
    return b''.join(chunks)


def _build_router(deps: PluginZipDeps) -> APIRouter:
    api = APIRouter()

    @api.post('/plugins/inspect')
    async def plugins_inspect(
        request: Request, file: UploadFile = File(...), brain: str = Form('brain')
    ):
        """Validate and stage a plugin zip; the plugins folder is left untouched for now."""
        if not deps.co_phien(request):
            return _not_signed_in()
        archive = await read_capped(file)
        if archive is None:
            return _too_large()
        filename = (file.filename or '').strip()
        target_root = deps.brain_root(brain or _DEFAULT_BRAIN)
        report = plugin_install.inspect(archive, filename, vault_root=target_root)
        if report.get('ok') and report.get('kind') == 'pack':
            # A full store pack: answer with the pack inspector so one installer handles it.
            report = pack_install.soi(archive, filename)
            report['kind'] = 'pack'
        return report

    @api.post('/plugins/install')
    async def plugins_install(request: Request):
        if not deps.co_phien(request):
            return _not_signed_in()
        body = await request.json()
        outcome = plugin_install.install(
            str(body.get('staging_id') or ''),
            str(body.get('consent_sha256') or ''),
            replace=body.get('replace') is True,
        )
        if not outcome.get('ok'):
            return JSONResponse(outcome, status_code=400)
        deps.after_install(str(body.get('brain') or _DEFAULT_BRAIN))
        return outcome

    return api


def register(app, deps: PluginZipDeps):
    """Attach the routes. main.py calls this at one fixed place, since route_table.json pins order."""
    built = _build_router(deps)
    app.include_router(built)
    return built
