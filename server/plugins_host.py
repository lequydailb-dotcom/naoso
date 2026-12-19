"""NAOSO plugins: Python folders that add tools and lifecycle hooks without editing the core.

One plugin is one folder:
    plugin.yaml   manifest (name, slug, description, version, author, enabled, min_mode, page)
    plugin.py     defines register(ctx), which calls ctx.register_tool / register_hook / register_http

Folders are collected from four places. When two hold the same slug, the later place wins:
    bundled   <project>/system/plugins, shipped with the app and trusted
    pack      plugins inside a store pack the owner agreed to install
    user      STATE_DIR/plugins, shared by every brain on this machine
    vault     <brain>/plugins (the older layout <brain>/Naota/plugins is still read)

Plugin tools reach every engine through mcp_hub and obey the readonly / safe / full levels exactly
like the built-in write tools. The pre/post_tool_call hooks are fired around every tool call, but only
once some plugin registered one, so a machine without hooks pays nothing for them.

Plugin code is real Python running inside the server process, so:
    - a bundled plugin loads when its effective state is on (its manifest `enabled`, which
      STATE_DIR/plugins.json may override without touching the app files);
    - a user or vault plugin loads when its manifest says enabled: true, unless the machine opted out
      with NAOTA_ENABLE_USER_PLUGINS=false (the flag used to be opt-in);
    - loading, every tool call and every hook are wrapped, so one broken plugin cannot stop the hub.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import importlib.util
import inspect
import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import fastyaml
import kept
import localefmt
import mcp_catalog
import plugin_tool_calls
import turn_context
import yaml
from config import STATE_DIR

PROJECT_ROOT = Path(__file__).parents[1]
BUNDLED_DIR = PROJECT_ROOT / 'system' / 'plugins'
# Plugins the owner installed for the whole machine, visible from every brain.
GLOBAL_DIR = STATE_DIR / 'plugins'
# On/off overrides for bundled plugins, plus the list of plugins the owner removed.
_STATE_PATH = STATE_DIR / 'plugins.json'
# Private scratch space each plugin gets, kept out of the brain.
_PLUGIN_DATA_DIR = STATE_DIR / 'plugin-data'

VALID_MIN_MODE = ('readonly', 'safe', 'full')
_MANIFEST_FILES = ('plugin.yaml', 'plugin.yml')
_ENTRY_FILES = ('plugin.py', '__init__.py')

# Slugs and tool names are checked so a folder name can never climb out of its directory and a
# plugin cannot announce a tool under a strange name.
_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
_TOOL_RE = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
_ROUTE_PATH_RE = re.compile(r'^[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)*$')
_WELL_KNOWN_NAME_RE = _SLUG_RE
_HTTP_METHODS = frozenset(('GET', 'POST', 'PUT', 'PATCH', 'DELETE'))
# Sources allowed to serve HTTP routes. Vault plugins are left out on purpose: the model itself can
# write files into a brain, so a route there would be a route the model wrote.
_HTTP_SOURCES = frozenset(('bundled', 'pack', 'user'))

# Core tool names a plugin may not take over. mcp_hub skips clashes too; this is the second fence.
_RESERVED_TOOLS = {
    'naota_' + suffix
    for suffix in (
        'connections',
        'read_file',
        'list_dir',
        'write_file',
        'use_skill',
        'edit_file',
        'search_files',
        'run_command',
        'terminal',
        'process',
        'web_search',
        'web_fetch',
    )
}

# The in-process MCP server name under which the Claude Agent SDK engine mounts plugin tools
# (see claude_sdk_engine).
PLUGIN_SERVER = 'naota-plugins'


def grant_patterns(names) -> list[str]:
    """Allowlist entries that hand a restricted background session these plugin tools and no more.

    Background work below Full access runs with a fixed allowlist (Read, Write, Edit...) and without
    MCP, so before this a Kanban job or workflow step that needed one plugin tool, say
    `naota_generate_image`, could only get it by opening Full access, which also opens posting and
    messaging. Each name is granted under both server names it can arrive by: the SDK engine's own
    in-process server and the hub (`mcp__naota__<name>`). The tool's min_mode is still compared with
    the session level when it is called, so a grant never raises a level."""
    patterns: list[str] = []
    for raw in names or ():
        tool = str(raw or '').strip()
        if not _TOOL_RE.match(tool):
            continue
        for server in (PLUGIN_SERVER, 'naota'):
            entry = f'mcp__{server}__{tool}'
            if entry not in patterns:
                patterns.append(entry)
    return patterns


def granted_plugin_tools(allowed) -> set[str]:
    """Tool names an allowlist grants through the in-process plugin server (see grant_patterns)."""
    prefix = f'mcp__{PLUGIN_SERVER}__'
    granted = set()
    for item in allowed or ():
        text = str(item)
        if text.startswith(prefix) and '*' not in text:
            granted.add(text[len(prefix) :])
    return granted


_lock = threading.Lock()
# Loaded plugins per brain key: {"sig", "plugins": [LoadedPlugin], "hooks": {event: [cb]}, "errors"}.
_cache: dict[str, dict] = {}


def valid_slug(s: object) -> bool:
    return bool(_SLUG_RE.match(str(s or '')))


_FALSE_WORDS = ('0', 'false', 'no', 'off')


def _env_user_enabled() -> bool:
    """Whether plugins the owner installed (global or in a brain) may run on this machine.

    They may unless switched off. Each one still needs `enabled: true` in its own manifest (a plugin
    written from chat starts disabled) and every call is still judged by the caller's level. The
    opt-out is NAOTA_ENABLE_USER_PLUGINS=false, or its older name NAOTA_ENABLE_VAULT_PLUGINS, read
    in that order; an empty value counts as unset. Bundled plugins never pass through here."""
    for variable in ('NAOTA_ENABLE_USER_PLUGINS', 'NAOTA_ENABLE_VAULT_PLUGINS'):
        setting = str(os.getenv(variable, '') or '').strip().lower()
        if setting:
            return setting not in _FALSE_WORDS
    return True


# Older name, kept for callers written before user plugins existed.
_env_vault_enabled = _env_user_enabled


def global_plugins_dir() -> Path:
    """Folder of the machine-wide plugins (NAOTA_STATE_DIR/plugins)."""
    return GLOBAL_DIR


# --- Cached reads of plugins.json and of every manifest ---
# describe() sits on the system prompt path: every chat turn, Kanban job, reminder and loop tick
# calls it, and it used to parse every manifest and re-read plugins.json once per bundled plugin.
# Both reads are therefore cached under the file's (mtime_ns, size); a write changes the stamp, so
# the cache expires by itself. Callers edit the returned dicts and save them back, so the cache
# always hands out deep copies.
_STATE_CACHE = {'sig': None, 'data': None}
_MANIFEST_CACHE: dict[str, dict] = {}

# Stamp for "the file does not exist". plugins.json is only written the first time the owner flips a
# bundled plugin, so on most installs it is absent, and that answer has to be cacheable too.
_MISSING = '<absent>'


def _file_stamp(path: Path):
    """(mtime_ns, size); _MISSING when there is no such file; None on any other error (not cached)."""
    try:
        info = path.stat()
    except OSError as exc:
        return _MISSING if isinstance(exc, FileNotFoundError) else None
    return (info.st_mtime_ns, info.st_size)


def _read_state() -> dict:
    stamp = _file_stamp(_STATE_PATH)
    cached = _STATE_CACHE['data']
    if stamp is not None and cached is not None and stamp == _STATE_CACHE['sig']:
        return copy.deepcopy(cached)
    try:
        parsed = json.loads(_STATE_PATH.read_text(encoding='utf-8'))
    except Exception:
        parsed = None
    state = parsed if isinstance(parsed, dict) else {}
    if stamp is not None:
        _STATE_CACHE.update(sig=stamp, data=copy.deepcopy(state))
    return state


def _write_state(state: dict) -> None:
    scratch = _STATE_PATH.with_suffix('.json.tmp')
    try:
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        scratch.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        scratch.replace(_STATE_PATH)
    except Exception as exc:
        print(f'[plugins] could not save plugin state: {exc}', file=sys.stderr)


# --- Finding plugins (manifests only, no plugin code runs here) ---
def vault_plugins_dir(vault_root: str | None) -> Path | None:
    """The brain's plugin folder: <root>/plugins, or the older <root>/Naota/plugins when only that one
    exists. The returned folder may not exist yet."""
    if not vault_root:
        return None
    brain = Path(vault_root)
    current, legacy = brain / 'plugins', brain / 'Naota' / 'plugins'
    use_legacy = not current.is_dir() and legacy.is_dir()
    return legacy if use_legacy else current


def _pack_plugin_dirs() -> list[tuple]:
    """[(slug, folder, pack_id)] for the plugins of every enabled pack; [] if packs cannot be read."""
    try:
        import packs

        return [(folder.name, folder, pack_id) for pack_id, folder in packs.plugin_dirs()]
    except Exception as exc:
        print(f'[plugins] cannot list pack plugins: {exc}', file=sys.stderr)
        return []


def _entry_file(pdir: Path) -> Path | None:
    return next((pdir / name for name in _ENTRY_FILES if (pdir / name).is_file()), None)


def _plugin_folders(base) -> list[Path]:
    """Sub-folders of `base` that carry an entry file, by name; [] when `base` is not a folder."""
    root = Path(base) if base else None
    if root is None or not root.is_dir():
        return []
    return [
        child
        for child in sorted(root.iterdir())
        if child.is_dir() and _entry_file(child) is not None
    ]


def _iter_plugin_dirs(vault_root: str | None):
    """Yield (source, folder) once per slug, source being bundled, pack, user or vault.

    A slug found again in a later source replaces the earlier folder but keeps its position. Packs sit
    after bundled and before user so the long-standing rule "user and vault replace bundled" still
    holds exactly. A pack replacing a bundled plugin is refused much earlier, by the installer (see
    `_slug_bundled`). User and pack plugins do not depend on the brain, so every brain and every engine
    sees them."""
    winners: dict[str, tuple] = {}
    for folder in _plugin_folders(BUNDLED_DIR):
        winners[folder.name] = ('bundled', folder)
    for slug, folder, _pack_id in _pack_plugin_dirs():
        winners[slug] = ('pack', folder)
    for source, base in (('user', GLOBAL_DIR), ('vault', vault_plugins_dir(vault_root))):
        for folder in _plugin_folders(base):
            winners[folder.name] = (source, folder)
    yield from winners.values()


def _slug_bundled() -> set:
    """Slugs of the plugins shipped with the app. The pack installer refuses a pack carrying one.

    Refusing at install time, not at load time, is the point: a pack quietly replacing `naota_task` or
    `naota_schedule` behind a consent screen that only says "this pack runs code" would be a nasty
    surprise, and refusing early shows the reason before anything lands on disk."""
    try:
        return {folder.name for folder in _plugin_folders(BUNDLED_DIR)}
    except OSError:
        return set()


def _theo_ngon_ngu(manifest: dict, field: str, original: str) -> str:
    """Display name or description in the viewing device's interface language.

    Same convention as SKILL.md: `name_<code>` / `description_<code>` beside the original. Missing a
    translation for that language, English is tried (the dashboard falls back the same way), then the
    original. Display only: tool descriptions sent to the model always keep the original text."""
    try:
        import lang_registry

        current = localefmt.ngon_ngu_giao_dien()
        if current != lang_registry.MAC_DINH:
            for code in (current, lang_registry.DU_PHONG_GIAO_DIEN):
                translated = manifest.get(f'{field}_{code}')
                if isinstance(translated, str) and translated.strip():
                    return translated.strip()
    except Exception:
        pass
    return original


def _manifest_path(pdir: Path) -> Path:
    """plugin.yaml, or plugin.yml when the .yaml is missing (that path may not exist either)."""
    preferred = pdir / _MANIFEST_FILES[0]
    return preferred if preferred.is_file() else pdir / _MANIFEST_FILES[1]


def _read_manifest(pdir: Path) -> tuple[dict, str]:
    path = _manifest_path(pdir)
    if not path.is_file():
        return {}, ''
    stamp = _file_stamp(path)
    cached = _MANIFEST_CACHE.get(str(path))
    if stamp is not None and cached is not None and cached['sig'] == stamp:
        return copy.deepcopy(cached['manifest']), cached['err']
    problem = ''
    try:
        loaded = fastyaml.safe_load(path.read_text(encoding='utf-8')) or {}
    except Exception as exc:
        loaded, problem = {}, f'manifest lỗi: {type(exc).__name__}: {exc}'
    manifest = loaded if isinstance(loaded, dict) else {}
    if stamp is not None:
        _MANIFEST_CACHE[str(path)] = {
            'sig': stamp,
            'manifest': copy.deepcopy(manifest),
            'err': problem,
        }
    return manifest, problem


def _is_removed(slug: str) -> bool:
    """A shipped plugin the owner removed.

    Removing never deletes files: the code tree is read-only under Docker, and on a native install the
    next `git pull` would bring the folder back, and something "deleted" that returns by itself is
    worse than something switched off. A removed plugin leaves the main list, every engine and the
    prompt, while its files stay where they are so putting it back is one click. Switched off means
    "not now, keep it in view"; removed means "I do not need this". The page treats them differently,
    so the state file keeps them apart."""
    return slug in (_read_state().get('removed') or [])


def _effective_enabled(source: str, slug: str, manifest: dict) -> bool:
    """On or off once overrides apply (the env opt-out for user plugins is checked elsewhere)."""
    state = _read_state()
    if slug in (state.get('removed') or []):
        return False
    wanted = bool(manifest.get('enabled', False))
    if source != 'bundled':
        # User and vault plugins keep their switch in their own manifest.
        return wanted
    if slug in (state.get('disabled') or []):
        return False
    return True if slug in (state.get('enabled') or []) else wanted


def describe(vault_root: str | None = None) -> list[dict]:
    """What the Plugins page, the index and the API show for every plugin. Runs no plugin code; load
    errors appear once the plugins have been loaded at least once."""
    load_errors = (_cache.get(_key(vault_root)) or {}).get('errors') or {}
    user_ok = _env_user_enabled()
    rows: list[dict] = []
    for source, folder in _iter_plugin_dirs(vault_root):
        slug = folder.name
        manifest, manifest_error = _read_manifest(folder)
        wanted = _effective_enabled(source, slug, manifest)
        user_installed = source in ('user', 'vault')
        # Packs skip the env opt-out: they went through the installer, where someone looked and
        # agreed, and their code digest is checked again on every load. Without this the card would
        # say "on (not loaded)" while the pack's tools already reach every engine.
        loaded = wanted and (user_ok or not user_installed)
        level = manifest.get('min_mode', 'readonly')
        page = _page_of(manifest)
        # The "Open page" button only appears when the route would really answer: a declared page,
        # a source allowed to serve HTTP, and a plugin that is loaded.
        serves_page = page is not None and loaded and source in _HTTP_SOURCES
        rows.append(
            {
                'slug': slug,
                'name': _theo_ngon_ngu(manifest, 'name', manifest.get('name') or slug),
                'source': source,
                'description': _theo_ngon_ngu(
                    manifest, 'description', manifest.get('description', '')
                ),
                'version': str(manifest.get('version', '')),
                'author': manifest.get('author', ''),
                'enabled': bool(wanted),
                'loaded': bool(loaded),
                'gated': bool(user_installed and wanted and not user_ok),
                'min_mode': level if level in VALID_MIN_MODE else 'readonly',
                'tools': list(manifest.get('tools') or []),
                'hooks': list(manifest.get('hooks') or []),
                'valid_slug': valid_slug(slug),
                'removed': _is_removed(slug),
                'page': f'/ext/{slug}/{page}' if serves_page else '',
                'error': manifest_error or load_errors.get(slug, ''),
                'dir': str(folder),
            }
        )
    return rows


# --- PluginContext: what register(ctx) receives ---
class PluginContext:
    """Handed to register(ctx). Collects the plugin's tools, hooks and routes, and offers a private
    data folder plus calls into other NAOSO tools."""

    def __init__(self, slug: str, source: str, plugin_dir: Path, vault_root: str | None):
        self.slug = slug
        self.source = source
        self.dir = Path(plugin_dir)
        self.vault_root = vault_root
        self.state_dir = STATE_DIR
        self._tools: list[dict] = []
        self._hooks: dict[str, list[Callable]] = {}
        self._on_unload: list[Callable] = []
        self._http: list[dict] = []
        self._well_known: dict[str, Callable] = {}
        self._webhook_handlers: dict[str, dict] = {}

    @property
    def data_dir(self) -> Path:
        """This plugin's own state folder, created on first use, outside the brain."""
        folder = _PLUGIN_DATA_DIR / self.slug
        with contextlib.suppress(Exception):
            folder.mkdir(parents=True, exist_ok=True)
        return folder

    def register_tool(
        self,
        name: str,
        description: str,
        handler: Callable,
        schema: dict | None = None,
        parameters: dict | None = None,
        min_mode: str = 'readonly',
        check_fn: Callable | None = None,
        emoji: str = '',
        visible_fn: Callable | None = None,
        op_modes: dict | None = None,
        op_key: str = 'op',
    ) -> None:
        """Offer one tool to every engine. handler(args: dict, ctx) -> str, plain or async.

        min_mode: readonly (default, always runs), safe (refused in suggest runs), full (Full access
        only). check_fn() returns None when the tool is ready, or the reason it is not (signed out,
        say); the tool stays listed and the reason comes back at call time. visible_fn(vault_root)
        returning False hides the tool from that brain altogether, so a brain without the feature
        neither sees it, spends prompt room on it, nor calls it by mistake.

        op_modes maps operations of a multi-purpose tool (chosen by the `op_key` argument, "op" by
        default) to their own levels, e.g. {"write": "safe"} on a tool that otherwise reads. min_mode
        remains the floor for every op, a listed op needs the stronger of the two, and an op that is NOT
        listed needs the strongest level the tool declares, so a misspelt op cannot sneak a write in at
        read level. The tool is listed at every level and the check happens when it is called."""
        if not _TOOL_RE.match(str(name or '')):
            raise ValueError(f'tên tool không hợp lệ (a-z0-9_): {name!r}')
        per_op = {}
        for op_name, op_level in (op_modes or {}).items():
            op_name = str(op_name or '').strip().lower()
            if op_name and op_level in VALID_MIN_MODE:
                per_op[op_name] = op_level
        self._tools.append(
            {
                'name': name,
                'description': description or name,
                'handler': handler,
                'schema': schema or parameters or {'type': 'object', 'properties': {}},
                'min_mode': min_mode if min_mode in VALID_MIN_MODE else 'readonly',
                'check_fn': check_fn,
                'emoji': emoji,
                'visible_fn': visible_fn,
                'op_modes': per_op,
                'op_key': str(op_key or 'op'),
            }
        )

    def on_unload(self, fn: Callable) -> None:
        """Run `fn` when the plugin is switched off or removed; callbacks run newest first.

        Tools and hooks need no cleanup: they live only in the cached LoadedPlugin, and the hub
        rebuilds its routes whenever that cache expires. What NAOSO cannot take back is whatever
        register() opened to the outside world: a thread, a socket, a file watcher, a child process.
        Close those here, or they outlive the Off button. An error in a callback is printed and
        swallowed, so a broken cleanup never prevents the plugin from being switched off."""
        if callable(fn):
            self._on_unload.append(fn)

    def register_hook(self, event: str, callback: Callable) -> None:
        """Subscribe to a lifecycle event. callback(**kwargs); always accept **kwargs, since new keys
        appear over time (`denied` on post_tool_call, for one) and a fixed parameter list breaks.

        'pre_tool_call' and 'post_tool_call' fire around every tool call with tool_name, args, mode,
        vault_root and turn (post also gets result). pre_tool_call can steer the call:

            return {"deny": "reason"}   -> the tool does not run and the model reads that reason
            return {"args": {...}}      -> the tool runs with these arguments instead
            return None                 -> no effect (what older plugins do)

        A pre hook that raises lets the tool run anyway (deliberately, see `_fire_pre`).
        post_tool_call cannot change anything, the tool has already run.

        `turn` tells who is speaking in the turn behind this call, as {"kenh", "sender_id",
        "chat_type", "chat_id", "la_chu"} (details in turn_context). None means unknown (background
        work, or an engine that cannot carry the turn yet): a hook that needs an identity must read
        None as "nobody", never as "the owner".

        'chatbot_turn_context' fires once per chatbot turn, just before the engine runs, with channel,
        account_id, bot_id, chat_type, chat_id, sender_id, vault_root and trial, and may return ONE
        short line for that turn's system prompt (see `chatbot_turn_context` below)."""
        bucket = self._hooks.setdefault(str(event), [])
        bucket.append(callback)

    # ---- HTTP routes ----
    #
    # Added so "NAOSO in ChatGPT" could leave the core and become a store pack: that pack needs an
    # OAuth door and an MCP address OpenAI's servers can call, and plugins could only add tools and
    # hooks. It was made general rather than tailored to that pack, because a webhook from any outside
    # service is the same need.
    #
    # Limits the core enforces and a plugin cannot widen:
    #   - every route lives under /ext/<slug>/ and can never shadow a core route;
    #   - by default a route needs a real dashboard login (API tokens do not count);
    #   - public=True drops the login and leaves authentication to the plugin (an OAuth token, a
    #     webhook signature);
    #   - no_cookie=True (only together with public) exempts the route from the CSRF check, and the
    #     core strips every cookie from the request first. An exemption that still carried cookies
    #     would let a foreign page borrow the owner's session; without cookies there is nothing to
    #     borrow;
    #   - only bundled plugins, plugins of an installed pack and global plugins (past the env gate)
    #     get routes. Brain plugins never do, because the model can write into a brain.

    def register_http(
        self,
        path: str,
        handler: Callable,
        methods=('GET',),
        public: bool = False,
        no_cookie: bool = False,
    ) -> None:
        """Serve /ext/<slug>/<path>. handler(request, ctx), plain or async, returns a Starlette
        Response, a dict or list (sent as JSON) or a string (sent as HTML)."""
        route = str(path or '').strip('/')
        if route and not _safe_relative_path(route):
            raise ValueError(f'đường HTTP không hợp lệ: {path!r}')
        if no_cookie and not public:
            raise ValueError('no_cookie chỉ đi kèm public=True')
        verbs = tuple(sorted({str(m).upper() for m in (methods or ('GET',))}))
        if not verbs or not set(verbs) <= _HTTP_METHODS:
            raise ValueError(f'method không hợp lệ: {methods!r}')
        self._http.append(
            {
                'path': route,
                'handler': handler,
                'methods': verbs,
                'public': bool(public),
                'no_cookie': bool(no_cookie),
            }
        )

    def register_event_handler(
        self,
        name: str,
        handler: Callable,
        schema: dict | None = None,
        min_mode: str = 'full',
        description: str = '',
        ai: bool = False,
        idempotent: bool = True,
    ) -> None:
        """A handler a webhook can bind as its action (spec section 8.2), written in the rule as
        {"kind": "plugin", "plugin": "<slug>", "handler": "<name>"}. Only that plugin and handler
        receive the event; nothing is broadcast and `fire_hook` is never used for business events.

        handler(envelope, ctx) -> {"status": ..., "ref"?: job id, "detail"?: str}, plain or async.
        The envelope holds delivery_id (identical on every retry of one delivery: remember it and
        answer a repeat with the same job id), event_id, hook_id, action_id, attempt, generation,
        source, brain, revision, verified, fields, payload, raw_sha256, business_key and level. It
        never holds the owner's cookie or the sender's signing secret. Status values:
            completed         done now, a short receipt in `detail`;
            accepted          the plugin committed the work to its OWN store and will run it on its
                              own schedule (a delay, an approval list); give its job id in `ref`, and
                              only after that commit;
            retryable_error   not done, worth trying again later;
            permanent_error   not done and never will be for this event;
            unknown           may have acted, the owner has to reconcile;
            waiting_approval  waiting for someone inside the plugin.
        `schema` uses the webhook rules format with paths into the envelope, e.g. {"fields":
        {"fields.order_id": {"type": "string", "required": true}}}; an event that does not fit is
        never handed over. ai=True says the handler calls a model, so it runs only where the owner
        allowed that in the action and each call counts against the hook's AI budget. idempotent
        (the contract above, on by default) lets a delivery whose worker died mid-call be handed over
        again under the same delivery id."""
        if not _TOOL_RE.match(str(name or '')):
            raise ValueError(f'tên handler không hợp lệ (a-z0-9_): {name!r}')
        checked_schema = None
        if schema:
            import webhook_rules

            checked_schema = webhook_rules._v_schema(schema)
        self._webhook_handlers[str(name)] = {
            'handler': handler,
            'min_mode': min_mode if min_mode in VALID_MIN_MODE else 'full',
            'description': str(description or '')[:300],
            'schema': checked_schema,
            'ai': bool(ai),
            'idempotent': bool(idempotent),
        }

    def register_webhook_handler(
        self,
        name: str,
        handler: Callable,
        min_mode: str = 'full',
        description: str = '',
        schema: dict | None = None,
        ai: bool = False,
        idempotent: bool = True,
    ) -> None:
        """Earlier name of register_event_handler; same contract, different argument order."""
        self.register_event_handler(
            name,
            handler,
            schema=schema,
            min_mode=min_mode,
            description=description,
            ai=ai,
            idempotent=idempotent,
        )



    async def call_tool(self, name: str, args: Optional[dict] = None) -> str:
        """Call another tool NAOSO lists, by name: `await ctx.call_tool("inbox_reply", {...})`. It goes through
        the same permission guard as an AI's call, at this run's level capped by what the running tool or handler
        declared (`min_mode`). Returns the tool's text, or "ERROR: ..." (refused, not listed, or broken)."""
        return await plugin_tool_calls.call(name, args, self.vault_root)

    def call_tool_sync(self, name: str, args: Optional[dict] = None, timeout: float = 150.0) -> str:
        """call_tool for a plain (sync) webhook event handler, which runs in a worker thread."""
        return plugin_tool_calls.call_sync(name, args, self.vault_root, timeout)

    def register_well_known(self, name: str, handler: Callable) -> None:
        """Answer GET /.well-known/<name> and /.well-known/<name>/<rest>, for documents that must sit
        at the domain root (OAuth metadata, for one). Public and cookie-free. When two plugins ask
        for one name, the plugin loaded first keeps it."""
        key = str(name or '').strip('/')
        if not _WELL_KNOWN_NAME_RE.match(key):
            raise ValueError(f'tên well-known không hợp lệ: {name!r}')
        self._well_known[key] = handler


class LoadedPlugin:
    """A plugin whose register(ctx) succeeded: manifest facts plus what it registered."""

    __slots__ = (
        'ctx',
        'description',
        'slug',
        'source',
        'name',
        'min_mode',
        'tools',
        'hooks',
        'http',
        'well_known',
        'page',
    )

    def __init__(self, ctx: PluginContext, manifest: dict):
        self.ctx = ctx
        self.slug, self.source = ctx.slug, ctx.source
        self.name = manifest.get('name') or ctx.slug
        # The hub introduces each plugin with this text in the lazy tool menu (see plugin_tools).
        self.description = str(manifest.get('description') or '').strip()
        # Shared with the context rather than copied, so they are the very lists register() filled.
        self.tools, self.hooks = ctx._tools, ctx._hooks
        self.http, self.well_known = ctx._http, ctx._well_known
        self.page = _page_of(manifest)


# --- Loading (this is where plugin code runs), cached by signature ---
def _key(vault_root: str | None, scope_vault: bool = True) -> str:
    return f'{vault_root or ""}|{scope_vault}'


def _signature(vault_root: str | None, scope_vault: bool = True) -> tuple:
    """Fingerprint telling when plugins must be loaded again: the env switch, plugins.json, the pack
    signature and the stamps of every manifest and entry file.

    Building it walks every plugin folder and stats four files in each, a few hundred disk calls with
    a dozen packs, and `_load_all` asks for it on each tool listing, each hooked tool call and each bot
    turn. So on the event loop it is served from memory (kept.py); `invalidate()` drops it, so a change
    made through NAOSO is noticed at once."""
    return _SIGS.get((vault_root, bool(scope_vault)))


def _signature_now(vault_root: str | None, scope_vault: bool = True) -> tuple:
    parts: list[Any] = [_env_user_enabled()]
    try:
        parts.append(_STATE_PATH.stat().st_mtime)
    except OSError:
        parts.append(0)
    try:
        import packs

        # Enabling, disabling, installing or removing a pack forces a reload.
        parts.append(packs.signature())
    except Exception:
        parts.append(None)
    scope = vault_root if scope_vault else None
    for source, folder in _iter_plugin_dirs(scope):
        for filename in (*_MANIFEST_FILES, *_ENTRY_FILES):
            try:
                info = (folder / filename).stat()
            except OSError:
                continue
            # Size rides along with mtime because a file can be rewritten with its mtime kept. Not
            # airtight (same mtime and size still slips through); the real lock is the code digest
            # compared at load time, see `_digest_thu_muc`.
            parts.append((source, folder.name, filename, info.st_mtime, info.st_size))
    return tuple(parts)


_SIGS = kept.Keyed(lambda key: _signature_now(key[0], key[1]), name='plugins signature')


def shared_signature() -> tuple:
    """Fingerprint of the sources every brain shares (bundled, packs, global plugins, plugins.json).
    Only stat calls; ops_index_watch takes it once per sweep instead of once per brain."""
    return _signature(None, scope_vault=False)


def _module_suffix(slug: str) -> str:
    return re.sub(r'[^a-z0-9_]', '_', slug.lower())


def _import_entry(slug: str, source: str, entry: Path):
    """Import the entry file as a module of its own, registered as naota_plugin_<source>_<slug>."""
    module_name = f'naota_plugin_{source}_{_module_suffix(slug)}'
    spec = importlib.util.spec_from_file_location(module_name, str(entry))
    if spec is None or spec.loader is None:
        raise ImportError(f'không tạo được spec cho {entry}')
    # Let the module import its sibling files without touching the global import path. Putting the
    # plugin folder at the front of that path while the module ran meant a plugin shipping its own
    # config.py or mcp_hub.py shadowed the server's real module for every import it made, and the
    # module cache then kept the wrong one.
    spec.submodule_search_locations = [str(entry.parent)]
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        # A failed import must not leave a half-built module behind in the cache.
        sys.modules.pop(module_name, None)
        raise
    return module


def _digest_thu_muc(thu_muc: Path) -> str:
    """SHA-256 over every .py file under the folder, in path order; '' when there is none.

    Has to agree bit for bit with `pack_install._digest_ma`: that one records the digest at install
    time and this one recomputes it at load time."""
    import hashlib

    digest = hashlib.sha256()
    hashed_any = False
    for source_file in sorted(thu_muc.rglob('*.py')):
        try:
            relative = str(source_file.relative_to(thu_muc)).replace('\\', '/')
            digest.update(relative.encode('utf-8'))
            digest.update(source_file.read_bytes())
        except OSError:
            continue
        hashed_any = True
    return digest.hexdigest() if hashed_any else ''


def _owning_pack(pdir: Path) -> str:
    """Id of the pack this plugin folder belongs to, '' when it is not a pack plugin."""
    return next((pack_id for _slug, folder, pack_id in _pack_plugin_dirs() if folder == pdir), '')


def _pack_duoc_nap(pdir: Path) -> tuple[bool, str]:
    """May this pack plugin run its code? (yes, '') or (no, the reason).

    Both conditions ask the same question: did a person look at this code and agree?
    1. The pack has a row in the install ledger, i.e. it came through the installer. A pack copied
       into the folder by hand has none, so its code does not start by itself.
    2. The digest recomputed from disk matches the one recorded at install. It is checked here and
       not only in the installer, because whoever can write plugin.py can write packs.json too; a lock
       that lives only in the installer guards the installer, not the next load.

    The NAOTA_ENABLE_USER_PLUGINS gate is not applied, on purpose. That gate closes "a writable folder
    runs code nobody approved", true of <brain>/plugins since the model writes there. The installer
    removes that condition: someone pressed a button on a screen listing every .py file, and the digest
    was recorded for comparison. Same guarantee, given per pack instead of all or nothing (see
    tang-goi-mo-rong-spec)."""
    pack_id = _owning_pack(pdir)
    if not pack_id:
        return False, 'không xác định được gói sở hữu'
    try:
        import packs
    except Exception as exc:
        return False, f'không đọc được sổ gói: {exc}'
    # The digest covers the whole pack, exactly as the installer computed it.
    on_disk = _digest_thu_muc(pdir.parent.parent)
    if not on_disk:
        # A pack without Python has nothing to guard.
        return True, ''
    if not packs.da_dong_y_ma(pack_id):
        return False, (
            'gói này chưa đi qua trình cài nên mã của nó không tự chạy - '
            'cài lại ở Kho cài đặt để xác nhận'
        )
    recorded = packs.digest_ma(pack_id)
    if recorded and recorded != on_disk:
        return False, (
            'mã trong gói đã đổi so với lúc bạn đồng ý cài - '
            'cài lại ở Kho cài đặt để xem và xác nhận lại'
        )
    return True, ''


def _admission(source: str, slug: str, pdir: Path, user_ok: bool) -> tuple[bool, str]:
    """Whether an enabled plugin may run its code here: (True, '') or (False, error for its card,
    '' when it is simply off on this machine)."""
    if source in ('user', 'vault') and not user_ok:
        # The machine opted out with NAOTA_ENABLE_USER_PLUGINS=false.
        return False, ''
    if source != 'bundled' and not valid_slug(slug):
        return False, 'slug không hợp lệ'
    if source == 'pack':
        # Packs answer to install consent and the code digest instead of the env gate.
        return _pack_duoc_nap(pdir)
    return True, ''


def _entry_to_load(source: str, pdir: Path, user_ok: bool) -> tuple[Path | None, dict, str]:
    """(entry file, manifest, error). No entry and no error: the plugin is off here, quietly."""
    manifest, problem = _read_manifest(pdir)
    if problem:
        return None, manifest, problem
    if not _effective_enabled(source, pdir.name, manifest):
        return None, manifest, ''
    admitted, problem = _admission(source, pdir.name, pdir, user_ok)
    if not admitted:
        return None, manifest, problem
    entry_path = _entry_file(pdir)
    return entry_path, manifest, '' if entry_path else 'thiếu plugin.py'


def _run_register(slug, source, pdir, vault_root, entry, manifest) -> LoadedPlugin:
    context = PluginContext(slug, source, pdir, vault_root)
    register = getattr(_import_entry(slug, source, entry), 'register', None)
    if not callable(register):
        raise AttributeError('thiếu hàm register(ctx)')
    register(context)
    return LoadedPlugin(context, manifest)


def _load_all(vault_root: str | None, scope_vault: bool = True) -> dict:
    """Load every enabled plugin for this brain, or return the cached result while nothing changed.

    scope_vault=False leaves out the brain's own plugin folder (bundled, pack and global only) while
    every loaded PluginContext still receives the real vault_root. The two meanings used to share one
    argument, which left plugins blind to their brain (see plugin_tools)."""
    cache_key = _key(vault_root, scope_vault)
    fingerprint = _signature(vault_root, scope_vault)
    with _lock:
        cached = _cache.get(cache_key)
        if cached and cached.get('sig') == fingerprint:
            return cached
        loaded: list[LoadedPlugin] = []
        hooks: dict[str, list[Callable]] = {}
        errors: dict[str, str] = {}
        user_ok = _env_user_enabled()
        scope = vault_root if scope_vault else None
        for source, folder in _iter_plugin_dirs(scope):
            slug = folder.name
            entry, manifest, problem = _entry_to_load(source, folder, user_ok)
            if problem:
                errors[slug] = problem
            if entry is None:
                continue
            try:
                plugin = _run_register(slug, source, folder, vault_root, entry, manifest)
            except Exception as exc:
                errors[slug] = f'{type(exc).__name__}: {exc}'
                print(f'[plugins] failed to load {slug!r}: {exc}', file=sys.stderr)
                continue
            loaded.append(plugin)
            for event, callbacks in plugin.hooks.items():
                hooks.setdefault(event, []).extend(callbacks)
        fresh = {'sig': fingerprint, 'plugins': loaded, 'hooks': hooks, 'errors': errors}
        _cache[cache_key] = fresh
        return fresh


# --- Plugin HTTP routes: the core looks them up here, main.py only forwards requests ---
def _safe_relative_path(value: str) -> bool:
    """a/b/c made of URL-safe segments, none of which is '.' or '..'."""
    return bool(_ROUTE_PATH_RE.match(value)) and not {'.', '..'} & set(value.split('/'))


def _page_of(manifest: dict) -> str | None:
    """Relative path of the plugin's own page declared as `page:` in plugin.yaml ('' is its root), or
    None when none is declared. The Plugins page uses it for the "Open page" button."""
    if 'page' not in (manifest or {}):
        return None
    page = str(manifest.get('page') or '').strip('/')
    return None if page and not _safe_relative_path(page) else page


def _http_plugins() -> list['LoadedPlugin']:
    """Loaded plugins allowed to serve routes, from ONE load that does not depend on the brain. With a
    copy per brain, a plugin's in-memory state (pending requests, one-time codes) would sit in one copy
    while the next request reached another."""
    every = _load_all(None, scope_vault=False)['plugins']
    return [plugin for plugin in every if plugin.source in _HTTP_SOURCES]


def _find_route(plugins, slug: str, route: str, method: str):
    for plugin in plugins:
        if plugin.slug != slug:
            continue
        for candidate in plugin.http:
            if candidate['path'] != route:
                continue
            if not method or method.upper() in candidate['methods']:
                return plugin, candidate
    return None


def tim_http(slug: str, duong: str, method: str = ''):
    """(plugin, route) serving /ext/<slug>/<duong>, or None. An empty method matches on the path
    alone (the login fence only needs to know whether the route exists)."""
    route = str(duong or '').strip('/')
    serving = _http_plugins()
    hit = _find_route(serving, slug, route, method)
    if hit:
        return hit
    # A pack that declares `replaces` renamed its plugin: addresses already handed out under the old
    # slug still reach the new one. One hop only, and only while no plugin holds the old slug.
    try:
        import packs

        renamed = packs.plugin_alias(slug)
    except Exception:
        renamed = ''
    if not renamed or renamed == slug or any(plugin.slug == slug for plugin in serving):
        return None
    return _find_route(serving, renamed, route, method)


def find_webhook_handler(vault_root: str | None, slug: str, name: str) -> dict | None:
    """Event handler `name` of the enabled plugin `slug` as this brain sees it (its own vault
    plugins plus bundled, pack and global ones): {"handler", "ctx", "min_mode", "schema", "ai",
    "idempotent"}, or None when absent or off. Another brain's vault plugin is never found."""
    for plugin in _load_all(vault_root)['plugins']:
        if plugin.slug != slug:
            continue
        spec = getattr(plugin.ctx, '_webhook_handlers', {}).get(name)
        if spec:
            return {
                'handler': spec['handler'],
                'ctx': plugin.ctx,
                'min_mode': spec['min_mode'],
                'schema': spec.get('schema'),
                'ai': spec.get('ai', False),
                'idempotent': spec.get('idempotent', True),
            }
    return None


def webhook_handlers(vault_root: str | None = None) -> list[dict]:
    """Event handlers a webhook of this brain may pick from (listed on the dashboard)."""
    choices = []
    for plugin in _load_all(vault_root)['plugins']:
        for handler_name, spec in getattr(plugin.ctx, '_webhook_handlers', {}).items():
            choices.append(
                {
                    'plugin': plugin.slug,
                    'handler': handler_name,
                    'label': plugin.name,
                    'min_mode': spec['min_mode'],
                    'description': spec['description'],
                    'ai': spec.get('ai', False),
                    'schema': spec.get('schema') or {},
                }
            )
    return choices


def tim_well_known(name: str):
    """(plugin, handler) serving /.well-known/<name>, or None; the first plugin loaded keeps it."""
    for plugin in _http_plugins():
        handler = plugin.well_known.get(name)
        if handler:
            return plugin, handler
    return None


def _split_ext_path(path: str):
    """'/ext/<slug>/<rest>' -> (slug, rest); None for any other path or a bad slug."""
    prefix = '/ext/'
    if not path.startswith(prefix):
        return None
    slug, _sep, rest = path[len(prefix) :].partition('/')
    return (slug, rest) if valid_slug(slug) else None


def _well_known_name(path: str) -> str:
    prefix = '/.well-known/'
    return path[len(prefix) :].split('/', 1)[0] if path.startswith(prefix) else ''


def _route_flag(path: str, method: str, flag: str) -> bool:
    """Shared by the two fence questions below. A well-known document is always a public,
    cookie-free GET; an /ext/ route answers with its own `flag` for this method."""
    try:
        well_known = _well_known_name(path)
        if well_known:
            return method.upper() == 'GET' and tim_well_known(well_known) is not None
        parts = _split_ext_path(path)
        if parts is None:
            return False
        found = tim_http(parts[0], parts[1], method or '?')
        return bool(found and found[1][flag])
    except Exception:
        return False


def http_cong_khai(path: str, method: str) -> bool:
    """Asked by the login fence: may this plugin route be reached without signing in? Judged per
    (path, method), since a plugin may make GET public and keep POST on the same path private."""
    return _route_flag(path, method, 'public')


def http_khong_cookie(path: str, method: str) -> bool:
    """Asked by the CSRF fence: is this route exempt? Only cookie-free routes are (the core strips
    cookies before the plugin sees the request), so the exemption lends nobody the owner's session."""
    return _route_flag(path, method, 'no_cookie')


def invalidate() -> None:
    """Forget loaded plugins and cached file reads; called after a plugin is switched, edited or added.

    The file caches would expire on their own when a write changes mtime, but some filesystems only
    keep mtime to the second, and switching a plugin on and straight off again within one second is
    exactly what people do on the Plugins page."""
    with _lock:
        _cache.clear()
    _SIGS.drop()
    _STATE_CACHE.update(sig=None, data=None)
    _MANIFEST_CACHE.clear()


# --- Tool specs for mcp_hub (rebuilt on every discover_all, per mode) ---
def _min_mode_ok(min_mode: str, mode: str) -> bool:
    ranks = mcp_catalog.PERM_RANK
    # readonly | safe | full that this run may use, after its mode caps it.
    allowed = mcp_catalog.effective_perm('full', mode)
    return ranks.get(allowed, 2) >= ranks.get(min_mode, 0)


def _highest_level(*levels: str) -> str:
    """Highest of the given levels (readonly < safe < full); readonly when none is valid."""
    valid = [level for level in levels if level in VALID_MIN_MODE]
    if not valid:
        return 'readonly'
    rank = mcp_catalog.PERM_RANK
    return max(valid, key=lambda level: rank.get(level, 0))


def _required_mode(tool: dict, args) -> str:
    """Level one call needs. A plain tool: its min_mode. A tool with op_modes: the op's level, never
    under min_mode; an op it does not list needs the highest level the tool declares."""
    floor = tool.get('min_mode') or 'readonly'
    per_op = tool.get('op_modes') or {}
    if not per_op:
        return floor
    op = str((args or {}).get(tool.get('op_key') or 'op') or '').strip().lower()
    levels = (per_op[op],) if op in per_op else tuple(per_op.values())
    return _highest_level(floor, *levels)


async def _maybe_await(value):
    return await value if inspect.isawaitable(value) else value


# Tools that queue work to run LATER, and the argument carrying that work's level (security fix from
# the 2026-11-05 audit). Both tools are `safe`, so an auto run (a customer bot, a loop reading
# untrusted text) could call them, and what it queued then ran at Full access by default, with shell
# and every connection. A run now passes on at most its own level.
_JOB_LEVEL_FIELD = {'naota_schedule': 'muc_quyen', 'naota_task': 'mode'}
_JOB_LEVEL_RANK = {'suggest': 0, 'auto': 1, 'full': 2}

# Every tool through which a turn leaves work for later (security fix, 2026-11-10).
_QUEUE_TOOLS = frozenset(('naota_schedule', 'naota_task', 'naota_job'))
_TRUE_FLAGS = (True, 'true', 'True', 1, '1')

_BOT_QUEUE_REFUSAL = (
    'ERROR: chatbot trả lời khách ở mức dưới Toàn quyền không được giao việc cho AI chạy sau '
    '(việc nền, loop, nhắc hẹn có AI làm hộ) và không được sửa, huỷ hay trả lời việc đã có. Đây là '
    'rào bảo mật: việc đó sẽ chạy bằng quyền của chủ, ngoài phạm vi của bot. Vẫn làm được: tạo lời '
    'nhắc CHỈ NHẮC bằng naota_schedule với notify_only=true. Việc cần AI làm thì ghi lại để chủ tự '
    'giao, hoặc chủ nâng bot này lên Toàn quyền.'
)
_SCHEDULE_UPDATE_REFUSAL = (
    'ERROR: việc chạy dưới mức Toàn quyền không được sửa việc đã lên lịch (việc đó có thể đang '
    'chạy toàn quyền). Nhờ chủ sửa ở trang Việc, hoặc tạo việc mới.'
)


def _customer_bot_turn() -> bool:
    """True when the current turn belongs to a dedicated chatbot, i.e. someone other than the owner
    is steering the model. main.py stamps `bot_id` on the turn; the model cannot set it."""
    try:
        import turn_context

        current = turn_context.current() or {}
        return bool(str(current.get('bot_id') or '').strip())
    except Exception:  # noqa: BLE001
        return False


def _run_level(mode_text: str) -> str:
    """readonly | safe | full this run really has. If the catalog cannot answer, only an empty or
    'full' mode counts as Full."""
    try:
        return mcp_catalog.effective_perm('full', mode_text)
    except Exception:  # noqa: BLE001
        return 'full' if mode_text in ('', 'full') else 'readonly'


def _op_of(name: str, args: dict) -> str:
    fallback = 'create' if name == 'naota_schedule' else ''
    return str(args.get('op') or fallback).strip().lower()


def _bot_queue_refusal(name: str, args: dict, mode: str) -> str:
    """The refusal when a chatbot below Full access tries to leave model-run work for later, else ''.

    Capping that work's level (`_cap_job_level`) was not enough. A job a customer queued through a
    "can write" bot later ran as one of the OWNER's background jobs, with Claude Code's own
    Read/Write/Edit (not confined to the bot's brain) and tools a bot never sees (the login vault, web
    fetch, memory): one message was a way out of the bot's sandbox. Below Full access a bot may now
    leave only a reminder that SAYS its text at the set time (notify_only), with no model or tool
    behind it. A bot the owner raised to Full access, and every owner turn, queue work as before."""
    if name not in _QUEUE_TOOLS:
        return ''
    if not _customer_bot_turn():
        return ''
    level_text = str(mode or '').strip().lower()
    if level_text == 'gated' or _run_level(level_text) == 'full':
        return ''
    supplied = args or {}
    op = _op_of(name, supplied)
    if op == 'list':
        return ''
    if name == 'naota_schedule' and op == 'create' and supplied.get('notify_only') in _TRUE_FLAGS:
        return ''
    return _BOT_QUEUE_REFUSAL


def _cap_job_level(name: str, args: dict, mode: str):
    """Returns (args, refusal): work queued below Full access never outranks the run queueing it.

    Full-access runs and gated Team steps (those go through the owner's approval) pass untouched.
    Below Full, the level argument becomes the weaker of what was asked (missing means the tool's
    default, Full) and the run's own level. `naota_schedule op=update` is refused outright: it would
    rewrite the prompt of a job the owner may have created at Full."""
    refusal = _bot_queue_refusal(name, args, mode)
    if refusal:
        return args, refusal
    field = _JOB_LEVEL_FIELD.get(name)
    level_text = str(mode or '').strip().lower()
    if not field or level_text == 'gated':
        return args, ''
    allowed = _run_level(level_text)
    if allowed == 'full':
        return args, ''
    ceiling = 'auto' if allowed == 'safe' else 'suggest'
    capped = dict(args or {})
    op = _op_of(name, capped)
    if name == 'naota_schedule' and op == 'update':
        return capped, _SCHEDULE_UPDATE_REFUSAL
    if name == 'naota_task' and op != 'add':
        return capped, ''
    asked = str(capped.get(field) or 'full').strip().lower()
    if _JOB_LEVEL_RANK.get(asked, 2) > _JOB_LEVEL_RANK[ceiling]:
        capped[field] = ceiling
    return capped, ''


async def _precheck(name: str, args, mode: str, needed: str, readiness) -> str | None:
    """Text to return instead of running the tool, or None to go ahead."""
    if str(mode or '').strip().lower() == 'gated' and needed != 'readonly':
        # A gated Team step. A plugin tool that writes or acts needs the owner's approval of this
        # exact call (team_gate.py); `naota_task` and `naota_schedule` count, being `safe` yet
        # queueing work that later runs at Full. Read-only tools just run.
        import team_gate

        approved, reason = await asyncio.to_thread(
            team_gate.hub_check, name, args or {}, f'plugin: {name}'
        )
        if not approved:
            return reason
    elif not _min_mode_ok(needed, mode):
        kind = 'ghi/hành động' if needed == 'safe' else 'nguy hiểm (chỉ chế độ full)'
        return (
            f"ERROR: tool '{name}' cần mức quyền cao hơn ({needed}) - thao tác {kind} "
            f'bị chặn ở chế độ hiện tại. Nâng chế độ chạy nếu thật sự cần.'
        )
    if readiness:
        try:
            blocker = await _maybe_await(readiness())
        except Exception as exc:
            return f"ERROR: kiểm tra điều kiện tool '{name}' lỗi: {type(exc).__name__}: {exc}"
        if blocker:
            return f'ERROR: {blocker}'
    return None


async def _execute(name: str, handler, ctx, mode: str, needed: str, args):
    async def invoke(call_args):
        # Tools this handler reaches through ctx.call_tool run at this call's level, capped by the
        # level the tool declared.
        token = plugin_tool_calls.bind(mode, needed)
        try:
            produced = await _maybe_await(handler(call_args or {}, ctx))
            if isinstance(produced, str):
                return produced
            return json.dumps(produced, ensure_ascii=False, default=str)
        except Exception as exc:
            return f"ERROR: tool plugin '{name}' lỗi: {type(exc).__name__}: {exc}"
        finally:
            plugin_tool_calls.reset(token)

    if name.startswith('zalo_send'):
        # A pack tool that sends into a personal Zalo chat (zalo_send_image, zalo_send_mention): the
        # echo that comes back is NAOSO's doing, not the owner typing. The account is unknown at this
        # point, so the ledger matches on the chat.
        import zalo_sent_ledger

        async def runner(call_args):
            return await zalo_sent_ledger.sending('', name, call_args or {}, invoke)
    else:
        runner = invoke

    if needed == 'full':
        # An outside action (send, post, order) happens once per Kanban job, even when the job reruns.
        import once_ledger

        outcome = await once_ledger.run(name, args or {}, runner)
    else:
        outcome = await runner(args)
    if needed != 'readonly':
        # Whatever this call delivered to a chat (photo, file, text) is not sent there again at the
        # end of the turn. Matched by what the arguments name, never by the tool's name.
        import delivery_ledger

        delivery_ledger.note_call(args or {}, outcome, base_dir=getattr(ctx, 'vault_root', None))
    elif not str(outcome).startswith('ERROR:'):
        # A product photo a read-only tool (a POS pack, say) returns during a bot turn may be sent to
        # that chat (bot_images); a link that came in through the arguments never is.
        import bot_images

        bot_images.note_tool_result(outcome, args)
    return outcome


def _make_call(tool: dict, ctx: PluginContext, mode: str) -> Callable:
    """Wrap one plugin handler as `async call(args)`: level gate, check_fn, job-level cap, and no
    exception ever escapes."""
    handler = tool['handler']
    check_fn = tool.get('check_fn')
    name = tool['name']

    async def call(args):
        needed = _required_mode(tool, args)
        refusal = await _precheck(name, args, mode, needed, check_fn)
        if refusal is not None:
            return refusal
        args, refusal = _cap_job_level(name, args, mode)
        if refusal:
            return refusal
        return await _execute(name, handler, ctx, mode, needed, args)

    return call


def _run_unload_callbacks(ctx, slug: str) -> int:
    finished = 0
    # Newest first, the way nested try/finally blocks unwind: what opened last closes first.
    for callback in reversed(getattr(ctx, '_on_unload', []) or []):
        try:
            callback()
        except Exception as exc:
            print(f"[plugins] on_unload '{slug}': {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        finished += 1
    return finished


def unload(slug: str) -> dict:
    """Really stop a plugin: run its on_unload callbacks, drop it from every cache entry and drop its
    module from sys.modules.

    _import_entry registers the module there and nothing used to take it out. A later load overwrites
    the key, so results stayed right, but the old module lived on in memory with everything it held,
    and "the pack is uninstalled yet its code is still in the process" is hard to defend.

    Returns how many callbacks ran and how many modules were dropped. It never raises: this is the
    cleanup path, and a cleanup that throws leaves exactly the half-done state it exists to end."""
    slug = str(slug or '').strip()
    report = {'ok': True, 'callbacks': 0, 'modules': 0}
    if slug == '':
        return report
    suffix = f'_{_module_suffix(slug)}'
    with _lock:
        for entry in list(_cache.values()):
            matching = [p for p in entry.get('plugins') or [] if p.ctx.slug == slug]
            for plugin in matching:
                report['callbacks'] += _run_unload_callbacks(plugin.ctx, slug)
            if matching:
                entry['plugins'] = [p for p in entry['plugins'] if p.ctx.slug != slug]
                # Force a rebuild on the next call.
                entry['sig'] = None
        stale = [
            m for m in list(sys.modules) if m.startswith('naota_plugin_') and m.endswith(suffix)
        ]
        for module_name in stale:
            sys.modules.pop(module_name, None)
        report['modules'] += len(stale)
    return report


def set_removed(slug: str, removed: bool) -> dict:
    """Remove or restore a plugin. Recorded in STATE_DIR/plugins.json; the code tree is not touched.

    Works for every source, bundled included, which is the whole point: the owner can clear out the
    defaults and a later update does not bring them back."""
    slug = str(slug or '').strip()
    if slug == '':
        return {'ok': False, 'error': localefmt.chu('thiếu slug', 'missing slug')}
    state = _read_state()
    others = set(state.get('removed') or []) - {slug}
    state['removed'] = sorted(others | {slug} if removed else others)
    _write_state(state)
    if removed:
        # Removing stops the plugin for real, it does not merely vanish from the list.
        unload(slug)
    invalidate()
    return {'ok': True, 'removed': bool(removed)}


_EFFECT_OF_LEVEL = {'readonly': 'read', 'safe': 'write', 'full': 'danger'}


def _visible_here(tool: dict, vault_root: str | None) -> bool:
    check = tool.get('visible_fn')
    if check is None:
        return True
    try:
        return bool(check(vault_root))
    except Exception as exc:  # noqa: BLE001 - in doubt, hide a tool that may not be switched on
        print(
            f"[plugins] visible_fn of '{tool['name']}' failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return False


def plugin_tools(
    mode: str = 'full', vault_root: str | None = None, *, scope_vault: bool = True
) -> tuple[list[dict], dict[str, dict]]:
    """(tool specs, routes) from every loaded plugin, merged by mcp_hub into discover_all.
    A spec is {fn, server: 'naota', name, description, schema, ...}; a route is {fn: {'call': ...}}.

    mode: the run's permission level. vault_root: the brain, so each plugin context knows where it is.
    scope_vault=False skips the brain's own plugins (bundled and global only) while contexts still see
    vault_root; one None used to mean both things and left plugins blind to their brain."""
    loaded = _load_all(vault_root, scope_vault)
    specs: list[dict] = []
    routes: dict[str, dict] = {}
    for plugin in loaded['plugins']:
        for tool in plugin.tools:
            tool_name = tool['name']
            if tool_name in _RESERVED_TOOLS or tool_name in routes:
                print(
                    f"[plugins] tool '{tool_name}' ({plugin.slug}) has a name already taken, skipped",
                    file=sys.stderr,
                )
                continue
            if not _visible_here(tool, vault_root):
                continue
            description = tool['description']
            if plugin.source == 'vault':
                description = f'[plugin {plugin.slug}] {description}'
            # namespace, label and group_desc let the hub show each plugin as its OWN group in the
            # lazy tool menu instead of folding it into "naota". This matters: with lazy tools on, the
            # menu is all the model reads about what it can reach. Without these fields the twenty
            # tools of a dropshipping pack sat inside a "naota" line about brain skills and internal
            # helpers, with no word about shops or orders, so the model concluded the pack was not
            # connected while the hub still served every tool (a user reported "cannot place orders").
            specs.append(
                {
                    'fn': tool_name,
                    'server': 'naota',
                    'name': tool_name,
                    'description': description,
                    'schema': tool['schema'],
                    'namespace': plugin.slug,
                    'label': plugin.name,
                    'group_desc': plugin.description,
                }
            )
            # Advertise the highest level any op of the tool can reach, so neither the registry nor a
            # fast path ever files a tool that can write under read-only.
            top = _highest_level(tool['min_mode'], *(tool.get('op_modes') or {}).values())
            routes[tool_name] = {
                'call': _make_call(tool, plugin.ctx, mode),
                # Derived metadata for the Capability Registry; the dispatcher only reads `call`.
                'source_type': 'plugin',
                'source_id': f'{plugin.source}:{plugin.slug}',
                'effect': _EFFECT_OF_LEVEL[top],
                'required_mode': top,
                'health': 'healthy',
            }
            if tool.get('op_modes'):
                routes[tool_name]['op_modes'] = dict(tool['op_modes'])
    return specs, routes


# --- Hooks fired by mcp_hub around tool calls (only when one exists) ---
def has_tool_hooks(vault_root: str | None = None) -> bool:
    registered = _load_all(vault_root)['hooks']
    return bool(registered.get('pre_tool_call') or registered.get('post_tool_call'))


async def _fire(event: str, vault_root: str | None, payload: dict) -> None:
    """Fire an event and ignore what the callbacks return; for observing hooks (post_tool_call).
    A hook that may block goes through `_fire_pre` instead."""
    for callback in _load_all(vault_root)['hooks'].get(event, []):
        try:
            await _maybe_await(callback(**payload))
        except Exception as exc:
            print(f'[plugins] hook {event} failed: {type(exc).__name__}: {exc}', file=sys.stderr)


async def _fire_pre(vault_root: str | None, payload: dict) -> dict:
    """Fire pre_tool_call and READ the answers: {"deny": str}, {"args": dict} or {}.

    Why it exists: wrap_with_hooks used to await `_fire("pre_tool_call")`, discard the result, and
    `_fire` even swallowed exceptions. Hooks could only watch, while register_hook's promise of firing
    "around every tool call" made everyone believe they were a checkpoint. A guard that guards nothing
    is worse than none, because people rely on it.

    Contract with plugins (unchanged signature, older plugins need no edit):
        {"deny": "reason"}  -> the tool does not run, the model gets that reason
        {"args": {...}}     -> the tool runs with these arguments (to steer a path into place, say)
        anything else       -> no effect, as before

    Fail-open on purpose: a hook that raises lets the tool run and costs one stderr line. Hooks are
    installed by users, and letting one broken plugin lock every NAOSO tool trades a small bug for a
    dead system. A hook that wants fail-closed catches its own errors and returns deny.

    With several hooks, the first deny wins and stops the loop: once there is a clear reason to
    refuse, running the remaining hooks only adds side effects."""
    verdict: dict = {}
    for callback in _load_all(vault_root)['hooks'].get('pre_tool_call', []):
        try:
            answer = await _maybe_await(callback(**payload))
        except Exception as exc:
            print(
                f'[plugins] hook pre_tool_call failed: {type(exc).__name__}: {exc}', file=sys.stderr
            )
            continue
        if not isinstance(answer, dict):
            continue
        reason = str(answer.get('deny') or '').strip()
        if reason:
            return {'deny': reason[:2000]}
        new_args = answer.get('args')
        if isinstance(new_args, dict):
            payload = {**payload, 'args': new_args}
            verdict['args'] = new_args
    return verdict


def _blocked_message(fn: str, reason: str) -> str:
    # Lands where the model reads tool results, so it says what to do next; given a bare "blocked"
    # the model simply retries the same call.
    return (
        f'ERROR: lời gọi `{fn}` bị chặn bởi một hook đang bật trên máy này.\n'
        f'Lý do: {reason}\n'
        'Đọc kỹ lý do rồi làm lại theo đúng cách nó chỉ. Đừng gọi lại y nguyên.'
    )


def _turn_copy(turn):
    return dict(turn) if turn else None


def wrap_with_hooks(fn: str, base_call: Callable, mode: str, vault_root: str | None) -> Callable:
    """Wrap one route call (async base_call(args) -> result) with pre/post_tool_call.

    pre_tool_call can refuse the call or replace its arguments (see `_fire_pre`); post_tool_call only
    observes, since by then the tool has run."""

    async def wrapped(args):
        # Read when CALLED, never when the route is built: routes are cached and shared by every turn
        # (mcp_hub.discover_all), so a turn captured at build time would belong to someone else.
        speaker = turn_context.current()
        common = {'tool_name': fn, 'mode': mode, 'vault_root': vault_root}
        verdict = await _fire_pre(vault_root, {**common, 'args': args, 'turn': speaker})
        if verdict.get('deny'):
            blocked = _blocked_message(fn, verdict['deny'])
            # post_tool_call still fires: an audit hook has to see refused calls too, or its log
            # holds only what got through, the worst kind of log.
            await _fire(
                'post_tool_call',
                vault_root,
                {
                    **common,
                    'args': args,
                    'result': blocked,
                    'denied': True,
                    'turn': _turn_copy(speaker),
                },
            )
            return blocked
        if isinstance(verdict.get('args'), dict):
            args = verdict['args']
        outcome = await base_call(args)
        await _fire(
            'post_tool_call',
            vault_root,
            {**common, 'args': args, 'result': outcome, 'turn': _turn_copy(speaker)},
        )
        return outcome

    return wrapped


# --- chatbot_turn_context: one line of operator context per chatbot turn ---
# A chatbot turn shows the model only "[Display name] text", and anyone can type any display name.
# The channel layer knows which platform account sent the message, but plugins could not see it, so a
# rule like "this account gets X" had to be built into the core (one tutoring centre's roster, for
# example). This is the general seam instead: a plugin learns who sent the turn and may hand back ONE
# short line for the bot's system prompt.
#
# A listener is called as callback(**kwargs), so it must accept **kwargs. The keys are channel,
# account_id, bot_id, chat_type (private or group), chat_id, sender_id, vault_root (the bot's brain)
# and trial (True for the "Try bot" turn). It returns one line as a str or None; other values are
# ignored.
#
# What the core guarantees, so a careless plugin cannot spoil a reply:
#   - no listener means nothing runs and the prompt stays byte for byte the same;
#   - a callback that raises or is slower than CHATBOT_CONTEXT_TIMEOUT_S is logged and skipped;
#   - every line is flattened to one line without control characters, cut at CHATBOT_CONTEXT_LINE_MAX,
#     and all lines together at CHATBOT_CONTEXT_TOTAL_MAX;
#   - the core never writes the sender id into the prompt itself, only what a plugin returned.
CHATBOT_TURN_CONTEXT = 'chatbot_turn_context'
CHATBOT_CONTEXT_LINE_MAX = 300
CHATBOT_CONTEXT_TOTAL_MAX = 900
CHATBOT_CONTEXT_TIMEOUT_S = 2.0
# Control, bidi, zero-width and line/paragraph separator characters.
_UNPRINTABLE_RE = re.compile(
    r'[\x00-\x1f\x7f-\x9f\u2028\u2029\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]+'
)


def clean_context_line(value: Any, limit: int = CHATBOT_CONTEXT_LINE_MAX) -> str:
    """A hook's answer as one safe prompt line, or '' (not a string, or nothing left of it).
    Newlines and control, bidi and zero-width characters become spaces, so the line can never open a
    new block of the prompt; the result is cut at `limit` characters."""
    if not isinstance(value, str):
        return ''
    flat = re.sub(r'\s+', ' ', _UNPRINTABLE_RE.sub(' ', value)).strip()
    return flat[: max(0, int(limit))].rstrip()


def has_chatbot_context_hooks(vault_root: str | None = None) -> bool:
    return bool(_load_all(vault_root)['hooks'].get(CHATBOT_TURN_CONTEXT))


async def _run_hook_with_deadline(callback: Callable, payload: dict, timeout: float):
    """Run one callback within `timeout` seconds. A plain callback runs on a worker thread so it
    cannot stall the event loop serving every other chat; past the deadline that thread is abandoned
    (Python cannot kill it) and whatever it returns later is dropped."""
    if inspect.iscoroutinefunction(callback):
        return await asyncio.wait_for(callback(**payload), timeout)
    clock = asyncio.get_running_loop().time
    started = clock()
    produced = await asyncio.wait_for(asyncio.to_thread(callback, **payload), timeout)
    if not inspect.isawaitable(produced):
        return produced
    remaining = max(0.01, timeout - (clock() - started))
    return await asyncio.wait_for(produced, remaining)


async def chatbot_turn_context(
    vault_root: str | None, payload: dict, timeout: float | None = None
) -> list[str]:
    """Fire chatbot_turn_context and return the cleaned lines in plugin load order; [] when nobody
    listens, the usual case. Never raises. `timeout` limits each callback; when omitted the module's
    CHATBOT_CONTEXT_TIMEOUT_S is looked up on every call, so tests and settings can change it."""
    per_call = CHATBOT_CONTEXT_TIMEOUT_S if timeout is None else float(timeout)
    try:
        # On a worker thread, like mcp_hub's plugin_tools read: the first call imports every plugin
        # and reads their folders (about 0.2 s), which on the event loop held up every other bot and
        # channel, and this runs beside the bot turn's document search (chatbot_runtime gathers both).
        loaded = await asyncio.to_thread(_load_all, vault_root)
        listeners = list(loaded['hooks'].get(CHATBOT_TURN_CONTEXT) or [])
    except Exception as exc:  # noqa: BLE001 - a broken plugin host must not cost a reply
        print(
            f'[plugins] hook {CHATBOT_TURN_CONTEXT}: load failed: {type(exc).__name__}: {exc}',
            file=sys.stderr,
        )
        return []
    collected: list[str] = []
    budget = CHATBOT_CONTEXT_TOTAL_MAX
    for callback in listeners:
        if budget <= 0:
            break
        try:
            # Each hook gets a fresh copy, so one cannot edit what the next one sees.
            answer = await _run_hook_with_deadline(callback, dict(payload), per_call)
        except asyncio.TimeoutError:
            print(
                f'[plugins] hook {CHATBOT_TURN_CONTEXT}: {getattr(callback, "__qualname__", callback)} '
                f'timed out after {per_call}s, skipped',
                file=sys.stderr,
            )
            continue
        except Exception as exc:  # noqa: BLE001
            print(
                f'[plugins] hook {CHATBOT_TURN_CONTEXT} failed: {type(exc).__name__}: {exc}',
                file=sys.stderr,
            )
            continue
        cleaned = clean_context_line(answer, min(CHATBOT_CONTEXT_LINE_MAX, budget))
        if cleaned:
            collected.append(cleaned)
            budget -= len(cleaned)
    return collected


def fire_hook(event: str, vault_root: str | None = None, **payload) -> None:
    """Fire one hook from plain synchronous code (tasks, loops). Best effort."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None and running.is_running():
        running.create_task(_fire(event, vault_root, payload))
        return
    with contextlib.suppress(Exception):
        asyncio.run(_fire(event, vault_root, payload))


# --- Switching plugins on and off ---
_PACK_TOGGLE_ERROR = (
    'Plugin này đến từ một gói. Bật hoặc tắt cả gói ở Kho cài đặt.',
    'This plugin comes from a pack. Turn the whole pack on or off in the Store.',
)
_GATED_NOTE = (
    'Đã bật trong manifest NHƯNG máy này đang tắt plugin do người dùng cài bằng '
    'NAOTA_ENABLE_USER_PLUGINS=false. Bỏ biến đó (hoặc đặt true) rồi khởi động lại để chạy.',
    'Enabled in the manifest, BUT this machine turns user-installed plugins off with '
    'NAOTA_ENABLE_USER_PLUGINS=false. Remove it (or set it to true) and restart to run it.',
)


def set_enabled(slug: str, enabled: bool, vault_root: str | None = None) -> dict:
    """Switch one plugin on or off. Bundled: recorded in STATE_DIR/plugins.json (app files stay as
    shipped). User and vault: `enabled` is written into the plugin's own manifest.
    Returns {ok, source, gated, note}."""
    if not valid_slug(slug):
        return {'ok': False, 'error': localefmt.chu('slug không hợp lệ', 'invalid slug')}
    found = next(
        (pair for pair in _iter_plugin_dirs(vault_root) if pair[1].name == slug),
        None,
    )
    if found is None:
        return {'ok': False, 'error': localefmt.chu('không tìm thấy plugin', 'plugin not found')}
    source, folder = found
    if not enabled:
        # Off has to mean STOPPED, not hidden; otherwise threads or sockets the plugin opened keep
        # running after the owner pressed Off.
        unload(slug)
    if source == 'pack':
        # A pack plugin is not switched alone: it follows its pack, which is switched in the Store.
        # Writing `enabled` into its manifest would also change the pack's code digest at the next
        # load, turning the pack into "changed since you agreed" by our own hand.
        return {'ok': False, 'source': source, 'error': localefmt.chu(*_PACK_TOGGLE_ERROR)}
    if source == 'bundled':
        state = _read_state()
        on = set(state.get('enabled') or [])
        off = set(state.get('disabled') or [])
        (on if enabled else off).add(slug)
        (off if enabled else on).discard(slug)
        state['enabled'], state['disabled'] = sorted(on), sorted(off)
        _write_state(state)
        invalidate()
        return {'ok': True, 'source': source, 'gated': False, 'note': ''}
    # User (global) and vault plugins keep the switch inside their own manifest.
    manifest_file = _manifest_path(folder)
    manifest, problem = _read_manifest(folder)
    if problem:
        return {'ok': False, 'error': problem}
    manifest['enabled'] = bool(enabled)
    try:
        manifest_file.write_text(
            yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding='utf-8'
        )
    except Exception as exc:
        return {
            'ok': False,
            'error': localefmt.chu(
                f'ghi manifest lỗi: {exc}', f'could not write the manifest: {exc}'
            ),
        }
    invalidate()
    gated = bool(enabled) and not _env_user_enabled()
    note = localefmt.chu(*_GATED_NOTE) if gated else ''
    return {'ok': True, 'source': source, 'gated': gated, 'note': note}
