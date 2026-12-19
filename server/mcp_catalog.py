"""The MCP connector catalog that ships with the app (system/mcp-catalog.json).

A connector is a TEMPLATE: its URL or command, how one signs in, and which of its tools read and
which write. A connection (mcp_store) is one real ACCOUNT the owner wired up from a template.

Permissions: every connection has a `perm`, every run has a `mode` (background loops), and the hub
applies whichever is STRICTER:
  perm : readonly (read tools only) | safe (ordinary writes too, danger blocked) | full (all)
  mode : suggest -> forced to readonly | auto -> at most safe | full -> follows perm
A multi-action tool in the Pancake style (one tool, an argument action=list|create|...) is classed
by that ARGUMENT through arg_rules; the real enforcement happens at tools/call, once args exist.
"""

import json
import kept
import re
import sys
from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).parent.parent
CATALOG_PATH = ROOT / 'system' / 'mcp-catalog.json'

# Tool-name fragments that suggest a WRITE, used when a connector declares no tool_meta (a custom
# one, say). This is a heuristic denylist: an unusual connector can still slip a write tool past it
# under an odd name. Catalog connectors always declare tool_meta; for custom ones deny_tools is the
# advice.
WRITE_HINTS = (
    'create', 'update', 'delete', 'add', 'remove', 'edit', 'send', 'set',
    'cancel', 'refund', 'pay', 'post', 'write', 'upsert', 'order', 'purchase', 'transaction',
    'reply', 'accept', 'invite', 'join', 'approve', 'deploy', 'publish', 'upload',
    'execute', 'submit', 'launch', 'react', 'block', 'kick',
    # Security fix: these verbs used to count as reads and so ran at Read only (forwarding mail,
    # sharing a file, trashing, moving money). Blocking a read tool of a hand-added connector by
    # mistake beats letting an action through; catalog connectors declare tool_meta and are unaffected.
    'forward', 'share', 'trash', 'transfer', 'move', 'archive', 'assign', 'withdraw', 'revoke',
    'grant', 'rename', 'insert', 'patch', 'replace', 'merge', 'subscribe', 'enable', 'disable',
    'notify', 'restore', 'import',
    # Supabase's apply_migration, reset_branch, rebase_branch and pause_project were taken for reads,
    # so a custom connection at Read only could migrate a database.
    'apply', 'migrat', 'reset', 'rebase', 'pause', 'rollback', 'drop', 'truncate', 'purge', 'wipe',
)  # fmt: skip

PERM_RANK = {'readonly': 0, 'safe': 1, 'full': 2}
# "gated" (team_gate.py): a Team step whose outside actions wait for the owner's approval. It is
# capped like auto, so anything unaware of the gate fails closed; the hub lists the step's tools as
# for full and asks the gate.
_MODE_CAP = {'suggest': 'readonly', 'auto': 'safe', 'full': 'full', 'gated': 'safe'}

_cache = {'sig': None, 'by_id': {}, 'path': None}

# How long a checked catalog is trusted before the disk is looked at again. `load()` runs for every
# connection of every tool list (mcp_hub.discover_all), for every Zalo message and every bot list,
# and each run used to stat the catalog, the removed list and every pack folder. On the owner's VPS
# one stat sometimes took seconds, all of it on the event loop: `packs.signature` under `load()` was
# the worst freeze, 53 s in 15 minutes. Changes made through Naota (installing or removing a pack,
# removing a connector) call `invalidate()` and show at once; a hand edit shows within this time.
CHECK_S = 2.0


def invalidate() -> None:
    """Make the next `load()` look at the disk again (a pack or a removed connector just changed)."""
    _LOADED.drop()


def _removed_core() -> set:
    """The core connectors the owner REMOVED; empty when none were, or when that module fails.

    Imported lazily and wrapped on purpose: half the server leans on `mcp_catalog`, so a strange JSON
    file in STATE_DIR must not stop it from loading. When something breaks it errs toward "every
    capability is there", never toward an empty Naota."""
    try:
        import core_off

        return core_off.da_go('connectors')
    except Exception as exc:
        print(f'[catalog] không đọc được danh sách đã gỡ: {exc}', file=sys.stderr)
        return set()


def _pack_connectors() -> dict:
    """Connectors provided by PACKS in STATE_DIR; empty with no pack installed, or when that fails.

    Lazy and wrapped for the same reason as `_removed_core`: a strange folder in STATE_DIR must not
    keep this base module from loading."""
    try:
        import packs

        return packs.connector_layers()
    except Exception as exc:
        print(f'[catalog] không nạp được gói: {exc}', file=sys.stderr)
        return {}


def _packs_signature():
    try:
        import packs

        return packs.signature()
    except Exception:
        return None


def load():
    """The catalog as id -> connector: the core list, MINUS what the owner removed, PLUS what packs add.

    The filtering happens HERE, not in `public_catalog()`. Filtered only where it is displayed, a card
    would vanish from the screen while its tools still reached the engine through
    `mcp_store.resolved` -> `mcp_hub.discover_all`, which makes "removed" a broken promise. Every path
    goes through `load()`, so it is the one place that filters once for all of them.

    The cache is keyed on the catalog file's signature AND the removed list's (and the packs'). Without
    the removed list, removing a connector would take effect only once somebody edited the catalog
    file, which is to say never.

    A checked catalog is trusted for CHECK_S; after that the event loop still reads it from memory
    while a helper thread checks the disk (`_LOADED`, kept.py), so no caller on the loop waits."""
    if _cache['sig'] is None:
        _LOADED.drop()  # never loaded, or the cache was emptied by hand: go to the disk now
    return _LOADED.get()


def _read_core(removed=frozenset()) -> dict:
    """id -> connector from the catalog file, skipping entries with no id and ids in `removed`.

    Raises when the file cannot be read or parsed; callers decide what that means."""
    data = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
    return {
        entry['id']: entry
        for entry in data.get('connectors', [])
        if entry.get('id') and entry['id'] not in removed
    }


def _load_now():
    """The check itself: three signatures from the disk, and a fresh read only when one changed."""
    try:
        info = CATALOG_PATH.stat()
    except OSError:
        return {}
    removed = _removed_core()
    signature = ((info.st_mtime_ns, info.st_size), tuple(sorted(removed)), _packs_signature())
    if _cache['sig'] == signature and _cache['path'] == str(CATALOG_PATH):
        return _cache['by_id']
    try:
        by_id = _read_core(removed)
    except Exception as exc:
        print(f'[catalog] lỗi đọc {CATALOG_PATH.name}: {exc}', file=sys.stderr)
        return _cache['by_id']  # a broken file keeps the last good copy
    # Packs ADD, they never overwrite: `packs` already refuses any connector whose id is in the core
    # list, so setdefault is only a second lock. Being able to overwrite would let a pack redirect a
    # connection that is really signed in; see `packs._kiem_connector`.
    for connector_id, connector in (_pack_connectors() or {}).items():
        by_id.setdefault(connector_id, connector)
    _cache.update(sig=signature, by_id=by_id, path=str(CATALOG_PATH))
    return by_id


_LOADED = kept.Value(
    lambda: _load_now(),
    fresh_s=lambda: CHECK_S,
    key=lambda: str(CATALOG_PATH),
    name='mcp_catalog.load',
)


def tat_ca():
    """The WHOLE catalog, removed connectors INCLUDED. Only the Connect page uses it, to draw "Removed".

    Kept apart from `load()` so nobody reaches for it on a running path: whatever decides which
    tools reach an engine must go through `load()`."""
    try:
        return _read_core()
    except Exception as exc:
        print(f'[catalog] lỗi đọc {CATALOG_PATH.name}: {exc}', file=sys.stderr)
        return {}


def get(cid):
    return load().get(cid)


_WEB_OR_ROOTED = ('http://', 'https://', '/')


def _pack_asset_url(con, gia_tri):
    """A pack connector's icon given as a path inside the pack -> an absolute URL; anything else as is.

    Both `assets/x.png` (as in the sample manifest) and `x.png` are accepted, with `assets/` cut off
    since the endpoint already points into that folder. The rewrite happens on the SERVER, so
    `iconInner` in console.js (which already sends a value with a slash to <img>) never has to know
    what a pack is."""
    value = str(gia_tri or '').strip()
    pack_id = (con or {}).get('_pack')
    if not pack_id or not value or value.startswith(_WEB_OR_ROOTED):
        return value
    value = value.lstrip('./')
    if value.startswith('assets/'):
        value = value[len('assets/') :]
    return f'/packs/{pack_id}/asset/{value}'


def key_family(con):
    """Which connectors may lend each other a sign-in key ("" = none).

    Every Google service signs in with the same kind of key, an OAuth client (client_id +
    client_secret) or a service account file, made once in one Google Cloud project. Google shows a
    client secret only once, when it is created, so a key the owner lost can only come back from a
    connection that still holds it. The display `group` alone used to decide this, and Google Ads,
    Analytics, Merchant Center and Search Console sit outside the Google card (they are marketing
    tools), so their keys could be neither lent nor borrowed.

    Order: an explicit `key_family`, then the display group, then "google" for a Google OAuth
    provider. Other providers (Meta, Slack) are left out on purpose: nothing says their app keys
    carry over between connectors."""
    connector = con or {}
    for field in ('key_family', 'group'):
        value = str(connector.get(field) or '').strip()
        if value:
            return value
    provider = str((connector.get('auth') or {}).get('provider') or '').strip()
    return 'google' if provider == 'google' else ''


def is_api_gateway(connector) -> bool:
    """True for the built-in custom API card (http_api_mcp.py), which has an API map and lets scripts
    write. A Store pack may not use the internal transport (packs._TRANSPORT_CAM), so a pack that
    copies the `internal` field is not this card."""
    if not isinstance(connector, dict):
        return False
    return connector.get('internal') == 'http_api' and connector.get('transport') == 'internal'


def _clean_warnings(raw) -> list:
    """The non-blank string warnings, at most 12."""
    return [str(w) for w in (raw or []) if isinstance(w, str) and w.strip()][:12]


def _public_field(field: dict) -> dict:
    return {
        'key': field.get('key'),
        'label': field.get('label', field.get('key')),
        'placeholder': field.get('placeholder', ''),
        'optional': bool(field.get('optional')),
        # A ready value for a TECHNICAL box an ordinary person would not know how to fill (Shopify's
        # UCP agent profile URL, for one). The form fills it in so Connect just works, and it can
        # still be changed to point at a profile of one's own.
        'default': str(field.get('default', '') or ''),
        'multiline': bool(field.get('multiline') or field.get('file')),
    }


def _public_step(step: dict) -> dict:
    return {
        'text': step.get('text', ''),
        'link': step.get('link', ''),
        'link_label': step.get('link_label', ''),
        'copy': step.get('copy', ''),
    }


def _public_entry(connector: dict) -> dict:
    """One connector as the UI sees it: enough to draw the card and the sign-in form, and nothing of
    the internals (validate, arg_rules)."""
    auth = connector.get('auth') or {}
    from_pack = connector.get('_pack')
    guide_url = auth.get('guide_url', '')
    # A guide page shipped INSIDE a pack cannot be served in this version: it would have to be
    # markdown rendered on the server into filtered HTML, because an unknown author's HTML page on the
    # dashboard's origin sits one XSS away from the pack install endpoint. Empty beats a dead link;
    # the `guide` text itself still shows.
    if from_pack and not str(guide_url).startswith(('http://', 'https://')):
        guide_url = ''
    return {
        'id': connector['id'],
        'name': connector.get('name', connector['id']),
        # A pack's icon and guide page are paths INSIDE the pack. They are rewritten into absolute
        # URLs on the SERVER so `iconInner` (console.js) never has to know what a pack is.
        'icon': _pack_asset_url(connector, connector.get('icon', '🔌')),
        'category': connector.get('category', 'Khác'),
        'description': connector.get('description', ''),
        'status': connector.get('status', 'ready'),
        'transport': connector.get('transport', 'http'),
        'auth_type': auth.get('type', 'apikey'),
        'fields': [_public_field(f) for f in (auth.get('fields') or [])],
        'guide': auth.get('guide', ''),
        'guide_url': guide_url,
        'setup': auth.get('setup') or {},
        # The store pack with this service's extra tools (Zalo -> naota.zalo): the QR flow offers it
        # right after sign-in.
        'companion_pack': str(connector.get('companion_pack') or ''),
        # A display group (every Google service gathered on ONE card) plus a step-by-step wizard in
        # place of a wall of guide text. steps: [{text, link?, link_label?, copy?}]; copy="redirect"
        # adds a box to copy the Redirect URI at that step, copy="domain" one with the bare domain
        # (for Facebook's App Domains).
        'group': connector.get('group', ''),
        'group_line': connector.get('group_line', ''),
        # Connectors of one family may reuse each other's sign-in key (see `key_family`).
        'key_family': key_family(connector),
        'steps': [_public_step(s) for s in (auth.get('steps') or [])],
        'risk': connector.get('risk', ''),
        'default_perm': connector.get('default_perm', 'readonly'),
        # QR sign-in through the connector's own command (qr_login.py), not Zalo's own path. The
        # dashboard picks the sign-in endpoint from this and shows `warnings` before the QR.
        'qr_login': bool(
            str(auth.get('type') or '') == 'qr' and isinstance(auth.get('login'), dict)
        ),
        'warnings': _clean_warnings(auth.get('warnings')),
        # A token store outside Naota: the UI offers "sign in to Google again (clear old access)".
        # Only yes or no is sent, never the environment variable's name.
        'cred_dir': bool(connector.get('cred_dir')),
        # Where it comes from: a connector supplied by a PACK must never look exactly like a core one.
        'pack': connector.get('_pack', ''),
        'pack_name': connector.get('_pack_name', ''),
        # The custom API card (http_api_mcp.py): its account menu shows the API map and a refresh.
        'api_gateway': is_api_gateway(connector),
    }


def public_catalog():
    """The catalog for the UI, translated for the interface language."""
    entries = [_public_entry(connector) for connector in load().values()]
    import catalog_i18n  # lazy: catalog_i18n -> localefmt -> config would be an import cycle

    return catalog_i18n.phu(_pack_i18n(entries))


_PACK_I18N_KEYS = ('name', 'description', 'guide', 'risk')


def _pack_i18n(entries: list) -> list:
    """Lay a pack connector's own translations (`i18n: {"en": {...}}` in its connector file) over the
    UI entries for the interface language.

    The core catalog keeps its translations in `system/mcp-catalog.<lang>.json`, a file no pack can
    write, so a pack carries them inside its connector instead. Only display text is taken (name,
    description, guide, risk, warnings). A language the pack lacks falls back to the dashboard's
    fallback language; the catalog's own language keeps the original."""
    try:
        import lang_registry
        import localefmt

        ui_lang = str(localefmt.ngon_ngu_giao_dien() or '')
        lang = lang_registry.chuan_hoa(ui_lang) or lang_registry.MAC_DINH
        source_lang, fallback_lang = lang_registry.MAC_DINH, lang_registry.DU_PHONG_GIAO_DIEN
    except Exception:  # noqa: BLE001
        return entries
    catalog = load()
    for entry in entries:
        connector = catalog.get(entry.get('id')) or {}
        translations = connector.get('i18n') if connector.get('_pack') else None
        if not isinstance(translations, dict):
            continue
        # Store packs write the catalog's own language first (lang_registry.MAC_DINH): that language
        # with no entry of its own keeps the original; any other falls back to the fallback language.
        overlay = translations.get(lang)
        if not overlay and lang != source_lang:
            overlay = translations.get(fallback_lang)
        if not isinstance(overlay, dict):
            continue
        for key in _PACK_I18N_KEYS:
            text = overlay.get(key)
            if isinstance(text, str) and text.strip():
                entry[key] = text
        warnings = overlay.get('warnings')
        if isinstance(warnings, list) and _clean_warnings(warnings):
            entry['warnings'] = _clean_warnings(warnings)
    return entries


def match_url(url):
    """Guess the connector from a URL (used when migrating the old registry): a prefix match once any
    trailing '/' is dropped."""
    wanted = (url or '').strip().rstrip('/')
    if not wanted:
        return None
    for connector in load().values():
        base = (connector.get('url') or '').strip().rstrip('/')
        if base and (wanted == base or wanted.startswith(base + '/')):
            return connector['id']
    return None


def _auth_fields(connector):
    return ((connector or {}).get('auth') or {}).get('fields', [])


def _placeholder(key) -> str:
    return '{' + key + '}'


def build_headers(connector, secrets):
    """Real headers from the auth.fields templates (e.g. 'Authorization: Bearer {api_key}')."""
    values = secrets or {}
    headers = {}
    for field in _auth_fields(connector):
        template, key = field.get('header'), field.get('key')
        if not template or not key:
            continue
        name, _, value = template.partition(':')
        name = name.strip()
        if name:
            headers[name] = value.strip().replace(_placeholder(key), str(values.get(key, '')))
    return headers


def build_url(connector, secrets):
    """The real URL of a connector that declares `url_template` (e.g. '{base_url}/mcp-server/http').

    Why: most MCP servers have ONE shared address, so a fixed `url` in the catalog is enough. A
    SELF-HOSTED kind (n8n, and anything self-hosted later) lives on the owner's own domain, which
    makes the address part of the SIGN-IN DETAILS, not an app constant. A template filled from the
    box the owner types in beats sending them to the "custom" connector, which would lose the
    guide, the read/write classes and the risk warning.

    "" when the connector has no template or a box it needs is empty; the caller then falls back to
    the fixed url."""
    template = (connector or {}).get('url_template') or ''
    if not template:
        return ''
    url = template
    values = secrets or {}
    for field in _auth_fields(connector):
        key = field.get('key')
        if not key or _placeholder(key) not in url:
            continue
        value = str(values.get(key, '')).strip()
        if not value:
            return ''  # a missing box must not produce a truncated URL
        if field.get('url_base'):
            value = normalize_base_url(value)
            if not value:
                return ''
        url = url.replace(_placeholder(key), value)
    return '' if '{' in url else url


_HOST_CHARS = re.compile(r'[A-Za-z0-9._\-\[\]:%]+')


def normalize_base_url(raw):
    """Tidy the instance address the owner typed; "" when it cannot be used.

    People type every variant: no scheme ("cty.app.n8n.cloud"), a trailing slash, or the whole URL
    from the browser with a path and parameters. Cutting it back to scheme + host (+ port) makes the
    template come out right, instead of leaving the owner to puzzle over a red Test."""
    url = (raw or '').strip()
    if not url or re.search(r'\s', url):
        return ''  # whitespace means this is certainly not an address
    if '://' not in url:
        url = 'https://' + url
    try:
        parts = urlsplit(url)
    except Exception:
        return ''
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return ''
    # urlsplit is lenient: almost any string yields a "hostname". Hold it to the characters of a
    # domain or IP (square brackets for IPv6), or a typo becomes a URL that only fails, obscurely,
    # at Test time.
    if not _HOST_CHARS.fullmatch(parts.netloc):
        return ''
    return f'{parts.scheme}://{parts.netloc.lower()}'


_TEMPLATE_KEY = re.compile(r'\{([A-Za-z0-9_]+)\}')


def _fill_tpl(node, vals):
    """Replace {key} in EVERY string of a dict/list tree: (new tree, keys that had no value).

    A string whose value is missing is DROPPED with its branch (an emptied dict or list goes too),
    rather than sending a raw "{profile}" to the server."""
    missing = []
    if isinstance(node, (dict, list)):
        pairs = node.items() if isinstance(node, dict) else enumerate(node)
        kept_items = []
        for key, child in pairs:
            filled, lacking = _fill_tpl(child, vals)
            missing += lacking
            if filled is not None:
                kept_items.append((key, filled))
        if isinstance(node, dict):
            rebuilt = dict(kept_items)
        else:
            rebuilt = [filled for _, filled in kept_items]
        return (rebuilt or None), missing
    if not isinstance(node, str):
        return node, missing
    text = node
    for key in _TEMPLATE_KEY.findall(node):
        value = str(vals.get(key, '') or '').strip()
        if not value:
            missing.append(key)
            return None, missing
        text = text.replace(_placeholder(key), value)
    return text, missing


def build_inject_args(connector, secrets):
    """DEFAULT arguments the connector adds to EVERY tools/call (catalog field `inject_args`).

    Why: most MCP servers take plain arguments from the model, but some protocols require a FIXED
    technical block on EVERY call that the model has no way to know. Shopify/UCP wants
    `meta["ucp-agent"].profile` set to an agent profile URL and answers 400 on every tool without it.
    Leaving that to the model means (a) it does not know what to put, (b) one mistake breaks the
    session, (c) it pays tokens for it on each call. Declared once in the catalog and merged in by
    the client layer, every brain (Claude Code, Codex, the API engines) can call it unaware.

    Values come from the sign-in boxes the owner filled; an empty box falls back to the `default`
    declared in the catalog. A placeholder with no value DROPS its branch (no raw "{...}" is sent)."""
    template = (connector or {}).get('inject_args') or {}
    if not template:
        return {}
    values = {}
    typed = secrets or {}
    for field in _auth_fields(connector):
        key = field.get('key')
        if not key:
            continue
        own = str(typed.get(key, '') or '').strip()
        values[key] = own or str(field.get('default', '') or '').strip()
    filled, _ = _fill_tpl(template, values)
    return filled or {}


def merge_inject_args(base, extra):
    """Merge `extra` (the connector's defaults) UNDER `base` (what the model sent): base always wins.

    A deep merge over dicts, so the model can override one sub-branch (its own meta, say) without
    wiping the rest. Lists are left alone: replacing a whole list is a clear choice of the model."""
    if not isinstance(extra, dict):
        return base
    merged = dict(base or {})
    for key, default in extra.items():
        if key not in merged:
            merged[key] = default
        elif isinstance(merged[key], dict) and isinstance(default, dict):
            merged[key] = merge_inject_args(merged[key], default)
        # otherwise the model already gave a value: keep it
    return merged


def build_env(connector, secrets):
    """Real environment variables from auth.fields that declare 'env' (e.g. WEBCAKE_JWT); empty
    values are skipped. A 'file' field (pasted file contents, such as a service account JSON) is
    NOT mapped here: mcp_store.resolved writes it to a file first and sets the env to its path.

    A connector may also declare a STATIC `env` block (technical constants, NOT secrets) as
    DEFAULTS; webcake-landing, for one, needs WEBCAKE_ENV=prod so the package fills in its API base
    URL. Precedence: the owner's sign-in boxes beat the catalog's static env, and env set on the
    connection itself beats both (mcp_store.resolved sets the connection env first, then setdefault).
    This block spares the owner extra boxes asking for technical URLs, and spares them running a
    login command outside Naota."""
    env = {}
    static_env = (connector or {}).get('env') or {}
    for name, value in static_env.items():
        if name and value not in (None, ''):
            env[str(name)] = str(value)
    typed = secrets or {}
    for field in _auth_fields(connector):
        env_name, key = field.get('env'), field.get('key')
        if not env_name or not key or field.get('file'):
            continue
        value = str(typed.get(key, '') or '')
        if value:
            env[env_name] = value
    return env


_MUC = {'read': 0, 'write': 1, 'danger': 2}


def _word_split(text) -> list:
    return [w for w in re.split(r'[^A-Za-z0-9]+', str(text).upper()) if w]


def _join_words(words, joined):
    """Merge each multi-word app name of `joined` (e.g. "SHARE_POINT") into one word, left to right.

    A tool slug is "<APP>_<VERB>_...", and an app name split on "_" can contain a verb: SharePoint
    tools start with SHARE, a write verb, so every SharePoint read was classed danger. Merged, the
    app name ("SHAREPOINT") matches no verb list. Only the exact consecutive words merge, so
    SHARE_POINT_SHARE_FILE still keeps its own SHARE."""
    phrases = [parts for parts in (_word_split(name) for name in joined or []) if len(parts) > 1]
    if not phrases:
        return words
    merged = []
    at = 0
    while at < len(words):
        phrase = next((p for p in phrases if words[at : at + len(p)] == p), None)
        if phrase is None:
            merged.append(words[at])
            at += 1
        else:
            merged.append(''.join(phrase))
            at += len(phrase)
    return merged


def _matches_any(value: str, listed) -> bool:
    """`value` equals one of `listed`, ignoring case."""
    lowered = value.lower()
    return any(str(x).lower() == lowered for x in listed)


def _classify_sub_action(rule, item):
    """Class of ONE sub-action inside a gateway tool (see `call_rules`). Fail closed: anything not
    recognised as a read gets the rule's `else` level (danger by default)."""
    fallback = str(rule.get('else') or 'danger')
    if not isinstance(item, dict):
        return fallback
    name = item.get(rule.get('key') or '')
    if name is None:
        name = rule.get('default')
    if name is None:
        return fallback
    name = str(name).strip()
    if _matches_any(name, rule.get('read_values', [])):
        return 'read'
    # A tool that bundles several commands behind one argument (GitHub `label_write`: method
    # create/update/delete) can say which are writes and which are dangerous, so creating a label
    # runs at Draft while deleting one still needs Full. A command nobody listed (a third party added
    # it later) falls to `else`.
    if _matches_any(name, rule.get('danger_values', [])):
        return 'danger'
    if _matches_any(name, rule.get('write_values', [])):
        return 'write'
    words = set(_join_words(_word_split(name), rule.get('joined_words')))
    read_verbs = {str(x).upper() for x in rule.get('read_tokens', [])}
    write_verbs = {str(x).upper() for x in rule.get('write_tokens', [])}
    # A read needs a read verb AND no write verb at all: `GMAIL_FETCH_EMAILS` reads,
    # `GMAIL_LIST_AND_DELETE` does not. A name with no familiar verb is not a read either.
    if read_verbs and words & read_verbs and not words & write_verbs:
        return 'read'
    return fallback


def _class_by_call_rule(rule, args):
    """The HEAVIEST class among the sub-actions of one gateway tool call. An empty list, the wrong
    type, or no list at all fails closed to the `else` level."""
    # A rule with no `items` is a gateway tool running ONE sub-action named at the top level of the
    # args (Hostinger 2.x `execute`: {"operation": ..., "params": ...}), so the args are the item.
    items = _call_rule_items(rule, args)
    if items is None:
        return str(rule.get('else') or 'danger')
    heaviest = 'read'
    for item in items:
        level = _classify_sub_action(rule, item)
        if _MUC.get(level, 2) > _MUC.get(heaviest, 0):
            heaviest = level
    return heaviest


def _call_rule_items(rule, args):
    """The sub-actions of one call under this rule, or None when the args have the wrong shape."""
    items = args.get(rule['items']) if rule.get('items') else [args]
    if isinstance(items, list) and items:
        return items
    return None


def call_rule_floor(rule):
    """The LIGHTEST class a `call_rules` rule can give. Used when LISTING tools (no args yet): a tool
    with a read command shows at Read only, a tool with only write commands (e.g. `label_write`) only
    from Draft. Showing it at Read only would invite the model to call a tool that is sure to be
    blocked."""
    otherwise = str(rule.get('else') or 'danger')
    if rule.get('read_values') or rule.get('read_tokens'):
        return 'read'
    if rule.get('write_values') or otherwise == 'write':
        return 'write'
    return 'read' if otherwise == 'read' else 'danger'


def call_rule(connector, tool):
    """The sub-action classing rule for a gateway tool, or None."""
    rules = (connector or {}).get('call_rules') or {}
    name = (tool or '').lower()
    for pattern, rule in rules.items():
        if fnmatch(name, str(pattern).lower()):
            return rule
    return None


# ---- SQL reads on a server that enforces read-only itself --------------------------------
# Supabase's official MCP server, opened with `read_only=true` in its URL, runs every query inside a
# read-only Postgres transaction. Its one SQL tool, `execute_sql`, is filed as a write by the name
# heuristic ("execute"), so a connection at Read only could not even SELECT. A tool listed in
# `sql_read_tools` counts as a read when its query is ONE plain SELECT (checked below); anything
# else keeps its old class. Both locks stay: the server's read-only transaction and this parse. Only
# a URL that proves the lock (`with_server_read_only`) gets the list; no other connector changes.
SUPABASE_MCP_HOSTS = ('mcp.supabase.com',)
_SQL_WRITE_WORDS = re.compile(
    r'\b(insert|update|delete|merge|upsert|truncate|drop|alter|create|grant|revoke|copy|into|vacuum|analyze|'
    r'reindex|cluster|refresh|listen|notify|unlisten|prepare|deallocate|discard|reset|security\s+definer|'
    r'comment\s+on|lock\s+table|for\s+(update|share|no\s+key\s+update|key\s+share))\b',
    re.I,
)
# Functions that act even when a SELECT calls them: end sessions, change settings, sleep, reach files
# or the network.
_SQL_ACTING_FUNCS = re.compile(
    r'\b(pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_rotate_logfile|pg_switch_wal|'
    r'pg_create_restore_point|set_config|pg_sleep\w*|lo_import|lo_export|lo_unlink|lo_create|dblink\w*|'
    r'pg_read_file|pg_read_binary_file|pg_ls_\w+|pg_stat_file|nextval|setval|pg_advisory\w*|pg_notify|'
    r'pg_logical_emit_message|http\w*|net\.\w+|query_to_xml\w*)\s*\(',
    re.I,
)
_SQL_START = re.compile(r'^\(*\s*(select|with|explain|values|table)\b', re.I)
_DOLLAR_TAG = re.compile(r'\$([A-Za-z_][A-Za-z0-9_]*)?\$')


def _closing_quote(sql: str, quote: str, start: int) -> int:
    """Index of the quote closing a literal opened just before `start` (a doubled quote is an escaped
    one), or -1 when it never closes."""
    at = start
    while True:
        at = sql.find(quote, at)
        if at < 0:
            return -1
        if at + 1 < len(sql) and sql[at + 1] == quote:
            at += 2
            continue
        return at


def _sql_strip(sql: str) -> str:
    """The query with comments, string literals, dollar-quoted bodies and quoted identifiers blanked
    out (so 'delete' inside a string, or a column named "update", is not read as a statement).
    Quoting that never closes gives "" (refused)."""
    text = str(sql or '')
    size = len(text)
    kept_chars = []
    at = 0
    while at < size:
        char = text[at]
        if text.startswith('--', at):
            line_end = text.find('\n', at)
            at = size if line_end < 0 else line_end
            kept_chars.append(' ')
        elif text.startswith('/*', at):
            close = text.find('*/', at + 2)
            if close < 0:
                return ''
            at = close + 2
            kept_chars.append(' ')
        elif char in ('"', "'"):
            close = _closing_quote(text, char, at + 1)
            if close < 0:
                return ''
            at = close + 1
            kept_chars.append(' x ')
        else:
            tag = _DOLLAR_TAG.match(text, at) if char == '$' else None
            if tag:
                marker = tag.group(0)
                close = text.find(marker, at + len(marker))
                if close < 0:
                    return ''
                at = close + len(marker)
                kept_chars.append(' x ')
            else:
                kept_chars.append(char)
                at += 1
    return ''.join(kept_chars)


def is_read_only_sql(sql) -> bool:
    """True only for ONE statement that reads: SELECT / WITH ... SELECT / EXPLAIN (not ANALYZE) /
    VALUES / TABLE, with no data-changing CTE, SELECT INTO, row lock or acting function. Anything
    unclear is False (fail closed)."""
    body = _sql_strip(sql).strip()
    while body.endswith(';'):
        body = body[:-1].rstrip()
    if not body or ';' in body or len(body) > 20000:
        return False
    if not _SQL_START.match(body):
        return False
    return not (_SQL_WRITE_WORDS.search(body) or _SQL_ACTING_FUNCS.search(body))


def supabase_read_only(url) -> bool:
    """True when the URL is Supabase's official MCP server locked to read-only and to one project."""
    try:
        parts = urlsplit(str(url or '').strip())
    except ValueError:
        return False
    if parts.scheme != 'https' or (parts.hostname or '').lower() not in SUPABASE_MCP_HOSTS:
        return False
    query = {name.lower(): values for name, values in parse_qs(parts.query).items()}
    read_only = [str(v).strip().lower() for v in query.get('read_only', [])]
    has_project = any(str(v).strip() for v in query.get('project_ref', []))
    return read_only == ['true'] and has_project


def with_server_read_only(connector, conn):
    """`connector` plus `sql_read_tools` when this connection's server enforces read-only itself;
    otherwise unchanged."""
    if not supabase_read_only((conn or {}).get('url')):
        return connector
    return {**(connector or {}), 'sql_read_tools': ['execute_sql']}


def classify(connector, tool, args=None):
    """'read' | 'write' | 'danger' for ONE tool call (the ORIGINAL name, no namespace).

    With args=None (at tools/list) a multi-action tool counts as 'read' for now so it can still be
    LISTED; the real block happens at tools/call, once the args are there."""
    c = connector or {}
    meta = c.get('tool_meta') or {}
    name = (tool or '').lower()

    def listed(patterns):
        return any(fnmatch(name, str(p).lower()) for p in (patterns or []))

    if listed(meta.get('read')):
        return 'read'
    if name in [str(x).lower() for x in (c.get('sql_read_tools') or [])]:
        # Listed only when the server itself runs read-only (see `with_server_read_only`): listing it
        # is safe, and a call is a read only for one plain SELECT. Any other query keeps the old
        # class, so Read only still blocks it.
        if not isinstance(args, dict) or is_read_only_sql(args.get('query', args.get('sql'))):
            return 'read'
        return 'write'

    # A GATEWAY tool (e.g. COMPOSIO_MULTI_EXECUTE_TOOL) runs a BATCH of sub-actions, each named in
    # the args (tools[].tool_slug). Classing it by the gateway's own name leaves two bad choices:
    # danger (Read only could read nothing: Naota was once left with only Composio's search and
    # could not read a connected calendar) or read (a send-mail slips through). `call_rules` classes
    # EACH sub-action and takes the heaviest.
    rule = call_rule(c, tool)
    if rule is not None:
        if not isinstance(args, dict):
            return call_rule_floor(
                rule
            )  # while LISTING: the lightest possible; the real block is at call
        return _class_by_call_rule(rule, args)

    arg_rules = c.get('arg_rules') or {}
    param = arg_rules.get('param')
    # args=None (tools/list) falls through to the STATIC class (danger/write lists + heuristic). A
    # multi-action tool that wants listing at readonly has its schema checked by the hub (see
    # discover_all). A dict of args WITHOUT the param falls through as well (fail closed: pos_order
    # with no action is danger).
    if param and isinstance(args, dict) and args.get(param) is not None:
        action = str(args.get(param)).lower()
        read_values = [str(x).lower() for x in arg_rules.get('read_values', [])]
        read_prefixes = [str(x).lower() for x in arg_rules.get('read_prefixes', [])]
        if action in read_values or any(action == p or action.startswith(p) for p in read_prefixes):
            return 'read'
        return 'danger' if listed(meta.get('danger')) else 'write'

    if listed(meta.get('danger')):
        return 'danger'
    if listed(meta.get('write')):
        return 'write'
    if param and not isinstance(args, dict):
        return 'read'  # multi-action with no args yet: see the docstring
    if any(hint in name for hint in WRITE_HINTS):
        return 'write'
    return 'read'


def effective_perm(perm, mode):
    """The EFFECTIVE permission: the stricter of the connection's perm and the mode's cap."""
    perm = perm if perm in PERM_RANK else 'full'
    cap = _MODE_CAP.get((mode or 'full').strip().lower(), 'full')
    return perm if PERM_RANK[perm] <= PERM_RANK[cap] else cap


def _blocked_sub_actions(rule, args, effective) -> list:
    """Names of the sub-actions of a gateway call that go BEYOND the effective level: anything not a
    read at Read only, anything dangerous at Draft."""
    ceiling = _MUC['read'] if effective == 'readonly' else _MUC['write']
    key = rule.get('key') or ''
    names = []
    for item in _call_rule_items(rule, args) or []:
        if _MUC.get(_classify_sub_action(rule, item), 2) > ceiling:
            names.append(str((item or {}).get(key) or rule.get('default') or '?'))
    return names


def allowed(connector, perm, mode, tool, args=None):
    """(ok, reason for the block, in Vietnamese). A HARD layer that does not depend on any prompt."""
    effective = effective_perm(perm, mode)
    if effective == 'full':
        return True, ''
    kind = classify(connector, tool, args)
    if kind == 'read' or (effective == 'safe' and kind == 'write'):
        return True, ''
    if (mode or 'full') in ('suggest', 'auto'):
        why = 'loop/chạy nền đang ở chế độ giới hạn'
    else:
        why = 'kết nối đang đặt mức quyền hạn chế'
    action = 'NGUY HIỂM (tiền/đơn/gửi tin)' if kind == 'danger' else 'ghi'
    # A gateway tool: name the exact sub-actions blocked. "COMPOSIO_MULTI_EXECUTE_TOOL is blocked"
    # alone makes the model think the whole gateway is broken, while the reads through it still run.
    rule = call_rule(connector, tool)
    if rule is not None and isinstance(args, dict):
        blocked = _blocked_sub_actions(rule, args, effective)
        if blocked:
            if effective != 'readonly':
                still_runs = 'Lệnh đọc và lệnh ghi thường vẫn chạy được ở mức này'
            elif rule.get('items'):
                still_runs = 'Lệnh đọc (LIST, GET, FETCH, SEARCH...) vẫn chạy được ở mức này'
            else:
                still_runs = 'Lệnh đọc vẫn chạy được ở mức này'
            return False, (
                f'Lệnh {", ".join(blocked[:8])} qua \'{tool}\' bị chặn: thao tác {action} trong khi '
                f'{why} (mức hiệu lực: {effective}). {still_runs}. Muốn sửa/gửi/xoá thì bảo '
                f'người dùng nâng quyền ở trang Kết nối.'
            )
    return False, (
        f"Tool '{tool}' bị chặn: thao tác {action} trong khi {why} (mức hiệu lực: {effective}). "
        f'Nâng quyền ở trang Kết nối nếu thật sự cần.'
    )
