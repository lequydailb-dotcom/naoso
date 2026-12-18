"""Self-learning can now EDIT an existing skill in place (op=update), not only create new ones.

`_promote_sync` used to reject any skill whose slug already existed ("exists,
will not overwrite"). So when a chat exposed a mistake in a skill, the learning
pass was stuck: it either dropped the fix or spawned a near-duplicate slug next
to the original. Agents and workflows already had `op=update` behind four
guards enforced in Python; this brings the same pattern to skills and adds TWO
guards that only skills need:

  5. SYSTEM skills shipped with the app are off limits. Editing one makes the
     app stop updating it, which quietly loses a built-in capability.
  6. Skills the user has DISABLED are off limits, for both create and update.

Each guard breaks something different when it goes missing, so each has its own test.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
from pathlib import Path

import yaml

from learn import LearnDeps
from learn import LearnFeature

# Only skill promotion is switched on for these tests.
SKILL_ONLY_CAPS = {
    'memory': False,
    'wiki': False,
    'skill': True,
    'task': False,
    'agent': False,
    'workflow': False,
}

ORIGINAL_BODY = '## Khi nào dùng\nKhi cần chốt đơn.\n\n## Quy trình\n1. Bước cũ.'
IMPROVED_BODY = ORIGINAL_BODY + '\n2. Bước còn thiếu.'
ADDED_STEP = 'Bước còn thiếu'


def _write_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def build_learner(tmp_path):
    deps = LearnDeps(
        build_system_prompt=lambda name: '',
        brain_root=lambda name: str(tmp_path),
        brain_memory_dir=lambda name: tmp_path / 'memory',
        resolve_subfolder=lambda root, key, default: str(tmp_path / 'Wiki'),
        aux_model=lambda: None,
        atomic_write_text=_write_file,
        sessions_store=None,
        state_dir=tmp_path,
        readonly_tools=['Read'],
    )
    return LearnFeature(deps)


def write_existing_skill(tmp_path, slug='chot-don', extra_frontmatter='', body=ORIGINAL_BODY):
    skill_file = tmp_path / 'skills' / slug / 'SKILL.md'
    frontmatter = (
        'name: Chốt đơn\n'
        'description: Chốt đơn cho khách đã hỏi giá.\n'
        'group: Sales\n'
        'status: active\n'
        'created: 2026-01-01\n'
        'model: sonnet\n'
        f'{extra_frontmatter}'
    )
    _write_file(skill_file, f'---\n{frontmatter}---\n{body}\n')
    return skill_file


def proposal(**overrides):
    """A skill proposal as the learning fork would return it; update by default."""
    return {
        'op': 'update',
        'slug': 'chot-don',
        'name': 'Chốt đơn',
        'description': 'Chốt đơn cho khách đã hỏi giá.',
        'group': 'Sales',
        'body': IMPROVED_BODY,
        'reason': 'Làm theo skill cũ bị sót bước xác nhận địa chỉ',
        'confidence': 3,
        **overrides,
    }


def promote(learner, *proposals, allow_write=True):
    return learner._promote_sync(
        'brain',
        {'skills': list(proposals)},
        learner.read_config(),
        SKILL_ONLY_CAPS,
        allow_write=allow_write,
    )


def read_skill(skill_file):
    """Return (parsed frontmatter, stripped body)."""
    _, frontmatter, body = skill_file.read_text(encoding='utf-8').split('---\n', 2)
    return yaml.safe_load(frontmatter), body.strip()


def was_refused(report, skill_file, phrase):
    """The file kept its old body and the report names the reason."""
    untouched = ADDED_STEP not in skill_file.read_text(encoding='utf-8')
    explained = any(phrase in reason for reason in report['blocked'])
    return untouched and explained


# Updating works, and in place -----------------------------------------------


def test_sua_tai_cho_khong_de_ra_ban_sao(tmp_path):
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path)
    report = promote(learner, proposal())
    assert report['skills_updated'] == ['chot-don'], report
    assert report['skills'] == []
    # No second slug appears beside the original.
    assert list((tmp_path / 'skills').iterdir()) == [skill_file.parent]
    _, body = read_skill(skill_file)
    assert ADDED_STEP in body


def test_giu_nguyen_thu_cua_chu(tmp_path):
    """name, group, status, created and ANY custom field the owner added belong to the OWNER.
    Learning may only change the expertise itself; otherwise every edit would erase choices
    the user made."""
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path, extra_frontmatter='uu_tien: cao\n')
    promote(learner, proposal(name='Tên fork tự đặt', group='Nhóm fork tự đặt'))
    meta, _ = read_skill(skill_file)
    assert meta['name'] == 'Chốt đơn'
    assert meta['group'] == 'Sales'
    assert meta['status'] == 'active'
    # Checked on the raw text: PyYAML turns an unquoted date into datetime.date,
    # while what must survive is the exact line on disk.
    assert 'created: 2026-01-01' in skill_file.read_text(encoding='utf-8')
    assert meta['model'] == 'sonnet'
    assert meta['uu_tien'] == 'cao'
    assert meta['learned_updated']


def test_de_trong_description_la_giu_nguyen_khong_phai_xoa(tmp_path):
    """An empty description would leave the skill unroutable, so a blank from the fork
    means "leave it alone"."""
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path)
    promote(learner, proposal(description=''))
    meta, _ = read_skill(skill_file)
    assert meta['description'] == 'Chốt đơn cho khách đã hỏi giá.'


def test_ghi_lai_lich_su_sua(tmp_path):
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path)
    promote(learner, proposal())
    _, body = read_skill(skill_file)
    assert 'sót bước xác nhận địa chỉ' in body


def test_description_co_dau_hai_cham_van_doc_lai_duoc(tmp_path):
    """The most common way skill frontmatter breaks (see the note on `_skill_frontmatter`):
    a Vietnamese description with a colon, written unquoted, parses as a mapping. The
    forgiving router then returns {} and the skill silently loses ALL of its frontmatter.
    The update path goes through `dump_fm`, not `_skill_frontmatter`, so it needs its own
    check."""
    import skill_router

    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path)
    with_colon = 'Chốt đơn: khách đã hỏi giá nhưng chưa chốt'
    promote(learner, proposal(description=with_colon))
    meta = skill_router.split_frontmatter(skill_file.read_text(encoding='utf-8'))[0]
    assert meta.get('description') == with_colon


# The six guards -------------------------------------------------------------


def test_rao1_khong_co_file_thi_khong_am_tham_tao_moi(tmp_path):
    learner = build_learner(tmp_path)
    report = promote(learner, proposal(slug='chua-ton-tai'))
    assert not (tmp_path / 'skills' / 'chua-ton-tai').exists()
    assert any('chưa có skill' in reason for reason in report['blocked']), report['blocked']


def test_rao2_sua_ma_khong_neu_ly_do_thi_chan(tmp_path):
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path)
    report = promote(learner, proposal(reason='  '))
    assert was_refused(report, skill_file, 'không nêu lý do'), report['blocked']


def test_rao4_learn_lock_la_cam_dung(tmp_path):
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path, extra_frontmatter='learn_lock: true\n')
    report = promote(learner, proposal())
    assert was_refused(report, skill_file, 'learn_lock'), report['blocked']


def test_rao5_skill_he_thong_la_cam(tmp_path):
    """naota-builder ships with the app and updates itself. Editing it would turn that copy
    into the user's own, the app would stop updating it, and a default capability would
    quietly go stale."""
    import system_sync

    assert system_sync.is_system_skill('naota-builder')
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path, slug='naota-builder')
    report = promote(learner, proposal(slug='naota-builder'))
    assert was_refused(report, skill_file, 'hệ thống'), report['blocked']


def test_rao6_skill_user_da_tat_thi_khong_hoi_sinh(tmp_path):
    learner = build_learner(tmp_path)
    _write_file(
        tmp_path / 'skills' / '.disabled' / 'chot-don' / 'SKILL.md', '---\nname: x\n---\ncũ'
    )
    report = promote(learner, proposal())
    assert not (tmp_path / 'skills' / 'chot-don').exists()
    assert any('đã tắt' in reason for reason in report['blocked']), report['blocked']


def test_op_create_van_khong_bao_gio_de_skill_da_co(tmp_path):
    """Create behaves exactly as before: a slug that already exists stops it, no overwrite."""
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path)
    report = promote(learner, proposal(op='create'))
    assert was_refused(report, skill_file, 'đã tồn tại'), report['blocked']


def test_tao_moi_van_chay_binh_thuong(tmp_path):
    learner = build_learner(tmp_path)
    report = promote(learner, proposal(op='create', slug='viet-email'))
    assert report['skills'] == ['viet-email']
    meta, _ = read_skill(tmp_path / 'skills' / 'viet-email' / 'SKILL.md')
    assert meta['origin'] == 'naota-learned'


# Dry run: list the change, write nothing ------------------------------------


def test_dry_run_khong_ghi_gi(tmp_path):
    learner = build_learner(tmp_path)
    skill_file = write_existing_skill(tmp_path)
    report = promote(learner, proposal(), allow_write=False)
    assert report['skills_updated'] == ['chot-don']
    assert ADDED_STEP not in skill_file.read_text(encoding='utf-8')


# The prompt must SHOW which skills can be edited ----------------------------


def test_prompt_liet_ke_skill_da_co_va_dan_nhan_cam(tmp_path):
    learner = build_learner(tmp_path)
    write_existing_skill(tmp_path)
    write_existing_skill(tmp_path, slug='naota-builder')
    write_existing_skill(tmp_path, slug='da-khoa', extra_frontmatter='learn_lock: true\n')
    prompt = learner._build_prompt(SKILL_ONLY_CAPS, 'brain', 'hội thoại')
    for expected in ('SKILL ĐÃ CÓ', '- chot-don', '[hệ thống, cấm sửa]', '[chủ đã khoá]'):
        assert expected in prompt, expected


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
