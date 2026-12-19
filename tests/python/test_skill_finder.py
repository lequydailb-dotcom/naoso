"""skill_finder ranks skills against their full text. Plain script, fine for CI:

    python tests/run.py skill_finder

No pytest and no network. What it covers:
  - the quality bar on the synthetic 44-skill brain (tests/fixtures/skill_routing_cases.json): the
    right skill shows up for almost every request that has one, a request with no matching skill
    preloads nothing, and the new ranking beats both the old router list and the old Phase 8 picker;
  - Vietnamese: accents matter ("bán" vs "bạn", "về" vs "vẽ"), phrases count, and a Vietnamese
    request can land on a skill described in English;
  - a short follow-up ranked by earlier messages, a skill called by its slug, words past char 150;
  - learning: a miss teaches the skill the request, a hit is counted, the sidecar outlives a restart;
  - where it surfaces: naota_use_skill(find=...) and a mistyped name, the tool search,
    find_skills() inside naota_code, the turn head in main, the Phase 8 lazy skill source;
  - nothing raises, and the new files contain no long dash.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-skillfinder-'))
sys.path.insert(0, str(ROOT / 'tools'))

import skill_finder as sf  # noqa: E402
import skill_routing_bench as bench  # noqa: E402

misses = []


def check(label, passed, info=''):
    extra = f'  [{info}]' if info and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + extra)
    if not passed:
        misses.append(label)


def make_brain(skills):
    return bench.write_brain(skills, Path(tempfile.mkdtemp(prefix='naota-skillfinder-brain-')))


def slug_list(matches):
    return [match.slug for match in matches]


def top(brain, request, *history, **kw):
    """Slug of the best suggestion as a one-item list (empty when nothing is suggested)."""
    return slug_list(sf.suggest(brain, request, *history, **kw))[:1]


def skill(name, group, description):
    return {'name': name, 'group': group, 'description': description}


fixture_path = ROOT / 'tests' / 'fixtures' / 'skill_routing_cases.json'
FIXTURE = json.loads(fixture_path.read_text(encoding='utf-8'))
MAIN_BRAIN = make_brain(FIXTURE['skills'])

# 1. The quality bar on the fixture.
sf.reset_memory()
score = bench.evaluate(MAIN_BRAIN, FIXTURE['cases'])
print(bench.report(score))
fixture_sizes = len(FIXTURE['skills']) == 44 and score['positive'] == 54
check('the fixture has 44 skills and 54 requests with a right skill', fixture_sizes)
shown = score['new_shown']
check('the right skill is among the suggestions for at least 50 of 54', shown >= 50, shown)
for label, field, rule in (
    ('the right skill comes first for at least 48 of 54', 'new_top', lambda n: n >= 48),
    ('at most 2 of 8 requests no skill fits get a suggestion', 'false', lambda n: n <= 2),
    ('nothing is preloaded for a request no skill fits', 'false_load', lambda n: n == 0),
    ('a wrong body is preloaded at most once', 'wrong_load', lambda n: n <= 1),
):
    check(label, rule(score[field]), score[field])
check('better than the old router list', shown > score['old_list'] + 15, (shown, score['old_list']))
check(
    'better than the old Phase 8 selector',
    shown > score['old_pick'] + 10,
    (shown, score['old_pick']),
)

# 2. Vietnamese words, phrases and a second language.
sf.reset_memory()
invoice_text = (
    'Helps with routine office paperwork of many kinds, keeps things tidy and consistent, and '
    'saves time on repetitive formatting work for the team. '
    'Also reconciles supplier invoices against purchase orders.'
)
VI_BRAIN = make_brain(
    {
        'sales-page': skill(
            'Trang bán hàng', 'Marketing', 'Viết trang bán hàng dài cho khoá học và ebook.'
        ),
        'habit': skill('Thói quen', 'Cá nhân', 'Xây thói quen mới, theo dõi chuỗi ngày.'),
        'weather': skill('Thời tiết', 'Cá nhân', 'Báo thời tiết và gợi ý mặc gì hôm nay.'),
        'paint': skill('Paint', 'Art', 'Paint an original image in a watercolor style.'),
        'late-words': skill('Report helper', 'Ops', invoice_text),
    }
)
vi_cases = [
    (
        "'bán hàng' keeps 'bán' (folded it is 'bạn', a stop word)",
        top(VI_BRAIN, 'viết trang bán hàng cho khoá học') == ['sales-page'],
    ),
    (
        "'thời tiết' finds the weather skill, not the habit one ('thói' folds the same)",
        top(VI_BRAIN, 'thời tiết hôm nay thế nào') == ['weather'],
    ),
    (
        "'về' (about) is not 'vẽ' (draw): no painting skill for a question about something",
        'paint' not in slug_list(sf.suggest(VI_BRAIN, 'kể anh nghe về chuyện hôm qua')),
    ),
    (
        "a Vietnamese request reaches an English description ('vẽ tranh màu nước' -> paint)",
        top(VI_BRAIN, 'vẽ tranh màu nước con mèo') == ['paint'],
    ),
    (
        "typed without marks it still works ('viet trang ban hang')",
        'sales-page' in slug_list(sf.suggest(VI_BRAIN, 'viet trang ban hang cho khoa hoc')),
    ),
]
for label, passed in vi_cases:
    check(label, passed)
late = top(VI_BRAIN, 'reconcile supplier invoices against purchase orders')
check(
    'words after character 150 of a description count (the old router cut them)',
    late == ['late-words'],
)
named = top(MAIN_BRAIN, 'dùng skill thu-tay-email-sequence nhé')
check('a skill named outright comes first', named == ['thu-tay-email-sequence'])
check('a request that is only a one-word slug is that skill', top(VI_BRAIN, 'paint') == ['paint'])
check('a greeting gets no suggestion', sf.suggest(MAIN_BRAIN, 'chào em, khoẻ không') == [])

# 3. Follow-ups lean on what was said before.
follow = top(MAIN_BRAIN, 'ok làm tiếp đi', ['viết kịch bản video tiktok 30 giây'])
check("'ok làm tiếp đi' is ranked by the previous message", follow == ['video-script'])
self_contained = top(MAIN_BRAIN, 'soát lỗi chính tả bài viết này', ['lịch trình đi Đà Lạt'])
check(
    'a request that says enough is not pulled away by the previous message',
    self_contained == ['proofread-vietnamese'],
)

# 4. How the suggestion block is rendered.
rendered = sf.render_suggestions(sf.suggest(MAIN_BRAIN, 'viết email chăm sóc khách sau khi mua'))
email_desc = FIXTURE['skills']['thu-tay-email-sequence']['description']
check('the block opens with the English head', rendered.startswith(sf.SUGGESTIONS_HEAD))
check('the description is whole, not cut at 150', len(email_desc) > 150 and email_desc in rendered)
check('nothing to suggest renders nothing', sf.render_suggestions([]) == '')
stripped = sf.strip_suggestions(f'{rendered}\n\nviết email cho khách')
check(
    'readers of the request get it without the suggestions block',
    stripped == 'viết email cho khách' and sf.strip_suggestions('plain message') == 'plain message',
)
engine_src = (SERVER / 'engine.py').read_text(encoding='utf-8')
check(
    'the API engine loop notes the request without the block',
    'skill_finder.strip_suggestions(text)' in engine_src,
)
bulky = [sf.Match(f's{n}', f'S{n}', 'G', 'x' * 3000, 9.0, 1.0) for n in range(3)]
check('the block keeps to its budget', len(sf.render_suggestions(bulky)) < sf.SUGGEST_CHARS + 3200)

# 5. Learning from what the agent actually loaded.
sf.reset_memory()
picked = ('video-script', 'sales-funnel-8-plus-2', 'digital-product-creator', 'content-calendar')
LEARN_BRAIN = make_brain(
    {slug: FIXTURE['skills'][slug] for slug in (*picked, 'proofread-vietnamese')}
)
hoi_an = 'dựng khoảnh khắc nổi bật phố cổ Hội An'
initial = sf.suggest(LEARN_BRAIN, hoi_an, session='s1')
check('before learning, no skill has these words', initial == [], slug_list(initial))
sf.note_suggested(LEARN_BRAIN, 's1', slug_list(initial), hoi_an)
taught = sf.note_load(LEARN_BRAIN, 'video-script', 's1')
check('a load the suggestions missed teaches the skill the request', taught == 'learned')
sidecar_file = LEARN_BRAIN / 'Naota' / 'skill-routing.json'
sidecar = json.loads(sidecar_file.read_text(encoding='utf-8'))
first_learned = sidecar['skills']['video-script']['learned'][0]
check('the request is in the sidecar', first_learned['text'] == hoi_an)
sf.reset_memory()  # same as restarting the app
later = slug_list(sf.suggest(LEARN_BRAIN, 'khoảnh khắc nổi bật phố cổ', session='s2'))
check(
    'after a restart a similar request finds the learned skill first',
    later[:1] == ['video-script'],
    later,
)
sf.note_suggested(LEARN_BRAIN, 's3', ['video-script'], 'làm cái quảng bá ngắn cho kênh')
check(
    'a load of a suggested skill is a hit', sf.note_load(LEARN_BRAIN, 'video-script', 's3') == 'hit'
)
check(
    'a load with no turn behind it teaches nothing',
    sf.note_load(LEARN_BRAIN, 'video-script', '') == '',
)
dropped = sf.forget(LEARN_BRAIN, 'video-script')
check(
    'learned requests can be forgotten', dropped and sf.learned(LEARN_BRAIN, 'video-script') == []
)

# 6. The index tracks the skill files on disk.
sf.reset_memory()
EDIT_BRAIN = make_brain(
    {
        'a': skill('A', 'G', 'Write wedding speeches.'),
        'b': skill('B', 'G', 'Plan garden layouts.'),
    }
)


def search_slugs(brain, query):
    return [hit['slug'] for hit in sf.search(brain, query)]


check('ranked by the current text', search_slugs(EDIT_BRAIN, 'wedding speech toast')[:1] == ['a'])
skill_b = EDIT_BRAIN / 'skills' / 'b' / 'SKILL.md'
rewritten = skill_b.read_text(encoding='utf-8').replace(
    'Plan garden layouts.', 'Write wedding speeches and toasts, best man and maid of honour.'
)
skill_b.write_text(rewritten, encoding='utf-8')
stat = skill_b.stat()
os.utime(skill_b, (stat.st_atime, stat.st_mtime + 5))
moved_up = search_slugs(EDIT_BRAIN, 'best man wedding toast')[:1] == ['b']
check('an edited skill is ranked by its new text', moved_up)
parked = EDIT_BRAIN / 'skills' / '.disabled'
parked.mkdir()
(EDIT_BRAIN / 'skills' / 'a').rename(parked / 'a')
check(
    'a disabled skill is never found', 'a' not in search_slugs(EDIT_BRAIN, 'wedding speech toast')
)

# 7. Bad input never raises.
messy = make_brain({'ok': skill('Ok', 'G', 'Translate documents.')})
broken_dir = messy / 'skills' / 'broken'
broken_dir.mkdir()
(broken_dir / 'SKILL.md').write_bytes(b'---\ndescription: [unclosed\n---\n\xff\xfe')
survivor = 'ok' in search_slugs(messy, 'translate this document to English')
check('a broken skill file does not break the others', survivor)
nowhere = sf.suggest(Path('/nonexistent/brain/x'), 'anything')
check('a missing brain is no suggestion', nowhere == [])
check('turn_block never raises', sf.turn_block(None, 'x') == '')

# 8. naota_use_skill, the tool search and naota_code.
import mcp_hub  # noqa: E402
import code_mode  # noqa: E402

sf.reset_memory()
tool_specs, tool_routes = mcp_hub._builtin_tools('full', MAIN_BRAIN)
use_skill = [spec for spec in tool_specs if spec['fn'] == 'naota_use_skill']
use_desc = use_skill[0]['description']
check('naota_use_skill names the skills', 'thu-tay-email-sequence' in use_desc)
check('naota_use_skill no longer carries descriptions', email_desc[:60] not in use_desc)
check('naota_use_skill takes find=', 'find' in use_skill[0]['schema']['properties'])


def call_use_skill(args):
    return asyncio.run(tool_routes['naota_use_skill']['call'](args))


answer = call_use_skill({'find': 'chuỗi email chăm sóc khách hàng'})
check(
    'find= returns the best skills with their whole description',
    'thu-tay-email-sequence' in answer and email_desc in answer,
    answer[:200],
)
answer = call_use_skill({'name': 'email-sequence'})
check(
    'a wrong name answers with the closest skills',
    answer.startswith('ERROR') and 'thu-tay-email-sequence' in answer,
    answer[:200],
)
check('neither name nor find is a clear error', call_use_skill({}).startswith('ERROR'))

_, lazy = mcp_hub._lazy_tools_and_route([], {}, use_skill, tool_routes, 8, scope=str(MAIN_BRAIN))
raw = asyncio.run(lazy['naota_search_tools']['call']({'query': 'soát lỗi chính tả tiếng Việt'}))
parsed = {} if not raw.strip().startswith('{') else json.loads(raw)
listed = parsed.get('skills') or []
check(
    'the tool search returns skills with their whole description',
    any(entry['name'] == 'proofread-vietnamese' for entry in listed),
    raw[:300],
)
check('and says how to load one', 'naota_use_skill' in (parsed.get('skills_note') or ''))

query = {'query': 'dự báo dòng tiền'}
ran, output = asyncio.run(code_mode._dispatch({}, code_mode.SKILL_SEARCH, query, str(MAIN_BRAIN)))
check(
    'find_skills() in naota_code reads the skill index',
    ran and json.loads(output)[0]['slug'] == 'cashflow-forecast',
    output[:200],
)
check('find_skills() needs a brain', code_mode._dispatch.__code__.co_argcount == 4)
check('naota_code tells the model about find_skills()', 'find_skills(' in code_mode.DESCRIPTION)
check('the child script defines find_skills()', 'def find_skills(' in code_mode.CHILD)

# 9. The turn head built in main, and every lane putting it first.
import main  # noqa: E402

sf.reset_memory()
brain_str = str(MAIN_BRAIN)
youtube_q = 'tóm tắt video youtube này giúp anh'
head = main._skill_turn_head(brain_str, 'sess-1', youtube_q)
check(
    'main._skill_turn_head opens with the suggestions',
    head.startswith(sf.SUGGESTIONS_HEAD) and 'youtube-summary' in head,
    head[:200],
)
check(
    'a non-text message gets nothing',
    main._skill_turn_head(brain_str, 's', [{'type': 'image'}]) == '',
)
without = main._skill_turn_head(brain_str, 's', youtube_q, exclude=('youtube-summary',))
check('a skill already loaded this turn is left out', 'youtube-summary' not in without)
history = [
    dict(role='user', content='viết kịch bản video tiktok 30 giây'),
    dict(role='assistant', content='...'),
    dict(role='user', content='ok làm tiếp đi'),
]
from_history = main._skill_turn_head(brain_str, 's', 'ok làm tiếp đi', history)
check('the stored history ranks a follow-up', 'video-script' in from_history)
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')


def function_body(name):
    """Source of one top-level async function of main.py, up to the next one."""
    start = main_src.index(f'async def {name}(')
    return main_src[start : main_src.index('\nasync def ', start + 10)]


CLI_MARK = '_with_skills(await t.skills_head(plan), current)'
lanes = [
    ('Grok', function_body('_turn_lane_grok'), CLI_MARK),
    ('Antigravity', function_body('_turn_lane_antigravity'), CLI_MARK),
    ('Codex', function_body('_turn_lane_codex'), CLI_MARK),
    ('API engines', function_body('_api_full_turn'), 'skills = await t.skills_head('),
    (
        'Claude Code',
        function_body('_turn_lane_claude'),
        '_with_skills(await t.skills_head(plan), prompt)',
    ),
    ('channels', main_src, 'engine_prompt = skill_head + "\\n\\n" + text'),
]
for lane_name, source_text, mark in lanes:
    check(f'the {lane_name} lane puts the suggestions at the head of the turn', mark in source_text)
plain_kept = 'question["content"] = turn.text' in main_src
check('the channel API lane keeps the plain message in its history', plain_kept)

# 10. The Phase 8 lazy skill source.
from capability_registry import CapabilityRegistry  # noqa: E402
from lazy_skill_runtime import LazySkillSource  # noqa: E402

sf.reset_memory()
registry_dir = Path(tempfile.mkdtemp(prefix='naota-skillfinder-reg-'))
lazy_source = LazySkillSource(CapabilityRegistry(registry_dir))
choice = lazy_source.resolve(
    MAIN_BRAIN, 'lên thực đơn bữa cơm gia đình cả tuần, kèm danh sách đi chợ'
)
check(
    "a clear request preloads that skill's body",
    (choice.action, choice.slug) == ('load', 'meal-planner'),
    (choice.action, choice.reason, choice.slug),
)
choice = lazy_source.resolve(MAIN_BRAIN, 'doanh thu hôm nay bao nhiêu')
check(
    'a request no skill fits preloads nothing and does not fall back',
    choice.action == 'none',
    (choice.action, choice.reason),
)

# 11. No long dash (em or en) in the files this feature added.
NEW_FILES = (
    'server/skill_finder.py',
    'tools/skill_routing_bench.py',
    'tests/fixtures/skill_routing_cases.json',
    'tests/python/test_skill_finder.py',
)
for relative in NEW_FILES:
    content = (ROOT / relative).read_text(encoding='utf-8')
    clean = not any(chr(code) in content for code in (0x2014, 0x2013))
    check(f'no long dash in {relative}', clean)

if misses:
    print(f'\nFAILED {len(misses)}: ' + '; '.join(misses))
    sys.exit(1)
print('\nall skill_finder checks passed')
