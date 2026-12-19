"""Agent tags: an agent can carry several tags and the legacy group becomes one tag. Run by hand or CI:

    python tests/run.py agent_tags

Contract: agent-tags. Behaviour is checked through the app's real HTTP surface (TestClient) on
throwaway brains: migrating old files, adding, removing, renaming and deleting tags, old clients
that only send `group`, two concurrent writers, a write failing halfway, Unicode normalisation,
bundle export and import, and the guarantee that tags never touch identity, sessions or Resonance.

No network and no model calls. No em dash characters anywhere.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-tags-state-')
os.environ.setdefault('NAOTA_STATE_DIR', STATE)

import agent_tags  # noqa: E402
import httpx  # noqa: E402
import main  # noqa: E402
import share_bundle  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

DEFAULT_BODY = 'Bạn là trợ lý. Giữ giọng gần gũi.'
# "Viết" spelled with combining marks (NFD) instead of the precomposed letter.
VIET_NFD = 'Vie\u0302\u0301t'

_fails = []


def check(label, passed, detail=''):
    suffix = '  [' + str(detail)[:300] + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        _fails.append(label)


main.cfgmod.gate_active = lambda: False
client = TestClient(main.app, base_url='http://127.0.0.1')


def new_brain(prefix):
    brain = Path(tempfile.mkdtemp(prefix=prefix))
    for folder in ('agents', 'workflows'):
        (brain / folder).mkdir(parents=True)
    return brain


def agent_frontmatter(name, slug, role='x', *, group=None, tags=None, extra=''):
    lines = ['type: agent', f'name: {name}', f'slug: {slug}', f'role: {role}']
    if group is not None:
        lines.append(f'group: {group}')
    if tags is not None:
        lines.append('tags:' + ''.join(f'\n- {tag}' for tag in tags) if tags else 'tags: []')
    return '\n'.join(lines) + '\n' + extra


def write_agent(brain, slug, frontmatter, body=DEFAULT_BODY):
    path = brain / 'agents' / f'{slug}.md'
    path.write_text(f'---\n{frontmatter}---\n{body}\n', encoding='utf-8')


def read_agent(brain, slug):
    return main._read_md(brain / 'agents' / f'{slug}.md')


def stored_tags(brain, slug):
    return read_agent(brain, slug)[0].get('tags')


def listed(brain):
    return client.get('/agents', params={'brain': str(brain), 'prompt': '0'}).json()['agents']


def listed_agent(brain, slug):
    return next(agent for agent in listed(brain) if agent['slug'] == slug)


def post_meta(brain, slug, kind='agent', **form):
    return client.post(
        '/capability/meta', data={**form, 'kind': kind, 'slug': slug, 'brain': str(brain)}
    )


def save_form(brain, **fields):
    return client.post('/agents', data={'brain': str(brain), **fields})


def rename_tag(brain, old, new):
    return client.post(
        '/agents/tags/rename', data={'brain': str(brain), 'from_tag': old, 'to_tag': new}
    )


def delete_tag(brain, tag):
    return client.post('/agents/tags/delete', data={'brain': str(brain), 'tag': tag})


def delete_agent(brain, slug):
    return client.post('/agents/delete', data={'brain': str(brain), 'slug': slug})


def as_json(*tags):
    return json.dumps(list(tags), ensure_ascii=False)


def legacy_bundle(name, slug, group):
    return ('---\n' + agent_frontmatter(name, slug, group=group) + '---\nthân\n').encode('utf-8')


def import_into(brain, payload, filename):
    share_bundle.import_bundle(
        payload,
        filename,
        agents_dir=brain / 'agents',
        workflows_dir=brain / 'workflows',
        skills_root=brain / 'skills',
    )


def capability_meta_call(brain, slug, **overrides):
    """Call the capability_meta route function directly, every form field spelled out."""
    fields = {
        'kind': 'agent',
        'slug': slug,
        'brain': str(brain),
        'pinned': None,
        'group': None,
        'tags': None,
        'add_tags': None,
        'remove_tags': None,
    }
    fields.update(overrides)
    return main.capability_meta(**fields)


BRAIN_A = new_brain('naota-tags-a-')
BRAIN_B = new_brain('naota-tags-b-')

# Resonance and the engine must stay untouched while tags change: both are replaced with traps
# that remember being hit.
touched = []


def trapped_store(*args, **kwargs):
    touched.append('resonance_store')
    raise RuntimeError('cham')


def trapped_engine(*args, **kwargs):
    touched.append('engine')


main._resonance_store = trapped_store
main._resonance_engine = trapped_engine


def legacy_files_migrate_safely():
    """Sections 1-2: old files read correctly and migrating them twice changes nothing more."""
    write_agent(
        BRAIN_A,
        'mk',
        agent_frontmatter('MK', 'mk', 'tiếp thị', group='Marketing', extra='model: sonnet\n'),
    )
    write_agent(BRAIN_A, 'khong-nhom', agent_frontmatter('Không nhóm', 'khong-nhom'))
    write_agent(BRAIN_A, 'chung-that', agent_frontmatter('Chung thật', 'chung-that', group='Chung'))
    write_agent(BRAIN_A, 'nhom-rong', agent_frontmatter('Nhóm rỗng', 'nhom-rong', group="''"))

    check(
        '1 file cũ group: Marketing đọc thành tags [Marketing]',
        listed_agent(BRAIN_A, 'mk')['tags'] == ['Marketing'],
    )
    check(
        '2 file không có group vẫn hiện, chưa gắn tag',
        listed_agent(BRAIN_A, 'khong-nhom')['tags'] == [],
    )
    check('2 group rỗng: chưa gắn tag', listed_agent(BRAIN_A, 'nhom-rong')['tags'] == [])
    check(
        '2 group: Chung THẬT thành tag Chung (khác nhãn mặc định)',
        listed_agent(BRAIN_A, 'chung-that')['tags'] == ['Chung'],
    )
    check(
        '2 đọc danh sách KHÔNG ghi file (không có khoá tags sau khi tải)',
        'tags' not in read_agent(BRAIN_A, 'mk')[0],
    )
    for _attempt in range(2):
        post_meta(BRAIN_A, 'mk', pinned='1')
    meta, body = read_agent(BRAIN_A, 'mk')
    check(
        '1 lưu (ghim) hai lần: tags [Marketing] không nhân đôi, gương group đúng',
        meta.get('tags') == ['Marketing'] and meta.get('group') == 'Marketing',
        meta,
    )
    check(
        '1 chuyển đổi giữ nội dung và khoá khác',
        'Bạn là trợ lý' in body
        and meta.get('model') == 'sonnet'
        and meta.get('role') == 'tiếp thị'
        and meta.get('pinned') is True,
        meta,
    )


def several_tags_add_and_remove():
    """Sections 3-4: many tags per agent, adding, removing one, removing all."""
    reply = post_meta(BRAIN_A, 'mk', add_tags=as_json('Viết nội dung'))
    check(
        '4 gắn tag mới giữ tag cũ',
        reply.json().get('tags') == ['Marketing', 'Viết nội dung'],
        reply.text,
    )
    agents = listed(BRAIN_A)
    check(
        '3 agent nhiều tag xuất hiện MỘT lần trong danh sách',
        [agent['slug'] for agent in agents].count('mk') == 1,
    )
    check('3 tổng số agent không nhân đôi', len(agents) == 4, len(agents))
    reply = post_meta(BRAIN_A, 'mk', remove_tags=as_json('marketing'))
    check(
        '4 bỏ một tag (khác hoa thường) giữ tag còn lại',
        reply.json().get('tags') == ['Viết nội dung'],
        reply.text,
    )
    post_meta(BRAIN_A, 'mk', remove_tags=as_json('Viết nội dung'))
    meta, _ = read_agent(BRAIN_A, 'mk')
    check(
        '4 bỏ hết: file ghi tags: [] và xoá gương group',
        meta.get('tags') == [] and 'group' not in meta,
        meta,
    )
    check('4 bỏ hết rồi tải lại không hồi sinh nhóm cũ', listed_agent(BRAIN_A, 'mk')['tags'] == [])
    main._RESONANCE_STORE = None
    check(
        "4 sau 'khởi động lại' (đọc lại từ đĩa) vẫn rỗng",
        agent_tags.tags_of(read_agent(BRAIN_A, 'mk')[0]) == [],
    )
    reply = post_meta(BRAIN_A, 'mk', tags=as_json('A', 'B', 'a'))
    check(
        'thay cả tập bằng `tags` (bỏ trùng khoá)',
        reply.json().get('tags') == ['A', 'B'],
        reply.text,
    )
    reply = post_meta(BRAIN_A, 'mk', tags='[]')
    check('6 `tags: []` có chủ ý là bỏ hết', reply.json().get('tags') == [], reply.text)


def edit_form_without_tags_keeps_them():
    """Section 5: the edit form never sends tags, so saving it must leave them alone."""
    post_meta(BRAIN_A, 'mk', tags=as_json('Marketing', 'Viết nội dung'))
    post_meta(BRAIN_A, 'mk', pinned='1')
    save_form(
        BRAIN_A,
        slug='mk',
        name='MK mới',
        role='tiếp thị 2',
        prompt='Prompt mới.',
        model='opus',
        skills='',
        avatar_shape='star',
        avatar_palette='amber',
    )
    meta, body = read_agent(BRAIN_A, 'mk')
    check(
        '5 form không gửi tags giữ đủ tag', meta.get('tags') == ['Marketing', 'Viết nội dung'], meta
    )
    check(
        '5 form vẫn lưu tên/prompt/model/avatar và giữ ghim',
        meta.get('name') == 'MK mới'
        and body.strip() == 'Prompt mới.'
        and meta.get('model') == 'opus'
        and (meta.get('avatar') or {}).get('shape') == 'star'
        and meta.get('pinned') is True,
        meta,
    )
    created = save_form(BRAIN_A, name='Agent mới', role='x')
    fresh = read_agent(BRAIN_A, created.json()['slug'])[0]
    check(
        "agent mới không gửi tag: tags: [] (không ghi 'Chung' giả)",
        fresh.get('tags') == [] and 'group' not in fresh,
    )


def old_clients_that_only_send_group():
    """Section 6."""
    both_tags = ['Marketing', 'Viết nội dung']
    reply = post_meta(BRAIN_A, 'mk', group='Sales')
    check(
        '6 client cũ group-only trên agent nhiều tag: 409, không đổi gì',
        reply.status_code == 409
        and reply.json().get('code') == 'stale_client'
        and stored_tags(BRAIN_A, 'mk') == both_tags,
        reply.text,
    )
    reply = save_form(BRAIN_A, slug='mk', name='MK mới', role='x', group='Sales')
    check(
        '6 form cũ gửi group trên agent nhiều tag: 409, giữ tag',
        reply.status_code == 409 and stored_tags(BRAIN_A, 'mk') == both_tags,
        reply.text,
    )
    reply = post_meta(BRAIN_A, 'chung-that', group='Sales')
    check(
        '6 client cũ group-only trên agent một tag: thành đúng một tag',
        reply.json().get('tags') == ['Sales'],
        reply.text,
    )
    reply = post_meta(BRAIN_A, 'chung-that', group='X', add_tags=as_json('Y'))
    check(
        '6 gửi cùng group và tags: 400 rõ ràng',
        reply.status_code == 400 and reply.json().get('code') == 'group_and_tags',
        reply.text,
    )


def rename_merge_and_delete_tags():
    """Section 7."""
    write_agent(
        BRAIN_A, 'nd', agent_frontmatter('ND', 'nd', tags=['Viết nội dung', 'Kỹ thuật']), 'Thân ND.'
    )
    write_agent(BRAIN_B, 'mk2', agent_frontmatter('MK2', 'mk2', tags=['Marketing']), 'Thân MK2.')
    reply = rename_tag(BRAIN_A, 'Viết nội dung', 'Nội dung')
    outcome = reply.json()
    check(
        '7 đổi tên: đúng các agent có tag',
        reply.status_code == 200
        and sorted(outcome['changed']) == ['mk', 'nd']
        and not outcome['merged'],
        reply.text,
    )
    check(
        '7 đổi tên giữ tag khác và vị trí',
        read_agent(BRAIN_A, 'nd')[0]['tags'] == ['Nội dung', 'Kỹ thuật']
        and read_agent(BRAIN_A, 'mk')[0]['tags'] == ['Marketing', 'Nội dung'],
    )
    check('7 đổi tên giữ nội dung file', read_agent(BRAIN_A, 'nd')[1] == 'Thân ND.')
    check('7 brain khác không bị chạm', read_agent(BRAIN_B, 'mk2')[0]['tags'] == ['Marketing'])
    write_agent(BRAIN_A, 'kt', agent_frontmatter('KT', 'kt', tags=['Kỹ thuật']), 'Thân KT.')
    reply = rename_tag(BRAIN_A, 'Kỹ thuật', 'nội DUNG')
    outcome = reply.json()
    check(
        '7 đổi tên sang tag đã có: gộp, báo merged, không nhân đôi',
        outcome['merged'] and read_agent(BRAIN_A, 'nd')[0]['tags'] == ['Nội dung'],
        reply.text,
    )
    kt_meta = read_agent(BRAIN_A, 'kt')[0]
    check(
        '7 gộp dùng CÁCH VIẾT của tag đã có, kể cả agent chỉ mang tag cũ',
        outcome['tag'] == 'Nội dung' and kt_meta['tags'] == ['Nội dung'],
        (outcome, kt_meta),
    )
    reply = delete_tag(BRAIN_A, 'nội dung')
    check(
        '7 xoá tag chỉ gỡ nhãn, agent còn nguyên',
        reply.json()['ok']
        and (BRAIN_A / 'agents' / 'nd.md').is_file()
        and read_agent(BRAIN_A, 'nd')[0]['tags'] == []
        and read_agent(BRAIN_A, 'mk')[0]['tags'] == ['Marketing']
        and read_agent(BRAIN_A, 'nd')[1] == 'Thân ND.',
        reply.text,
    )
    check(
        '7 xoá tag ở brain này không chạm brain khác',
        read_agent(BRAIN_B, 'mk2')[0]['tags'] == ['Marketing'],
    )


def concurrent_writers_and_partial_failure():
    """Section 8."""
    write_agent(BRAIN_A, 'dua', agent_frontmatter('Đua', 'dua', tags=[]))
    errors = []

    def add_ten_tags(prefix):
        for index in range(10):
            try:
                asyncio.run(
                    capability_meta_call(BRAIN_A, 'dua', add_tags=as_json(f'{prefix}{index}'))
                )
            except Exception as error:  # noqa: BLE001
                errors.append(repr(error))

    writers = [threading.Thread(target=add_ten_tags, args=(prefix,)) for prefix in ('a', 'b')]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    final_tags = stored_tags(BRAIN_A, 'dua') or []
    expected = {f'{prefix}{index}' for prefix in 'ab' for index in range(10)}
    check(
        "8 hai 'tab' thêm tag cùng lúc: không mất tag nào",
        not errors and set(final_tags) == expected,
        (len(final_tags), errors),
    )

    for slug, name in (('loi-a', 'LA'), ('loi-b', 'LB')):
        write_agent(BRAIN_A, slug, agent_frontmatter(name, slug, tags=['Hỏng']))
    real_write = main._write_md

    def disk_full_for_b(path, meta, body):
        if Path(path).stem == 'loi-b':
            raise OSError('đĩa đầy')
        return real_write(path, meta, body)

    main._write_md = disk_full_for_b
    reply = delete_tag(BRAIN_A, 'Hỏng')
    main._write_md = real_write
    outcome = reply.json()
    check(
        '8 lỗi ghi giữa chừng: không báo thành công, nói rõ đã làm và chưa làm',
        reply.status_code == 500
        and outcome['ok'] is False
        and outcome['changed'] == ['loi-a']
        and [failure['slug'] for failure in outcome['failed']] == ['loi-b']
        and outcome.get('error'),
        reply.text,
    )
    check('8 file lỗi giữ nguyên tag', read_agent(BRAIN_A, 'loi-b')[0]['tags'] == ['Hỏng'])
    write_agent(BRAIN_A, 'yaml-hong', 'type: agent\nname: [hỏng\nrole: x\n')
    reply = post_meta(BRAIN_A, 'yaml-hong', add_tags=as_json('X'))
    raw_file = (BRAIN_A / 'agents' / 'yaml-hong.md').read_text(encoding='utf-8')
    check(
        '8 frontmatter hỏng: từ chối, không xoá sạch khoá',
        reply.status_code == 422 and 'name: [hỏng' in raw_file,
        reply.text,
    )


def normalisation_unicode_and_special_characters():
    """Section 9."""
    tricky = 'a: b # c [d] \'e\' "f" <script>x</script>'
    reply = post_meta(
        BRAIN_A, 'nd', tags=as_json('  Viết   nội\tdung ', 'viết nội dung', 'Viet noi dung', tricky)
    )
    saved = reply.json().get('tags')
    check(
        '9 gộp khoảng trắng, bỏ trùng hoa thường, giữ dấu (Viết khác Viet)',
        saved[:2] == ['Viết nội dung', 'Viet noi dung'],
        saved,
    )
    check(
        '9 ký tự đặc biệt qua YAML khứ hồi nguyên vẹn',
        read_agent(BRAIN_A, 'nd')[0]['tags'][2] == tricky and saved[2] == tricky,
    )
    post_meta(BRAIN_A, 'nd', tags=as_json('Viết'))
    reply = post_meta(BRAIN_A, 'nd', add_tags=as_json(VIET_NFD))
    check('9 NFD và NFC là một tag', reply.json().get('tags') == ['Viết'], reply.text)
    reply = post_meta(BRAIN_A, 'nd', add_tags=as_json('x' * 41))
    check(
        '9 tag quá 40 ký tự: 400 tag_too_long',
        reply.status_code == 400 and reply.json().get('code') == 'tag_too_long',
        reply.text,
    )
    reply = post_meta(BRAIN_A, 'nd', add_tags='không-phải-json[')
    check(
        '9 chuỗi đơn được nhận như một tag',
        reply.status_code == 200 and 'không-phải-json[' in reply.json()['tags'],
        reply.text,
    )


def export_and_import_bundles():
    """Section 10, plus the capability index line."""
    post_meta(BRAIN_A, 'mk', tags=as_json('Marketing', 'Viết nội dung'))
    archive, _filename = share_bundle.build_bundle(
        'agent',
        'mk',
        agents_dir=BRAIN_A / 'agents',
        workflows_dir=BRAIN_A / 'workflows',
        skills_root=BRAIN_A / 'skills',
    )
    target = new_brain('naota-tags-c-')
    import_into(target, archive, 'goi.zip')
    check(
        '10 xuất/nhập vòng kín giữ đủ tag',
        listed_agent(target, 'mk')['tags'] == ['Marketing', 'Viết nội dung'],
    )
    import_into(target, legacy_bundle('Gói cũ', 'goi-cu', 'Bán hàng'), 'goi-cu.md')
    check(
        '10 nhập gói cũ: group thành đúng một tag',
        listed_agent(target, 'goi-cu')['tags'] == ['Bán hàng'],
    )
    post_meta(target, 'goi-cu', pinned='1')
    post_meta(target, 'goi-cu', pinned='0')
    check(
        '10 gói cũ chuyển đúng một lần (lưu hai lần không nhân đôi)',
        read_agent(target, 'goi-cu')[0]['tags'] == ['Bán hàng'],
    )
    index_text = main._render_naota_index(main._gather_capabilities(str(BRAIN_A)))
    check('chỉ mục ghi tag trên dòng agent', 'tags: Marketing, Viết nội dung' in index_text)


def tags_leave_resonance_alone_and_workflows_unchanged():
    """Sections 11-12."""
    check('11 gắn/bỏ/đổi tên/xoá tag không chạm Cộng hưởng hay engine', touched == [], touched)
    state_dir = Path(STATE)
    check(
        '11 không tạo kho Cộng hưởng hay sổ lượt engine',
        not (state_dir / 'resonance.sqlite3').exists()
        and not (state_dir / 'usage-events.jsonl').exists(),
    )
    workflow = BRAIN_A / 'workflows' / 'wf.md'
    workflow.write_text(
        '---\ntype: workflow\nname: WF\nslug: wf\nstatus: active\ngroup: Content\n'
        'steps: []\n---\nmô tả\n',
        encoding='utf-8',
    )
    reply = post_meta(BRAIN_A, 'wf', kind='workflow', group='Nội dung')
    check(
        '12 workflow vẫn chuyển nhóm như cũ',
        reply.json().get('group') == 'Nội dung'
        and main._read_md(workflow)[0].get('group') == 'Nội dung'
        and 'tags' not in reply.json(),
        reply.text,
    )
    reply = post_meta(BRAIN_A, 'wf', kind='workflow', add_tags=as_json('X'))
    check(
        '12 workflow không nhận tag (400)',
        reply.status_code == 400 and reply.json().get('code') == 'tags_not_for_kind',
        reply.text,
    )


# Review round 1, R1: data that ALREADY exceeds the new limits (a legacy group over 40 characters,
# a file with more than 20 tags) must survive pinning, form saves, bundle import and reloads. The
# checks read the metadata stored in the file, not just the HTTP status.
LONG_GROUP = 'Marketing noi dung cho thi truong quoc te 2026'  # 46 characters, still valid
MANY_TAGS = [f't{index:02d}' for index in range(25)]


def existing_data_over_the_limits_survives():
    brain = new_brain('naota-tags-r1-')
    write_agent(
        brain,
        'dai',
        agent_frontmatter('Dài', 'dai', group=LONG_GROUP, extra='model: sonnet\n'),
        'Thân dài.',
    )
    write_agent(
        brain, 'thuong', agent_frontmatter('Thường', 'thuong', group='Marketing'), 'Thân thường.'
    )
    check(
        'R1 nhóm cũ dài đọc thành đúng một tag (không bị lọc mất)',
        listed_agent(brain, 'dai')['tags'] == [LONG_GROUP],
    )
    reply = post_meta(brain, 'dai', pinned='1')
    meta, body = read_agent(brain, 'dai')
    check(
        'R1 ghim agent nhóm cũ dài: giữ nguyên tag và gương group trong file',
        reply.status_code == 200
        and meta.get('tags') == [LONG_GROUP]
        and meta.get('group') == LONG_GROUP
        and body == 'Thân dài.',
        (reply.text, meta),
    )
    reply = save_form(brain, slug='dai', name='Dài 2', role='y', model='sonnet')
    meta, _ = read_agent(brain, 'dai')
    check(
        'R1 lưu form không gửi tags: giữ nguyên tag dài',
        reply.status_code == 200
        and meta.get('tags') == [LONG_GROUP]
        and meta.get('group') == LONG_GROUP
        and meta.get('name') == 'Dài 2',
        (reply.text, meta),
    )
    check('R1 tải lại (F5) vẫn đúng tag dài', listed_agent(brain, 'dai')['tags'] == [LONG_GROUP])
    post_meta(brain, 'thuong', pinned='1')
    check(
        'R1 đối chứng: tên thường qua cùng đường vẫn đúng',
        stored_tags(brain, 'thuong') == ['Marketing'],
    )
    reply = post_meta(brain, 'dai', remove_tags=as_json(LONG_GROUP))
    check(
        'R1 bỏ được tag cũ dài (so theo khoá, không áp giới hạn độ dài)',
        reply.status_code == 200 and reply.json()['tags'] == [],
        reply.text,
    )
    reply = post_meta(brain, 'dai', add_tags=as_json(LONG_GROUP))
    check(
        'R1 THÊM MỚI tag dài vẫn bị từ chối (giới hạn chỉ cho đầu vào mới)',
        reply.status_code == 400 and reply.json().get('code') == 'tag_too_long',
        reply.text,
    )
    write_agent(brain, 'dai2', agent_frontmatter('Dài 2', 'dai2', group=LONG_GROUP), 'Thân.')
    reply = rename_tag(brain, LONG_GROUP, 'Marketing QT')
    check(
        'R1 đổi tên được tag cũ dài sang tên hợp lệ',
        reply.status_code == 200 and read_agent(brain, 'dai2')[0]['tags'] == ['Marketing QT'],
        reply.text,
    )
    write_agent(brain, 'dai3', agent_frontmatter('Dài 3', 'dai3', group=LONG_GROUP), 'Thân.')
    reply = delete_tag(brain, LONG_GROUP)
    check(
        'R1 xoá được tag cũ dài',
        reply.status_code == 200 and read_agent(brain, 'dai3')[0]['tags'] == [],
        reply.text,
    )
    imported = new_brain('naota-tags-r1-nhap-')
    import_into(imported, legacy_bundle('Gói dài', 'goi-dai', LONG_GROUP), 'goi-dai.md')
    post_meta(imported, 'goi-dai', pinned='1')
    check(
        'R1 nhập gói cũ có nhóm dài rồi ghim: giữ đúng tag',
        stored_tags(imported, 'goi-dai') == [LONG_GROUP]
        and listed_agent(imported, 'goi-dai')['tags'] == [LONG_GROUP],
    )

    write_agent(brain, 'nhieu', agent_frontmatter('Nhiều', 'nhieu', tags=MANY_TAGS), 'Thân.')
    check(
        'R1 file có 25 tag: đọc đủ 25, không cắt', listed_agent(brain, 'nhieu')['tags'] == MANY_TAGS
    )
    post_meta(brain, 'nhieu', pinned='1')
    save_form(brain, slug='nhieu', name='Nhiều', role='z')
    check(
        'R1 ghim rồi lưu form: file vẫn đủ 25 tag',
        stored_tags(brain, 'nhieu') == MANY_TAGS,
        stored_tags(brain, 'nhieu'),
    )
    reply = post_meta(brain, 'nhieu', add_tags=as_json('moi'))
    check(
        'R1 thêm tag thứ 26: từ chối, không đổi file',
        reply.status_code == 400
        and reply.json().get('code') == 'too_many_tags'
        and stored_tags(brain, 'nhieu') == MANY_TAGS,
        reply.text,
    )
    reply = post_meta(brain, 'nhieu', add_tags=as_json('T05'))
    check(
        'R1 thêm tag đã có (khác hoa thường) khi đang quá 20: không lỗi, không đổi',
        reply.status_code == 200 and reply.json()['tags'] == MANY_TAGS,
        reply.text,
    )
    reply = post_meta(brain, 'nhieu', remove_tags=as_json('t00'))
    check(
        'R1 bỏ tag khi đang quá 20 luôn được',
        reply.status_code == 200 and reply.json()['tags'] == MANY_TAGS[1:],
        reply.text,
    )


def run_ui_probe(api_payload):
    """Feed the GET /agents payload to tests/js/agent_tags_ui_probe.js and parse what it prints."""
    probe = subprocess.run(
        ['node', str(Path(ROOT) / 'tests' / 'js' / 'agent_tags_ui_probe.js')],
        input=json.dumps(api_payload),
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=60,
    )
    try:
        return probe, json.loads(probe.stdout)
    except ValueError:
        return probe, None


def ui_and_server_agree_on_tag_keys():
    """R2 + R3: real API data run through the real tag code of the Workspace and Studio pages."""
    brain = new_brain('naota-tags-r3-')
    seeded = (
        ('a', ['Straße']),
        ('b', ['STRASSE']),
        ('c', ['Viết']),
        ('d', ['VIẾT']),
        ('e', ['Viet']),
        ('f', [VIET_NFD]),
        ('g', ['__proto__', 'constructor', 'Marketing']),
        ('h', ['constructor']),
    )
    for slug, tags in seeded:
        save_form(
            brain, slug=slug, name=slug.upper(), role='x', tags=json.dumps(tags, ensure_ascii=False)
        )
    api = client.get('/agents', params={'brain': str(brain), 'prompt': '0'}).json()
    # .get keeps this runnable on code without `tag_keys` (the old head used as a control), so the
    # later cases still run; a missing key only fails this case.
    keys = {agent['slug']: agent.get('tag_keys') for agent in api['agents']}
    check(
        'R3 API trả khoá host: Straße và STRASSE cùng khoá casefold',
        keys['a'] == keys['b'] == ['strasse'],
        keys,
    )
    check(
        'R3 API: Viết, VIẾT, Viết dạng NFD cùng khoá; Viet khác',
        keys['c'] == keys['d'] == keys['f'] and keys['e'] != keys['c'],
        keys,
    )
    check(
        'R2 API nhận và trả nguyên tag __proto__, constructor',
        listed_agent(brain, 'g')['tags'] == ['__proto__', 'constructor', 'Marketing'],
    )
    probe, ui = run_ui_probe(api)
    check(
        'R2/R3 probe giao diện chạy được trên dữ liệu API',
        ui is not None,
        (probe.returncode, probe.stderr[-400:]),
    )
    if ui:
        # Expected grouping: agents bucketed by the key the SERVER computes from each tag name,
        # recomputed here so the API does not need to return it.
        server_buckets = {}
        for agent in api['agents']:
            for key in (agent_tags.tag_key(tag) for tag in agent['tags']):
                server_buckets.setdefault(key, set()).add(agent['slug'])
        workspace, studio = ui['workspace'], ui['studio']
        workspace_counts = {bucket.get('key'): bucket['n'] for bucket in workspace['buckets']}
        studio_counts = {bucket.get('key'): bucket['n'] for bucket in studio['buckets']}
        check(
            'R3 Cộng sự đếm đúng theo khoá server (Straße/STRASSE = 2, Viết = 3, Viet = 1)',
            workspace_counts == {key: len(slugs) for key, slugs in server_buckets.items()},
            workspace_counts,
        )
        check(
            'R3 Studio đếm giống hệt Cộng sự và server',
            studio_counts == workspace_counts,
            studio_counts,
        )
        check(
            'R3 lọc theo khoá ra đúng tập agent của server (Cộng sự và Studio)',
            all(
                sorted(slugs) == workspace['filter'].get(key) == studio['filter'].get(key)
                for key, slugs in server_buckets.items()
            ),
            workspace['filter'],
        )
        check(
            "R3 lọc theo TÊN 'STRASSE' cũng ra cả hai agent",
            workspace['filterByName'].get('STRASSE') == ['a', 'b'],
            workspace['filterByName'],
        )
        ticks = workspace['ticks']
        check(
            'R2/R3 dấu tick bộ chọn đúng khoá của chính agent (kể cả __proto__, constructor)',
            ticks is not None
            and all(
                sorted(agent_tags.tag_key(tag) for tag in agent['tags']) == ticks.get(agent['slug'])
                for agent in api['agents']
            ),
            ticks,
        )
        check(
            'R2 tag __proto__ và constructor được đếm, không làm hỏng prototype',
            workspace_counts.get('__proto__') == 1
            and workspace_counts.get('constructor') == 2
            and ui['prototypeClean'],
            workspace_counts,
        )
    reply = post_meta(brain, 'a', remove_tags=as_json('STRASSE'))
    check(
        "R3 server bỏ 'STRASSE' trên agent mang 'Straße' (cùng khoá với giao diện)",
        reply.json().get('tags') == [],
        reply.text,
    )
    reply = rename_tag(brain, 'viết', 'Viết bài')
    check(
        'R3 đổi tên theo khoá: Viết, VIẾT, NFD cùng đổi; Viet giữ nguyên',
        sorted(reply.json()['changed']) == ['c', 'd', 'f']
        and read_agent(brain, 'e')[0]['tags'] == ['Viet']
        and reply.json().get('tag_key') == agent_tags.tag_key('Viết bài'),
        reply.text,
    )


class LoopLagMeter:
    """Wakes every 20 ms and records how late each wake-up was; a blocked loop shows up as lag."""

    def __init__(self):
        self.lags = []
        self._stopped = False
        self._task = None

    def start(self):
        self._task = asyncio.create_task(self._beat())

    async def _beat(self):
        while not self._stopped:
            started = time.perf_counter()
            await asyncio.sleep(0.02)
            self.lags.append(time.perf_counter() - started - 0.02)

    async def stop(self):
        self._stopped = True
        await self._task


async def measure_lag(coro):
    meter = LoopLagMeter()
    meter.start()
    # Let the meter start its first 20 ms sleep BEFORE the route runs: a synchronous route then
    # blocks the loop, the meter wakes late and the lag is recorded. Without this pause an old
    # blocking route would finish before the meter ever ran, leaving no samples.
    await asyncio.sleep(0.005)
    try:
        result = await coro
    finally:
        await meter.stop()
    # No samples means the measurement broke, not that there was no lag.
    return result, max(meter.lags) if meter.lags else float('inf')


def save_form_call(brain, slug, role):
    """Call the save_agent route function directly, the way the edit form does."""
    return main.save_agent(
        name=slug.upper(),
        role=role,
        skills='',
        model='',
        slug=slug,
        prompt='',
        brain=str(brain),
        model_provider='',
        group=None,
        avatar_shape=None,
        avatar_palette=None,
        avatar_color=None,
        avatar_eye=None,
        avatar_eye_color=None,
        avatar_eye_size=None,
        tags=None,
    )


def tag_io_runs_off_the_event_loop():
    """R4: tag routes do their file I/O on a worker so the loop stays responsive on a slow disk.
    The slow disk is SIMULATED with a sleep inside _write_md, it is not a hardware measurement."""
    brain = new_brain('naota-tags-r4-')
    for index in range(3):
        write_agent(
            brain,
            f'cham{index}',
            agent_frontmatter(f'C{index}', f'cham{index}', tags=['Chậm']),
            f'Thân {index}.',
        )
    real_write = main._write_md

    def slow_write(path, meta, body):
        time.sleep(0.08)
        return real_write(path, meta, body)

    main._write_md = slow_write
    try:
        response, lag = asyncio.run(
            measure_lag(main.agent_tag_rename(brain=str(brain), from_tag='Chậm', to_tag='Nhanh'))
        )
        outcome = json.loads(response.body)
        check(
            f'R4 đổi tên 3 agent khi mỗi lần ghi chậm 80 ms: event loop trễ tối đa {lag * 1000:.0f} ms (< 60 ms)',
            lag < 0.06 and sorted(outcome['changed']) == ['cham0', 'cham1', 'cham2'],
            (lag, outcome),
        )
        response, lag = asyncio.run(
            measure_lag(main.agent_tag_delete(brain=str(brain), tag='Nhanh'))
        )
        check(
            f'R4 xoá tag 3 agent khi ghi chậm: event loop trễ tối đa {lag * 1000:.0f} ms (< 60 ms)',
            lag < 0.06 and json.loads(response.body)['ok'],
            lag,
        )

        async def interleave(form_first):
            add_tag = capability_meta_call(brain, 'cham0', add_tags=as_json('Xen'))
            save = save_form_call(brain, 'cham0', 'vai mới')
            first, second = (save, add_tag) if form_first else (add_tag, save)
            return await asyncio.gather(first, second)

        for form_first in (True, False):
            post_meta(brain, 'cham0', tags='[]')
            asyncio.run(interleave(form_first))
            meta, _ = read_agent(brain, 'cham0')
            order = 'form trước' if form_first else 'tag trước'
            check(
                f'R4 form lưu xen với thêm tag ({order}): giữ cả vai mới lẫn tag',
                meta.get('tags') == ['Xen'] and meta.get('role') == 'vai mới',
                meta,
            )
        slow_writer = main._write_md

        def slow_and_full_for_one(path, meta, body):
            if Path(path).stem == 'cham1':
                raise OSError('đĩa đầy')
            return slow_writer(path, meta, body)

        for index in range(3):
            post_meta(brain, f'cham{index}', tags=as_json('Lỗi'))
        main._write_md = slow_and_full_for_one
        response, lag = asyncio.run(measure_lag(main.agent_tag_delete(brain=str(brain), tag='Lỗi')))
        outcome = json.loads(response.body)
        check(
            'R4 lỗi một phần trên worker vẫn báo đúng đã đổi và chưa đổi',
            response.status_code == 500
            and outcome['changed'] == ['cham0', 'cham2']
            and [failure['slug'] for failure in outcome['failed']] == ['cham1']
            and read_agent(brain, 'cham1')[0]['tags'] == ['Lỗi'],
            outcome,
        )
    finally:
        main._write_md = real_write


# Review round 2, R5: deleting an agent and every write to an agent file are serialised on the
# SAME lock, on a worker. The barrier is deterministic: hold the writer right BEFORE _write_md
# (file already read, lock held), delete through the real API, release, wait for EVERYTHING, and
# only then inspect the disk and GET /agents. Only events are awaited (with timeouts so nothing
# hangs); sleeping is never used as a synchronisation condition.
DELETE_BRAIN = new_brain('naota-tags-r5-')


def seed_tagged(slug, tags):
    write_agent(DELETE_BRAIN, slug, agent_frontmatter(slug, slug, tags=tags))


def status_or_error(result):
    return getattr(result, 'status_code', None) or f'{type(result).__name__}: {result}'[:120]


def async_client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url='http://127.0.0.1'
    )


async def listed_slugs(async_http):
    reply = await async_http.get('/agents', params={'brain': str(DELETE_BRAIN), 'prompt': '0'})
    return [agent['slug'] for agent in reply.json()['agents']]


def gate_for(target, original):
    """Wrap `original` so a call on `target` signals `entered` and waits for `release`."""
    entered, release = threading.Event(), threading.Event()

    def gated(path, *args, **kwargs):
        if Path(path) == target:
            entered.set()
            if not release.wait(5):
                raise RuntimeError('barrier R5 hết giờ')
        return original(path, *args, **kwargs)

    return gated, entered, release


async def delete_while_write_is_held(slug, start_write):
    """Hold the write started by `start_write(client)` just before it writes `slug`, delete the
    agent through the API meanwhile while measuring the loop, then report once all is done."""
    target = DELETE_BRAIN / 'agents' / f'{slug}.md'
    real_write = main._write_md
    gated, entered, release = gate_for(target, real_write)
    meter = LoopLagMeter()
    main._write_md = gated
    try:
        async with async_client() as async_http:
            write_task = asyncio.create_task(start_write(async_http))
            reached_write = await asyncio.to_thread(entered.wait, 5)
            delete_task = asyncio.create_task(
                async_http.post('/agents/delete', data={'brain': str(DELETE_BRAIN), 'slug': slug})
            )
            meter.start()
            # For 300 ms the delete has to WAIT for the lock the other worker holds, while the
            # loop keeps serving the meter.
            await asyncio.wait({delete_task}, timeout=0.3)
            deleted_while_held = delete_task.done()
            file_while_held = target.is_file()
            await meter.stop()
            release.set()
            write_result, delete_result = await asyncio.gather(
                write_task, delete_task, return_exceptions=True
            )
            still_listed = slug in await listed_slugs(async_http)
    finally:
        release.set()
        main._write_md = real_write
    lags = meter.lags
    return {
        'reached_write': reached_write,
        'write': status_or_error(write_result),
        'delete': status_or_error(delete_result),
        'deleted_while_held': deleted_while_held,
        'file_while_held': file_while_held,
        'samples': len(lags),
        'lag_ms': round(max(lags) * 1000) if lags else None,
        'file_at_end': target.is_file(),
        'listed_at_end': still_listed,
    }


def held_write_then_delete_passed(report):
    # Pass: the write reached the lock first, so it finished before the delete ran; the delete did
    # not return before the worker let go; afterwards the agent is gone from disk and API; and the
    # loop produced enough samples without being blocked while the delete waited.
    return (
        report['reached_write']
        and report['write'] == 200
        and report['delete'] == 200
        and not report['deleted_while_held']
        and report['file_while_held']
        and not report['file_at_end']
        and not report['listed_at_end']
        and report['samples'] >= 5
        and report['lag_ms'] is not None
        and report['lag_ms'] < 60
    )


def meta_request(slug, **fields):
    data = {'kind': 'agent', 'slug': slug, 'brain': str(DELETE_BRAIN), **fields}
    return lambda async_http: async_http.post('/capability/meta', data=data)


def rename_request(old, new):
    data = {'brain': str(DELETE_BRAIN), 'from_tag': old, 'to_tag': new}
    return lambda async_http: async_http.post('/agents/tags/rename', data=data)


HELD_WRITE_CASES = [
    ('đổi tên tag', 'r5-doi-ten', ['Cũ5'], rename_request('Cũ5', 'Mới5')),
    (
        'xoá tag',
        'r5-xoa-tag',
        ['Bỏ5'],
        lambda async_http: async_http.post(
            '/agents/tags/delete', data={'brain': str(DELETE_BRAIN), 'tag': 'Bỏ5'}
        ),
    ),
    (
        '/capability/meta thêm tag',
        'r5-meta',
        ['A5'],
        meta_request('r5-meta', add_tags=as_json('B5')),
    ),
    ('/capability/meta ghim', 'r5-ghim', ['A5'], meta_request('r5-ghim', pinned='1')),
    (
        'form lưu agent',
        'r5-form',
        ['A5'],
        lambda async_http: async_http.post(
            '/agents',
            data={'name': 'R5 Form', 'role': 'vai', 'slug': 'r5-form', 'brain': str(DELETE_BRAIN)},
        ),
    ),
    (
        'thêm link tài liệu của agent',
        'r5-link',
        ['A5'],
        lambda async_http: async_http.post(
            '/agents/r5-link/assets/links',
            data={'url': 'https://example.com/r5', 'brain': str(DELETE_BRAIN)},
        ),
    ),
]


async def delete_finishes_before_write_enters_lock(slug, start_write):
    """The write has located the file but NOT yet taken the lock; the API delete runs to the end
    first, and only then is the write released. The gate sits on `_sua_meta_agent`, the point
    where the lock is entered."""
    target = DELETE_BRAIN / 'agents' / f'{slug}.md'
    real_edit = main._sua_meta_agent
    gated, entered, release = gate_for(target, real_edit)
    main._sua_meta_agent = gated
    try:
        async with async_client() as async_http:
            write_task = asyncio.create_task(start_write(async_http))
            reached = await asyncio.to_thread(entered.wait, 5)
            delete_reply = await async_http.post(
                '/agents/delete', data={'brain': str(DELETE_BRAIN), 'slug': slug}
            )
            gone_first = not target.is_file()
            release.set()
            (write_result,) = await asyncio.gather(write_task, return_exceptions=True)
            still_listed = slug in await listed_slugs(async_http)
    finally:
        release.set()
        main._sua_meta_agent = real_edit
    return {
        'reached': reached,
        'delete': status_or_error(delete_reply),
        'gone_first': gone_first,
        'write': status_or_error(write_result),
        'body': write_result.json() if hasattr(write_result, 'json') else {},
        'file_at_end': target.is_file(),
        'listed_at_end': still_listed,
    }


def delete_and_writes_share_one_lock():
    for label, slug, tags, start_write in HELD_WRITE_CASES:
        seed_tagged(slug, tags)
        report = asyncio.run(delete_while_write_is_held(slug, start_write))
        check(
            f'R5 {label} đang ghi + xoá agent: xoá đợi khoá, agent vắng trên đĩa và API sau cùng, '
            f'event loop {report["samples"]} mẫu, trễ tối đa {report["lag_ms"]} ms',
            held_write_then_delete_passed(report),
            report,
        )

    seed_tagged('r5-sau-meta', ['A5'])
    report = asyncio.run(
        delete_finishes_before_write_enters_lock(
            'r5-sau-meta', meta_request('r5-sau-meta', add_tags=as_json('B5'))
        )
    )
    check(
        'R5 xoá xong trước, /capability/meta cũ tới sau: 404 có kiểm soát, không tạo lại',
        report['reached']
        and report['delete'] == 200
        and report['gone_first']
        and report['write'] == 404
        and not report['file_at_end']
        and not report['listed_at_end'],
        report,
    )
    seed_tagged('r5-sau-doi', ['Cũ6'])
    seed_tagged('r5-ban-doi', ['Cũ6'])
    report = asyncio.run(
        delete_finishes_before_write_enters_lock('r5-sau-doi', rename_request('Cũ6', 'Mới6'))
    )
    check(
        'R5 xoá xong giữa lúc đổi tên hàng loạt: agent đã xoá bỏ qua (không đổi, không lỗi), agent khác vẫn đổi',
        report['reached']
        and report['delete'] == 200
        and report['write'] == 200
        and report['body'].get('changed') == ['r5-ban-doi']
        and report['body'].get('failed') == []
        and not report['file_at_end']
        and not report['listed_at_end']
        and stored_tags(DELETE_BRAIN, 'r5-ban-doi') == ['Mới6'],
        report,
    )

    # In sequence: delete first, then a stale action from another tab still showing the agent
    # arrives; none of them may recreate the file.
    seed_tagged('r5-tuan-tu', ['Cũ7'])
    deleted = delete_agent(DELETE_BRAIN, 'r5-tuan-tu')
    meta_reply = post_meta(DELETE_BRAIN, 'r5-tuan-tu', add_tags=as_json('X7'))
    rename_reply = rename_tag(DELETE_BRAIN, 'Cũ7', 'Mới7')
    delete_reply = delete_tag(DELETE_BRAIN, 'Cũ7')
    link_reply = client.post(
        '/agents/r5-tuan-tu/assets/links',
        data={'url': 'https://example.com/x', 'brain': str(DELETE_BRAIN)},
    )
    check(
        'R5 xoá rồi mới sửa tag, đổi tên, xoá tag, thêm link: 404 hay không đổi gì, không tạo lại agent',
        deleted.status_code == 200
        and meta_reply.status_code == 404
        and rename_reply.json().get('changed') == []
        and rename_reply.json().get('ok')
        and delete_reply.json().get('changed') == []
        and link_reply.status_code == 404
        and not (DELETE_BRAIN / 'agents' / 'r5-tuan-tu.md').exists()
        and 'r5-tuan-tu' not in [agent['slug'] for agent in listed(DELETE_BRAIN)],
        [meta_reply.status_code, rename_reply.text, delete_reply.text, link_reply.status_code],
    )

    # Control: rename then delete in sequence still deletes; saving the form under the same slug
    # afterwards CREATES a new agent (same as main).
    seed_tagged('r5-doi-chung', ['Cũ8'])
    rename_tag(DELETE_BRAIN, 'Cũ8', 'Mới8')
    deleted = delete_agent(DELETE_BRAIN, 'r5-doi-chung')
    check(
        'R5 đối chứng: đổi tên rồi xoá tuần tự, agent bị xoá',
        deleted.status_code == 200 and not (DELETE_BRAIN / 'agents' / 'r5-doi-chung.md').exists(),
    )
    recreated = client.post(
        '/agents',
        data={
            'name': 'R5 Mới',
            'role': 'vai mới',
            'slug': 'r5-doi-chung',
            'brain': str(DELETE_BRAIN),
        },
    )
    meta, _ = read_agent(DELETE_BRAIN, 'r5-doi-chung')
    check(
        'R5 đối chứng: form lưu sau khi xoá tạo agent mới, không mang tag hay vai cũ',
        recreated.status_code == 200 and meta.get('tags') == [] and meta.get('role') == 'vai mới',
        meta,
    )


def pure_helpers():
    check(
        'thuần: rename không có tag thì không đổi',
        agent_tags.rename(['A'], 'B', 'C') == (['A'], False),
    )
    check(
        'thuần: tags chuỗi đơn trong file đọc thành một tag',
        agent_tags.tags_of({'tags': 'Marketing'}) == ['Marketing'],
    )
    check(
        'thuần: tags lạ (số) bỏ qua khi đọc', agent_tags.tags_of({'tags': [1, 'A', None]}) == ['A']
    )
    check(
        'thuần: có tags thì không đọc group', agent_tags.tags_of({'tags': [], 'group': 'Cũ'}) == []
    )
    try:
        agent_tags.normalize_tags([f't{index}' for index in range(21)])
    except agent_tags.TagError as error:
        check('thuần: quá 20 tag bị từ chối', str(error) == 'too_many_tags')
    else:
        check('thuần: quá 20 tag bị từ chối', False)


legacy_files_migrate_safely()
several_tags_add_and_remove()
edit_form_without_tags_keeps_them()
old_clients_that_only_send_group()
rename_merge_and_delete_tags()
concurrent_writers_and_partial_failure()
normalisation_unicode_and_special_characters()
export_and_import_bundles()
tags_leave_resonance_alone_and_workflows_unchanged()
existing_data_over_the_limits_survives()
ui_and_server_agree_on_tag_keys()
tag_io_runs_off_the_event_loop()
delete_and_writes_share_one_lock()
pure_helpers()

if _fails:
    print(f'\n{len(_fails)} FAIL:', _fails)
    sys.exit(1)
print('\nOK - test_agent_tags: tất cả pass')
