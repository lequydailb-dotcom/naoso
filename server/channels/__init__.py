"""The inbox CHANNEL registry: the only place in the core that knows what a channel is.

Everything about a channel (its name, logo, where its token comes from, whether it has groups or
can send files, its transport, how it stores messages) used to be spread over eight places
(`chatbot_store`, `chatbot_runtime`, `conversations`, `GET /chatbots` and
`/conversations/channels` in main.py, `icons.js`, `chatbots.js`, `conversations.js`), and
personal Zalo was a special case in each of them. Now every channel is treated ALIKE and a new
channel never touches the core.

Each channel is ONE module of this package declaring a `KenhSpec` plus the functions of the
contract below. The core (bot store, supervisor, routes, UI) only reads the registry, and the UI
never guesses from a channel id: it draws from the `logo`, `nhan` and `nang_luc` the server sends.

Module contract (a missing function means the capability is absent and reads as False):

    SPEC: KenhSpec                                  required
    async verify_token(token) -> dict               kind="bot": which bot is this token? Returns
                                                    {"ok", "username", "bot_name", ...} or
                                                    {"ok": False, "error"}.
    Transport: class                                kind="bot": the long-polling class (the
                                                    TelegramBot contract)
    tai_khoan() -> list[dict]                       kind="account": the accounts it has (id,
                                                    label, theo_doi, lan_cuoi, loi, so_tin)
    bat(account_id, on) -> dict                     kind="account": inbox recording on/off
    async gui(tk: dict, chat_id, text, chat_type)   send ONE text message from account `tk`;
                                                    returns (ok, error). Having it gives the
                                                    "reply from Naota" capability.

The three channel KINDS differ in where accounts come from, not in how they look:
    bot      an account is a bot TOKEN (Telegram Bot API, Zalo Bot API), stored in
             `channel_accounts` and long-polled through `Transport`.
    account  an account is a sign-in that already exists elsewhere (personal Zalo through MCP);
             the module lists them with `tai_khoan()` and has a recording switch.
    webhook  the platform CALLS Naota (reserved, unused). WhatsApp, Messenger and Zalo OA also
             receive by webhook but declare kind "bot": their account is still a stored token, and
             the module adds `WEBHOOK_PATH` so the add-account form shows the address to paste.

Adding a channel = one file here + one line in `_MODULES` + one logo in icons.js. Nothing else.

Store pack channels: a pack lists `provides.channels: [channels/<name>.py]` in its manifest and
follows the same contract, so `_MODULES` stays as it is. They load after the core channels, only
from an ENABLED pack whose code passed the install gate (`packs.code_allowed`), and never replace
an existing channel id: on any problem the channel is MISSING, never half loaded.

Optional module attributes:
    GENERATED_KEY = True            the secret is a key Naota generates on Save and shows once (no
                                    pasted token); the module has `new_key()`, `key_meta(raw)`,
                                    `default_settings()` (internal API channel)
    PERMISSION_CEILING = "<level>"  the highest Chatbot permission level a turn may run at;
                                    `chatbot_runtime` refuses anything above it
    clean_settings(data), account_settings_spec()   numeric settings on the account form
    MAX_ACCOUNTS_PER_BOT = <n>      accounts of this channel one bot may serve (default 20, see
                                    `max_accounts_per_bot`)
    TOKEN_FORM = {...}              the account form as declared fields instead of one token box
                                    (see `_token_form`)
    NETWORKS = ("<network>", ...)   social networks a CORE channel answers (default: its `logo`);
                                    a pack channel that reaches one again is warned, see
                                    `covered_networks`

A pack channel may set `SPEC.logo_svg`, its own logo as the inner SVG of a 24x24 viewBox, cut
down to plain drawing elements (`_clean_svg`), so icons.js never has to know it.

    NETWORK_LOGOS = {"<network>": {"nhan": "Shopee", "mau": "#EE4D2D", "logo_svg": "<inner SVG>"}}
                                    how the inbox draws networks icons.js does not know (Shopee,
                                    Lazada, TikTok Shop... through a bridging pack): a chat's logo
                                    and chip, the Network filter. Logos are filtered like
                                    `SPEC.logo_svg`; a refused logo keeps its name. A network
                                    icons.js already draws keeps its own logo and name, so a pack
                                    can never repaint a core network.

Renaming a chat from the inbox:
    RENAMES = {"group": "title", "private": "alias"}   what the platform lets Naota rename and
                                    how: "title" is the chat's own name, the same for everyone (a
                                    Zalo or Telegram group); "alias" is the account's private
                                    nickname for a person (a Zalo friend alias)
    async rename(tk, chat_id, name, chat_type) -> (ok, error)
    A chat type missing from RENAMES (or no `rename`) is renamed in Naota only. Either way the
    platform's own name comes back by itself: a message carrying a name the platform never sent
    before renames the chat (`conversations`).
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import importlib.util
import re
import sys

KIND = ('bot', 'account', 'webhook')

# Capabilities the core and the UI ask about; a key a spec leaves out is False.
DEFAULT_CAPABILITIES = {
    'nhom': False,  # a bot can sit in a group
    'gui_chu': False,  # can send text out
    'gui_file': False,  # can send images or documents out
    'tra_loi_tu_naota': False,  # the owner answers straight from the inbox (needs `gui`)
    'bot': False,  # a dedicated Bot can be attached
    'ghi_theo_cong_tac': False,  # recorded into the inbox while the owner has it ON (kind account)
    'nhap_lich_su': False,  # old messages can be imported on request (needs `nhap_lich_su`)
}


@dataclasses.dataclass
class KenhSpec:
    id: str  # store id: telegram | zalo | zalo_personal | ...
    nhan: str  # display name: "Telegram", "Zalo Bot", "Zalo cá nhân"
    kind: str  # bot | account | webhook
    logo: str = ''  # logo key in icons.js (Icons.kenh): "telegram", "zalo"
    mau: str = ''  # brand colour for the UI chip
    lay_token: str = ''  # kind=bot: one sentence on where to get the token
    nang_luc: dict[str, bool] = dataclasses.field(default_factory=dict)
    # One line for the channel picker: who can message, and what this channel CANNOT do.
    tom_tat: str = ''
    # Whether the platform's account name carries an "@" (Telegram yes, Zalo no).
    tien_to_ten: str = ''
    # English for the shown texts (`nhan`, `lay_token`, `tom_tat`). Missing ones fall back to
    # `_ENGLISH_TEXT` by id, then to the Vietnamese.
    en: dict[str, str] = dataclasses.field(default_factory=dict)
    # Id of the Store pack that added the channel ("" for a core channel).
    pack: str = ''
    # Logo of a channel icons.js does not know (pack channels): inner SVG of a 24x24 viewBox.
    logo_svg: str = ''

    def nl(self, capability: str) -> bool:
        fallback = DEFAULT_CAPABILITIES.get(capability, False)
        return bool(self.nang_luc.get(capability, fallback))


# Registry order is the order on screen. No channel is the "main" one: Zalo comes first because
# Vietnamese customers use it most, not because the code favours it.
_MODULES = (
    'channels.zalo_bot',
    'channels.zalo_personal',
    'channels.zalo_oa',
    'channels.messenger',
    'channels.threads',
    'channels.telegram',
    'channels.slack',
    'channels.whatsapp',
    'channels.wechat',
    'channels.lark',
    'channels.api',
)

# English for the built-in channels, kept in one place so changing a shown text is one edit. A
# new channel can declare its own `en=` in SPEC instead.
_ENGLISH_TEXT: dict[str, dict[str, str]] = {
    'telegram': {
        'lay_token': 'Message @BotFather on Telegram, type /newbot and follow the steps.',
        'tom_tat': 'Can join groups and send images and documents. Less common in Vietnam.',
    },
    'zalo': {
        'lay_token': (
            'Open the Zalo app, find the Official Account "Zalo Bot Manager" and choose Create '
            'bot. The bot name must start with "Bot". The token is sent to you as a Zalo message.'
        ),
        'tom_tat': (
            'Vietnamese customers already have it on their phones. Private chats only, cannot '
            'send documents yet.'
        ),
    },
    'zalo_personal': {
        'nhan': 'Personal Zalo',
        'tom_tat': (
            'Your own Zalo account. When a bot is on duty it replies in private chats and allowed '
            'groups, under your name.'
        ),
    },
}

_registry: dict[str, KenhSpec] | None = None
_registry_signature: str | None = None
_loaded_modules: dict[str, object] = {}


def _channel_key(channel) -> str:
    return str(channel or '').strip().lower()


def _import_channel(name: str, pack_id: str):
    if pack_id:
        return _load_pack_module(name, pack_id)
    return importlib.import_module(name)


def _derive_capabilities(spec: KenhSpec, mod) -> dict:
    """The declared capabilities plus the ones the module itself proves (a function or class it
    really has), never taken on the spec's word."""
    capabilities = dict(DEFAULT_CAPABILITIES)
    capabilities.update(spec.nang_luc or {})

    def has(name):
        return callable(getattr(mod, name, None))

    capabilities['tra_loi_tu_naota'] = bool(capabilities.get('gui_chu')) and has('gui')
    # Any channel with a transport can take a bot, kind "account" included (personal Zalo has no
    # token, but messages arrive through its own reader and the bot answers with `gui`). The
    # kinds differ only in where accounts come from, see `bot_token_ids`.
    has_transport = getattr(mod, 'Transport', None) is not None
    capabilities['bot'] = spec.kind in ('bot', 'account') and has_transport
    capabilities['ghi_theo_cong_tac'] = spec.kind == 'account' and has('bat')
    capabilities['nhap_lich_su'] = has('nhap_lich_su')
    return capabilities


def _admit(name: str, pack_id: str, mod, registry: dict) -> KenhSpec | None:
    """The module's SPEC ready for the registry, or None (reported) when it cannot be used."""
    declared = getattr(mod, 'SPEC', None)
    usable = isinstance(declared, KenhSpec) and declared.kind in KIND and bool(declared.id)
    if not usable:
        print(f'[channels] {name} không có SPEC hợp lệ, bỏ qua', file=sys.stderr)
        return None
    if pack_id and declared.id in registry:
        print(
            f"[channels] pack {pack_id}: channel '{declared.id}' already exists, skipped",
            file=sys.stderr,
        )
        return None
    if pack_id:
        declared.pack = pack_id
        declared.logo_svg = _clean_svg(declared.logo_svg)
    declared.nang_luc = _derive_capabilities(declared, mod)
    declared.logo = declared.logo or declared.id
    return declared


def _nap() -> dict[str, KenhSpec]:
    """The registry, rebuilt whenever the set of packs changed since the last build."""
    global _registry, _registry_signature
    signature = _packs_signature()
    if _registry is not None and _registry_signature == signature:
        return _registry
    _registry_signature = signature
    built: dict[str, KenhSpec] = {}
    modules: dict = {}
    sources = [(name, '') for name in _MODULES]
    sources.extend(_pack_channel_files())
    for name, pack_id in sources:
        try:
            mod = _import_channel(name, pack_id)
        except Exception as exc:  # one broken channel must never take the registry down
            print(f'[channels] không nạp được {name}: {type(exc).__name__}: {exc}', file=sys.stderr)
            continue
        spec = _admit(name, pack_id, mod, built)
        if spec is not None:
            built[spec.id] = spec
            modules[spec.id] = mod
    # Replace both together, so a channel of a pack just removed cannot linger.
    _loaded_modules.clear()
    _loaded_modules.update(modules)
    _registry = built
    return built


def _packs_module():
    return importlib.import_module('packs')


def _packs_signature() -> str:
    """Changes whenever a pack is installed, removed or switched; "" when packs cannot load."""
    with contextlib.suppress(Exception):
        return str(_packs_module().signature())
    return ''


def _pack_channel_files() -> list[tuple[str, str]]:
    """[(file path, pack id)] for every pack channel allowed to run. Never raises."""
    try:
        packs = _packs_module()
        allowed = []
        for pack_id, path in packs.channel_files():
            ok, reason = packs.code_allowed(pack_id)
            if ok:
                allowed.append((str(path), pack_id))
            else:
                print(
                    f'[channels] pack {pack_id}: channel {path.name} not loaded: {reason}',
                    file=sys.stderr,
                )
        return allowed
    except Exception as exc:  # noqa: BLE001
        print(
            f'[channels] could not read pack channels: {type(exc).__name__}: {exc}',
            file=sys.stderr,
        )
        return []


def _load_pack_module(path: str, pack_id: str):
    """Import one pack channel file as `channels._pack_<pack>_<name>`; the stable name lets a
    reload replace it."""
    from pathlib import Path

    safe_pack = re.sub(r'[^a-z0-9_]', '_', pack_id)
    module_name = f'channels._pack_{safe_pack}_{Path(path).stem}'
    found = importlib.util.spec_from_file_location(module_name, path)
    if found is None or found.loader is None:
        raise ImportError(f'no loader for {path}')
    loaded = importlib.util.module_from_spec(found)
    sys.modules[module_name] = loaded
    try:
        found.loader.exec_module(loaded)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return loaded


def reload_registry():
    """Drop the registry so the next read builds it again (a pack was installed, removed or
    switched)."""
    global _registry, _registry_signature
    _registry = None
    _registry_signature = None
    _loaded_modules.clear()


# What `SPEC.logo_svg` may contain. The logo goes into the page as markup, so anything beyond
# plain drawing (script, foreignObject, event handlers, links, external references, style) is
# refused and the WHOLE logo dropped rather than repaired: a pack channel without a logo still
# reads fine beside its name.
_SVG_NS = 'http://www.w3.org/2000/svg'
_SVG_TAGS = frozenset(
    'g path rect circle ellipse line polyline polygon defs lineargradient radialgradient stop '
    'title'.split()
)
_SVG_ATTRS = frozenset(
    'd x y x1 y1 x2 y2 cx cy r rx ry width height points fill fill-rule clip-rule fill-opacity '
    'stroke stroke-width stroke-linecap stroke-linejoin stroke-opacity opacity transform id '
    'offset stop-color stop-opacity gradientunits gradienttransform'.split()
)
_SVG_BAD_VALUE = re.compile(r'url\(\s*(?!#)|javascript:|data:|expression|[<>]', re.I)
_MAX_SVG_CHARS = 8000


def _local_name(qualified: str) -> str:
    return qualified.split('}')[-1].lower()


def _svg_element_ok(element) -> bool:
    if _local_name(element.tag) not in _SVG_TAGS:
        return False
    return all(
        _local_name(name) in _SVG_ATTRS and not _SVG_BAD_VALUE.search(str(value))
        for name, value in element.attrib.items()
    )


def _clean_svg(svg: str | None) -> str:
    markup = str(svg or '').strip()
    if not markup or len(markup) > _MAX_SVG_CHARS:
        return ''
    from xml.etree import ElementTree

    try:
        wrapper = ElementTree.fromstring(f'<svg xmlns="{_SVG_NS}">{markup}</svg>')
    except ElementTree.ParseError:
        return ''
    if not all(_svg_element_ok(node) for node in wrapper.iter() if node is not wrapper):
        return ''
    ElementTree.register_namespace('', _SVG_NS)
    inner = ''.join(ElementTree.tostring(child, encoding='unicode') for child in wrapper)
    return inner.replace(f' xmlns="{_SVG_NS}"', '')


# Each distinct logo is cleaned once: the channel list goes out on every inbox refresh.
_clean_svg_cached = functools.lru_cache(maxsize=256)(_clean_svg)

_NETWORK = re.compile(r'^[a-z][a-z0-9_]{0,29}$')


def channel_networks(channel_id: str | None) -> list[str]:
    """The networks one channel answers: its module's `NETWORKS`, else its logo id."""
    found = spec(channel_id)
    if not found:
        return []
    declared = getattr(_loaded_modules.get(found.id), 'NETWORKS', None)
    if declared is None:
        declared = (found.logo or found.id,)
    names = (str(item or '').strip().lower() for item in declared)
    return [name for name in names if _NETWORK.match(name)]


def covered_networks() -> dict[str, str]:
    """{network: core channel id} for every network a CORE channel already answers (Messenger:
    facebook, instagram).

    A pack channel bridging many networks could reach one of them again, so the same customer
    would arrive twice and might be answered twice in the shop's name. The account form warns
    about it and the account routes refuse the pick without an explicit acknowledgement."""
    covered: dict[str, str] = {}
    for entry in danh_sach():
        if entry.pack:
            continue
        for network in channel_networks(entry.id):
            covered.setdefault(network, entry.id)
    return covered


def clean_network(v: object) -> str:
    candidate = str(v or '').strip().lower()
    return candidate if _NETWORK.match(candidate) else ''


def danh_sach() -> list[KenhSpec]:
    return [*_nap().values()]


def ids() -> tuple[str, ...]:
    return tuple(_nap())


def spec(kenh: str | None) -> KenhSpec | None:
    return _nap().get(_channel_key(kenh))


def module(kenh: str | None):
    _nap()
    return _loaded_modules.get(_channel_key(kenh))


def bot_ids() -> tuple[str, ...]:
    """Channels that can take a dedicated Bot (they have a Transport), in registry order."""
    return tuple(channel_id for channel_id, entry in _nap().items() if entry.nl('bot'))


def bot_token_ids() -> tuple[str, ...]:
    """Channels that take a bot AND whose accounts are tokens in the account store (Telegram,
    Zalo Bot).

    Differs from `bot_ids` by exactly personal Zalo, whose accounts are Connections-page sign-ins
    with no token to create or store, so every "create a token account" path uses this list.
    """
    return tuple(
        channel_id
        for channel_id, entry in _nap().items()
        if entry.nl('bot') and entry.kind == 'bot'
    )


# Accounts of ONE channel a bot may serve when the module does not say. A channel that polls or
# keeps a session per account (personal Zalo, Telegram, Zalo Bot) pays for each account the whole
# time the bot runs, so it keeps this cap; a webhook channel (Messenger, where the platform pushes
# to one route and nothing is held per Page) declares more with `MAX_ACCOUNTS_PER_BOT`, since a
# shop with 26 Fanpages wants one bot.
MAX_ACCOUNTS_PER_BOT_DEFAULT = 20


def max_accounts_per_bot(kenh: str | None) -> int:
    """The module's `MAX_ACCOUNTS_PER_BOT` for channel `kenh`, else 20."""
    try:
        declared = int(getattr(module(kenh), 'MAX_ACCOUNTS_PER_BOT', 0) or 0)
    except (TypeError, ValueError):
        declared = 0
    return declared if declared > 0 else MAX_ACCOUNTS_PER_BOT_DEFAULT


def nhan(kenh: str | None) -> str:
    found = spec(kenh)
    return found.nhan if found else str(kenh or '')


def logo(kenh: str | None) -> str:
    found = spec(kenh)
    return found.logo if found else ''


def nhan_theo_id() -> dict[str, str]:
    return {channel_id: entry.nhan for channel_id, entry in _nap().items()}


def _shown_text(entry: KenhSpec, attribute: str) -> str:
    """A spec text in the UI language; for screens only, never for prompts."""
    vietnamese = str(getattr(entry, attribute, '') or '')
    if not vietnamese:
        return ''
    english = (
        (entry.en or {}).get(attribute)
        or (_ENGLISH_TEXT.get(entry.id) or {}).get(attribute)
        or vietnamese
    )
    return _bilingual(vietnamese, english)


def nhan_giao_dien(kenh: str | None) -> str:
    """The channel name to SHOW on screen (UI language). Prompts keep using `nhan`."""
    found = spec(kenh)
    return _shown_text(found, 'nhan') if found else str(kenh or '')


def _ui_entry(entry: KenhSpec) -> dict:
    mod = _loaded_modules.get(entry.id)
    return {
        'id': entry.id,
        'nhan': _shown_text(entry, 'nhan'),
        'kind': entry.kind,
        'logo': entry.logo,
        'mau': entry.mau,
        'pack': entry.pack,
        # A pack channel draws its own logo (icons.js does not know it), see Icons.learnChannels.
        'logo_svg': entry.logo_svg,
        # Networks a core channel answers; the form warns before a pack channel answers one again.
        'networks': [] if entry.pack else channel_networks(entry.id),
        'lay_token': _shown_text(entry, 'lay_token'),
        'tom_tat': _shown_text(entry, 'tom_tat'),
        'tien_to_ten': entry.tien_to_ten,
        'nang_luc': dict(entry.nang_luc),
        # Two older flags the Chatbot UI still reads. `co_nhom` is the BOT form's question, can a
        # bot sit in a group: personal Zalo counts (it answers in allowed groups), Zalo Bot has no
        # `nhom`.
        'co_nhom': entry.nl('nhom') and entry.nl('bot'),
        'gui_tai_lieu': entry.nl('gui_file'),
        # Webhook channels (Messenger): the add-account form asks GET /channels/webhook-info for
        # the address and verify code to paste on the platform.
        'webhook': str(getattr(mod, 'WEBHOOK_PATH', '') or ''),
        # Step-by-step guide {"vi": "<file in docs/>", "en": "<file in docs/en/>"}, linked next to
        # the token hint; no guide, no link.
        'huong_dan': dict(getattr(mod, 'GUIDE', None) or {}),
        # The channel has its own card on the Connections page (Messenger).
        'the_ket_noi': bool(getattr(mod, 'CONNECT_CARD', False)),
        # Naota makes the key and shows it once (internal API): no token box, a Rotate button.
        'khoa_tu_sinh': bool(getattr(mod, 'GENERATED_KEY', False)),
        'tran_muc_quyen': str(getattr(mod, 'PERMISSION_CEILING', '') or ''),
        'cai_dat_tk': _account_settings(mod),
        # Declared credential form (pack channels), drawn instead of one token box.
        'token_form': _token_form(mod),
        # Logos and names of the networks this channel reaches, see Icons.learnChannels.
        'network_logos': _network_logos(mod),
    }


def cho_giao_dien() -> list[dict]:
    """What the UI needs to draw the channel picker, chips and add-account form, guessing nothing."""
    return [_ui_entry(entry) for entry in danh_sach()]


_HEX_COLOR = re.compile(r'^#[0-9A-Fa-f]{3,8}$')
MAX_NETWORK_LOGOS = 40


def _module_label(m) -> str:
    return getattr(m, '__name__', m)


def _guarded(what: str, m: object, build, fallback):
    """`build()`, or `fallback` (reported) when it raises: one broken declaration in a channel
    module must never take the whole channel list down."""
    try:
        return build()
    except Exception as exc:  # noqa: BLE001
        print(
            f'[channels] {what} of {_module_label(m)}: {type(exc).__name__}: {exc}',
            file=sys.stderr,
        )
        return fallback


def _network_logos(m: object) -> list[dict]:
    """A module's `NETWORK_LOGOS` as [{"id", "nhan", "mau", "logo_svg"}], cleaned per entry: a bad
    network id, or an entry with neither a name nor a usable logo, is dropped; a refused logo
    keeps the name."""
    table = getattr(m, 'NETWORK_LOGOS', None)
    if not isinstance(table, dict):
        return []

    def build():
        pairs = list(table.items())[:MAX_NETWORK_LOGOS]
        drawn = (_network_logo(raw_network, entry) for raw_network, entry in pairs)
        return [item for item in drawn if item]

    return _guarded('network logos', m, build, [])


def _network_logo(raw_network, entry) -> dict | None:
    network = clean_network(raw_network)
    if not network or not isinstance(entry, dict):
        return None
    label = _form_text(entry.get('nhan'), 40).strip()
    svg = _clean_svg_cached(str(entry.get('logo_svg') or ''))
    if not (label or svg):
        return None
    colour = str(entry.get('mau') or '')
    return {
        'id': network,
        'nhan': label or network,
        'mau': colour if _HEX_COLOR.match(colour) else '',
        'logo_svg': svg,
    }


# `TOKEN_FORM` (optional): the account form as DATA, so a channel with a structured credential
# (several ids, a connection to pick, accounts to list) needs no code in conversations.js and a
# pack ships no dashboard JS. The dashboard joins the fields into one JSON object and posts it as
# the token, which `prepare_token` / `verify_token` read as usual. Anything outside this shape is
# dropped, field by field:
#
#   {"fields": [{"key": "account_id", "type": "text" | "password" | "select",
#                "label": str | {"vi","en"}, "hint": ..., "required": bool,
#                "required_unless": "<other key>", "hidden_when": "<other key>",
#                "send": bool (default True), "initial": "external_id" | "meta.<key>",
#                "generate": bool (text/password: Generate + Copy, a random 64-hex secret),
#                "options": {"url": "/ext/<slug>/<path>", "list": "<array key>",
#                            "value": "<item key>", "label": "@{username} ({platform})",
#                            "empty": label, "from": ["<keys>"], "fill": {"<field>": "<item key>"},
#                            "button": label, "auto_single": bool, "network": "<item key>",
#                            "open_connections": bool}}],
#    "webhook_params": {"<query param>": "<field key>"}}
#
# `webhook_params` ends up in a GET query string (logs, browser history), so it may only name a
# NON-secret field: password fields, generated secrets and credential-like keys (`_SECRET_KEY`)
# are dropped.
#
# A select with `options.from` POSTs those fields as a form body (a typed key never lands in a
# URL); without it, a GET. Option URLs must stay under /ext/ (plugin routes), so a declared form
# can never call a core route. `options.network` names the item key holding its social network:
# an item on a network a core channel already answers (`covered_networks`) is never picked
# automatically and needs an acknowledgement when picked. `options.open_connections`: the select
# lists accounts already connected on the Connections page (a QR sign-in, a saved API key), so the
# dashboard adds an Open Connections button, like the personal Zalo card: the owner fixes the
# connection there instead of pasting its secret again.
_FORM_KEY = re.compile(r'^[a-z][a-z0-9_]{0,39}$')
_FORM_URL = re.compile(r'^/ext/[a-z0-9][a-z0-9._-]{0,63}(/[A-Za-z0-9._-]+){1,4}$')
_FORM_TYPES = ('text', 'password', 'select')
_SECRET_KEY = re.compile(r'(secret|password|passwd|token|api_?key|private|credential)')
_MAX_FORM_FIELDS = 12


def _form_text(v: object, limit: int = 300) -> str:
    """A declared label: plain text, or {"vi", "en"} shown in the UI language; cut to `limit`."""
    value = v
    if isinstance(value, dict):
        vi_text, en_text = str(value.get('vi') or ''), str(value.get('en') or '')
        value = _bilingual(vi_text or en_text, en_text or vi_text) if (vi_text or en_text) else ''
    return value[:limit] if isinstance(value, str) else ''


def _form_key(v: object) -> str:
    candidate = str(v or '')
    return candidate if _FORM_KEY.match(candidate) else ''


def _select_options(declared: dict):
    """The cleaned `options` of a select field, or None when its URL is not allowed."""
    url = str(declared.get('url') or '')
    if not _FORM_URL.match(url) or any(part in ('.', '..') for part in url.split('/')):
        return None
    value_key = _form_key(declared.get('value')) or 'id'
    sources = [key for key in (declared.get('from') or []) if _form_key(key)]
    fill = declared.get('fill') or {}
    return {
        'url': url,
        'list': _form_key(declared.get('list')) or 'items',
        'value': value_key,
        'label': str(declared.get('label') or '{' + value_key + '}')[:80],
        'empty': _form_text(declared.get('empty'), 120),
        'from': sources[:4],
        'fill': {key: item for key, item in fill.items() if _form_key(key) and _form_key(item)},
        'button': _form_text(declared.get('button'), 60),
        'auto_single': bool(declared.get('auto_single')),
        'network': _form_key(declared.get('network')),
        'open_connections': declared.get('open_connections') is True,
    }


def _form_field(raw):
    """One cleaned form field, or None when it is malformed or not allowed."""
    if not isinstance(raw, dict) or not _form_key(raw.get('key')):
        return None
    kind = raw.get('type')
    if kind not in _FORM_TYPES:
        return None
    key = raw['key']
    cleaned = {
        'key': key,
        'type': kind,
        'label': _form_text(raw.get('label'), 120) or key,
        'hint': _form_text(raw.get('hint')),
        'required': bool(raw.get('required')),
        'send': raw.get('send', True) is not False,
    }
    if kind in ('text', 'password') and raw.get('generate') is True:
        cleaned['generate'] = True  # the dashboard adds Generate + Copy (random 256-bit hex)
    for link in ('required_unless', 'hidden_when'):
        if _form_key(raw.get(link)):
            cleaned[link] = raw[link]
    initial = str(raw.get('initial') or '')
    if initial == 'external_id' or (initial.startswith('meta.') and _form_key(initial[5:])):
        cleaned['initial'] = initial
    if kind == 'select':
        declared = raw.get('options') if isinstance(raw.get('options'), dict) else {}
        options = _select_options(declared)
        if options is None:
            return None
        cleaned['options'] = options
    return cleaned


def _url_safe(field_spec: dict) -> bool:
    """A field that may appear in a URL: never a password, a generated secret or a key that reads
    like a credential."""
    if field_spec['type'] == 'password' or field_spec.get('generate'):
        return False
    return not _SECRET_KEY.search(field_spec['key'])


def _token_form(m: object) -> dict:
    declared = getattr(m, 'TOKEN_FORM', None)
    if not isinstance(declared, dict) or not isinstance(declared.get('fields'), list):
        return {}

    def build():
        cleaned = (_form_field(raw) for raw in declared['fields'][:_MAX_FORM_FIELDS])
        kept = [item for item in cleaned if item is not None]
        if not kept:
            return {}
        public = {item['key'] for item in kept if _url_safe(item)}
        params = declared.get('webhook_params')
        if not isinstance(params, dict):
            params = {}
        query = {param: key for param, key in params.items() if _form_key(param) and key in public}
        return {'fields': kept, 'webhook_params': query}

    return _guarded('token form', m, build, {})


def _account_settings(m: object) -> list[dict]:
    describe = getattr(m, 'account_settings_spec', None)
    if not callable(describe):
        return []
    return _guarded('account settings', m, lambda: list(describe()), [])


def _succeeded(outcome) -> bool:
    return bool(outcome and outcome[0])


def _bilingual(vietnamese: str, english: str) -> str:
    import localefmt  # lazy: the registry loads early and must not pull settings on import

    return localefmt.chu(vietnamese, english)


async def _platform_call(action, *args, **kwargs):
    """Await one channel module call; an exception becomes (False, "<type>: <message>")."""
    try:
        return await action(*args, **kwargs)
    except Exception as exc:
        return False, f'{type(exc).__name__}: {exc}'


async def gui(kenh: str, tk: dict, chat_id: str, text: str, chat_type: str = 'private', **extra):
    """Send one text message through a channel. Returns (ok, error); a channel without the
    capability gives (False, reason).

    `extra` (today only personal Zalo's `mention`) goes to the channel untouched; callers leave it
    out for a channel that does not take it."""
    entry, mod = spec(kenh), module(kenh)
    if not entry or not mod:
        return False, f"kênh '{kenh}' không có trong sổ đăng ký"
    if not entry.nl('tra_loi_tu_naota'):
        return False, f'{entry.nhan} chưa gửi được tin từ Naota'
    body = str(text or '')
    outcome = await _platform_call(mod.gui, tk, str(chat_id), body, chat_type or 'private', **extra)
    if _succeeded(outcome):
        _delivered(chat_id, texts=[body])
    return outcome


def can_send_file(channel: str | None) -> bool:
    """True when `send_file` can carry an image or file here: the `gui_file` capability AND a
    module `send_file`. Checked before anything is stored or sent (inbox route, `inbox_reply`)."""
    entry = spec(channel)
    if not entry or not entry.nl('gui_file'):
        return False
    return hasattr(module(channel), 'send_file')


async def send_file(
    kenh: str, tk: dict, chat_id: str, path: str, caption: str = '', chat_type: str = 'private'
):
    """Send one image or file through a channel (the inbox's + button). Returns (ok, error).

    Needs the `gui_file` capability AND a module `send_file(tk, chat_id, path, caption, chat_type)`."""
    entry, mod = spec(kenh), module(kenh)
    if not entry or not mod:
        return False, _bilingual(
            f"kênh '{kenh}' không có trong sổ đăng ký", f"channel '{kenh}' is not in the registry"
        )
    if not can_send_file(kenh):
        return False, _bilingual(
            f'{entry.nhan} chưa gửi được ảnh hay file từ Naota',
            f'{entry.nhan} cannot send images or files from Naota yet',
        )
    target, note = str(path), str(caption or '')
    outcome = await _platform_call(
        mod.send_file, tk, str(chat_id), target, note, chat_type or 'private'
    )
    if _succeeded(outcome):
        _delivered(chat_id, files=[target])
    return outcome


def rename_kind(channel: str | None, chat_type: str | None) -> str:
    """How a chat of this type is renamed on its platform: "title", "alias", or "" (Naota only)."""
    mod = module(channel)
    if not mod or not callable(getattr(mod, 'rename', None)):
        return ''
    allowed = getattr(mod, 'RENAMES', None) or {}
    if not isinstance(allowed, dict):
        return ''
    side = 'group' if str(chat_type or '') == 'group' else 'private'
    return str(allowed.get(side) or '')


async def rename(kenh: str, tk: dict, chat_id: str, name: str, chat_type: str = 'private'):
    """Rename a chat on its platform. Returns (ok, error); (False, reason) when the channel
    cannot."""
    if not rename_kind(kenh, chat_type):
        return False, _bilingual(
            'kênh này không cho đổi tên qua Naota',
            'this channel does not allow renaming from Naota',
        )
    renamer = module(kenh).rename
    outcome = await _platform_call(renamer, tk, str(chat_id), str(name), chat_type or 'private')
    if isinstance(outcome, tuple) and len(outcome) == 2:
        return outcome
    return False, 'bad reply'


def _delivered(chat_id: object, files: tuple | list = (), texts: tuple | list = ()):
    """Record what the inbox (or `inbox_reply` through it) just sent into a chat, so the end of a
    turn answering that chat does not send it again (`delivery_ledger.trim_reply`)."""
    # The message already went out; the record is a bonus, so a failure here is ignored.
    with contextlib.suppress(Exception):
        ledger = importlib.import_module('delivery_ledger')
        ledger.note(chat_id, files=files, texts=texts)


def reset_cho_test() -> None:
    """Tests only: rebuild the registry (after monkeypatching a channel module)."""
    global _registry
    _registry = None
    _loaded_modules.clear()
