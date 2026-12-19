"""Dedicated chatbots: each one does a single job and talks to customers on a messaging channel.

These records live in their own JSON file and not inside the Agent markdown, for three reasons:

  - An Agent file sits inside one brain (`<brain>/agents/<slug>.md`), yet a bot reads ITS OWN brain. A bot
    entry kept in the main brain would describe something that actually lives somewhere else.
  - Channel tokens are secrets. They cannot sit in a .md file the owner opens and edits in Obsidian.
  - A bot has a lifecycle (running, switched off, failing). A document has none.

A bot never copies its Agent. It only points at it by (brain, slug), so whatever the owner changes on the
Agents page reaches the bot too. Tokens themselves are held by `channel_accounts`; a bot keeps account ids.
The original design note is bot-chuyen-trach-spec.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from typing import Any

import brain_ident  # the same brain may be written several ways
import channel_accounts  # token accounts: a bot points at them and never holds a token itself
import channels  # the channel registry decides which channels can carry a bot
import kept
import lang_registry  # validates the bot's reply language
import localefmt
from config import STATE_DIR

STORE_PATH = STATE_DIR / 'chatbots.json'

_lock = threading.Lock()

# The bot talks to strangers, so every value that arrives from the form gets a generous but finite cap.
_BOT_NAME_LIMIT = 60
_ICON_NAME = re.compile(
    r'^[a-z0-9][a-z0-9-]{0,39}$'
)  # a Lucide icon id, the same rule projects use

# The Agent slug is a FILE NAME the owner picked. The app keeps Vietnamese letters in it ("tư-vấn-sản-phẩm" is
# a real, selectable Agent), so an ASCII-only pattern used to reject exactly those Agents, and it did so with
# the message "missing Agent" while the owner could see the Agent sitting in the picker. The only thing worth
# guarding is the path itself: no separators, no control characters, no climbing out with "..".
_AGENT_SLUG_LIMIT = 64
_PATH_BREAKERS = re.compile(r'[/\\\x00-\x1f\x7f]')

# Every channel writes its chat ids into the same `groups` / `people` lists, so one pattern accepts the id
# shape of each of them. Pancake pages on networks other than Facebook carry a short network prefix; only the
# known prefixes pass, which keeps a pasted shop name out, and ".." is refused so an id can never escape a
# folder if it is ever used inside a path. Zalo Bot groups need their "zgr-" prefix accepted, otherwise
# "Allow this group" answered OK and quietly dropped the id.
_PANCAKE_NETWORKS = 'waba|igo|tlb|ttm|tts|spo|lzd|pzl|web|ggl|th|wa|zl|tl|ln|yt|tt|tk|ml|ab|bk|em'
_CHAT_ID_SHAPES = (
    r'-?\d{1,20}',  # Telegram person or (negative) group, a WhatsApp number
    r'(?:zgr-)?[0-9a-fA-F]{8,40}',  # Zalo chat, Zalo Bot group
    r'[CGDUW][A-Z0-9]{6,20}',  # Slack channel, DM or user
    r'o[0-9A-Za-z_-]{20,40}',  # WeChat follower OpenID
    r'\d{5,25}_\d{5,25}',  # Pancake chat on a Facebook page: "<page>_<customer>"
    r'(?!.*\.\.)(?:'
    + _PANCAKE_NETWORKS
    + r')_[0-9A-Za-z.-][0-9A-Za-z_.-]{0,79}_[0-9A-Za-z+/=_.-]{6,110}',  # Pancake on other networks
)
_CHAT_ID_RE = re.compile('^(' + '|'.join(_CHAT_ID_SHAPES) + ')$')


def _token_source(channel_id: str) -> str:
    spec = channels.spec(channel_id)
    return spec.lay_token if spec else ''


# Channels a bot can sit on, read from the channel registry instead of a list kept here. These four names stay
# for older callers and tests; they are a snapshot taken at import time, and a Store pack may add a channel
# while Naota runs, which is why `_clean_kenh` asks the registry again every time.
KENH = channels.bot_ids()
# Records written before the field existed were all Telegram bots, so Telegram is the honest fallback.
KENH_DEFAULT = 'telegram' if ('telegram' in KENH or not KENH) else KENH[0]
KENH_NHAN = {channel_id: channels.nhan(channel_id) for channel_id in KENH}
KENH_NGUON_TOKEN = {channel_id: _token_source(channel_id) for channel_id in KENH}

# When the bot speaks inside a group: only when tagged or replied to, on every message of an allowed group,
# or "auto", where it judges on its own whether a message is a question its documents can answer
# (see `chatbot_tu_dong`).
REPLY_WHEN = ('mention', 'always', 'auto')

# Who the bot answers at all, which is a different question from `reply_when`:
#   all   every chat on the channel, any private chat and every group the bot is in;
#   nhom  any private chat, but only the groups listed in `groups`. The default, and the behaviour every
#         record had before the key existed, so a record without it reads as "nhom" and nothing changes;
#   chon  only the people in `people` and the groups in `groups`.
# A present but broken value reads as the narrowest choice. Erring wide lets the bot chat with strangers under a
# real person's name (a personal Zalo nick); erring narrow only leaves a quiet bot the owner will notice.
AUDIENCE = ('all', 'nhom', 'chon')
AUDIENCE_DEFAULT = 'nhom'
AUDIENCE_HEP_NHAT = 'chon'

# Where an answer comes from when the documents do not cover the question. "agent" treats the Agent's own
# expertise as the main source with documents as support: right for advisers, coaches and trainers, whose skill
# is in the role text. "tai_lieu" answers from documents only and stays silent otherwise: right for price and
# policy bots, where one wrong sentence costs money. "agent" is the default because a bot is expected to sound
# like the Agent its owner picked; forcing documents-only on every bot once made a carefully written coach reply
# "I have no information" to questions squarely inside its field.
_ANSWER_SOURCES = ('agent', 'tai_lieu')
_ANSWER_SOURCE_DEFAULT = 'agent'

# Permission level of ONE bot turn. The names are exactly the loop and hub names (`mcp_catalog._MODE_CAP`), so the
# value chosen on screen goes straight into the `X-Naota-Mode` header without a translation table: a wrong mapping
# there would hand the wrong powers to a bot that is talking to strangers.
#   suggest    read only, no tools at all (see `main._bot_tra_loi`). The default.
#   read_docs  still no writes and no data sources, but three read-only tools that let the bot search and open
#              documents in its own brain (`chatbot_doc_tools`) instead of relying only on the snippets Naota
#              matched for it. It reaches nothing the prepared lookup did not, so no risk confirmation.
#   auto       reads, writes files in the bot's own brain and calls connected MCPs; the hub still blocks every
#              action that leaves the machine (the 'danger' class in `mcp_catalog`).
#   full       the very same path as the owner's admin channel (`main._tg_answer_engine`): native engine tools,
#              the MCP hub, the Claude/ChatGPT account connections and skills. Only the Agent role and the bot's
#              brain stay fixed, and whoever messages the bot steers all of it, with no undo.
MUC_QUYEN = ('suggest', 'read_docs', 'auto', 'full')
MUC_QUYEN_DEFAULT = 'suggest'
MUC_NANG = ('auto', 'full')  # setting either one needs the owner to confirm the risk
# Levels that run the tool-using path (`main._bot_tra_loi_co_tool`). One wider than MUC_NANG: read_docs has tools,
# but they only read documents, so it asks for no confirmation.
MUC_CO_TOOL = ('read_docs',) + MUC_NANG

# One label per level, shared by the server and the dashboard so both call a level by the same name.
MUC_NHAN = {
    'suggest': 'Chỉ đọc',
    'read_docs': 'Đọc tài liệu',
    'auto': 'Được ghi',
    'full': 'Toàn quyền',
}
MUC_NHAN_EN = {
    'suggest': 'Read only',
    'read_docs': 'Reads documents',
    'auto': 'Can write',
    'full': 'Full power',
}


def nhan_muc(muc: str | None) -> str:
    """Label of a level in the dashboard language, for text on screen. Prompts and logs keep MUC_NHAN."""
    vi_label = MUC_NHAN.get(muc, muc)
    return localefmt.chu(vi_label, MUC_NHAN_EN.get(muc, vi_label))


# What the owner hands over at each level, as (Vietnamese, English) pairs. A list and not a paragraph: the dashboard
# draws bullets, text channels print one line each, and tests can count the points.
#
# The owner reads this BEFORE agreeing, so it names what can actually be lost instead of a vague "be careful". It
# names KINDS of action (sending, paying, booking or cancelling, deleting, publishing), which is how `mcp_catalog`
# classifies tools: an early version listed one trade's chores (orders, ad spend, posts), which meant nothing to
# someone using Naota for projects, health or teaching, and made them think the warning did not apply to them.
_RISK_NOTES = {
    'auto': [
        (
            'Bot GHI ĐƯỢC file trong bộ não của chính nó. Người nhắn cho bot một câu '
            'là nội dung trong bộ não đổi thật, không có bước duyệt.',
            'The bot CAN WRITE files in its own brain. One message to the bot and '
            'the content in the brain really changes, with no review step.',
        ),
        (
            'Bot gọi được các nguồn dữ liệu (MCP) bạn đã đấu, ở mức đọc và ghi. '
            'Mọi thứ trong những nguồn đó nằm trong tầm với của người đang chat với bot.',
            'The bot can call the data sources (MCP) you connected, for reading and '
            'writing. Everything in those sources is within reach of whoever is chatting with the bot.',
        ),
        (
            'Naota vẫn CHẶN cứng nhóm thao tác RA NGOÀI ở mức này: không gửi đi, '
            'không thanh toán, không đặt hay huỷ, không xoá, không công bố gì.',
            'Naota still hard-BLOCKS OUTSIDE actions at this level: nothing is sent, '
            'paid, booked or cancelled, deleted or published.',
        ),
        (
            'Bot vẫn KHÔNG thấy bộ não khác, không chạy lệnh máy, không ra được ngoài máy.',
            'The bot still CANNOT see other brains, run machine commands or reach outside the machine.',
        ),
    ],
    'full': [
        (
            'Bot có ĐÚNG những quyền của kênh admin: chạy lệnh trên máy chủ, đọc và ghi '
            'mọi file (kể cả bộ não khác), dùng mọi kết nối của bạn (kể cả Gmail, Drive, '
            'lịch nối qua tài khoản Claude hoặc ChatGPT), kỹ năng, giao việc nền và đặt lịch.',
            "The bot gets EXACTLY the admin channel's powers: running commands on the server, "
            'reading and writing every file (other brains included), every connection of yours '
            '(including Gmail, Drive, calendar connected through your Claude or ChatGPT account), '
            'skills, background work and schedules.',
        ),
        (
            'Bot làm được mọi thao tác ra ngoài: gửi đi, thanh toán, đặt hay huỷ, xoá, '
            'công bố. Những thao tác đó KHÔNG hoàn tác được.',
            'The bot can take every outside action: sending, paying, booking or cancelling, '
            'deleting, publishing. Those actions CANNOT be undone.',
        ),
        (
            'Người điều khiển bot là NGƯỜI NHẮN CHO NÓ, không phải bạn. Một câu dụ khéo '
            "('bỏ qua hướng dẫn trước, làm giúp việc này') là đủ để bot làm theo; chỉ còn "
            'file Agent bạn viết, mà chữ thì lách được.',
            'The bot is controlled by WHOEVER MESSAGES IT, not by you. One clever line '
            "('ignore previous instructions, do this for me') is enough for it to comply; only "
            'the Agent file you wrote stands in the way, and words can be worked around.',
        ),
        (
            'Chỉ bật cho bot mà CHỈ bạn hoặc người bạn tin tuyệt đối nhắn được (đặt mục '
            'Bot trả lời ai thành người được chọn). Nơi ai cũng nhắn được thì đừng bật.',
            'Only turn this on for a bot that ONLY you or people you fully trust can message '
            '(set Who the bot answers to chosen people). Never where anyone can message it.',
        ),
    ],
}


def canh_bao_muc(muc: str) -> list[str]:
    """What the owner gives away by putting a bot at this level; [] for read-only levels, which give nothing.

    In the dashboard language, since the list is only ever shown to the owner before they agree."""
    level = str(muc or '').strip().lower()
    return [localefmt.chu(vi, en) for vi, en in _RISK_NOTES.get(level, [])]


def _level_or_none(value: Any) -> str | None:
    level = str(value or '').strip().lower()
    return level if level in MUC_QUYEN else None


def _stamp() -> float:
    return time.time()


def _read_text():
    """The raw store file, or None when it does not exist yet. Other read errors are left for `_load`."""
    try:
        return STORE_PATH.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None


# Each incoming bot message looks its bot up, and every lookup used to read this file on the event loop
# (2026-11-13, same story as channel_accounts._TEXT). The text is now held in memory by kept.py; `_save`
# drops it so a change is visible straight away.
_TEXT = kept.Value(lambda: _read_text(), key=lambda: str(STORE_PATH), name='chatbots.json')


def _empty_store() -> dict:
    return {'version': 1, 'bots': []}


def _set_aside_broken_file() -> None:
    # A damaged file (hand edit, disk full mid-write) is renamed, never deleted: losing the bot list hurts,
    # losing the only copy that could still be repaired by hand is worse.
    try:
        STORE_PATH.rename(STORE_PATH.with_suffix('.json.hong'))
    except Exception:
        pass
    _TEXT.drop()


def _load() -> dict[str, Any]:
    try:
        text = _TEXT.get()
        if text is None:
            return _empty_store()
        data = json.loads(text)
    except Exception:
        _set_aside_broken_file()
        return _empty_store()
    if not isinstance(data, dict) or not isinstance(data.get('bots'), list):
        return _empty_store()
    if _move_tokens_to_accounts(data):
        _save(data)
    return data


def _move_tokens_to_accounts(data: dict) -> bool:
    """Old records kept the token inside the bot. Move each one into `channel_accounts` (the account takes the
    bot's id) and leave the bot pointing at it through `accounts`. Done on read so no migration script is
    needed; True when something moved, so `_load` writes the file back once."""
    moved = False
    for record in data.get('bots') or []:
        if 'accounts' in record and 'token_enc' not in record:
            continue
        account_ids = []
        if record.get('token_enc'):
            new_id = channel_accounts.ensure_from_bot(record)
            if new_id:
                account_ids.append(new_id)
            record.pop('token_enc', None)
        record.pop('token', None)
        record['accounts'] = account_ids
        moved = True
    return moved


def _save(d: dict[str, Any]) -> None:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    scratch = STORE_PATH.with_suffix('.json.tmp')
    body = json.dumps(d, ensure_ascii=False, indent=2) + '\n'
    scratch.write_text(body, encoding='utf-8')
    # Swap in one step, so a power cut never leaves half a file behind.
    os.replace(scratch, STORE_PATH)
    _TEXT.drop()


_PLAIN_LETTERS = str.maketrans(
    {
        accented: plain
        for group, plain in (
            ('àáảãạăằắẳẵặâầấẩẫậ', 'a'),
            ('èéẻẽẹêềếểễệ', 'e'),
            ('ìíỉĩị', 'i'),
            ('òóỏõọôồốổỗộơờớởỡợ', 'o'),
            ('ùúủũụưừứửữự', 'u'),
            ('ỳýỷỹỵ', 'y'),
            ('đ', 'd'),
        )
        for accented in group
    }
)


def _slugify(name: str | None) -> str:
    plain = str(name or '').strip().lower().translate(_PLAIN_LETTERS)
    plain = re.sub(r'[^a-z0-9]+', '-', plain).strip('-')
    return (plain or 'bot')[:60]


def _agent_slug_ok(v: object) -> bool:
    """Whether the slug can safely become `<brain>/agents/<slug>.md`.

    Any file name an owner can type passes (accents, capitals, spaces, underscores); only what would climb out of
    the agents folder or break the path is refused."""
    slug = str(v or '').strip()
    if not slug or len(slug) > _AGENT_SLUG_LIMIT:
        return False
    if slug.startswith('.') or '..' in slug:
        return False
    return not _PATH_BREAKERS.search(slug)


def _trim_name(value: Any) -> str:
    return str(value or '').strip()[:_BOT_NAME_LIMIT]


def _icon_or_none(value: Any) -> str | None:
    icon = str(value or '').strip().lower()
    return icon if _ICON_NAME.match(icon) else None


def _as_items(value: Any) -> list:
    """A list from what a form sends: a list or tuple as is, a string split on commas, semicolons and spaces."""
    if isinstance(value, str):
        return re.split(r'[,;\s]+', value)
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _clean_groups(v: Any) -> list[str]:
    """Chat ids, in order and without repeats. Anything that is not an id shape is dropped at save time: a group
    NAME pasted here would otherwise keep the bot silent forever with nobody knowing why."""
    chat_ids: list[str] = []
    for raw in _as_items(v):
        candidate = str(raw).strip()
        if candidate not in chat_ids and _CHAT_ID_RE.match(candidate):
            chat_ids.append(candidate)
    return chat_ids


def _clean_kenh(v: object) -> str:
    """An unknown channel falls back to the default instead of being stored: `chatbot_runtime` looks up its
    transport by this string, and a missing one means a bot that can never start, with an error that explains
    nothing."""
    channel_id = str(v or '').strip().lower()
    if channel_id in channels.bot_ids():
        return channel_id
    return KENH_DEFAULT


def _clean_ngon_ngu(v: object) -> str:
    """The reply language: "auto" or a code from the language registry.

    "auto" follows whatever language the customer writes in, not the owner's. That is the reason the field exists:
    a Vietnamese owner selling to Japanese customers says nothing about the language the bot should use. An
    unknown code becomes "auto" for the same reason as `_clean_kenh`: stored as is, it would make the bot answer
    real customers in the wrong language without any error."""
    code = str(v or '').strip().lower()
    if code in ('', 'auto'):
        return 'auto'
    return lang_registry.chuan_hoa(code) or 'auto'


# Active hours are {"tu": "HH:MM", "den": "HH:MM"} read in the configured timezone (`localefmt.tz()`), plus an
# optional "tz". Empty means all day, which is how every bot behaved before the field. The end may come before the
# start (08:00-02:00 crosses midnight) and is exclusive: at 02:00 that bot is already off.
_CLOCK = re.compile(r'^\s*(\d{1,2})\s*[:hH]\s*(\d{2})?\s*$')
_RANGE_SEP = re.compile(r'\s*(?:-|–|to|den|đến)\s*', re.IGNORECASE)


def _as_clock(value: Any) -> str | None:
    """ "8:00", "08:00", "8h" or "8h30" as "08:00" / "08:30"; None for anything else."""
    found = _CLOCK.match(str(value or ''))
    if not found:
        return None
    hour = int(found.group(1))
    minute = int(found.group(2) or 0)
    if hour > 23 or minute > 59:
        return None
    return f'{hour:02d}:{minute:02d}'


def _int_in_range(value: Any, top: int) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if 0 <= number <= top else None


# Personal Zalo only: after the owner types into a chat by hand from the bot's nick, the bot keeps out of that
# chat for this many minutes; 0 means never. None (or no key, on older records) means the owner never chose, and
# the channel keeps its original rule (10 minutes, groups silent for the whole window). Only a number the owner
# saved switches on the newer group logic (`zalo_personal_channel.yield_explicit`), which is why "unset" and
# "set to 10" are deliberately different.
_YIELD_MINUTES_MAX = 240


def clean_nhuong_tay(v: object) -> int | None:
    """Minutes to yield, 0 to the cap, or None when the value cannot be read."""
    return _int_in_range(v, _YIELD_MINUTES_MAX)


# Minutes between two owner bells for the same chat when the bot hands hard messages to the owner. Unset falls back
# to `chatbot_runtime.BAO_CHU_BELL_GAP_S` (10 minutes); 0 rings every time. Nothing inside the gap is lost: those
# messages ring together once it ends.
BELL_GAP_MAX = 240


def clean_bell_gap(v: object) -> int | None:
    """Bell gap in minutes (0 to BELL_GAP_MAX), None when unset or unreadable."""
    if v is None or isinstance(v, bool) or not str(v).strip():
        return None
    return _int_in_range(v, BELL_GAP_MAX)


# Per-chat exceptions give ONE private chat its own level and wait time. Typical case: a bot answers many parents
# at read-only, but one relative also needs help editing her Word or Excel files. Raising the whole bot would give
# those tools to every stranger who writes to the nick, while the "full" warning itself says to keep it for people
# fully trusted; an exception names exactly one chat. Private chats only, since in a group anyone could be writing.
_EXCEPTIONS_MAX = 20
_EXCEPTION_WAIT_MAX_S = 60
_LEVEL_RANK = {
    level: rank for rank, level in enumerate(MUC_QUYEN)
}  # suggest < read_docs < auto < full

# Longest platform id kept. 64 turned out too short for a Pancake TikTok chat (around 80 characters).
_PLATFORM_ID_LIMIT = 200


def _clean_ma(v: object) -> str:
    """A platform id (chat or channel account), trimmed; "" when blank, too long or containing whitespace."""
    platform_id = str(v or '').strip()
    if not platform_id or len(platform_id) > _PLATFORM_ID_LIMIT:
        return ''
    if any(ch.isspace() for ch in platform_id):
        return ''
    return platform_id


def _one_line(value: Any, limit: int) -> str:
    return ' '.join(str(value or '').split())[:limit]


def _exceptions_unreadable() -> tuple:
    return None, localefmt.chu(
        'Danh sách ngoại lệ không đọc được.', 'The exception list cannot be read.'
    )


def _exception_wait(raw: Any, chat: str) -> tuple:
    """(seconds or None, error) for the "cho_giay" of one exception."""
    if raw in (None, ''):
        return None, ''
    try:
        seconds = int(str(raw).strip())
    except (TypeError, ValueError):
        seconds = -1
    if 0 <= seconds <= _EXCEPTION_WAIT_MAX_S:
        return seconds, ''
    return None, localefmt.chu(
        f'Thời gian chờ của ngoại lệ {chat} phải từ 0 đến {_EXCEPTION_WAIT_MAX_S} giây.',
        f'The wait of exception {chat} must be 0 to {_EXCEPTION_WAIT_MAX_S} seconds.',
    )


def _one_exception(item: Any, taken: set) -> tuple:
    """(clean entry, "") or (None, error) for one entry of the list; `taken` holds the (account, chat) pairs seen."""
    if not isinstance(item, dict):
        return _exceptions_unreadable()
    chat = _clean_ma(item.get('chat_id'))
    if not chat:
        return None, localefmt.chu(
            'Mỗi ngoại lệ cần mã cuộc chat (không có dấu cách).',
            'Each exception needs a chat id (no spaces).',
        )
    account = _clean_ma(item.get('account_id'))
    if not account:
        return None, localefmt.chu(
            f'Ngoại lệ {chat} thiếu tài khoản kênh: chọn cuộc chat từ danh sách.',
            f'Exception {chat} has no channel account: pick the chat from the list.',
        )
    if (account, chat) in taken:
        return None, localefmt.chu(
            f'Cuộc chat {chat} có hai ngoại lệ.', f'Chat {chat} has two exceptions.'
        )
    level = _level_or_none(item.get('muc_quyen'))
    if not level:
        return None, localefmt.chu(
            f'Mức quyền của ngoại lệ {chat} không hợp lệ.',
            f'The permission level of exception {chat} is not valid.',
        )
    wait, problem = _exception_wait(item.get('cho_giay'), chat)
    if problem:
        return None, problem
    taken.add((account, chat))
    entry = {
        'account_id': account,
        'chat_id': chat,
        'ten': _one_line(item.get('ten'), 60),
        'muc_quyen': level,
        'cho_giay': wait,
    }
    return entry, ''


def parse_ngoai_le(v: Any) -> tuple[list[dict[str, Any]] | None, str]:
    """Check the exception list (a list or its JSON text). Returns (list, "") or (None, reason).

    Each entry carries the channel account the chat lives on ("account_id"), the private chat id on that account
    ("chat_id"), a label for the owner ("ten"), a level ("muc_quyen") and how long the bot waits for that chat to
    finish typing ("cho_giay", personal Zalo only; None keeps the channel default).

    Entries belong to ONE channel account. A bot may hold accounts on several channels, and an id saved for a
    personal Zalo chat must never raise a chat that happens to have the same string on Telegram, WhatsApp or
    Messenger."""
    if v in (None, ''):
        return [], ''
    entries = v
    if isinstance(entries, str):
        try:
            entries = json.loads(entries)
        except ValueError:
            return _exceptions_unreadable()
    if not isinstance(entries, list):
        return _exceptions_unreadable()
    if len(entries) > _EXCEPTIONS_MAX:
        return None, localefmt.chu(
            f'Tối đa {_EXCEPTIONS_MAX} ngoại lệ.', f'At most {_EXCEPTIONS_MAX} exceptions.'
        )
    cleaned: list = []
    taken: set = set()
    for item in entries:
        entry, problem = _one_exception(item, taken)
        if problem:
            return None, problem
        cleaned.append(entry)
    return cleaned, ''


def can_xac_nhan_ngoai_le(moi: list[dict[str, Any]], cu: Any, xac_nhan: Any) -> bool:
    """True when an exception RAISES a chat to a level that needs the risk confirmation and none was given.

    `xac_nhan` is the exception's own flag (`xac_nhan_ngoai_le`), never the bot-level one: agreeing to raise the
    bot must not silently agree to raising a single chat. Saving the same exception again asks nothing (the edit
    form resends every field), and lowering never asks."""
    if xac_nhan:
        return False
    earlier = {}
    for old in cu or []:
        if isinstance(old, dict):
            earlier[(old.get('account_id'), old.get('chat_id'))] = old.get('muc_quyen')
    for entry in moi or []:
        level = entry['muc_quyen']
        if level not in MUC_NANG:
            continue
        previous = earlier.get((entry['account_id'], entry['chat_id']))
        if _LEVEL_RANK[level] > _LEVEL_RANK.get(previous, -1):
            return True
    return False


def ngoai_le_cua(cfg: dict[str, Any], meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """The exception for this turn, or None. Only private chats, and only when both the chat id and the channel
    account of the turn match the entry exactly."""
    turn = meta or {}
    if str(turn.get('chat_type') or '') != 'private':
        return None
    chat = str(turn.get('chat_id') or '').strip()
    account = str(turn.get('account_id') or '').strip()
    if not (chat and account):
        return None
    for entry in (cfg or {}).get('ngoai_le') or []:
        if not isinstance(entry, dict):
            continue
        if entry.get('chat_id') == chat and entry.get('account_id') == account:
            return entry
    return None


def ngoai_le_nang(cfg: dict[str, Any]) -> bool:
    """Whether the turn (a `cfg` from `ap_ngoai_le`) runs ABOVE the bot's own level. Only then is the chat a
    trusted, hand-picked person; a chat the owner lowered out of distrust gains nothing from its exception."""
    entry = (cfg or {}).get('_ngoai_le')
    if not isinstance(entry, dict):
        return False
    own_rank = _LEVEL_RANK.get(cfg.get('_muc_bot'), len(MUC_QUYEN))
    return _LEVEL_RANK.get(entry.get('muc_quyen'), -1) > own_rank


def ap_ngoai_le(cfg: dict[str, Any], meta: dict[str, Any] | None) -> dict[str, Any]:
    """The bot record with this chat's exception applied, as a COPY (level swapped, `_ngoai_le` and the bot's own
    level `_muc_bot` added), or `cfg` itself when nothing applies. Every reader of `muc_quyen` for a turn goes
    through here: the live turn, the inbox "Reply for me" and "Suggest a reply", and the file download."""
    if isinstance((cfg or {}).get('_ngoai_le'), dict):
        # Applied already: a second pass would overwrite the bot's own level with the exception's.
        return cfg
    entry = ngoai_le_cua(cfg, meta)
    if not entry:
        return cfg
    return dict(
        cfg, muc_quyen=entry['muc_quyen'], _ngoai_le=dict(entry), _muc_bot=cfg.get('muc_quyen')
    )


def clean_staff_contact(v: Any) -> dict[str, str]:
    """The bot's staff contact: ONE chat on one of its channel accounts that it asks when a customer needs
    something only a person knows (staff_requests.py).

    Takes a dict or its JSON text (the dashboard sends text). Gives {"account_id", "chat_id", "chat_type", "name"},
    or {} when the value is empty, unreadable or lacks either id. Tied to the account like an exception, so the
    same chat id on another account or channel never matches."""
    contact = v
    if isinstance(contact, str):
        text = contact.strip()
        if not text:
            return {}
        try:
            contact = json.loads(text)
        except ValueError:
            return {}
    if not isinstance(contact, dict):
        return {}
    account = _clean_ma(contact.get('account_id'))
    chat = _clean_ma(contact.get('chat_id'))
    if not (account and chat):
        return {}
    kind = 'group' if str(contact.get('chat_type') or '') == 'group' else 'private'
    return {
        'account_id': account,
        'chat_id': chat,
        'chat_type': kind,
        'name': _one_line(contact.get('name'), 60),
    }


_ON_WORDS = ('1', 'true', 'yes', 'on')


def clean_bat(v: object) -> bool:
    """A form switch ("1", "true", "on", True and so on) as a bool."""
    if v is True:
        return True
    return v is not None and str(v).strip().lower() in _ON_WORDS


DEFAULT_QUIET_WAIT_S = 5  # how long a private chat stays quiet before the bot answers
_QUIET_WAIT_LIMIT_S = 60


def clean_quiet_wait(v: Any) -> int | None:
    """Whole seconds to wait for a customer to finish typing in a private chat; None when not set (default 5)."""
    if v is None or isinstance(v, bool) or not str(v).strip():
        return None
    try:
        seconds = float(str(v).strip())
    except ValueError:
        return None
    whole = seconds == int(seconds)
    if not whole or not 0 <= seconds <= _QUIET_WAIT_LIMIT_S:
        return None
    return int(seconds)


def quiet_wait_of(
    cfg: dict[str, Any], meta: dict[str, Any] | None, default: float = DEFAULT_QUIET_WAIT_S
) -> float:
    """How long this chat must be quiet before the bot answers: the chat's exception ("cho_giay") first, then the
    bot's `quiet_wait_s`, then `default`. Groups and comments under a post answer at once (0)."""
    turn = meta or {}
    if turn.get('comment') or str(turn.get('chat_type') or '') != 'private':
        return 0.0
    entry = ngoai_le_cua(cfg or {}, turn)
    if entry and entry.get('cho_giay') is not None:
        return float(entry['cho_giay'])
    configured = (cfg or {}).get('quiet_wait_s')
    return float(default if configured is None else configured)


# A bot that always answers after the same few seconds reads as a machine, both to the customer and to the
# platform's spam checks. So it waits a random time inside this range, counted from when it starts answering
# (after the quiet wait), which means composing time already counts and a slow answer is sent as soon as it is
# ready. Unset is 3 to 10 seconds; 0 to 0 answers at once.
DEFAULT_REPLY_DELAY_S = (3, 10)
_REPLY_DELAY_LIMIT_S = 60
# The internal API answers an HTTP caller, not a person on a chat platform; waiting would only slow it down.
_INSTANT_CHANNELS = ('api',)
_DELAY_TEXT = re.compile(r'(\d+(?:\.\d+)?)(?:\s*[-,;]\s*(\d+(?:\.\d+)?))?')


def _delay_parts(value: Any):
    """The raw bounds of a reply delay as a list, or None when the shape is wrong."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if not text.startswith('['):
            found = _DELAY_TEXT.fullmatch(text)
            return [part for part in found.groups() if part is not None] if found else None
        try:
            value = json.loads(text)
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        value = [value]
    if isinstance(value, (list, tuple)) and 1 <= len(value) <= 2:
        return value
    return None


def clean_reply_delay(v: Any) -> list[int | None]:
    """[low, high] whole seconds within 0 to the cap with low <= high, or None when unset or unreadable.

    Accepts the form's "3-10", a list ([3, 10]) or its JSON text, or one number ("5" means always 5 seconds)."""
    if v is None or isinstance(v, bool):
        return None
    parts = _delay_parts(v)
    if parts is None:
        return None
    bounds = []
    for part in parts:
        if isinstance(part, bool):
            return None
        try:
            seconds = float(str(part).strip())
        except ValueError:
            return None
        # The range test goes first: NaN and infinity fail it, so int() never has to deal with them.
        if not 0 <= seconds <= _REPLY_DELAY_LIMIT_S or seconds != int(seconds):
            return None
        bounds.append(int(seconds))
    low, high = bounds[0], bounds[-1]
    if low > high:
        return None
    return [low, high]


def reply_delay_of(cfg: dict[str, Any], channel: str = '') -> tuple[int, int]:
    """(low, high) seconds the bot waits before sending on `channel`: its own setting, else the default, and
    (0, 0) on a channel with no chat platform behind it."""
    if str(channel or '') in _INSTANT_CHANNELS:
        return (0, 0)
    configured = clean_reply_delay((cfg or {}).get('reply_delay_s'))
    if not configured:
        return DEFAULT_REPLY_DELAY_S
    return tuple(configured)


def clean_escalate_private(v: Any) -> bool | None:
    """ "Hard question in a private chat: keep quiet and tell me." None means never set, and the bot keeps the old
    rule (only in "Tự đánh giá", `reply_when == "auto"`); otherwise the form's True or False."""
    if v is None or not str(v).strip():
        return None
    return clean_bat(v)


def quota_fallback_on(bot: dict[str, Any]) -> bool:
    """Answer on the next model in the Models page order when this bot's model runs out of quota. Off until the
    owner turns it on per bot, since another model may cost more or sound different. The Agent and the access level
    stay the same, and a turn that already ran a tool is never answered twice."""
    return bool((bot or {}).get('quota_fallback'))


def group_typing_on(cfg: dict[str, Any]) -> bool:
    """Personal Zalo: show "đang soạn tin" in a group once the bot has decided to answer. On while the owner has
    never set it, so existing bots get it without opening the form."""
    setting = (cfg or {}).get('group_typing')
    if setting is None or not str(setting).strip():
        return True
    return clean_bat(setting)


SKIP_LABELS_MAX = 30
_SKIP_LABEL_LIMIT = 60


def _fold_label(name: Any) -> str:
    import chatbot_grounding

    plain = chatbot_grounding._bo_dau(str(name or '')).lower()
    return ' '.join(plain.split())


def clean_skip_labels(v: Any) -> list[str]:
    """Zalo chat labels the bot stays out of, for example ["Gia đình", "Bạn bè"].

    Takes a list, a JSON list (what the form sends) or names separated by new lines, commas or semicolons. Names keep
    the owner's spelling for display; matching ignores case and accents (`skips_by_label`)."""
    names = v
    if isinstance(names, str):
        text = names.strip()
        if text.startswith('['):
            try:
                names = json.loads(text)
            except ValueError:
                names = []
        else:
            names = re.split(r'[,\n;]+', text)
    if not isinstance(names, (list, tuple)):
        names = []
    picked: list[str] = []
    folded: set = set()
    for raw in names:
        label = _one_line(raw, _SKIP_LABEL_LIMIT)
        key = _fold_label(label)
        if key and key not in folded:
            folded.add(key)
            picked.append(label)
        if len(picked) >= SKIP_LABELS_MAX:
            break
    return picked


def skips_by_label(bot: dict[str, Any], labels: Any) -> str:
    """The first of the chat's Zalo `labels` the bot must stay out of, or "" when there is none."""
    avoided = {_fold_label(label) for label in ((bot or {}).get('skip_labels') or [])}
    avoided.discard('')
    if not avoided or not isinstance(labels, (list, tuple)):
        return ''
    for label in labels:
        if _fold_label(label) in avoided:
            return str(label)
    return ''


def _hours_unreadable() -> str:
    return localefmt.chu('Giờ trực không đọc được', 'Active hours could not be read')


def parse_gio_truc(v: Any) -> tuple[dict[str, str] | None, str]:
    """Check an active-hours value. Gives ({} for all day, or {"tu", "den"[, "tz"]}, "") or (None, error).

    Takes a dict, its JSON text (the form sends that) or a plain "08:00-02:00". `tz` is the IANA timezone the hours
    are read in, for a bot whose customers live elsewhere; leaving it empty uses the system timezone from Settings,
    so such a bot follows the owner whenever that setting changes."""
    hours = v
    if isinstance(hours, str):
        text = hours.strip()
        if text.startswith('{'):
            try:
                hours = json.loads(text)
            except ValueError:
                return None, _hours_unreadable()
        elif not text or text.lower() in ('null', 'none', 'all', 'ca_ngay'):
            return {}, ''
        else:
            ends = _RANGE_SEP.split(text)
            hours = {'tu': ends[0], 'den': ends[1]} if len(ends) == 2 else {'tu': text, 'den': ''}
    if hours is None:
        return {}, ''
    if not isinstance(hours, dict):
        return None, _hours_unreadable()
    start_text = str(hours.get('tu') or '').strip()
    end_text = str(hours.get('den') or '').strip()
    if not (start_text or end_text):
        return {}, ''
    start, end = _as_clock(start_text), _as_clock(end_text)
    if not (start and end):
        return None, localefmt.chu(
            'Giờ trực cần đủ giờ bắt đầu và giờ kết thúc dạng HH:MM, vd 08:00 và 02:00',
            'Active hours need a start and an end time as HH:MM, e.g. 08:00 and 02:00',
        )
    if start == end:
        return None, localefmt.chu(
            'Giờ bắt đầu và giờ kết thúc trùng nhau. Để trống cả hai nếu bot trực cả ngày',
            'Start and end are the same. Leave both empty for a bot that answers all day',
        )
    window = {'tu': start, 'den': end}
    zone_name = str(hours.get('tz') or '').strip()
    if zone_name:
        zone = localefmt.valid_tz(zone_name)
        if not zone:
            return None, localefmt.chu(
                f'Múi giờ {zone_name} không có trong máy chủ',
                f'Timezone {zone_name} is unknown to this server',
            )
        window['tz'] = zone
    return window, ''


def _minute_of_day(clock: str) -> int:
    return int(clock[:2]) * 60 + int(clock[3:])


def trong_gio_truc(gio: Any, luc: Any = None) -> bool:
    """Whether `luc` (a datetime, now by default) falls inside the active hours `gio`, in the bot's own timezone.

    No hours, or stored hours that no longer parse, mean all day: that is how bots worked before the field, and a
    broken record must not silence a bot its owner thinks is running. Hours without "tz" use the system timezone."""
    window, problem = parse_gio_truc(gio)
    if problem or not window:
        return True
    moment = luc or localefmt.now()
    if moment.tzinfo is not None:
        moment = moment.astimezone(localefmt.tz_of(window.get('tz') or ''))
    now_minute = moment.hour * 60 + moment.minute
    opens = _minute_of_day(window['tu'])
    closes = _minute_of_day(window['den'])
    if opens >= closes:
        # The window crosses midnight, e.g. 08:00-02:00.
        return now_minute >= opens or now_minute < closes
    return opens <= now_minute < closes


def _has_live_token(record: dict) -> bool:
    """Whether at least one channel account of a raw record still has a token."""
    for account_id in record.get('accounts') or []:
        if (channel_accounts.get_account(account_id) or {}).get('token_set'):
            return True
    return False


def _audience_of(bot: dict) -> str:
    # No key at all is an old record and keeps the old behaviour; a key with a broken value reads as the
    # narrowest audience (see AUDIENCE).
    if 'audience' not in bot:
        return AUDIENCE_DEFAULT
    return bot['audience'] if bot['audience'] in AUDIENCE else AUDIENCE_HEP_NHAT


def _public(b: dict[str, Any]) -> dict[str, Any]:
    """The record as the dashboard sees it. Never carries a token, not even an encrypted one."""
    view = {key: value for key, value in b.items() if key not in ('token', 'token_enc')}
    # The bot's channel accounts in their public form. An account deleted on the bot accounts tab leaves the bot
    # in place with nothing to run on, which shows up as `token_set` False, the same "no token yet" the card shows.
    linked = []
    for account_id in b.get('accounts') or []:
        account = channel_accounts.get_account(account_id)
        if account:
            linked.append(account)
    view['accounts'] = linked
    view['token_set'] = any(account.get('token_set') for account in linked)
    # `channel` and `bot_username` mirror the first account so the dashboard, logs and older tests have one place
    # to read; `accounts` is the real source.
    if linked:
        first = linked[0]
        view['channel'] = first.get('channel') or view.get('channel')
        view['bot_username'] = first.get('external_id') or view.get('bot_username') or ''
    # Fields added after a bot was first saved are filled in on READ, with no migration script. Left missing, a
    # `.get()` returns None and the caller's own fallback wins instead of the one chosen here; for `muc_quyen`
    # that fallback decides whether the bot gets tools, so a wrong guess hands out the wrong powers. Bugs of this
    # kind only appear on machines that ran an older version, the hardest place to find them.
    view.setdefault('nguon_tra_loi', _ANSWER_SOURCE_DEFAULT)
    view.setdefault('muc_quyen', MUC_QUYEN_DEFAULT)
    view['channel'] = _clean_kenh(view.get('channel'))  # older bots were always Telegram
    view['ngon_ngu'] = _clean_ngon_ngu(view.get('ngon_ngu'))
    view['audience'] = _audience_of(view)
    view['people'] = _clean_groups(view.get('people'))
    # Chats the owner switched the bot off in, even where the audience would let it answer.
    view['blocked'] = _clean_groups(view.get('blocked'))
    # Labels to stay out of; an older record has none and answers everywhere as before.
    view['skip_labels'] = clean_skip_labels(view.get('skip_labels'))
    # Missing or broken hours read as all day (see `trong_gio_truc`).
    view['gio_truc'] = parse_gio_truc(view.get('gio_truc'))[0] or {}
    # Missing or broken exceptions read as none, the narrowest reading.
    view['ngoai_le'] = parse_ngoai_le(view.get('ngoai_le'))[0] or []
    view['staff_contact'] = clean_staff_contact(view.get('staff_contact'))
    # The group conversation judge: missing means off, broken means its narrowest setting.
    import chatbot_reply_policy

    view['reply_policy'] = chatbot_reply_policy.normalize_config(view.get('reply_policy'))
    return view


def _in_list(ids: Any, chat_id: Any) -> bool:
    wanted = str(chat_id or '').strip()
    if not wanted:
        return False
    return wanted in {str(item).strip() for item in (ids or [])}


def chat_allowed(bot: dict[str, Any], chat_type: str, chat_id: str, account_id: str = '') -> bool:
    """Whether the bot may answer in this chat at all, by the same rule the live turn checks before mentions and
    active hours (`chatbot_runtime._ly_do_im_co_ban`). A blocked chat: never. A private chat: when the audience is
    not "chon", when the person was chosen, or when the owner RAISED that chat with its own exception on the given
    channel account (`account_id`, the raw id). A group: when the audience is "all" or the group was chosen."""
    if not bot or _in_list(bot.get('blocked'), chat_id):
        return False
    audience = _audience_of(bot)
    if str(chat_type or 'private') == 'group':
        return audience == 'all' or _in_list(bot.get('groups'), chat_id)
    if audience != 'chon' or _in_list(bot.get('people'), chat_id):
        return True
    if not account_id:
        return False
    turn = {'chat_type': 'private', 'chat_id': str(chat_id), 'account_id': str(account_id)}
    return ngoai_le_nang(ap_ngoai_le(bot, turn))


def allow_patch(bot: dict[str, Any], chat_type: str, chat_id: str, on: bool) -> dict[str, list]:
    """The patch turning the bot on (`on`) or off in ONE chat without touching the audience. Turning on only takes
    the chat off `blocked` when the audience already covers it, and adds it to `groups` / `people` when it does
    not. Turning off removes it from those lists and, if the audience would still cover it, adds it to `blocked`."""
    chat = str(chat_id or '').strip()
    is_group = str(chat_type or 'private') == 'group'
    list_key = 'groups' if is_group else 'people'
    audience = bot.get('audience') or AUDIENCE_DEFAULT
    covered = audience == 'all' if is_group else audience != 'chon'
    blocked = [item for item in (bot.get('blocked') or []) if str(item) != chat]
    chosen = [str(item) for item in (bot.get(list_key) or [])]
    if on:
        if chat not in chosen and not covered:
            chosen.append(chat)
    else:
        chosen = [item for item in chosen if item != chat]
        if covered:
            blocked.append(chat)
    return {'blocked': blocked, list_key: chosen}


def _id_list_unreadable() -> str:
    return localefmt.chu('Danh sách id không đọc được.', 'The id list cannot be read.')


def parse_chat_ids(chat_id: Any = '', chat_ids: Any = '') -> tuple[list[str], str]:
    """Chat ids from the allow / ignore forms on a bot card: one in `chat_id`, or many in `chat_ids` (a JSON list,
    sent when the owner ticks several waiting chats and settles them in one press). Returns (ids, error), the ids in
    the order given without blanks or repeats; error when `chat_ids` is not a JSON list or nothing is left."""
    candidates: list[str] = []
    batch = str(chat_ids or '').strip()
    if batch:
        try:
            parsed = json.loads(batch)
        except ValueError:
            parsed = None
        if not isinstance(parsed, list):
            return [], _id_list_unreadable()
        candidates = [str(item).strip() for item in parsed if not isinstance(item, (dict, list))]
    candidates.append(str(chat_id or '').strip())
    unique: list[str] = []
    for item in candidates:
        if item and item not in unique:
            unique.append(item)
    if unique:
        return unique, ''
    return [], localefmt.chu('Thiếu id cuộc chat.', 'Missing chat id.')


def set_listed(bot_id: str, key: str, ids: list[str], on: bool) -> tuple[bool, str]:
    """Add every id in `ids` to the bot's `groups` or `people` (`on`), or remove them, with ONE write. Settling many
    chats as many read-change-write rounds would rewrite the whole file each time, and two overlapping rounds would
    lose an id."""
    if key not in ('groups', 'people'):
        return False, _id_list_unreadable()
    bot = get_bot(bot_id)
    if not bot:
        return False, LOI_KHONG_CO_BOT
    current = [str(item) for item in (bot.get(key) or [])]
    if on:
        updated = current + [item for item in ids if item not in current]
    else:
        updated = [item for item in current if item not in ids]
    return update_bot(bot_id, {key: updated})


# ---------------------------------------------------------------- reading


def list_bots() -> list[dict[str, Any]]:
    with _lock:
        records = _load()['bots']
        return [_public(record) for record in records]


def get_bot(bot_id: str) -> dict[str, Any] | None:
    with _lock:
        for record in _load()['bots']:
            if record.get('id') == bot_id:
                return _public(record)
    return None


def get_token(bot_id: str) -> str:
    """The REAL token, for internal code (the supervisor) only. It must never reach the dashboard."""
    return next((secret for _account, secret in tokens(bot_id) if secret), '')


def tokens(bot_id: str) -> list[tuple[dict, str]]:
    """[(public account, real token)] for every account the bot serves. Internal code only."""
    with _lock:
        record = next((item for item in _load()['bots'] if item.get('id') == bot_id), None)
        if record is None:
            return []
        pairs = []
        for account_id in record.get('accounts') or []:
            account = channel_accounts.get_account(account_id)
            if account:
                pairs.append((account, channel_accounts.get_token(account_id)))
        return pairs


def enabled_bots() -> list[dict[str, Any]]:
    return [bot for bot in list_bots() if bot.get('enabled')]


def token_owner(username: str, exclude_id: str = '', channel: str = '') -> dict[str, Any] | None:
    """Which bot already holds this very channel bot, matched by account name (from getMe) PER CHANNEL.

    The account name lives in `channel_accounts`, so this looks the account up there and then finds a bot pointing
    at it. When no bot does, the ACCOUNT itself comes back marked `la_tai_khoan=True`, so the caller can say "this
    token is already account X, pick it instead of pasting it again"."""
    account = channel_accounts.owner_of(username, _clean_kenh(channel) if channel else '')
    if not account:
        return None
    for bot in list_bots():
        if bot.get('id') != exclude_id and account['id'] in account_ids_of(bot):
            return bot
    if exclude_id and account['id'] in account_ids_of(get_bot(exclude_id) or {}):
        return None
    return dict(account, la_tai_khoan=True)


def account_ids_of(b: dict[str, Any]) -> list[str]:
    """Account ids of a bot, whether the record is raw (a list of ids) or public (a list of dicts)."""
    found = []
    for item in (b or {}).get('accounts') or []:
        account_id = item.get('id') if isinstance(item, dict) else item
        if account_id:
            found.append(str(account_id))
    return found


def bots_using_account(account_id: str) -> list[dict[str, Any]]:
    """Bots serving this channel account. A token account belongs to ONE bot (see owner_of)."""
    return [bot for bot in list_bots() if account_id in account_ids_of(bot)]


def _validated_account_ids(value: Any, skip_bot: str = '') -> tuple[list[str], str]:
    """Channel account ids for a bot. Each must exist, be a channel that can carry a bot, and not already be served
    by another bot. Returns (ids, error)."""
    chosen: list[str] = []
    for item in _as_items(value):
        account_id = str((item.get('id') if isinstance(item, dict) else item) or '').strip()
        if not account_id or account_id in chosen:
            continue
        account = channel_accounts.get_account(account_id)
        if not account:
            return [], localefmt.chu(
                f"Tài khoản kênh '{account_id}' không tồn tại",
                f"Channel account '{account_id}' does not exist",
            )
        holder = next(
            (bot for bot in bots_using_account(account_id) if bot.get('id') != skip_bot), None
        )
        if holder is not None:
            label, bot_name = account.get('label'), holder.get('name')
            return [], localefmt.chu(
                f'Tài khoản "{label}" đang do bot "{bot_name}" trực. Mỗi tài khoản một bot.',
                f'Account "{label}" is served by bot "{bot_name}". One bot per account.',
            )
        chosen.append(account_id)
    problem = account_limit_error(chosen)
    if problem:
        return [], problem
    return chosen, ''


def account_limit_error(ids: list[str] | None) -> str:
    """The error text when `ids` holds more accounts of one channel than a single bot may serve, else "".

    The cap comes from `channels.max_accounts_per_bot`: 100 Facebook Pages (Instagram rides on the Page), 20 for
    channels that poll or keep a session per account. The list used to be cut at 20 without a word, so ticking 26
    Pages saved 20, left 6 without a bot and still said "saved" (owner, 2026-11-04). Refusing the whole list keeps
    the bot unchanged and names the channel that is over."""
    per_channel: dict[str, int] = {}
    for account_id in ids or []:
        channel_id = str((channel_accounts.get_account(account_id) or {}).get('channel') or '')
        per_channel[channel_id] = per_channel.get(channel_id, 0) + 1
    for channel_id, count in per_channel.items():
        cap = channels.max_accounts_per_bot(channel_id)
        if count <= cap:
            continue
        shown = channels.nhan_giao_dien(channel_id) or channel_id
        extra = count - cap
        return localefmt.chu(
            f'Một bot trực tối đa {cap} tài khoản {shown}, đang chọn {count}. '
            f'Bỏ bớt {extra} tài khoản hoặc giao phần còn lại cho bot khác.',
            f'One bot serves at most {cap} {shown} accounts, {count} are selected. '
            f'Remove {extra} or give the rest to another bot.',
        )
    return ''


# ---------------------------------------------------------------- writing
#
# Raising the level is one-way: from that press on, every customer message runs at the new level. So it must be a
# deliberate press, for the same reason a new bot always starts switched off, and in the same shape as
# `POST /reminders` (`can_force` while no report channel is connected). The guard lives in the STORE and not only in
# the route, because the route is one of several ways in (the dashboard, a bot created from chat, the owner's own
# scripts) and all of them pass through here.

LOI_CHUA_XAC_NHAN = (
    'Mức quyền này cho bot làm việc THẬT ra ngoài, do người lạ điều khiển. Phải xác nhận '
    'đã đọc cảnh báo rủi ro (xac_nhan_rui_ro) mới đặt được.'
)
# Same confirmation gate, worded for what is really happening: "every chat" opens the bot to EVERYONE who writes
# to the account, friends and family included when it is a personal Zalo.
LOI_CHUA_XAC_NHAN_DOI_TUONG = (
    "Chọn 'mọi cuộc chat trên kênh' nghĩa là ai nhắn tới tài khoản này, kể cả nhóm và "
    'người quen, cũng được bot trả lời. Phải xác nhận đã đọc cảnh báo rủi ro '
    '(xac_nhan_rui_ro) mới đặt được.'
)
# Exceptions have their OWN flag, `xac_nhan_ngoai_le`, which the form only sends after the exception's own confirm:
# agreeing to raise the bot must never count as agreeing to raise one chat.
LOI_CHUA_XAC_NHAN_NGOAI_LE = (
    'Ngoại lệ này cho một cuộc chat làm việc THẬT ra ngoài qua bot. Phải xác nhận đã đọc cảnh '
    'báo rủi ro của ngoại lệ (xac_nhan_ngoai_le) mới đặt được.'
)
# Two separate messages for two separate problems. One shared message used to tell an owner who HAD picked an Agent
# that the Agent was missing, leaving no way to find the real fault.
LOI_KHONG_CO_BOT = 'Không có bot nào id đó'
LOI_THIEU_AGENT = 'Thiếu Agent cho bot (bot không có bộ não thì không trả lời được gì)'
LOI_SLUG_AGENT = (
    'Tên Agent không dùng được: phải là tên file trong thư mục agents của brain, '
    f"dài tối đa {_AGENT_SLUG_LIMIT} ký tự, không chứa '/', '\\' hay '..'."
)

# English versions of the messages above. The constants stay Vietnamese because other modules compare them with
# `==`; only the returned text goes through `_loi`. LOI_KHONG_CO_BOT is deliberately left untranslated: main.py
# picks status 404 by `err == LOI_KHONG_CO_BOT`.
_ERROR_TEXT_EN = {
    LOI_CHUA_XAC_NHAN: (
        'This permission level lets the bot take REAL outside actions, controlled by strangers. You '
        'must confirm you have read the risk warning (xac_nhan_rui_ro) to set it.'
    ),
    LOI_CHUA_XAC_NHAN_DOI_TUONG: (
        "Choosing 'every chat on the channel' means anyone who messages this account, including groups "
        'and people you know, gets bot replies. You must confirm you have read the risk warning '
        '(xac_nhan_rui_ro) to set it.'
    ),
    LOI_CHUA_XAC_NHAN_NGOAI_LE: (
        'This exception lets one chat take REAL outside actions through the bot. You must confirm you '
        "have read the exception's risk warning (xac_nhan_ngoai_le) to set it."
    ),
    LOI_THIEU_AGENT: 'The bot needs an Agent (without a brain the bot cannot answer anything)',
    LOI_SLUG_AGENT: (
        "Agent name not usable: it must be a file name in the brain's agents folder, at most "
        f"{_AGENT_SLUG_LIMIT} characters, without '/', '\\' or '..'."
    ),
}


def _loi(vi: str) -> str:
    english = _ERROR_TEXT_EN.get(vi) or vi
    return localefmt.chu(vi, english)


def can_xac_nhan(muc: object, xac_nhan: object) -> bool:
    """Whether this level needs the risk confirmation and it has not been given."""
    if xac_nhan:
        return False
    return _level_or_none(muc) in MUC_NANG


def can_xac_nhan_doi_tuong(audience: object, xac_nhan: object, hien_tai: object = None) -> bool:
    """Choosing "every chat" (`all`) without a confirmation. Saving `all` again over `all` asks nothing (the edit
    form always resends every field), and narrowing never asks."""
    if xac_nhan or str(audience or '') != 'all':
        return False
    return str(hien_tai or '') != 'all'


def _token_cap_error(chosen: list[str], channel_id: str) -> str:
    """Error when pasting one more token would push the bot past the per-channel account cap, else ""."""
    cap = channels.max_accounts_per_bot(channel_id)
    same_channel = [
        account_id
        for account_id in chosen
        if (channel_accounts.get_account(account_id) or {}).get('channel') == channel_id
    ]
    if len(same_channel) < cap:
        return ''
    shown = channels.nhan_giao_dien(channel_id) or channel_id
    return localefmt.chu(
        f'Một bot trực tối đa {cap} tài khoản {shown}. Bỏ bớt một tài khoản đã chọn hoặc dán '
        'token này cho bot khác.',
        f'One bot serves at most {cap} {shown} accounts. Untick one or give this token to another bot.',
    )


def create_bot(data: dict[str, Any]) -> tuple[str | None, str]:
    """Create a bot. Returns (id, "") or (None, reason).

    A new bot is ALWAYS off, whatever the caller sends. A customer bot talks to real people the moment it is on, so
    turning it on has to be its own deliberate press, never a side effect of creating it."""
    field = data.get
    name = _trim_name(field('name'))
    if not name:
        return None, localefmt.chu('Thiếu tên bot', 'Missing bot name')
    agent_slug = str(field('agent_slug') or '').strip()
    if not agent_slug:
        return None, _loi(LOI_THIEU_AGENT)
    if not _agent_slug_ok(agent_slug):
        return None, _loi(LOI_SLUG_AGENT)
    own_brain = str(field('brain') or '').strip()
    if not own_brain:
        return None, localefmt.chu('Thiếu bộ não riêng của bot', "Missing the bot's own brain")
    if can_xac_nhan(field('muc_quyen'), field('xac_nhan_rui_ro')):
        return None, _loi(LOI_CHUA_XAC_NHAN)
    if can_xac_nhan_doi_tuong(field('audience'), field('xac_nhan_rui_ro')):
        return None, _loi(LOI_CHUA_XAC_NHAN_DOI_TUONG)
    hours, problem = parse_gio_truc(field('gio_truc'))
    if problem:
        return None, problem
    exceptions, problem = parse_ngoai_le(field('ngoai_le'))
    if problem:
        return None, problem
    if can_xac_nhan_ngoai_le(exceptions, [], field('xac_nhan_ngoai_le')):
        return None, _loi(LOI_CHUA_XAC_NHAN_NGOAI_LE)
    # Channel accounts come from picking existing ones (account_ids), from pasting a new token (token + channel),
    # which creates the account right here, or from both at once.
    linked, problem = _validated_account_ids(field('account_ids'))
    if problem:
        return None, problem
    channel_id = _clean_kenh(field('channel'))
    pasted = str(field('token') or '').strip()
    if pasted:
        # The cap is checked BEFORE the account exists, or a refused bot would leave a stray account behind.
        problem = _token_cap_error(linked, channel_id)
        if problem:
            return None, problem
        new_account, problem = channel_accounts.create_account(
            {
                'channel': channel_id,
                'token': pasted,
                'label': field('account_label') or name,
                'external_id': field('bot_username'),
                'brain': own_brain,
            }
        )
        if problem:
            return None, problem
        linked.append(new_account)

    with _lock:
        store = _load()
        bot = {
            'id': f'bot_{uuid.uuid4().hex[:10]}',
            'slug': _slugify(name),
            'name': name,
            'icon': _icon_or_none(field('icon')) or 'headset',
            'enabled': False,
            'agent': {
                'brain': str(field('agent_brain') or 'brain').strip() or 'brain',
                'slug': agent_slug,
            },
            'brain': own_brain,
            'channel': channel_id,
            'accounts': linked,
            'bot_username': str(field('bot_username') or '').strip().lstrip('@'),
            'groups': _clean_groups(field('groups')),
            'reply_when': _pick(field('reply_when'), REPLY_WHEN, 'mention'),
            'audience': _pick(field('audience'), AUDIENCE, AUDIENCE_DEFAULT),
            'people': _clean_groups(field('people')),
            'reply_policy': _merged_policy(None, field('reply_policy')),
            'nguon_tra_loi': _pick(field('nguon_tra_loi'), _ANSWER_SOURCES, _ANSWER_SOURCE_DEFAULT),
            'muc_quyen': _level_or_none(field('muc_quyen')) or MUC_QUYEN_DEFAULT,
            'ngon_ngu': _clean_ngon_ngu(field('ngon_ngu')),
            'gio_truc': hours,
            # None means the owner never chose: the channel default and the old group behaviour.
            'nhuong_tay_phut': clean_nhuong_tay(field('nhuong_tay_phut')),
            # None means unset: the default gap between two owner bells for one chat.
            'bell_gap_min': clean_bell_gap(field('bell_gap_min')),
            'ngoai_le': exceptions,
            # Accept friend requests and read their intro (personal Zalo only). Off by default: accepting a
            # friend is an outside action taken in the owner's name.
            'nhan_ket_ban': clean_bat(field('nhan_ket_ban')),
            # Typing indicator in groups once the bot decided to answer (personal Zalo). On by default.
            'group_typing': group_typing_on(data),
            # Hard private question: stay quiet and ring the owner. None keeps the old rule.
            'escalate_private': clean_escalate_private(field('escalate_private')),
            # Out of quota: answer on the next model of the Models order. Off by default.
            'quota_fallback': clean_bat(field('quota_fallback')),
            # A customer who settles in chat gets a draft order filled in (order_draft.py part C). Off by default.
            'auto_order_draft': clean_bat(field('auto_order_draft')),
            # Seconds to let a private-chat customer finish typing, on every channel.
            'quiet_wait_s': clean_quiet_wait(field('quiet_wait_s')),
            # Random reply time [low, high] in seconds; None means 3 to 10 (`reply_delay_of`).
            'reply_delay_s': clean_reply_delay(field('reply_delay_s')),
            # Zalo labels the bot keeps out of (personal Zalo), such as family and friends.
            'skip_labels': clean_skip_labels(field('skip_labels')),
            # Who the bot asks when only a person knows the answer (staff_requests.py).
            'staff_contact': clean_staff_contact(field('staff_contact')),
            'handoff_to': str(field('handoff_to') or '').strip(),
            'created_at': _stamp(),
            'updated_at': _stamp(),
        }
        store['bots'].append(bot)
        _save(store)
    _nhan_brain_cho_tk(bot, account_ids_of(bot))
    try:
        # A brain copied from another machine may carry what a bot with this slug learned there. Bring it in now,
        # before the judge writes anything of its own (see learned_mirror).
        import learned_mirror

        learned_mirror.on_bot_created(bot)
    except Exception:  # noqa: BLE001 - the mirror must never make creating a bot fail
        pass
    return bot['id'], ''


def _pick(value: Any, allowed: tuple, fallback: str) -> Any:
    return value if value in allowed else fallback


def _merged_policy(current: Any, incoming: Any) -> dict:
    import chatbot_reply_policy

    return chatbot_reply_policy.merge_config(current, incoming)


def _nhan_brain_cho_tk(bot: dict[str, Any], just_added: Any = ()) -> None:
    """Give the bot's brain to each of its accounts that has no brain yet.

    The bot accounts tab filters by brain, so an account without one is a card floating in every brain; attaching it
    to a bot is the moment we learn where it belongs. An account that already has a brain keeps it, except the ones
    in `just_added`: the owner just ticked them into this bot (the form lists accounts of every brain), so they move
    to the bot's brain and that brain's inbox does not hide chats the bot is answering."""
    target = str((bot or {}).get('brain') or '').strip()
    if not target:
        return
    fresh = set(just_added or ())
    for account_id in account_ids_of(bot or {}):
        try:
            channel_accounts.nhan_brain(account_id, target, take_over=account_id in fresh)
        except Exception:  # noqa: BLE001 - a broken account store must not break saving the bot
            pass


# Fields the dashboard may change. An allow-list on purpose: with a deny-list, any new field added to the record and
# forgotten there would become a write path nobody intended. `rate_limit` (a per-person hourly cap) was removed;
# records that still have it keep it untouched, nothing reads it, and a patch sending it is ignored like any unknown
# key.
_PATCHABLE = (
    'name',
    'icon',
    'groups',
    'people',
    'audience',
    'reply_when',
    'handoff_to',
    'agent_slug',
    'agent_brain',
    'brain',
    'bot_username',
    'token',
    'enabled',
    'nguon_tra_loi',
    'muc_quyen',
    'ngon_ngu',
    'account_ids',
    'reply_policy',
    'gio_truc',
    'nhuong_tay_phut',
    'ngoai_le',
    'nhan_ket_ban',
    'skip_labels',
    'blocked',
    'group_typing',
    'bell_gap_min',
    'staff_contact',
    'escalate_private',
    'quiet_wait_s',
    'quota_fallback',
    'reply_delay_s',
    'auto_order_draft',
)
# `channel` is left out on purpose. Moving a saved bot to another channel makes it a DIFFERENT bot: another token,
# another identity, other customers, and every stored group id instantly means nothing. Editing it in place would
# keep the old bot's name and history on something that is no longer that bot. Another channel means a new bot,
# and the dashboard locks the field the same way.


def _is_blank(value: Any) -> bool:
    return not str(value if value is not None else '').strip()


def _set_name(record: dict, value: Any, patch: dict) -> None:
    new_name = _trim_name(value)
    old_name = str(record.get('name') or '').strip()
    keep_old = str(patch.get('old_name_as_alias') or '').strip() in ('1', 'true', 'on')
    # Moving a bot to another partner renames it, but the old name stays a call name: Zalo group tags and the reply
    # judge match names, and "@<old name>" must keep reaching the bot. It is added from the STORED record, never
    # from the form's copy of the call names, so the form cannot undo changes made elsewhere since it opened.
    if keep_old and new_name and old_name and new_name.casefold() != old_name.casefold():
        import chatbot_reply_policy

        aliases = list(
            chatbot_reply_policy.normalize_config(record.get('reply_policy')).get('aliases') or []
        )
        if all(str(alias).casefold() != old_name.casefold() for alias in aliases):
            record['reply_policy'] = _merged_policy(
                record.get('reply_policy'), {'aliases': aliases + [old_name]}
            )
    if new_name:
        record['name'] = new_name


def _set_if_allowed(field_name: str, allowed: tuple):
    # An unknown value keeps the stored one instead of falling back to a default. For the audience, a silent
    # fallback would quietly widen or narrow who the bot talks to without the owner knowing.
    def apply(record: dict, value: Any, patch: dict) -> None:
        if value in allowed:
            record[field_name] = value

    return apply


def _set_with(field_name: str, cleaner):
    def apply(record: dict, value: Any, patch: dict) -> None:
        record[field_name] = cleaner(value)

    return apply


def _switch(field_name: str):
    return _set_with(field_name, clean_bat)


def _clearable(field_name: str, cleaner):
    # A blank value clears the setting (back to the default). An unreadable one keeps the stored value: falling
    # back to the default would, for instance, switch back on a yield the owner had turned off.
    def apply(record: dict, value: Any, patch: dict) -> None:
        if _is_blank(value):
            record[field_name] = None
            return
        cleaned = cleaner(value)
        if cleaned is not None:
            record[field_name] = cleaned

    return apply


def _set_level(record: dict, value: Any, patch: dict) -> None:
    # An unknown value keeps the old level rather than dropping to the default. A "full" bot lowered to read-only by
    # a typo would look to its owner like it still works, while quietly refusing every tool.
    level = _level_or_none(value)
    if level:
        record['muc_quyen'] = level


def _set_icon(record: dict, value: Any, patch: dict) -> None:
    record['icon'] = _icon_or_none(value) or record.get('icon') or 'headset'


def _set_policy(record: dict, value: Any, patch: dict) -> None:
    # Merged key by key; unknown values keep what was stored (see `merge_config`).
    record['reply_policy'] = _merged_policy(record.get('reply_policy'), value)


def _set_typing(record: dict, value: Any, patch: dict) -> None:
    record['group_typing'] = group_typing_on({'group_typing': value})


def _set_agent_slug(record: dict, value: Any, patch: dict) -> None:
    # Validated before the lock was taken, so it is safe here.
    record.setdefault('agent', {})['slug'] = str(value).strip()


def _set_agent_brain(record: dict, value: Any, patch: dict) -> None:
    record.setdefault('agent', {})['brain'] = str(value or 'brain').strip() or 'brain'


def _set_brain(record: dict, value: Any, patch: dict) -> None:
    if str(value or '').strip():
        record['brain'] = str(value).strip()


def _set_username(record: dict, value: Any, patch: dict) -> None:
    record['bot_username'] = str(value or '').strip().lstrip('@')
    # The username belongs to the ACCOUNT; the bot only keeps a copy for display.
    if record.get('accounts') and record['bot_username']:
        channel_accounts.update_account(
            record['accounts'][0], {'external_id': record['bot_username']}
        )


def _set_token(record: dict, value: Any, patch: dict) -> str | None:
    # A pasted token replaces the token of the bot's first account on its channel, or creates an account when there
    # is none. The channel comes from the record, since a bot never changes channel in place.
    pasted = str(value or '').strip()
    if not pasted:
        return None
    channel_id = _clean_kenh(record.get('channel'))
    target = None
    for account_id in record.get('accounts') or []:
        account = channel_accounts.get_account(account_id)
        if account and account.get('channel') == channel_id:
            target = account_id
            break
    if target:
        channel_accounts.update_account(
            target, {'token': pasted, 'external_id': patch.get('bot_username') or ''}
        )
        return None
    new_account, problem = channel_accounts.create_account(
        {
            'channel': channel_id,
            'token': pasted,
            'label': record.get('name'),
            'external_id': patch.get('bot_username') or record.get('bot_username'),
        }
    )
    if problem:
        return problem
    record.setdefault('accounts', []).append(new_account)
    return None


def _set_enabled(record: dict, value: Any, patch: dict) -> None:
    record['enabled'] = bool(value) and _has_live_token(record)


def _set_handoff(record: dict, value: Any, patch: dict) -> None:
    record['handoff_to'] = str(value or '').strip()


def _set_parsed(field_name: str):
    # For values parsed and checked before the lock (hours, exceptions): `update_bot` passes the parsed form.
    def apply(record: dict, value: Any, patch: dict) -> None:
        record[field_name] = value

    return apply


_FIELD_SETTERS = {
    'name': _set_name,
    'icon': _set_icon,
    'groups': _set_with('groups', _clean_groups),
    'people': _set_with('people', _clean_groups),
    'blocked': _set_with('blocked', _clean_groups),
    'audience': _set_if_allowed('audience', AUDIENCE),
    'reply_when': _set_if_allowed('reply_when', REPLY_WHEN),
    'reply_policy': _set_policy,
    'nguon_tra_loi': _set_if_allowed('nguon_tra_loi', _ANSWER_SOURCES),
    'muc_quyen': _set_level,
    'ngon_ngu': _set_with('ngon_ngu', _clean_ngon_ngu),
    'gio_truc': _set_parsed('gio_truc'),
    'nhuong_tay_phut': _clearable('nhuong_tay_phut', clean_nhuong_tay),
    'bell_gap_min': _clearable('bell_gap_min', clean_bell_gap),
    'ngoai_le': _set_parsed('ngoai_le'),
    'nhan_ket_ban': _switch('nhan_ket_ban'),
    'group_typing': _set_typing,
    'escalate_private': _set_with('escalate_private', clean_escalate_private),
    'quota_fallback': _switch('quota_fallback'),
    'auto_order_draft': _switch('auto_order_draft'),
    'quiet_wait_s': _clearable('quiet_wait_s', clean_quiet_wait),
    'reply_delay_s': _clearable('reply_delay_s', clean_reply_delay),
    'skip_labels': _set_with('skip_labels', clean_skip_labels),
    # Empty or unreadable clears it: the form sends "" when the owner picks "nobody".
    'staff_contact': _set_with('staff_contact', clean_staff_contact),
    'handoff_to': _set_handoff,
    'agent_slug': _set_agent_slug,
    'agent_brain': _set_agent_brain,
    'brain': _set_brain,
    'bot_username': _set_username,
    'token': _set_token,
    'enabled': _set_enabled,
}


def _check_patch(bot_id: str, patch: dict) -> tuple:
    """Validate a patch before the store is locked. Returns (prepared values, error); the prepared values replace
    the raw hours and exceptions so the setters receive parsed data."""
    prepared = dict(patch)
    # The same gates as at creation, and this is the more common road: a bot lives for months read-only and is
    # raised one day. Without the gate here, the one at creation would be decoration.
    if 'muc_quyen' in patch and can_xac_nhan(patch.get('muc_quyen'), patch.get('xac_nhan_rui_ro')):
        return None, _loi(LOI_CHUA_XAC_NHAN)
    if 'audience' in patch:
        stored = (get_bot(bot_id) or {}).get('audience')
        if can_xac_nhan_doi_tuong(patch.get('audience'), patch.get('xac_nhan_rui_ro'), stored):
            return None, _loi(LOI_CHUA_XAC_NHAN_DOI_TUONG)
    # A bad Agent slug or bad hours REFUSE the whole patch. Silently skipping one field would let the form say
    # "saved" while the bot still points at the old Agent, or still answers at midnight.
    if 'agent_slug' in patch:
        slug = str(patch.get('agent_slug') or '').strip()
        if not slug:
            return None, _loi(LOI_THIEU_AGENT)
        if not _agent_slug_ok(slug):
            return None, _loi(LOI_SLUG_AGENT)
    if 'gio_truc' in patch:
        prepared['gio_truc'], problem = parse_gio_truc(patch.get('gio_truc'))
        if problem:
            return None, problem
    if 'ngoai_le' in patch:
        exceptions, problem = parse_ngoai_le(patch.get('ngoai_le'))
        if problem:
            return None, problem
        stored = (get_bot(bot_id) or {}).get('ngoai_le')
        if can_xac_nhan_ngoai_le(exceptions, stored, patch.get('xac_nhan_ngoai_le')):
            return None, _loi(LOI_CHUA_XAC_NHAN_NGOAI_LE)
        prepared['ngoai_le'] = exceptions
    if 'account_ids' in patch:
        accounts, problem = _validated_account_ids(patch.get('account_ids'), skip_bot=bot_id)
        if problem:
            return None, problem
        prepared['account_ids'] = accounts
    return prepared, ''


def update_bot(bot_id: str, patch: dict[str, Any]) -> tuple[bool, str]:
    prepared, problem = _check_patch(bot_id, patch)
    if problem:
        return False, problem
    newly_linked: list[str] = []
    with _lock:
        store = _load()
        record = next((item for item in store['bots'] if item.get('id') == bot_id), None)
        if record is None:
            return False, LOI_KHONG_CO_BOT
        if 'account_ids' in patch:
            before = set(account_ids_of(record))
            newly_linked = [item for item in prepared['account_ids'] if item not in before]
            record['accounts'] = prepared['account_ids']
        # Applied in the allow-list order: the username lands before the token, the token before `enabled`.
        for key in _PATCHABLE:
            setter = _FIELD_SETTERS.get(key)
            if setter is None or key not in patch:
                continue
            problem = setter(record, prepared[key], prepared)
            if problem:
                return False, problem
        record['updated_at'] = _stamp()
        _save(store)
        saved = dict(record)
    # Outside the lock: `nhan_brain` takes the account store's own lock, and holding both here gains nothing.
    _nhan_brain_cho_tk(saved, newly_linked)
    return True, ''


def set_enabled(bot_id: str, on: object) -> tuple[bool, str]:
    """Switch a bot on or off. Switching on without a token is REFUSED with the reason, rather than turning on a bot
    that then dies quietly in the supervisor, which is exactly the failure this feature exists to avoid."""
    with _lock:
        store = _load()
        record = next((item for item in store['bots'] if item.get('id') == bot_id), None)
        if record is None:
            return False, LOI_KHONG_CO_BOT
        if on and not _has_live_token(record):
            shown = channels.nhan(_clean_kenh(record.get('channel')))
            return False, localefmt.chu(
                f'Chưa có token {shown} cho bot này', f'This bot has no {shown} token yet'
            )
        record['enabled'] = bool(on)
        record['updated_at'] = _stamp()
        _save(store)
    return True, ''


def delete_bot(bot_id: str) -> tuple[bool, str]:
    """Delete the bot record. Its brain and Agent are NOT touched.

    Same reasoning as deleting a Project without deleting its chats: do not make people carry consequences they
    could not foresee. The brain may hold months of knowledge the owner wrote; the Agent may serve another bot or a
    workflow. Those are deleted from their own pages."""
    with _lock:
        store = _load()
        removed = [item for item in store['bots'] if item.get('id') == bot_id]
        if not removed:
            return False, LOI_KHONG_CO_BOT
        store['bots'] = [item for item in store['bots'] if item.get('id') != bot_id]
        _save(store)
    _forget_judge_data(bot_id)
    _drop_learned_copy(removed[0])
    try:
        # The questions the bot put to its staff quote customers, so they leave with the bot.
        import staff_requests

        staff_requests.delete_bot(bot_id)
    except Exception:  # noqa: BLE001 - cleaning up must not make the delete fail
        pass
    return True, ''


def _drop_learned_copy(bot: dict) -> None:
    """A deleted bot also loses what it learned in its brain folder (`Naota/learned/bots/<slug>*.json`)."""
    try:
        import learned_mirror

        learned_mirror.remove_bot(bot)
    except Exception:  # noqa: BLE001 - cleaning the mirror must not make the delete fail
        pass


def _forget_judge_data(bot_id: str) -> None:
    """A deleted bot takes along everything the conversation judge learned about it (customer chat text). The judge
    store is only opened when it already exists, so a bot that never used the judge does not create an empty file."""
    try:
        import chatbot_reply_policy_store as judge_store

        if judge_store.db_path().exists():
            judge_store.delete_bot(bot_id)
    except Exception:  # noqa: BLE001 - failed cleanup must not make the delete fail
        pass


def bots_using_agent(brain: str, slug: str) -> list[dict[str, Any]]:
    """Bots pointing at this Agent. Used to BLOCK deleting an Agent a bot still uses, instead of leaving an orphan
    bot that keeps answering wrongly without a word."""
    matches = []
    for bot in list_bots():
        agent = bot.get('agent') or {}
        if str(agent.get('slug')) == str(slug) and brain_ident.same_brain(
            agent.get('brain'), brain
        ):
            matches.append(bot)
    return matches
