"""Skill descriptions per language: stage 5 of the multilingual layer.

    python tests/run.py skill_da_ngon_ngu

A skill description is NOT decoration. It is the surface the user's latest message is matched
against: the router pours the whole skill list into every engine's system prompt and the model
picks the skill that fits. Matching is sharper when both are in the same language.

But the most important rule here is the FALLBACK. A missing translation must fall back to the
original description, NEVER to empty: a Vietnamese description still routes for an English
speaker (the model reads both), while an empty one makes the skill VANISH from the router. That
fails silently, and far worse.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import pathlib
import shutil
import sys
import tempfile

import capability_registry
import lazy_skill_runtime
import skill_router
import system_sync

_loi = []
pick = skill_router.theo_ngon_ngu
is_translation_key = skill_router.la_khoa_ngon_ngu
DESC_CAP = skill_router.SKILL_DESC_MAX


def check(ten, dieu_kien):
    print(f"       {'ok  ' if dieu_kien else 'FAIL'} {ten}")
    if not dieu_kien:
        _loi.append(ten)


def detail(text):
    print('              ' + text)


# ---- 1. Picking by language, and the FALLBACK rule ----
notes_meta = {'name': 'Notes', 'description': 'Lưu note', 'description_en': 'Save a note'}

check('có bản dịch thì lấy bản dịch', pick(notes_meta, 'description', 'en') == 'Save a note')
check('ngôn ngữ gốc thì lấy bản gốc', pick(notes_meta, 'description', 'vi') == 'Lưu note')
check(
    'KHÔNG có bản dịch thì rơi về bản gốc, không rơi về rỗng',
    pick(notes_meta, 'description', 'th') == 'Lưu note',
)
check('không truyền ngôn ngữ cũng ra bản gốc', pick(notes_meta, 'description') == 'Lưu note')
check(
    'bản dịch RỖNG bị bỏ qua, rơi về gốc (chuỗi trắng không phải bản dịch)',
    pick({'description': 'Lưu note', 'description_en': '   '}, 'description', 'en') == 'Lưu note',
)
check(
    'mã ngôn ngữ dạng vùng vẫn khớp (en-US -> en)',
    pick(notes_meta, 'description', 'en-US') == 'Save a note',
)
check(
    'meta hỏng kiểu thì trả rỗng chứ không nổ',
    pick(None, 'description', 'en') == '' and pick({'description': 123}, 'description') == '',
)

check(
    'nhận ra khoá bản dịch',
    is_translation_key('description_en') and is_translation_key('name_th'),
)
check(
    'KHÔNG nhận nhầm khoá thường',
    not any(is_translation_key(key) for key in ('description', 'group', 'description_long')),
)
check(
    'liệt kê được mọi bản dịch có trong file',
    skill_router.ban_dich({'description': 'a', 'description_en': 'b', 'name_en': 'c'})
    == {'en': 'b'},
)


# ---- 2. SYSTEM skills: an English version for each, under the same cap as the original ----
# A translation goes into EXACTLY the place the original goes (the fixed opening of every chat
# turn), so it lives under the same cap. Exempting translations would reopen exactly the 61%
# token hole this cap closed.
def audit_system_skills(skill_files):
    """Return (untranslated, too_long, boilerplate) lists for the system skill files."""
    untranslated, too_long, boilerplate = [], [], []
    for skill_file in skill_files:
        slug = skill_file.parent.name
        meta, _ = skill_router.split_frontmatter(skill_file.read_text(encoding='utf-8'))
        english = pick(meta, 'description', 'en')
        if not english or english == pick(meta, 'description', 'vi'):
            untranslated.append(slug)
            continue
        if len(english) > DESC_CAP:
            too_long.append(f'{slug}={len(english)}')
        if skill_router.validate_description(english):
            boilerplate.append(slug)
    return untranslated, too_long, boilerplate


system_skill_files = sorted(system_sync.SYSTEM_SKILLS_DIR.glob('*/SKILL.md'))
untranslated, too_long, boilerplate = audit_system_skills(system_skill_files)
check(f'mọi skill hệ thống có description_en ({len(system_skill_files)} skill)', not untranslated)
if untranslated:
    detail('thiếu: ' + ', '.join(untranslated))
check('bản tiếng Anh lọt trần SKILL_DESC_MAX', not too_long)
if too_long:
    detail(', '.join(too_long))
check('bản tiếng Anh không mở đầu bằng cụm sáo rỗng', not boilerplate)


# ---- 3. Reading the whole skill tree in a language ----
def add_skill(root, slug, frontmatter, body):
    folder = root / 'skills' / slug
    folder.mkdir(parents=True)
    (folder / 'SKILL.md').write_text(f'---\n{frontmatter}---\n\n{body}\n', encoding='utf-8')


def by_slug(rows):
    return {row['slug']: row for row in rows}


brain = pathlib.Path(tempfile.mkdtemp(prefix='naota-skill-i18n-'))
add_skill(
    brain,
    'co-ban-dich',
    'name: Ghi chú\nname_en: Notes\ndescription: Lưu note nhanh\n'
    'description_en: Save a note fast\ngroup: AI\n',
    'thân skill',
)
add_skill(
    brain,
    'chua-dich',
    'name: Chưa dịch\ndescription: Mô tả chỉ có tiếng Việt\ngroup: AI\n',
    'thân',
)

english_list = by_slug(skill_router.list_skills(brain, 'en'))
vietnamese_list = by_slug(skill_router.list_skills(brain, 'vi'))
translated_en = english_list['co-ban-dich']
translated_vi = vietnamese_list['co-ban-dich']
check(
    'list_skills(en) trả mô tả tiếng Anh',
    translated_en['description'] == 'Save a note fast' and translated_en['name'] == 'Notes',
)
check(
    'list_skills(vi) trả mô tả gốc',
    translated_vi['description'] == 'Lưu note nhanh' and translated_vi['name'] == 'Ghi chú',
)
check(
    'skill CHƯA dịch vẫn có mô tả khi đọc bằng tiếng Anh (không biến mất khỏi router)',
    english_list['chua-dich']['description'] == 'Mô tả chỉ có tiếng Việt',
)
check(
    'ngôn ngữ chưa ai dịch gì cũng không làm rỗng danh sách',
    all(row['description'] for row in skill_router.list_skills(brain, 'th')),
)

manifests = by_slug(skill_router.list_skill_manifests(brain, 'en'))
check(
    'manifest (Phase 8) cũng theo ngôn ngữ',
    manifests['co-ban-dich']['description'] == 'Save a note fast',
)

# ---- 3b. Phase 8: skill scoring is WORD OVERLAP, so here language changes BEHAVIOUR ----
# The Phase 8 source ranks with skill_finder, which compares the words of the request with the
# skill's text; no model reads it. An English request against a Vietnamese description scores far
# lower, so the description in the request's language (`description_<lang>`) is what makes the
# skill found.
lazy_source = lazy_skill_runtime.LazySkillSource(capability_registry.CapabilityRegistry())
english_request = 'save a note fast'
score_en = lazy_source.resolve(brain, english_request, lang='en').score
score_vi = lazy_source.resolve(brain, english_request, lang='vi').score
check(f'câu tiếng Anh chấm trên mô tả tiếng Anh có điểm ({score_en:.2f})', score_en > 0.24)
check(
    f'cùng câu đó chấm trên mô tả tiếng Việt thì KHÔNG đủ điểm ({score_vi:.2f})',
    score_vi < score_en,
)

# The cache must be split by language. Otherwise whichever manifest set the first turn loaded is
# used for every later turn, so changing language in Settings keeps scoring in the old one,
# silently.
cache_keys = set(lazy_source._refresh_cache)
check('CANARY: cache manifest tách theo ngôn ngữ', len(cache_keys) == 2)
check('và khoá cache có mang mã ngôn ngữ', {key[1] for key in cache_keys} == {'en', 'vi'})

# ---- 4. Capping descriptions while mirroring: translations too, and NEVER the skill body ----
overlong_vi = 'V' * (DESC_CAP + 40)
overlong_en = 'E' * (DESC_CAP + 40)
body_example = 'M' * (DESC_CAP + 40)
original = (
    f'---\nname: X\ndescription: {overlong_vi}\ndescription_en: {overlong_en}\n'
    'group: AI\n---\n\n# Hướng dẫn\n\nVí dụ frontmatter cho skill mới:\n\n'
    f'```yaml\ndescription: {body_example}\n```\n'
)
capped = system_sync._cap_desc(original, DESC_CAP)
check('cắt được (có chỗ vượt trần)', capped is not None)
if capped:
    capped_meta, capped_body = skill_router.split_frontmatter(capped)
    check(
        'bản GỐC bị cắt về đúng trần',
        len(pick(capped_meta, 'description', 'vi')) <= DESC_CAP,
    )
    # The point of the whole change: before stage 5 the regex only matched the `description`
    # key, so an English description of any length went into the fixed opening of every turn.
    check(
        'bản DỊCH cũng bị cắt về đúng trần',
        len(pick(capped_meta, 'description', 'en')) <= DESC_CAP,
    )
    # The old single-key version dodged this by luck (it took the FIRST match). Scanning several
    # keys without stopping at the end of the frontmatter would edit the sample YAML in the body.
    check(
        'CANARY: dòng `description:` trong THÂN skill KHÔNG bị đụng tới',
        body_example in capped_body,
    )

check(
    'không có gì vượt trần thì trả None (không ghi lại file vô ích)',
    system_sync._cap_desc(
        '---\nname: X\ndescription: ngắn\ndescription_en: short\n---\n\nthân\n', DESC_CAP
    )
    is None,
)
check(
    'file không có frontmatter thì không đụng vào',
    system_sync._cap_desc('description: ' + 'Z' * 400 + '\n', DESC_CAP) is None,
)

# ---- 5. GUARD: editing a skill in the UI must NOT erase its translations ----
# The Skills page form only sends {name, description, group}. Blindly overwriting the
# frontmatter would erase the translations on every Save without anyone noticing, and system
# skills would quietly fall back to Vietnamese for English users.
main_source = pathlib.Path(SERVER, 'main.py').read_text(encoding='utf-8')
save_handler = main_source[main_source.find('async def save_skill(') :]
save_handler = save_handler[: save_handler.find('@app.post("/skills/delete")')]
check(
    'CANARY: POST /skills đọc frontmatter cũ trước khi ghi đè',
    '_read_md(skill_md)' in save_handler,
)
check('CANARY: POST /skills giữ lại khoá bản dịch', 'la_khoa_ngon_ngu' in save_handler)

shutil.rmtree(brain, ignore_errors=True)

print()
if _loi:
    print(f'ĐỎ {len(_loi)} mục: ' + '; '.join(_loi[:4]))
    sys.exit(1)
print('Tất cả xanh.')
