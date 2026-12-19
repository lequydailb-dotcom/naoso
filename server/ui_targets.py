"""Sidebar page and group names, and how SPOKEN words turn into the ids the dashboard knows.

Why this lives in its own module: page names are looked up on TWO paths, and only one of them
used to have the alias table.
  - The main brain calls the `naota_ui` tool (system/plugins/naota-ui/plugin.py), which looks
    names up.
  - The VOICE brain writes a `NAOTA_UI: open_page ...` line itself and main.py hands it straight
    to the dashboard (the Voice V2 shortcut). That path used to pass on whatever the model wrote,
    so whenever the model said "công cụ" or "kỹ năng" instead of the English id the dashboard
    answered "page does not exist".

The sidebar is in Vietnamese (Trợ lý, Kỹ năng, Quy trình, Công cụ), so the aliases must cover
EXACTLY the words people see and read aloud: seeing "Công cụ" and saying "mở trang công cụ" has
to land on the plugins page.

The tables below keep double quotes and their line layout on purpose: the dashboard tests read
this file as text and look for those exact pairs.
"""

from __future__ import annotations

import unicodedata

# fmt: off
# Valid pages = RAIL_ITEMS in dashboard/console.js and PAGES in dashboard/ui-actions.js, in that
# order. A new page goes into all three.
PAGES = (
    "home", "chat", "settings", "workspace", "teams", "skills",
    "chatbots", "conversations", "files", "terminal", "coding", "browser",
    "tasks", "webhooks", "learn", "office", "models", "channels", "mcp",
    "plugins", "packs", "logs", "account", "usage", "logins", "pet", "share",
)

# Words people say, mapped to a page id. Lookups fold text to plain ASCII first, so every key is
# written WITHOUT Vietnamese marks. Every Vietnamese label shown on the sidebar must be here.
# Grouped by the page they open.
ALIASES = {
    # Kanban and Scheduled merged into the Tasks page ("Nhiệm vụ"); their old ids stay as words.
    "viec": "tasks", "cong viec": "tasks", "bang viec": "tasks", "task": "tasks",
    "tasks": "tasks", "nhiem vu": "tasks", "kanban": "tasks", "selfimprove": "tasks",
    "lap lai": "tasks", "thoi quen": "tasks", "tu hoc": "tasks", "self improve": "tasks",
    "viec dinh ky": "tasks", "nhac hen": "tasks",
    "tep": "files", "tep tin": "files", "file": "files", "thu muc": "files",
    "brain": "files", "tai lieu": "files",
    "cai dat": "settings", "setting": "settings", "thiet lap": "settings",
    "mo hinh": "models", "model": "models", "bo nao": "models", "engine": "models",
    "models ai": "models",
    "ket noi": "mcp", "nguon": "mcp", "connect": "mcp", "nguon du lieu": "mcp",
    "goi": "packs", "kho": "packs", "store": "packs", "pack": "packs",
    "naota store": "packs", "cho ung dung": "packs",
    "kenh": "channels", "telegram": "channels", "zalo": "channels",
    "kenh cua toi": "channels",
    "muc dung": "usage", "token": "usage", "chi phi": "usage",
    # A bare "hoi thoai" stays the chat page (people are used to it); the customer inbox needs
    # "khách" or "hộp thư" in the phrase (see conversations below).
    "tro chuyen": "chat", "hoi thoai": "chat",
    "trang chu": "home", "naota": "home", "do thi": "home", "graph": "home",
    "khoang nao": "home", "do thi tri thuc": "home", "so do": "home",
    "linh vat": "pet", "mascot": "pet", "con pet": "pet", "pet": "pet", "thu cung": "pet",
    "chia se": "share", "share": "share", "link chia se": "share", "duong link": "share",
    "shared links": "share", "quan ly chia se": "share",
    "hoc": "learn", "ghi nho": "learn",
    "webhook": "webhooks", "webhooks": "webhooks", "hook": "webhooks",
    "tich hop": "webhooks", "integration": "webhooks", "integrations": "webhooks",
    "token api": "webhooks", "api token": "webhooks", "api": "webhooks",
    "van phong": "office", "office": "office", "phong ban": "office", "nhan su so": "office",
    "kho dang nhap": "logins", "dang nhap": "logins", "cookie": "logins", "cookies": "logins",
    "logins": "logins", "login vault": "logins", "tai khoan dang nhap": "logins",
    "phien dang nhap": "logins",
    "trinh duyet": "browser", "browser": "browser", "chrome": "browser",
    "chromium": "browser", "duyet web": "browser", "luot web": "browser",
    # A bare "code" KEEPS its old meaning, Terminal: people typed it daily long before the coding
    # page existed, and moving a word in use takes it away from them.
    "code": "terminal", "ma": "terminal",
    "coding": "coding", "lap trinh": "coding", "sua code": "coding", "repo": "coding",
    "nhat ky": "logs", "log": "logs", "cap nhat": "logs", "phien ban": "logs",
    "tai khoan": "account",
    # Assistants and Workflows merged into one page (Cộng sự); the earlier labels and the old
    # plural ids ("agents", "workflows") from older prompts and bookmarks still open it.
    "quy trinh": "workspace", "workflow": "workspace", "agent": "workspace",
    "tro ly": "workspace", "tro ly rieng": "workspace", "vai": "workspace",
    "cong su": "workspace", "workspace": "workspace", "tro ly va quy trinh": "workspace",
    "agents": "workspace", "workflows": "workspace",
    "ky nang": "skills", "skill": "skills",
    "chatbot": "chatbots", "bot": "chatbots", "bot tra loi khach": "chatbots",
    "tra loi khach": "chatbots", "tao chatbot": "chatbots",
    "cong cu": "plugins", "plugin": "plugins", "tien ich": "plugins",
    # The customer inbox (Chatbot V2). The sidebar calls the page "Chatbot" with tabs Hòm thư bot
    # / Kênh của bot (formerly Tài khoản bot, kept so familiar commands still work) / Tạo chatbot.
    "hoi thoai khach": "conversations", "hop thu khach": "conversations",
    "tin nhan khach": "conversations", "conversations": "conversations",
    "inbox khach": "conversations", "hop thu hoi thoai": "conversations",
    "khach nhan": "conversations",
    "hom thu bot": "conversations", "tai khoan bot": "conversations",
    "kenh cua bot": "conversations", "kenh bot": "conversations",
    # The team chat page, "Nhóm" on the sidebar. A bare "nhom" is NOT here (see _WHOLE_PHRASE).
    "nhom chat": "teams", "team": "teams", "teams": "teams",
}

# Sidebar groups = RAIL_GROUPS in dashboard/console.js (`id` keys) and GROUPS in
# dashboard/ui-actions.js. Opening a GROUP is not opening a PAGE: people often want to unfold a
# collapsed section to see what is inside before picking anything.
GROUPS = ("bo_nao", "nang_luc", "viec", "ket_noi", "nang_cao", "he_thong")

GROUP_ALIASES = {
    # The "Trợ lý" group was folded into Bộ não; its old words point there so spoken commands
    # keep working.
    "tro ly": "bo_nao", "assistant": "bo_nao", "bo nao": "bo_nao",
    "second brain": "bo_nao", "brain": "bo_nao",
    # The "Code" group left the rail and Terminal moved to Advanced, so those words open
    # Advanced instead of failing.
    "code": "nang_cao", "lap trinh": "nang_cao", "nang cao": "nang_cao",
    "advanced": "nang_cao", "mo rong": "nang_cao",
    "nang luc": "nang_luc", "kha nang": "nang_luc", "capability": "nang_luc",
    "doi ngu": "nang_luc",
    "viec": "viec", "cong viec": "viec", "task": "viec",
    "ket noi": "ket_noi", "connect": "ket_noi", "ket noi va model": "ket_noi",
    "he thong": "he_thong", "system": "he_thong", "cai dat chung": "he_thong",
}

# Scroll scopes. "cuộn xuống" must scroll WHAT THE PERSON IS LOOKING AT; the command once always
# scrolled the chat, so on the Learning or Scheduled page the list stood still while the chat
# beside it jumped (BUG-001). The target now carries a scope:
#   top | bottom              - automatic: the open content page if there is one, else the chat
#   page_top | page_bottom    - force the content of the open page
#   chat_top | chat_bottom    - force the conversation pane
SCROLL_TARGETS = ("top", "bottom", "page_top", "page_bottom", "chat_top", "chat_bottom")
# fmt: on

# Aliases that match only when the WHOLE phrase (after stripping "mở", "trang"...) equals them,
# never as a sub-phrase. Matching "nhom" inside a phrase would capture every sentence about a
# sidebar group ("nhóm việc" -> Tasks, "nhóm code" -> Code) and break familiar commands.
_WHOLE_PHRASE = {'nhom': 'teams'}

# Lead-in words people put in front. Stripped REPEATEDLY: "mở trang kỹ năng" has two layers, and
# stripping only one left "trang ky nang", which a two-word alias never matched (old bug).
_PAGE_LEAD_INS = ('trang ', 'page ', 'mo ', 'open ', 'muc ', 'tab ', 'cho xem ', 'xem ', 'vao ')
_GROUP_LEAD_INS = (
    'nhom ',
    'group ',
    'muc ',
    'phan ',
    'mo ',
    'open ',
    'bung ',
    'cho xem ',
    'xem ',
)

_UP_WORDS = frozenset({'top', 'len', 'dau', 'tren', 'up', 'cung'})
_DOWN_WORDS = frozenset({'bottom', 'xuong', 'cuoi', 'duoi', 'down', 'het'})
# Words allowed alongside, so "scroll left" is still refused instead of quietly becoming
# "bottom".
_CHAT_WORDS = frozenset({'chat', 'hoi', 'thoai', 'tro', 'chuyen', 'tin', 'nhan'})
_PAGE_WORDS = frozenset(
    'page trang noi dung man hinh danh sach bang cua so pane khung list'.split()
)
_FILLER_WORDS = frozenset(
    (
        'cuon scroll keo cai nay do dang xem giup ho minh em anh chi ban di ve toi o cho phan '
        'muc luon chut ti mot chuc mai tiep them nua va roi'
    ).split()
)
_SCROLL_VOCABULARY = _UP_WORDS | _DOWN_WORDS | _CHAT_WORDS | _PAGE_WORDS | _FILLER_WORDS
# Phrases that name the SCOPE. Matched as phrases (not loose words) because "khung chat" and
# "khung nội dung" share "khung": splitting into words guesses wrong at once.
_CHAT_PHRASES = ('chat', 'hoi thoai', 'tro chuyen', 'tin nhan', 'cuoc noi chuyen')
_PAGE_PHRASES = (
    'trang',
    'page',
    'noi dung',
    'man hinh',
    'danh sach',
    'cua so',
    'pane',
    'bang',
    'list',
)
_CLOSE_WORDS = ('close', 'dong', 'thu', 'thu gon', 'gap')


def khong_dau(s: str) -> str:
    """Lowercase ASCII words: marks removed (đ -> d), punctuation turned into spaces."""
    lowered = str(s or '').strip().lower().replace('đ', 'd')
    decomposed = unicodedata.normalize('NFKD', lowered)
    kept = (
        char if char.isalnum() or char.isspace() else ' '
        for char in decomposed
        if not unicodedata.combining(char)
    )
    return ' '.join(''.join(kept).split())


def _strip_lead_ins(text: str, lead_ins) -> str:
    """Remove any of `lead_ins` from the front, again and again until none is left."""
    while True:
        prefix = next((lead for lead in lead_ins if text.startswith(lead)), None)
        if prefix is None:
            return text
        text = text[len(prefix) :].strip()


def _phrases_longest_first(words: list):
    """Every contiguous sub-phrase shorter than the whole, longest first, left to right."""
    for size in range(len(words) - 1, 0, -1):
        for start in range(len(words) - size + 1):
            yield ' '.join(words[start : start + size])


def _lookup(text: str, table: dict, valid) -> str:
    """Try the whole phrase first, then the longest sub-phrases ("trang viec kanban" -> "kanban")."""
    for phrase in (text, *_phrases_longest_first(text.split())):
        if phrase in valid:
            return phrase
        if phrase in table:
            return table[phrase]
    return ''


def resolve_page(target: str) -> str:
    """A valid page id, or ""."""
    spoken = _strip_lead_ins(khong_dau(target), _PAGE_LEAD_INS)
    exact = _WHOLE_PHRASE.get(spoken)
    if exact is not None:
        return exact
    return _lookup(spoken, ALIASES, PAGES)


def resolve_group(target: str) -> str:
    """A valid sidebar group id, or ""."""
    spoken = _strip_lead_ins(khong_dau(target), _GROUP_LEAD_INS)
    as_id = spoken.replace(' ', '_')
    if as_id in GROUPS:
        return as_id
    return _lookup(spoken, GROUP_ALIASES, GROUPS)


def scroll_hop_le(target: str) -> bool:
    """Accept only words ABOUT SCROLLING. Unknown words (left, right, 50%) are refused right here
    on the server."""
    words = khong_dau(target).split()
    return bool(words) and all(word in _SCROLL_VOCABULARY for word in words)


def resolve_scroll(target: str) -> str:
    """One of SCROLL_TARGETS, or "" when the phrase is not a scroll command."""
    folded = khong_dau(target)
    if not scroll_hop_le(folded):
        return ''
    words = set(folded.split())
    upward = bool(words & _UP_WORDS) and not words & _DOWN_WORDS
    direction = 'top' if upward else 'bottom'
    if any(phrase in folded for phrase in _CHAT_PHRASES):
        return f'chat_{direction}'
    if any(phrase in folded for phrase in _PAGE_PHRASES):
        return f'page_{direction}'
    return direction


def normalize_target(action: str, target: str) -> str:
    """Bring a target into the form the dashboard accepts (ui-actions.js takes canonical ids only)."""
    raw = str(target or '').strip()
    if action == 'open_page':
        return resolve_page(raw)
    if action == 'open_group':
        return resolve_group(raw)
    if action == 'scroll':
        return resolve_scroll(raw)
    if action == 'open_file':
        return raw.replace('\\', '/').lstrip('./')
    if action == 'sidebar':
        return 'close' if khong_dau(raw) in _CLOSE_WORDS else 'open'
    return raw
