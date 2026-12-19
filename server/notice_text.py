"""Short, readable bell notices: a headline plus one summary line per item (owner request, 2026-11-19).

Background: the owner put Naota's bell next to another assistant's activity cards and found ours long and easy to
skip. Two things caused that, and this module handles both.

1. The card title used to be the first line of a background run. Models that work through tools tend to open with
   what they are about to do ("Em kiểm tra hướng dẫn và lượt nhắc đến hạn, rồi đối chiếu..."), so the card announced
   a plan instead of a finding. ``headline`` steps over such lines.
2. Nothing ever wrote a real headline. A run may now finish with one hidden block,
   ``<!-- NAOTA_NOTIFY: {"title": "...", "line": "...", "act": true} -->``, written by the model that knows what
   it found. ``split_block`` lifts it out of the text (no channel ever shows it) and the bell uses its fields.
   ``act`` means the owner must do or decide something; only then may a scheduled run ring, and only with a ``why``
   listed in URGENT_WHY (push_policy.act_check). ``line`` is the owner's next step, or empty.

Everything here is a pure function without I/O; reminders.py, tasks.py and main.py call into it.
"""

from __future__ import annotations

import json
import re

TITLE_MAX = 90
LINE_MAX = 160
# Accepted reasons behind an "act" (urgent) claim; a claim with any other reason drops to important.
URGENT_WHY = ('error', 'money', 'customer', 'question', 'deadline')

# Sent to every background run, in English for all languages (the model answers in the job's own language).
# It travels with each scheduled run, so it stays brief.
_PROMPT_RULES = (
    "At the very end of your answer add one hidden line for the owner's notification bell, exactly like this:",
    '<!-- NAOTA_NOTIFY: {"title": "...", "line": "...", "act": false, "why": ""} -->',
    "- title: at most 8 words, the RESULT with its key number, in the job's language "
    '("Order #1234 cancelled, 1.2M lost"), never what you were going to do ("Checking the list...").',
    '- line: the one thing the owner should do now, at most 10 words ("Call the customer back before 5 pm"), '
    'or "" when there is nothing to do.',
    '- act: true ONLY when the owner must act now; then why is one of error, money, customer, question, deadline. '
    'Routine runs are false. A run that claims act on most runs loses it.',
)
PROMPT = '\n'.join(_PROMPT_RULES)

_NOTIFY_BLOCK = re.compile(r'<!--\s*NAOTA_NOTIFY\s*:\s*(\{.*?\})\s*-->', re.S)
_EXTRA_BLANKS = re.compile(r'\n{3,}')
_TRUTHY = ('true', '1', 'yes')


def _alternatives(words) -> str:
    return '|'.join(words)


# A line that narrates the work rather than reporting a result. In Vietnamese: a first-person subject, an optional
# helper such as "sẽ" or "đang", then a working verb, with no "đã" (already) in between. In English: the common
# "let me / I'll / checking" openers.
_VI_LEAD_INS = ('để', 'bây giờ', 'giờ', 'trước tiên', 'đầu tiên')
_VI_SUBJECTS = ('em', 'mình', 'tôi', 'tớ', 'naota')
_VI_HELPERS = ('sẽ', 'đang', 'xin phép', 'tiếp tục', 'cần', 'bắt đầu', 'thử')
_VI_VERBS = (
    'kiểm tra',
    'kiểm',
    'xem',
    'xem lại',
    'đọc',
    'rà',
    'rà soát',
    'tìm',
    'tra',
    'tra cứu',
    'đối chiếu',
    'mở',
    'lấy',
    'soát',
    'chạy',
    'gọi',
    'tải',
    'truy vấn',
    'nạp',
    'quét',
    'liệt kê',
    'lọc',
    'so sánh',
    'tổng hợp',
    'phân tích',
    'bắt đầu',
    'tiến hành',
    'thử',
)
_EN_OPENERS = (
    "i'll",
    'i will',
    "i'm going to",
    'i am going to',
    'let me',
    "now i'll",
    "first,? i'll",
    "i'm checking",
    'i am checking',
    'checking',
    'looking',
    'reading',
    'fetching',
    'loading',
)
_VI_NARRATION = (
    f'(?:{_alternatives(_VI_LEAD_INS)})?\\s*(?:{_alternatives(_VI_SUBJECTS)})\\s+'
    f'(?:{_alternatives(_VI_HELPERS)})?\\s*(?:{_alternatives(_VI_VERBS)})\\b'
)
_EN_NARRATION = f'(?:{_alternatives(_EN_OPENERS)})\\b'
_NARRATION = re.compile(f'^(?:{_VI_NARRATION}|{_EN_NARRATION})', re.I)

_EMPHASIS = re.compile(r'\*\*|__|`')
# Markdown links and images, [words](url) or ![alt](url). Cards and the phone lock screen show only the words: a
# reminder once dropped a full calendar event URL into the bell and the unbroken address ran off the card.
_MD_LINK = re.compile(r'!?\[([^\]\n]+)\]\([^)\s]*\)')
# characters stripped from the start of a card line: headings, bullets, arrows and status emoji
_LEADING_MARKS = '#*->•⚠✅⏰ \t'
# A line holding only in-app links (my_tasks.chat_card's "[name](#mt=...)", "[Open](#task=...)") is a row of
# buttons under the notice: never a headline, never the bell's second line, never a push body.
_BUTTON_ROW = re.compile(r'^(?:\s*\[[^\]]+\]\(#[^)\s]+\)\s*[·|,]?)+\s*$')
_HIDDEN_PREFIXES = ('<!--', '[🔊')


def plain_links(s) -> str:
    """Replace each [words](url) with its words (an image keeps its alt text); other brackets are left alone."""
    return _MD_LINK.sub(r'\1', str(s or ''))


def clean_line(s) -> str:
    """A single card line: no emphasis marks, no leading bullets or status emoji, whitespace collapsed."""
    text = plain_links(_EMPHASIS.sub('', str(s or '')))
    text = text.strip().lstrip(_LEADING_MARKS).strip()
    return ' '.join(text.split())


def _parse_notify(payload: str) -> dict:
    """The block's fields, or {} when its JSON is broken or is not an object."""
    try:
        fields = json.loads(payload)
    except ValueError:
        return {}
    if not isinstance(fields, dict):
        return {}
    act = fields.get('act')
    reason = str(fields.get('why') or '').strip().lower()
    return {
        'title': clean_line(fields.get('title'))[:TITLE_MAX],
        'line': clean_line(fields.get('line'))[:LINE_MAX],
        'act': act is True or str(act).strip().lower() in _TRUTHY,
        'why': reason if reason in URGENT_WHY else '',
    }


def split_block(text: str) -> tuple:
    """Return (text with every NAOTA_NOTIFY block removed, fields of the last block or {}). A malformed block is
    still removed and then ignored: it must not eat the answer or appear raw in a chat."""
    source = str(text or '')
    found = list(_NOTIFY_BLOCK.finditer(source))
    fields = _parse_notify(found[-1].group(1)) if found else {}
    rest = _EXTRA_BLANKS.sub('\n\n', _NOTIFY_BLOCK.sub('', source)).strip()
    return rest, fields


def is_narration(line: str) -> bool:
    """Whether the line describes what Naota is going to do instead of what it found."""
    return _NARRATION.match(clean_line(line)) is not None


def _report_lines(text: str):
    """Cleaned, non-empty lines of `text` that could be shown, skipping button rows and hidden markers."""
    for original in str(text or '').splitlines():
        if _BUTTON_ROW.match(original):
            continue
        shown = clean_line(original)
        if shown and not shown.startswith(_HIDDEN_PREFIXES):
            yield shown


def headline(text: str, fallback: str = '') -> str:
    """The first line of `text` that reports something; `fallback` when there is only narration or nothing."""
    first = next((line for line in _report_lines(text) if not is_narration(line)), None)
    if first is None:
        return str(fallback or '')[:TITLE_MAX]
    return first[:TITLE_MAX]


def _repeats_title(line: str, title: str) -> bool:
    lowered = line.lower()
    return lowered == title or lowered.startswith(title) or title.startswith(lowered)


def summary(text: str, title: str = '') -> str:
    """The line shown under the title: the next reporting line that does not just repeat the title, else ''."""
    wanted_title = clean_line(title).lower()
    for line in _report_lines(text):
        if is_narration(line) or (wanted_title and _repeats_title(line, wanted_title)):
            continue
        return line[:LINE_MAX]
    return ''


def short_name(label: str, limit: int = 48) -> str:
    """A job's name fit for a headline: its label, or the start of its prompt cut at a word boundary."""
    first_line = str(label or '').splitlines()[0] if label else ''
    name = clean_line(first_line)
    if len(name) <= limit:
        return name
    trimmed = name[:limit].rsplit(' ', 1)[0].rstrip(',.;:')
    return (trimmed or name[:limit]) + '…'
