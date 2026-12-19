"""Skills page: a skill bundle must travel out of NAOTA and back in without losing anything.

    python tests/run.py trang_ky_nang      (KHÔNG mạng)

The complaint was that skills were awkward once moved elsewhere. Both directions are covered:
  1. Export writes the standard layout skills/<slug>/SKILL.md, so unpacking it into .claude is
     enough for Claude Code to pick the skills up (and the page needs no format picker).
  2. Import of a .zip holding several sibling skill folders (someone zipped another tool's whole
     skills folder) used to keep only the first skill and silently drop the rest.
Also: the 1,024-character description limit in studio.js has to equal the router's limit.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import io
import re
import sys
import tempfile
import zipfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import share_bundle  # noqa: E402
import skill_router  # noqa: E402

failed_labels = []


def expect(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


def skill_md(title, body=''):
    return f'---\nname: {title}\ndescription: mô tả {title}\n---\n# {title}\n{body}'


def pack(entries):
    """Zip a {path inside the archive: text} mapping in memory."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for arcname, text in entries.items():
            archive.writestr(arcname, text)
    return buffer.getvalue()


def empty_brain():
    """A throwaway brain with the three folders share_bundle reads and writes."""
    root = Path(tempfile.mkdtemp(prefix='naota-kynang-'))
    folders = {
        'agents_dir': root / 'agents',
        'workflows_dir': root / 'workflows',
        'skills_root': root / 'skills',
    }
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    return folders


def import_into_new_brain(entries):
    folders = empty_brain()
    result = share_bundle.import_bundle(pack(entries), 'goi.zip', **folders)
    return result, folders['skills_root']


def seed_skill(skills_root, slug, text):
    (skills_root / slug).mkdir()
    (skills_root / slug / 'SKILL.md').write_text(text, encoding='utf-8')


# Part 1: three sibling skill folders all arrive, Mac junk does not.
result, skills = import_into_new_brain(
    {
        '__MACOSX/viet-email/._SKILL.md': 'rác mac',
        'tom-tat/SKILL.md': skill_md('Tóm tắt'),
        'chot-don/SKILL.md': skill_md('Chốt đơn'),
        'viet-email/mau/thu.md': 'mẫu thư',
        'viet-email/SKILL.md': skill_md('Viết email'),
    }
)
expect(
    'CANARY: gói 3 thư mục skill nhập đủ 3',
    sorted(result['imported']) == ['skill:chot-don', 'skill:tom-tat', 'skill:viet-email'],
    result,
)
expect('không lỗi', not result['errors'], result['errors'])
attachment = skills / 'viet-email' / 'mau' / 'thu.md'
expect(
    'file phụ của skill đi theo đúng thư mục', attachment.read_text(encoding='utf-8') == 'mẫu thư'
)
expect(
    'rác __MACOSX không thành skill',
    not any('macosx' in entry.name.lower() for entry in skills.iterdir()),
)

# Part 2: the skills sit under one wrapping folder, whatever its name.
result, skills = import_into_new_brain(
    {'skills/a-b/SKILL.md': skill_md('Alpha'), 'skills/c-d/SKILL.md': skill_md('Beta')}
)
both_present = all((skills / slug / 'SKILL.md').is_file() for slug in ('a-b', 'c-d'))
expect(
    'gói có thư mục skills/ bọc ngoài vẫn nhập đủ',
    both_present,
    sorted(entry.name for entry in skills.iterdir()),
)
result, skills = import_into_new_brain(
    {'bo-skill/x/SKILL.md': skill_md('Xa'), 'bo-skill/y/SKILL.md': skill_md('Yen')}
)
expect(
    'thư mục bọc ngoài tên bất kỳ cũng nhập đủ',
    sorted(result['imported']) == ['skill:xa', 'skill:yen'],
    result,
)

# Part 3: layouts that already worked keep working.
result, skills = import_into_new_brain({'SKILL.md': skill_md('Một mình'), 'tham-khao.md': 'phụ'})
expect(
    'SKILL.md ở gốc gói = MỘT skill, kèm file phụ',
    result['imported'] == ['skill:mot-minh'] and (skills / 'mot-minh' / 'tham-khao.md').is_file(),
    result,
)
result, skills = import_into_new_brain(
    {'cha/SKILL.md': skill_md('Cha'), 'cha/vi-du/SKILL.md': skill_md('Con')}
)
nested_kept = (skills / 'cha' / 'vi-du' / 'SKILL.md').is_file()
expect(
    'SKILL.md nằm SÂU hơn thuộc về thư mục cha, không tách thành skill riêng',
    result['imported'] == ['skill:cha'] and nested_kept,
    result,
)
result, skills = import_into_new_brain(
    {'a/SKILL.md': 'không frontmatter', 'b/SKILL.md': skill_md('Bê')}
)
expect(
    "skill không có 'name' lấy tên thư mục, không làm hỏng skill bên cạnh",
    sorted(result['imported']) == ['skill:a', 'skill:be'],
    result,
)

# Part 4: a name clash skips only the clashing skill; the new one still lands.
folders = empty_brain()
seed_skill(folders['skills_root'], 'viet-email', skill_md('Viết email', 'bản cũ'))
incoming = pack(
    {
        'viet-email/SKILL.md': skill_md('Viết email', 'bản mới'),
        'chot-don/SKILL.md': skill_md('Chốt đơn'),
    }
)
result = share_bundle.import_bundle(incoming, 'g.zip', **folders)
expect(
    'trùng thì bỏ qua cái trùng, cái mới vẫn vào',
    result['skipped'] == ['skill:viet-email'] and result['imported'] == ['skill:chot-don'],
    result,
)
kept_text = (folders['skills_root'] / 'viet-email' / 'SKILL.md').read_text(encoding='utf-8')
expect('bản cũ không bị ghi đè khi không tick ghi đè', 'bản cũ' in kept_text)

# Part 5: export uses the standard layout, and the export imports cleanly into another brain.
folders = empty_brain()
seed_skill(folders['skills_root'], 'viet-email', skill_md('Viết email'))
seed_skill(folders['skills_root'], 'chot-don', skill_md('Chốt đơn'))
bundle, _filename = share_bundle.build_bundle('skill', ['viet-email', 'chot-don'], **folders)
exported = zipfile.ZipFile(io.BytesIO(bundle))
exported_names = set(exported.namelist())
expect(
    'gói xuất có cấu trúc chuẩn skills/<slug>/SKILL.md (giải nén vào .claude là dùng được)',
    {'skills/viet-email/SKILL.md', 'skills/chot-don/SKILL.md'} <= exported_names,
    exported_names,
)
result, skills = import_into_new_brain(
    {name: exported.read(name).decode('utf-8') for name in exported_names}
)
expect(
    'gói xuất nhập lại vào brain khác đủ cả hai',
    sorted(result['imported']) == ['skill:chot-don', 'skill:viet-email'],
    result,
)

# Part 6: the form's description limit matches the router, and the server still enforces it.
studio_js = (ROOT / 'dashboard' / 'studio.js').read_text(encoding='utf-8')
limit_match = re.search(r'const SKILL_DESC_MAX = (\d+);', studio_js)
router_limit = skill_router.SKILL_DESC_MAX
expect('studio.js khai trần mô tả', bool(limit_match))
expect(
    'CANARY: trần mô tả ở trang bằng skill_router.SKILL_DESC_MAX',
    bool(limit_match) and int(limit_match.group(1)) == router_limit,
    limit_match and limit_match.group(1),
)
expect(
    'server vẫn từ chối mô tả quá trần (form chỉ báo trước, không thay chốt chặn)',
    skill_router.validate_description('x' * (router_limit + 1)) is not None
    and skill_router.validate_description('x' * router_limit) is None,
)

if failed_labels:
    print(f'\nFAIL {len(failed_labels)} muc: ' + ', '.join(failed_labels))
    sys.exit(1)
print('\nOK - test_trang_ky_nang: tat ca pass')
