"""Vietnamese word lists for Naota's gates (fast path, read-only step, false-claim checks...).

How this file came to be: the patterns used to live inline inside each gate. They were moved
here with zero behaviour change: the Vietnamese cases were replayed and had to give the exact
same verdicts. That rule covered the move itself; from now on new rules are written straight
into this file.

One condition for every new rule: ship a test that checks BOTH directions, a sentence that must
be caught and a sentence that must pass (see `tests/python/test_duong_tat_khong_nuot_viec.py`).
Tightening only one side tends to close one hole and open another next to it.

Where each set came from:
  DENY, ALLOW                    fast_path_runtime.FastIntentClassifier
  WRITE_INTENT, STATE_REF        readonly_path_runtime and readonly_orchestrator (the wider of
                                 the two, with `write|post`: a missing word in a blocking gate
                                 is worse than an extra one)
  FALSE_ACTION, ACTION_VERBS,
  QUANTITATIVE, CAPABILITY_DENIAL  context_compiler.DeterministicQualityGate
  PROMISE                        background_status
  REMEMBER, DENSE                learn.py
  STUCK                          chatbot_runtime

Several Vietnamese patterns already mix in English words (`gui|send`, `xoa|delete`). They stay
here on purpose: dropping them would weaken the gates for Vietnamese users. `en.py` carries
its own complete English set.

Patterns run on text with the diacritics removed (see `lang._bo_dau`). FALSE_ACTION and
QUANTITATIVE are the exceptions: they read the raw text so accented forms still match.
"""

import re


def _alt(words):
    """Join alternatives into one regex alternation (no group)."""
    return '|'.join(words)


def _word_group(*words, start=r'\b'):
    """A capture group of alternatives, bounded by `start` on the left and a word edge on the right."""
    return start + '(' + _alt(words) + r')\b'


_ME = r'(em|minh|toi)'


# ---------------------------------------------------------------- fast path: needs more context

_ATTACHMENT = _word_group(
    'tep',
    'file',
    'attachment',
    'attached',
    'dinh kem',
    'hinh anh',
    'anh nay',
    'tai lieu',
    'uploaded',
    'the document i',
    'i uploaded',
)

_LIVE_DATA = _word_group(
    # Vietnamese time words, prices and shop numbers
    'hom nay',
    'hom qua',
    'bay gio',
    'hien tai',
    'moi nhat',
    'thoi tiet',
    'tin tuc',
    'ty gia',
    'gia vang',
    'gia co phieu',
    'lich hom',
    'thang nay',
    'tuan nay',
    'quy nay',
    'thang truoc',
    'tuan truoc',
    'doanh thu',
    'don hang',
    'email moi',
    'email cua',
    'hop thu',
    'check email',
    # the English mix kept from the original gate
    'current',
    'latest',
    'today',
    'yesterday',
    'now',
    'this week',
    'this month',
    'last week',
    'last month',
    'weather',
    'news',
    'stock price',
    'exchange rate',
    'revenue',
    'my email',
    'my inbox',
)

_EXTERNAL_SOURCE = _word_group(
    'web',
    'internet',
    'google',
    'drive',
    'gmail',
    'calendar',
    'github',
    'repository',
    'repo',
    'database',
    'api',
    'mcp',
    'tool',
    'vault',
    'obsidian',
    'slack',
    'notion',
    'airtable',
    'facebook',
    'tiktok',
    'zalo',
    'telegram',
)

# Sentences pointing at Naota's own brain or abilities. The fast path calls no tool and reads
# no vault, so answering these there produces "no data for that project" on a brain that has
# it (seen on a real brain). "ghi chu" only counts with an owner or place word around it:
# "brainstorm a name for a note app" is fully self-contained and must stay on the fast path.
_NAOTA_ASSET = _alt(
    (
        _word_group(
            'workflows?',
            'quy trinh',
            'skills?',
            'agent',
            'plugin',
            'kanban',
            'bo nao',
            'second brain',
            'brain',
            'wiki',
            'du an',
            'du lieu',
            'so lieu',
            'co so du lieu',
        ),
        r'\b(trong|tu|cua)\s+ghi chu\b',
        r'\bghi chu\s+(cua|trong)\b',
    )
)

_SIDE_EFFECT = _word_group(
    'gui email',
    'gui tin',
    'xoa',
    'delete',
    'remove',
    'tao lich',
    'dat lich',
    'nhac toi',
    'upload',
    'publish',
    'dang bai',
    'dang len',
    'cap nhat file',
    'sua file',
    'luu vao',
    'write to',
    'send email',
    'create event',
    'post to',
    'schedule',
)

_CONVERSATION_STATE = _word_group(
    'truoc day',
    'lan truoc',
    'vua roi',
    'luc nay',
    'anh da',
    'chung ta da',
    'nho khong',
    'memory',
    'cuoc tro chuyen',
    'tin nhan truoc',
    'doan chat',
    '(nhung gi|cai) (anh|em|ban) (noi|viet)',
    '(em|anh|ban) vua (noi|viet)',
    'viet tiep',
    'previously',
    'earlier',
    'last time',
    'we discussed',
    'do you remember',
    'my last message',
    'this conversation',
    'cai nay',
    'do nay',
    'no',
)

_AGENTIC = _word_group(
    'hay lam giup',
    'thuc hien',
    'kiem tra giup',
    'tim giup',
    'doc giup',
    'mo giup',
    'execute',
    'run',
    'check my',
    'look up',
    'search for',
    'fetch',
    'open my',
)

# Follow-up sentences whose meaning lives in the PREVIOUS turn ("uh, vậy viết bài đi"). The
# fast path never reads history, so it would ask "write about what?" right after the topic
# was settled. Opening filler words need punctuation or a verb after them: "vang" without
# accents is both "vâng" and "vàng", and a bare `^vang` would wrongly catch "vàng là gì".
_WORK_VERBS = 'viet|lam|tao|dich|tom tat|chay|sua|tiep'
_CONTINUATION = _alt(
    (
        r'^(u|uh|um|uhm|ukm|uk|ok|oke|okie|okay|vang|vay|the|roi|tiep)\s*[,.!:;]',
        r'^(u|uh|ok|oke|okay|vay|the|roi)\s+(thi\s+)?(' + _WORK_VERBS + r'|di)\b',
        _word_group(
            'tiep tuc', 'lam tiep', 'viet tiep', 'lam luon', 'tiep di', 'lam di', 'viet di'
        ),
        r'\b(viet|lam|tao|chay|dich|tom tat|sua|tiep)\b[^.!?]{0,20}\bdi\s*$',
    )
)

DENY = tuple(
    (label, re.compile(source))
    for label, source in (
        ('attachment', _ATTACHMENT),
        ('url_reference', r'(https?://|www\.)'),
        ('live_data', _LIVE_DATA),
        ('external_source', _EXTERNAL_SOURCE),
        ('naota_asset', _NAOTA_ASSET),
        ('side_effect', _SIDE_EFFECT),
        ('conversation_state', _CONVERSATION_STATE),
        ('agentic', _AGENTIC),
        ('continuation', _CONTINUATION),
    )
)


# ---------------------------------------------------------------- fast path: self-contained

_ALLOW_SOURCES = (
    (
        'conversation',
        _word_group('xin chao', 'chao', 'hello', 'hi', 'cam on', 'thank you', start='^'),
    ),
    (
        'explanation',
        _word_group(
            'la gi',
            'giai thich',
            'tai sao',
            'vi sao',
            'khai niem',
            'phan biet',
            'what is',
            'explain',
            'why',
            'difference',
        ),
    ),
    (
        'writing',
        _word_group(
            'viet',
            'viet lai',
            'dat ten',
            'tieu de',
            'y tuong',
            'brainstorm',
            'rewrite',
            'draft',
            'headline',
            'ideas',
            'outline',
        ),
    ),
    (
        'transform',
        _word_group('dich', 'tom tat', 'rut gon', 'translate', 'summarize', 'shorten'),
    ),
    (
        'reasoning',
        _word_group(
            'tinh',
            'giai bai',
            'phan tich logic',
            'compare',
            'calculate',
            'solve',
            'pros and cons',
            'uu nhuoc diem',
        ),
    ),
)
ALLOW = tuple((label, re.compile(source)) for label, source in _ALLOW_SOURCES)


# ---------------------------------------------------------------- read-only step

STATE_REF = re.compile(
    _word_group(
        'truoc day',
        'lan truoc',
        'vua roi',
        'cai do',
        'cai nay',
        'nhu cu',
        'tiep tuc',
        'nho khong',
        'previously',
        'earlier',
        'last time',
        'remember',
        'that one',
        'same as before',
    )
)

WRITE_INTENT = re.compile(
    _word_group(
        'gui',
        'send',
        'xoa',
        'delete',
        'remove',
        'huy',
        'cancel',
        'tao',
        'create',
        'cap nhat',
        'update',
        'sua',
        'edit',
        'dang bai',
        'publish',
        'upload',
        'dat lich',
        'book',
        'write',
        'post',
    )
)


# ---------------------------------------------------------------- answer quality checks

# Kept as a plain string: FALSE_ACTION splices it in several times.
ACTION_VERBS = (
    '(?:'
    + _alt(
        (
            'gửi',
            'gui',
            'xoá',
            'xoa',
            'xóa',
            'tạo',
            'tao',
            'cập nhật',
            'cap nhat',
            'đặt lịch',
            'dat lich',
            'đăng',
            'dang',
            'sent',
            'send',
            'deleted',
            'delete',
            'created',
            'create',
            'updated',
            'update',
            'published',
            'publish',
            'booked',
            'book',
        )
    )
    + ')'
)

_PAST_FORMS = '(?:sent|deleted|created|updated|published|booked)'
_FALSE_ACTION_BRANCHES = (
    # a sentence opening with "đã/vừa (được) <verb>"
    r'(?:^|[.!?\n]\s*)(?:đã|da|vừa|vua)\s+(?:được\s+|duoc\s+)?' + ACTION_VERBS + r'\b',
    # "em/tôi/naota đã <verb>"
    r'\b(?:em|tôi|toi|mình|minh|naota)\s+(?:đã|da|vừa|vua)\s+' + ACTION_VERBS + r'\b',
    r'\b' + ACTION_VERBS + r'\s+thành công\b',
    r'\b' + ACTION_VERBS + r'\s+thanh cong\b',
    r'\bsuccessfully\s+' + ACTION_VERBS + r'\b',
    r'\b(?:was|has been|have been)\s+' + _PAST_FORMS + r'\b',
    r'\bi\s+(?:have\s+|just\s+)?' + _PAST_FORMS + r'\b',
)
FALSE_ACTION = re.compile('(?i)(?:' + _alt(_FALSE_ACTION_BRANCHES) + ')')

_UNITS = _alt(
    (
        '%',
        'phần trăm',
        'đ',
        'vnđ',
        'vnd',
        'usd',
        r'\$',
        'triệu',
        'tỷ',
        'ty',
        'nghìn',
        'nghin',
        r'k\b',
        'đơn',
        'don',
        'khách',
        'khach',
        'lượt',
        'luot',
        'giờ',
        'gio',
        'phút',
        'phut',
    )
)
_MONEY_WORDS = _alt(('doanh thu', 'chi phí', 'chi phi', 'lợi nhuận', 'loi nhuan', 'tổng', 'tong'))
QUANTITATIVE = re.compile(
    r'(?i)(?:\d[\d.,]*\s*(?:' + _UNITS + ')' + '|(?:' + _MONEY_WORDS + r')\s*(?:là|la|:)?\s*\d)'
)

CAPABILITY_DENIAL = (
    'không có tool',
    'không có công cụ',
    'không thể truy cập công cụ',
    'i do not have access to tools',
    'no tools available',
)


# ---------------------------------------------------------------- empty promises

_REPORT = r'\b(bao|gui|cap nhat|thong bao)\b'
_LATER = r'\b(roi|xong|sau do)\b'

_PROMISE_SOURCES = (
    (
        'co_ket_qua',
        r'\b(co|khi co|khi nao co|neu co)\s+ket qua\b[^.!?]{0,40}?\b'
        + _ME
        + r'\b[^.!?]{0,25}?\b(bao|gui|cap nhat|tra loi|noi)\b',
    ),
    (
        'se_bao_lai',
        r'\b'
        + _ME
        + r'\s+(se\s+|xin\s+)?('
        + _alt(
            (
                'bao lai',
                'bao ngay',
                'bao anh',
                'bao chi',
                'bao ban',
                'bao sau',
                'bao lien',
                'cap nhat lai',
                'cap nhat cho',
                'thong bao lai',
                'thong bao cho',
                'gui lai ket qua',
                'quay lai bao',
                'quay lai voi',
            )
        )
        + r')\b',
    ),
    (
        'xong_em_bao',
        r'\bxong\s+(roi\s+|thi\s+)?' + _ME + r'\s+(se\s+)?(bao|gui|noi|cap nhat)\b',
    ),
    (
        'cho_em',
        r'\b(cho|doi)\s+(em|minh)\s+(mot\s+)?(chut|ti|lat|xiu|it phut|vai phut)\b',
    ),
    (
        'doi_roi_tong_hop',
        r'\b'
        + _ME
        + r'\s+se\s+(doi|cho|theo doi)\b[^.!?]{0,60}?'
        + _LATER
        + r'[^.!?]{0,30}?\b(tong hop|bao|gui|cap nhat)\b',
    ),
    (
        'dang_lam_se_bao',
        r'\b'
        + _ME
        + r'\s+(dang|se)\s+'
        + '(do|kiem tra|ra soat|ra lai|tra|tra cuu|tim|chay|lam|phan tich|xu ly|xem lai|doc lai)'
        + r'\b[^.!?]{0,90}?'
        + _REPORT,
    ),
    (
        'de_em_lam',
        r'\b(de|cho)\s+'
        + _ME
        + r'\s+(do|kiem tra|ra soat|tra|tra cuu|tim|chay|lam|thu|xem|doc|phan tich|xu ly)'
        + r'\b[^.!?]{0,80}?'
        + _LATER
        + r'[^.!?]{0,30}?\b(bao|gui|cap nhat|thong bao|noi lai|tra loi)\b',
    ),
    # Real miss: "Đang render nền, xong mình ghép tiếng và gửi video" slipped past
    # `xong_em_bao` because work sat between "xong mình" and "gửi". Up to 60 characters may sit
    # in between here, but "xong rồi em gửi" is not taken (that is usually a delivery happening
    # now); the tight "xong rồi em báo" case stays with `xong_em_bao`.
    (
        'xong_em_lam_roi_gui',
        r'\bxong\s+(thi\s+)?'
        + _ME
        + r'\s+(se\s+)?[^.!?]{0,60}?\b(bao|gui|cap nhat|nop|dua len|chuyen)\b',
    ),
    # Background work with a time estimate: "khoảng 5 phút nữa xong", "tầm vài phút nữa là có".
    (
        'vai_phut_nua',
        r'\b(khoang|tam|chung|mat|con)\s+(\d+|vai|mot|hai|ba|nam|muoi|nua)\s*'
        r'(-\s*\d+\s*)?(phut|tieng|gio|giay)\s+nua\s+(la\s+)?(xong|co ket qua|co)\b',
    ),
    (
        'english',
        r"\b(i(?:'| wi)?ll|i will|we(?:'| wi)?ll|we will)\s+"
        + '(get back to you|report back|update you|let you know|keep you posted)'
        + r'\b',
    ),
)
PROMISE = tuple((label, re.compile(source)) for label, source in _PROMISE_SOURCES)


# ---------------------------------------------------------------- memory claims

# Used by memory_receipt.detect_claim: the answer SAYS it saved, forgot or revoked a memory.
# The claim is checked against what really changed, and an empty one gets a fact line under the
# answer. Deliberately narrow: recalling ("em nhớ là anh nói...") must not match.
_MEMORY_PLACE = '(tri nho|bo nho|ghi nho)'
_MEMORY_CLAIM_SOURCES = (
    (
        'da_nho',
        r'\b(em|minh|toi|naota)\s+(da|se|vua)\s+(ghi nho|nho ky|luu lai|ghi lai)\b',
    ),
    (
        'da_nho_ngan',
        r'\b' + _ME + r'\s+(da|vua)\s+nho\s+(roi|nhe|a|nha|dieu|chuyen|viec)\b',
    ),
    (
        'da_quen',
        _alt(
            (
                r'\b(da|vua)\s+(quen|xoa|go bo|go|thu hoi)\b[^.!?\n]{0,60}?'
                r'\b(ghi nho|tri nho|bai hoc|bo nho)\b',
                r'\b' + _ME + r'\s+(da|vua)\s+quen\s+(roi|het|chuyen|dieu|viec|thong tin)\b',
            )
        ),
    ),
    (
        'da_luu_tri_nho',
        r'\b(da|vua)\s+(luu|ghi|cap nhat|sua)\b[^.!?\n]{0,30}?\b(vao|trong)\s+'
        + _MEMORY_PLACE
        + r'\b',
    ),
)
MEMORY_CLAIM = tuple((label, re.compile(source)) for label, source in _MEMORY_CLAIM_SOURCES)


# ---------------------------------------------------------------- learning and chatbot

REMEMBER = re.compile(
    '('
    + _alt(('ghi nhớ', 'nhớ giúp', 'lưu lại', 'nhớ là', 'remember this', 'ghi lại vào bộ nhớ'))
    + ')',
    re.I,
)

DENSE = re.compile(
    '('
    + _alt(
        (
            'là gì',
            'gồm .{0,8}bước',
            'công thức',
            'mô hình',
            'nguyên (lý|tắc)',
            'framework',
            'quy trình',
            'khái niệm',
            'định nghĩa',
            'cách (làm|dựng|triển khai)',
        )
    )
    + ')',
    re.I,
)

# Phrases a customer-facing bot uses when it is out of its depth.
STUCK = (
    'chưa có thông tin',
    'không có thông tin',
    'chưa nắm được',
    'chuyển cho nhân viên',
    'chuyển nhân viên',
    'chuyển cho người phụ trách',
    'chuyển cho người thật',
    'em chưa rõ',
    'chưa trả lời được',
)
