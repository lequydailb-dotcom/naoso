"""The chat bubble shows the right English term; the main brain does not explain the mishearing.

    python tests/run.py dien_giai_thuat_ngu

Why this file exists: the owner said "tìm hiểu cho anh Workers for Platforms của Cloudflare" and
"KV của Cloudflare"; speech-to-text wrote "Quốc cơ ford plat form của clap Play" and "cave". The
voice brain rewrote it correctly on the NAOTA_NGHE line, but the voice_brain.safe_transcript_rewrite
fence blocked it (a 5-word phrase over the 4-word cap; "KV" too short; English spelling compared
against Vietnamese), the turn fell back to the original sentence, the main brain opened with
"Em hiểu 'cave' là KV..." and the bubble still showed the wrong words. Requirement: the router
fills the chat box with the right term from context, no explanation needed. The fence must still
block every rewrite that changes the meaning, as before.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-diengiai-'))

import voice_brain as vb  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


# Rewrites that only fix a misheard term: accepted.
ACCEPTED = [
    (
        'tìm hiểu cho anh Minh cơ ford plat form của clap Play',
        'tìm hiểu cho anh Workers for Platforms của Cloudflare',
    ),
    ('giải thích cho anh về cave của clap Play', 'giải thích cho anh về KV của Cloudflare'),
    ('cave là gì', 'KV là gì'),
    ('vẫn không nhận ra huyết áp Action luôn', 'vẫn không nhận ra GitHub Actions luôn'),
    ('anh hỏi về khít half action', 'anh hỏi về GitHub Actions'),
    ('xin chào Naôta', 'xin chào Naota'),
    ('xem đơn trên pan cake', 'xem đơn trên Pancake'),
]
# Rewrites that change what the owner meant: blocked, the original is kept.
BLOCKED = [
    ('mở trang việc', 'mở trang Webhook'),  # once SLIPPED through: spelling similarity was 0.67
    ('mở trang kênh', 'mở trang Canva'),
    ('mở lịch', 'mở Slack'),
    ('trả lời khách đi', 'trở thành khách đi'),
    ('Em phải trả lời vâng', 'Em phải trở thành Vân'),
    ('không gửi nữa', 'có gửi nữa'),
    ('xoá hết đơn hôm nay', 'delete hết đơn hôm nay'),
    ('tắt quảng cáo đi', 'bật quảng cáo đi'),
    ('chuyển năm triệu', 'chuyển nam triệu'),
    ('gửi email cho sếp', 'gửi Zalo cho sếp'),
    ('nhắn cho Lan', 'nhắn cho Lane'),
    ('đừng gửi', 'don send'),
]
for heard, rewritten in ACCEPTED:
    check(
        f'nhận: {heard!r} -> {rewritten!r}',
        vb.safe_transcript_rewrite(heard, rewritten) == rewritten,
    )
for heard, rewritten in BLOCKED:
    check(
        f'chặn: {heard!r} -> {rewritten!r}', vb.safe_transcript_rewrite(heard, rewritten) == heard
    )

# Word cap: a rewrite that turns almost the whole sentence into English is still blocked.
spoken = 'anh đi chợ mua rau về nấu cơm'
check(
    'chặn: viết lại gần hết câu',
    vb.safe_transcript_rewrite(spoken, 'and she chose more roll voter comb') == spoken,
)

# Fallback: the main brain receives the original sentence PLUS a note, never the blocked rewrite.
note = vb.GHI_CHU_CAU_NGHE
check(
    'note: do not explain the mishearing',
    'KHÔNG giải thích' in note and 'em hiểu X là Y' in note,
)
check('note: outside actions still ask for confirmation', 'xác nhận' in note)
check('note: no long dash', chr(0x2014) not in note)
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
keep_original_src = main_src[
    main_src.index('async def fall_back_to_heard_words():') : main_src.index('async def accept_rewrite(')
]
check(
    'main: _giu_cau_goc sends the ORIGINAL sentence with GHI_CHU_CAU_NGHE to the main brain',
    'as_heard + "\\n\\n" + voice_brain.GHI_CHU_CAU_NGHE' in keep_original_src,
)
# Strip the phrases that legitimately contain "nghe"; anything left would be the voice brain's
# reading (which may change the meaning) leaking to the main brain.
leftover = (
    keep_original_src.replace('câu vừa nghe', '')
    .replace('nghe nhầm', '')
    .replace('GHI_CHU_CAU_NGHE', '')
)
check(
    "main: _giu_cau_goc does NOT pass the voice brain's reading on to the main brain",
    'nghe' not in leftover,
)

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - dien_giai_thuat_ngu')
