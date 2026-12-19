"""Whisper invents YouTube "subscribe to the channel" lines (stt.loc_ao_giac).

    python tests/run.py stt_ao_giac

Why this exists: Whisper learned mostly from YouTube subtitles, so on silence, background noise or
a short unclear clip it "remembers" the outro lines that fill its training data. The best known
Vietnamese one is "Hãy subscribe cho kênh Ghiền Mì Gõ Để không bỏ lỡ những video hấp dẫn". It is
not the user's words and not a network error, so nothing flags it: it quietly becomes a message
to Naota, and Naota answers it in earnest.

The line this filter must hold: it CUTS the invented sentence but KEEPS what the user really said
(Whisper often sticks the invented line in front and then transcribes the real speech). When the
cut leaves nothing, it reports "not heard clearly" so the caller keeps the Web Speech text, rather
than passing an empty string on.

It must also leave real speech ALONE just because it says "kênh" or "đăng ký": the user talks
marketing all day.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

import stt  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


clean = stt.loc_ao_giac

# ---- 1. classic invented lines are cut down to nothing ----
INVENTED = [
    'Hãy subscribe cho kênh Ghiền Mì Gõ Để không bỏ lỡ những video hấp dẫn',
    'hãy subscribe cho kênh ghiền mì gõ để không bỏ lỡ những video hấp dẫn.',
    'Ghiền Mì Gõ',
    'Hãy đăng ký kênh để không bỏ lỡ những video hấp dẫn!',
    'Hãy like và đăng ký kênh của chúng tôi để không bỏ lỡ những video mới nhất.',
    'Các bạn hãy đăng ký kênh để ủng hộ kênh của mình nhé.',
    'Hãy đăng ký kênh của mình nhé',
    'Nhớ đăng ký kênh và ủng hộ kênh nha các bạn',
    'Các bạn nhớ subscribe kênh nhé',
    'Subscribe to my channel for more videos',
    'Thanks for watching!',
    # Seen for real: Groq replaced the browser's correct draft with these.
    'Cảm ơn các bạn đã theo dõi và',
    'Cảm ơn các bạn đã xem video',
    'Các bạn có thể nhận thêm thông tin về các bài hát của mình trong phần bình luận.',
    '[Music]',
    '♪♪♪',
]
for invented in INVENTED:
    check(f'cắt sạch câu bịa: {invented[:42]!r}', clean(invented) == '')

# ---- 2. an invented line glued to real speech: the real speech stays ----
GHIEN_OUTRO = 'Hãy subscribe cho kênh Ghiền Mì Gõ Để không bỏ lỡ những video hấp dẫn. '
glued_cases = [
    (
        'câu bịa đứng trước, giữ nguyên lời thật phía sau',
        GHIEN_OUTRO + 'Doanh thu tháng này bao nhiêu?',
        'Doanh thu tháng này bao nhiêu?',
    ),
    (
        'câu bịa đứng sau, giữ nguyên lời thật phía trước',
        'Mở trang Việc giúp mình. Hãy subscribe cho kênh Ghiền Mì Gõ.',
        'Mở trang Việc giúp mình.',
    ),
    ('nhiều câu bịa xen giữa', '[Music] Chào Naota. Thanks for watching!', 'Chào Naota.'),
    (
        "biến thể 'ủng hộ kênh' cắt đúng, giữ nguyên câu lệnh phía sau",
        'Các bạn hãy đăng ký kênh để ủng hộ kênh của mình nhé. '
        'Thôi được rồi, mình mở rồi Bây giờ đổi sang tab bộ não xem nào',
        'Thôi được rồi, mình mở rồi Bây giờ đổi sang tab bộ não xem nào',
    ),
]
for label, heard, kept in glued_cases:
    check(label, clean(heard) == kept)

# ---- 3. real speech is NEVER touched (marketing talk is an everyday thing) ----
REAL_SPEECH = [
    'Đăng ký kênh YouTube cho shop mình tốn bao nhiêu tiền?',
    'Viết cho mình một câu kêu gọi đăng ký kênh nhé',
    'Kênh nào đang ra đơn nhiều nhất tháng này?',
    'Mình muốn làm video hấp dẫn hơn thì nên bắt đầu từ đâu?',
    'Subscribe là gì vậy?',
    'Doanh thu hôm nay bao nhiêu?',
    'Ghiền ăn mì quá',
    'Khách hàng hay ủng hộ shop mình nhất là ai?',
    'Kênh của mình tháng này ra bao nhiêu đơn?',
    'Các bạn bên kho báo hết hàng rồi',
    'Soạn giúp mình tin nhắn cảm ơn khách đã ủng hộ shop nhé',
    # Counterparts of the two patterns above: real speech with "cảm ơn các bạn", "thông tin",
    # "bình luận".
    'Cảm ơn các bạn đã giúp mình xử lý đơn hôm qua',
    'Gửi thêm thông tin sản phẩm cho khách giúp mình',
    'Xem phần bình luận trên bài đăng mới nhất có gì',
    'Nhận thêm thông tin đơn hàng qua Zalo nhé',
]


def matches_draft(draft, heard):
    return stt.khop_ban_nhap(draft, heard)[0]


# Comparing against the Web Speech draft (stt.khop_ban_nhap), measured on real pairs.
GROQ_FIXED_IT = [
    ('clash là dịch vụ như chưa đám mây', 'Cloudflare là dịch vụ lưu trữ đám mây'),
    ('Quốc cơ ford plat form', 'Workers for Platforms'),
    ('cave là gì', 'KV là gì'),
    ("today How are you I'm fine thank you", "Today, how are you? I'm fine, thank you."),
]
GROQ_MADE_IT_UP = [
    ("today How are you I'm fine thank you chào em nhé", 'Cảm ơn các bạn đã theo dõi và'),
    ('mở trang cài đặt giúp anh', 'Cảm ơn các bạn đã xem video'),
    (
        'anh đang tìm hiểu gói 5 đô của Cloudflare',
        'Hẹn gặp lại các bạn trong những video tiếp theo',
    ),
    ('cho anh hỏi về GitHub Actions', 'Các bạn có thể nhận thêm thông tin về các bài hát'),
]
for draft, heard in GROQ_FIXED_IT:
    check(f'khớp bản nháp (Groq sửa đúng): {draft!r}', matches_draft(draft, heard))
for draft, heard in GROQ_MADE_IT_UP:
    check(f'lệch bản nháp (Groq bịa): {heard!r}', not matches_draft(draft, heard))
check('không có bản nháp thì không chặn', matches_draft('', 'bất kỳ'))
for spoken in REAL_SPEECH:
    check(f'giữ nguyên lời thật: {spoken[:40]!r}', clean(spoken) == spoken)

# ---- 3b. when nothing is cut, the text comes back EXACTLY as it was ----
# The first version split sentences and rejoined them with spaces, so it broke dots in URLs,
# file names and decimals even when there was nothing invented. A scan of old chats found it
# (104 messages changed for no reason).
UNTOUCHED = [
    'Đọc note README.md trong second brain giúp mình',
    'https://github.com/vi-du/du-an-mau đọc mã này giúp anh',
    'Xem giúp https://www.youtube.com/watch?v=dQw4w9WgXcQ nhé',
    'Doanh thu tăng 3.5 lần so với tháng trước',
    '[File đính kèm để ĐỌC (đường dẫn):\n- D:\\Project\\naota\\server\\.staging\\a.txt\n- b.md]',
    'Dòng một\nDòng hai\n\nDòng bốn',
    'A.B.C viết tắt là gì?',
]
for original in UNTOUCHED:
    check(f'trả lại y nguyên khi không có câu bịa: {original[:44]!r}', clean(original) == original)
check(
    'cắt câu bịa nhưng KHÔNG đụng dấu chấm trong URL của lời thật',
    clean('Thanks for watching! Xem giúp https://downsub.com/vi/ nhé')
    == 'Xem giúp https://downsub.com/vi/ nhé',
)
# Naota's own control block sits on its own line; an invented line right after it must not drag
# the block away with it.
UI_BLOCK = '[NGỮ CẢNH GIAO DIỆN: trang=models]'
with_ui_block = UI_BLOCK + '\n\nCác bạn hãy đăng ký kênh để ủng hộ kênh của mình nhé. Mở được chưa?'
check(
    'giữ khối [NGỮ CẢNH GIAO DIỆN] khi cắt câu bịa đứng ngay sau',
    clean(with_ui_block).startswith(UI_BLOCK) and 'đăng ký kênh' not in clean(with_ui_block),
)
check(
    'cắt câu cảm ơn theo dõi hẹn gặp lại',
    clean('Chào Naota. Cảm ơn các bạn đã theo dõi và hẹn gặp lại.') == 'Chào Naota.',
)
# Whisper also glues the invented line to the END of real speech with NO full stop between.
# Throwing out the whole sentence would lose what the person said (found in the chat scan).
tail_glued = 'mình tên là Vương còn kia là bạn Nam Cảm ơn các bạn đã theo dõi và hẹn gặp lại.'
check(
    'câu bịa dính đuôi, không có dấu chấm ngăn: giữ lời thật phía trước',
    clean(tail_glued) == 'mình tên là Vương còn kia là bạn Nam',
)
check(
    'phần đứng trước dưới 3 chữ thì bỏ luôn (chỉ là lời dẫn vào câu bịa)',
    clean('Hãy đăng ký kênh để không bỏ lỡ những video hấp dẫn') == '',
)

# ---- 4. edges ----
check('chuỗi rỗng vẫn rỗng', clean('') == '' and clean(None) == '')
check('chỉ còn dấu câu thì coi như rỗng', clean('Ghiền Mì Gõ . !') == '')
check('không làm hỏng khoảng trắng thừa', clean('  Chào Naota  ') == 'Chào Naota')

# ---- 4b. Whisper repeating its own prompt (the word list) back ----
PROMPT_WORDS = 'GitHub, GitHub Actions, commit, push, pull request, merge, deploy, Naota, Pancake.'


def echoes_prompt(heard, prompt=PROMPT_WORDS):
    return stt.la_lap_loi_moi(heard, prompt)


check('chép lại một đoạn lời mồi: bỏ', echoes_prompt('commit, push, pull request, merge.'))
check('chép lại cả lời mồi: bỏ', echoes_prompt(PROMPT_WORDS))
check('câu thật ngắn trùng từ mồi: giữ', not echoes_prompt('GitHub Actions'))
check(
    'câu thật có từ mồi xen tiếng Việt: giữ',
    not echoes_prompt('cho anh hỏi về GitHub Actions deploy thế nào'),
)
check('không có lời mồi: không bỏ gì', not echoes_prompt('commit push pull request', ''))

# ---- 5. wired into the listening path: groq_nghe filters before returning ----
stt_source = (SERVER / 'stt.py').read_text(encoding='utf-8', errors='replace')
groq_body = stt_source[stt_source.index('async def groq_nghe') :]
filter_at = groq_body.index('loc_ao_giac(') if 'loc_ao_giac(' in groq_body else -1
check('groq_nghe gọi loc_ao_giac trước khi trả text', filter_at >= 0)
check(
    'lọc xong rỗng thì báo khong_nghe_ro (chỗ gọi giữ chữ Web Speech)',
    groq_body.index('loc_ao_giac(') < groq_body.index('"khong_nghe_ro"'),
)
check(
    'groq_nghe bỏ bản chép lại lời mồi trước khi trả',
    groq_body.index('la_lap_loi_moi(')
    < groq_body.index('"khong_nghe_ro"', groq_body.index('loc_ao_giac(')),
)

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - stt_ao_giac')
